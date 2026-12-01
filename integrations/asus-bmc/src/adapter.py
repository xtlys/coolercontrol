#!/usr/bin/python3
import concurrent.futures
import json
import logging
import signal
import socket
import os
import sys
import threading
import time
from pathlib import Path
import grpc
from cooling_runtime import CoolingRuntime, SDR, Superseded
from coolercontrol.device_service.v1 import device_service_pb2_grpc as service
from coolercontrol.device_service.v1 import health_pb2, list_devices_pb2, status_pb2
from coolercontrol.device_service.v1 import initialize_device_pb2, shutdown_pb2
from coolercontrol.device_service.v1 import reset_channel_pb2, enable_manual_fan_control_pb2, fixed_duty_pb2, speed_profile_pb2
from coolercontrol.models.v1 import device_pb2, device_info_pb2, channel_info_pb2, speed_options_pb2, driver_info_pb2, status_pb2 as metrics, temp_info_pb2

class Adapter(service.DeviceServiceServicer):
    def __init__(self,bmc):
        self.bmc=bmc;self.started=time.monotonic()

    def Health(self,request,context):
        data=self.bmc.current()
        return health_pb2.HealthResponse(name='custom-device',version='1.1.1-bmc',status=1 if data['ok'] else 3,uptime_seconds=int(time.monotonic()-self.started))

    def ListDevices(self,request,context):
        b=self.bmc
        channels={}
        for i,name in enumerate(b.fans):
            options=speed_options_pb2.SpeedOptions(min_duty=b.min_display_duty(name),max_duty=100,fixed_enabled=b.can_control(name))
            if b.can_control(name):options.extension=1
            channels['fan'+str(i+1)]=channel_info_pb2.ChannelInfo(label=name,speed_options=options)
        # Diagnostic metrics are read-only percentages, not physical fan RPMs.
        channels['bmc_health']=channel_info_pb2.ChannelInfo(label='BMC 采集健康（100=正常）')
        channels['bmc_alarm']=channel_info_pb2.ChannelInfo(label='BMC 硬件告警（100=触发）')
        info=device_info_pb2.DeviceInfo(channels=channels,
             temps={'bmc_cpu_temp':temp_info_pb2.TempInfo(label='BMC CPU 温度',number=1)},
             temp_min=0,temp_max=100,profile_min_length=5,profile_max_length=5,model='ASUS Pro WS W890E-SAGE SE / BMC 2.01',
             driver_info=driver_info_pb2.DriverInfo(name='ASUS BMC IPMI adapter',version='1.1.1',locations=[]))
        return list_devices_pb2.ListDevicesResponse(devices=[device_pb2.Device(id='asus-bmc-fans',name='ASUS BMC Fans',info=info)])

    def Status(self,request,context):
        if request.device_id!='asus-bmc-fans':context.abort(grpc.StatusCode.NOT_FOUND,'Unknown device')
        self.bmc.last_client=time.monotonic()
        d=self.bmc.current();result=[]
        for s in d['sensors']:
            metric=metrics.Status.FanSpeed()
            if d['ok'] and s['unit']!='discrete' and s['value'] is not None:metric.rpm=max(0,int(s['value']))
            if d['ok'] and s['zone'] is not None:
                z=d['zones'][s['zone']];duties=[p[1] for p in self.bmc.display_curve(z)[:3]]
                if z['mode']==4 and len(set(duties))==1:
                    # Configuration setpoint, not a measured PWM feedback.
                    metric.duty=duties[0]
            result.append(metrics.Status(id=s['id'],speed=metric))
        result.append(metrics.Status(id='bmc_health',speed=metrics.Status.FanSpeed(duty=100 if d['ok'] else 0)))
        active=d.get('control_fault',False) or d.get('control_failsafe',False) or any(s['level'] in ('warning','critical') for s in d['sensors'])
        result.append(metrics.Status(id='bmc_alarm',speed=metrics.Status.FanSpeed(duty=100 if active else 0)))
        for s in d['temperatures']:
            if s['name']=='CPU Package Temp' and d['ok'] and s['value'] is not None:result.append(metrics.Status(id='bmc_cpu_temp',temp=s['value']))
        return status_pb2.StatusResponse(status=result)

    def channel(self,request,context):
        if request.device_id!='asus-bmc-fans':context.abort(grpc.StatusCode.NOT_FOUND,'Unknown device')
        try:
            index=int(request.channel_id.removeprefix('fan'))-1
            name=self.bmc.fans[index]
            if index<0 or not self.bmc.accepts_control(name):raise ValueError()
            return name
        except (ValueError,IndexError):context.abort(grpc.StatusCode.FAILED_PRECONDITION,'接口只读或无已确认的控制区')

    def FixedDuty(self,request,context):
        name=self.channel(request,context)
        try:self.bmc.control(name,'set_duty',request.duty,context.is_active)
        except Superseded as e:context.abort(grpc.StatusCode.ABORTED,str(e))
        except ValueError as e:context.abort(grpc.StatusCode.INVALID_ARGUMENT,str(e))
        except Exception as e:
            logging.exception('Control rejected');context.abort(grpc.StatusCode.INTERNAL,str(e))
        return fixed_duty_pb2.FixedDutyResponse()

    def ResetChannel(self,request,context):
        name=self.channel(request,context)
        try:self.bmc.control(name,'reset',None,context.is_active)
        except Superseded as e:context.abort(grpc.StatusCode.ABORTED,str(e))
        except Exception as e:context.abort(grpc.StatusCode.INTERNAL,str(e))
        return reset_channel_pb2.ResetChannelResponse()

    def SpeedProfile(self,request,context):
        name=self.channel(request,context)
        if request.HasField('temp_source_id') and request.temp_source_id not in ('','bmc_cpu_temp'):
            context.abort(grpc.StatusCode.INVALID_ARGUMENT,'固件曲线只接受 BMC CPU 温度；其他温源请使用软件曲线')
        try:self.bmc.control(name,'set_curve',[(p.temp,p.duty) for p in request.speed_profile],context.is_active)
        except Superseded as e:context.abort(grpc.StatusCode.ABORTED,str(e))
        except ValueError as e:context.abort(grpc.StatusCode.INVALID_ARGUMENT,str(e))
        except Exception as e:context.abort(grpc.StatusCode.INTERNAL,str(e))
        return speed_profile_pb2.SpeedProfileResponse()

    def EnableManualFanControl(self,request,context):
        self.channel(request,context)
        # Mode switches only together with a verified curve write.
        return enable_manual_fan_control_pb2.EnableManualFanControlResponse()

    def InitializeDevice(self,request,context):return initialize_device_pb2.InitializeDeviceResponse()
    def Shutdown(self,request,context):return shutdown_pb2.ShutdownResponse()

def main():
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    b=CoolingRuntime();b.discover();b.collect()
    b.ipmi('sdr','dump',str(SDR))
    b.initialize_loop_health()
    b.last_scan=b.last_client=time.monotonic()
    if not b.data['ok']:raise RuntimeError('Initial BMC collection failed')
    server=grpc.server(concurrent.futures.ThreadPoolExecutor(max_workers=4))
    service.add_DeviceServiceServicer_to_server(Adapter(b),server)
    sock='/tmp/custom-device.sock'
    Path(sock).unlink(missing_ok=True)
    server.add_insecure_port('unix:'+sock);server.start()
    Path(sock).chmod(0o600)
    thread=threading.Thread(target=b.loop,daemon=True);thread.start()
    def stop(*args):b.stopping.set();server.stop(2)
    signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
    logging.info('ASUS BMC adapter ready: %d interfaces, %d PWM zones',len(b.fans),b.zone_count)
    if os.getenv('NOTIFY_SOCKET'):
        address=os.environ['NOTIFY_SOCKET']
        if address.startswith('@'):address='\0'+address[1:]
        with socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as n:
            n.connect(address);n.sendall(b'READY=1')
    server.wait_for_termination()

if __name__=='__main__':main()
