/*
 * SPDX-License-Identifier: MIT
 *
 * Copyright (c) 2026 Philip Langdale
 *
 * Permission is hereby granted, free of charge, to any person obtaining a copy
 * of this software and associated documentation files (the "Software"), to deal
 * in the Software without restriction, including without limitation the rights
 * to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
 * copies of the Software, and to permit persons to whom the Software is
 * furnished to do so, subject to the following conditions:
 *
 * The above copyright notice and this permission notice shall be included in
 * all copies or substantial portions of the Software.
 *
 * THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 * IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 * FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 * AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 * LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 * OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 * SOFTWARE.
 */

/* Read-only GB202 GDDR7 collector. Derived from philipl/nvidia-gpu-sensors.
 * Multi-GPU device-minor mapping based on VACInc/nvidia-gpu-sensors-beszel.
 * Local integration and validation: xtlys, assisted by OpenAI Codex.
 * Only READ_32 register operations; no power, clock or fan changes.
 */
#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>
#include <fcntl.h>
#include <unistd.h>
#include <sys/ioctl.h>
#define NV_IOCTL_MAGIC 'F'
#define NV_ESC_RM_ALLOC 0x2B
#define NV_ESC_RM_CONTROL 0x2A
#define NV_ESC_RM_FREE 0x29
#define NV_MAX_DEVICES 32
#define NV_PROC_NAME_MAX_LENGTH 100
#define NV2080_CTRL_CMD_GPU_EXEC_REG_OPS 0x20800122
#define NV2080_REG_OP_READ_32 0
#define NV2080_REG_OP_TYPE_GLOBAL 0
#define REGOPS_MAX_OPS 80
typedef uint32_t NvU32;
typedef int32_t  NvS32;
typedef uint32_t NvHandle;

typedef struct {
    NvHandle hRoot, hObjectParent, hObjectNew;
    NvU32    hClass;
    uint64_t pAllocParms;
    NvU32    paramsSize, status;
} NVOS21;

typedef struct {
    NvHandle hClient, hObject;
    NvU32    cmd, flags;
    uint64_t params;
    NvU32    paramsSize, status;
} NVOS54;

typedef struct {
    NvHandle hRoot, hObjectParent, hObjectOld;
    NvU32    status;
} NVOS00;

typedef struct {
    NvHandle hClient, hDevice, hMemory;
    uint64_t offset, length, pLinearAddress;
    NvU32    status, flags;
    int      fd;
    int      pad;
} NVOS33_FD;

typedef struct {
    NvHandle hClient;
    NvU32    processID;
    char     processName[NV_PROC_NAME_MAX_LENGTH];
    uint64_t pOsPidInfo;
} NV0000_ALLOC;

typedef struct {
    NvU32    deviceId;
    NvHandle hClientShare, hTargetClient, hTargetDevice;
    NvU32    flags;
    uint64_t vaSpaceSize, vaStartInternal, vaLimitInternal;
    NvU32    vaMode;
} NV0080_ALLOC;

typedef struct {
    NvU32 subDeviceId;
} NV2080_ALLOC;

typedef struct {
    uint8_t  regOp, regType, regStatus, regQuad;
    NvU32    regGroupMask, regSubGroupMask, regOffset;
    NvU32    regValueHi, regValueLo, regAndNMaskHi, regAndNMaskLo;
} NV2080_REG_OP;

typedef struct {
    NvHandle hClientTarget, hChannelTarget;
    NvU32    bNonTransactional, reserved00[2], regOpCount;
    uint64_t regOps;
    struct { NvU32 flags; uint64_t route; } grRouteInfo;
} NV2080_EXEC_REG_OPS_PARAMS;

_Static_assert(sizeof(NV2080_REG_OP) == 32, "NV2080_REG_OP layout");
_Static_assert(sizeof(NV2080_EXEC_REG_OPS_PARAMS) == 48, "EXEC_REG_OPS params layout");

typedef struct {
    uint64_t polledDataMask;
} NV00DE_ALLOC;

typedef struct {
    NvU32 gpuIds[NV_MAX_DEVICES];
    NvU32 excludedGpuIds[NV_MAX_DEVICES];
    NvU32 gpuFlags[NV_MAX_DEVICES];
} PROBED_IDS;

typedef struct {
    NvU32 gpuIds[NV_MAX_DEVICES];
    NvU32 failedId;
} ATTACH_IDS;

typedef struct {
    NvU32 gpuId, gpuFlags, deviceInstance, subDeviceInstance;
    NvU32 sliStatus, boardId, gpuInstance;
    NvS32 numaId;
} IDINFO_V2;

static int g_fd = -1;

static int nv_ioctl(unsigned nr, void *arg, unsigned size)
{
    return ioctl(g_fd, _IOC(_IOC_READ | _IOC_WRITE, NV_IOCTL_MAGIC, nr, size), arg);
}

static int rm_alloc(NvHandle hRoot, NvHandle parent, NvHandle *pNew, NvU32 cls, void *params, NvU32 psize)
{
    NVOS21 p = {0};
    p.hRoot = hRoot;
    p.hObjectParent = parent;
    p.hObjectNew = *pNew;
    p.hClass = cls;
    p.pAllocParms = (uint64_t)(uintptr_t)params;
    p.paramsSize = psize;
    if (nv_ioctl(NV_ESC_RM_ALLOC, &p, sizeof p) != 0 || p.status != 0)
        return -1;
    *pNew = p.hObjectNew;
    return 0;
}

static int rm_control(NvHandle hClient, NvHandle hObject, NvU32 cmd, void *params, NvU32 psize)
{
    NVOS54 p = {0};
    p.hClient = hClient;
    p.hObject = hObject;
    p.cmd = cmd;
    p.params = (uint64_t)(uintptr_t)params;
    p.paramsSize = psize;
    if (nv_ioctl(NV_ESC_RM_CONTROL, &p, sizeof p) != 0 || p.status != 0)
        return -1;
    return 0;
}

/* Batch-read global memory offsets via EXEC_REG_OPS ioctl. */
static int regops_read(NvHandle hClient, NvHandle hSubdev,
                       const NvU32 *offs, int n, NvU32 *vals)
{
    NV2080_REG_OP ops[REGOPS_MAX_OPS] = {0};
    if (n < 1 || n > (int)(sizeof ops / sizeof ops[0]))
        return -1;
    for (int i = 0; i < n; i++) {
        ops[i].regOp = NV2080_REG_OP_READ_32;
        ops[i].regType = NV2080_REG_OP_TYPE_GLOBAL;
        ops[i].regOffset = offs[i];
    }
    NV2080_EXEC_REG_OPS_PARAMS p = {0};
    p.bNonTransactional = 1;
    p.regOpCount = n;
    p.regOps = (uint64_t)(uintptr_t)ops;
    if (rm_control(hClient, hSubdev, NV2080_CTRL_CMD_GPU_EXEC_REG_OPS, &p, sizeof p))
        return -1;
    /* Caller validates returned values. */
    for (int i = 0; i < n; i++)
        vals[i] = ops[i].regStatus ? 0xBADF0000u : ops[i].regValueLo;
    return 0;
}

typedef uint8_t  NvU8;
typedef uint16_t NvU16;
typedef uint64_t NvU64;
typedef uint8_t  NvBool;


typedef struct {
    NvU32    domain;        /* PCI domain number   */
    NvU8     bus;           /* PCI bus number      */
    NvU8     slot;          /* PCI slot number     */
    NvU8     function;      /* PCI function number */
    NvU16    vendor_id;     /* PCI vendor ID       */
    NvU16    device_id;     /* PCI device ID       */
} nv_pci_info_t;

typedef struct nv_ioctl_card_info
{
    NvBool        valid;
    nv_pci_info_t pci_info;            /* PCI config information      */
    NvU32         gpu_id;
    NvU16         interrupt_line;
    NvU64         reg_address __attribute__((aligned(8)));
    NvU64         reg_size    __attribute__((aligned(8)));
    NvU64         fb_address  __attribute__((aligned(8)));
    NvU64         fb_size     __attribute__((aligned(8)));
    NvU32         minor_number;
    NvU8          dev_name[10];  /* device names such as vmgfx[0-32] for vmkernel */
} nv_ioctl_card_info_t;

struct nv_ioctl_wait_open_complete {
    int rc;
    NvU32 adapterStatus;
};


static void rm_free(NvHandle root, NvHandle object) {
    NVOS00 p = {.hRoot=root,.hObjectOld=object};
    nv_ioctl(NV_ESC_RM_FREE,&p,sizeof p);
}
int main(void) {
    nv_ioctl_card_info_t cards[NV_MAX_DEVICES] = {0};
    g_fd=open("/dev/nvidiactl",O_RDWR|O_CLOEXEC);
    if(g_fd<0 || nv_ioctl(200,cards,sizeof cards)<0) return 1;
    NvHandle root=0xCB000001;
    NV0000_ALLOC ca={.hClient=root,.processID=getpid()};
    snprintf(ca.processName,sizeof ca.processName,"cc-vram-reader");
    if(rm_alloc(0,0,&root,0x41,&ca,sizeof ca)) return 2;
    puts("["); int emitted=0;
    for(int i=0;i<NV_MAX_DEVICES;i++) {
        if(!cards[i].valid) continue;
        nv_ioctl_card_info_t *c=&cards[i];
        IDINFO_V2 idi={.gpuId=c->gpu_id};
        int ok=0,count=0,temps[64],ids[64];
        int fd=-1; NvHandle dev=0xCB000002+i*0x10,sub=dev+1;
        int have_dev=0;
        if(rm_control(root,root,0x205,&idi,sizeof idi)) goto report;
        char node[64];snprintf(node,sizeof node,"/dev/nvidia%u",c->minor_number);
        fd=open(node,O_RDWR|O_CLOEXEC);if(fd<0) goto report;
        struct nv_ioctl_wait_open_complete wait={0};
        if(ioctl(fd,_IOC(_IOC_READ|_IOC_WRITE,NV_IOCTL_MAGIC,218,sizeof wait),&wait)<0 || wait.rc) goto report;
        struct {int ctl_fd;} reg={g_fd};
        if(ioctl(fd,_IOC(_IOC_READ|_IOC_WRITE,NV_IOCTL_MAGIC,201,sizeof reg),&reg)<0) goto report;
        NV0080_ALLOC da={.deviceId=idi.deviceInstance};
        if(rm_alloc(root,root,&dev,0x80,&da,sizeof da)) goto report;
        have_dev=1;
        NV2080_ALLOC sa={.subDeviceId=idi.subDeviceInstance};
        if(rm_alloc(root,dev,&sub,0x2080,&sa,sizeof sa)) goto report;
        NvU32 zero=0,boot=0;
        if(regops_read(root,sub,&zero,1,&boot) || (boot>>20)!=0x1B2) goto report;
        NvU32 offs[80],vals[80];int n=0;
        for(int p=0;p<16;p++){
            for(int k=0;k<4;k++)offs[n++]=0x9024C0+p*0x4000+k*4;
            offs[n++]=0x9024D0+p*0x4000;
        }
        if(regops_read(root,sub,offs,80,vals)) goto report;
        for(int p=0;p<16;p++)for(int k=0;k<4;k++){
            unsigned dq=vals[p*5+k],vld=vals[p*5+4],code=(dq>>16)&255;
            if((vld>>16)==0xBADF || !(vld&(1u<<(24+k))))continue;
            if((dq>>16)==0xBADF || code<10 || code>80)continue;
            ids[count]=p*4+k;temps[count++]=((int)code-20)*2;
        }
        ok=count==32;
report:
        if(emitted++)puts(",");
        printf("{\"pci\":\"%04x:%02x:%02x.%u\",\"minor\":%u,\"ok\":%s,\"modules\":[",
            c->pci_info.domain,c->pci_info.bus,c->pci_info.slot,c->pci_info.function,c->minor_number,ok?"true":"false");
        for(int j=0;j<count;j++)printf("%s{\"id\":%d,\"temp\":%d}",j?",":"",ids[j],temps[j]);
        printf("]}");
        if(have_dev)rm_free(root,dev);
        if(fd>=0)close(fd);
    }
    puts("\n]");rm_free(root,root);close(g_fd);return emitted?0:3;
}
