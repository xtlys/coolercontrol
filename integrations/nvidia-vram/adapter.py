#!/usr/bin/python3
"""Read-only CoolerControl plugin for GB202 per-module memory temperatures."""
import concurrent.futures
import csv
import json
import logging
import os
from pathlib import Path
import signal
import socket
import subprocess
import threading
import time

import grpc
from coolercontrol.device_service.v1 import device_service_pb2_grpc as service
from coolercontrol.device_service.v1 import health_pb2, list_devices_pb2, status_pb2
from coolercontrol.device_service.v1 import initialize_device_pb2, shutdown_pb2
from coolercontrol.models.v1 import device_pb2, device_info_pb2, driver_info_pb2
from coolercontrol.models.v1 import status_pb2 as metrics, temp_info_pb2
from vram_core import Readings, pci_key, validate_sample

ROOT = Path(__file__).resolve().parent
RUNTIME = Path('/run/cc-nvidia-vram')
STOP = threading.Event()


def notify(message):
    address = os.getenv('NOTIFY_SOCKET')
    if address:
        if address.startswith('@'):
            address = '\0' + address[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(address)
            s.sendall(message.encode())


def inventory():
    output = subprocess.check_output([
        'nvidia-smi', '--query-gpu=index,uuid,pci.bus_id,name', '--format=csv,noheader'],
        text=True, timeout=10)
    result = []
    for fields in csv.reader(output.splitlines(), skipinitialspace=True):
        index, uuid, pci, name = [x.strip() for x in fields]
        if 'RTX PRO 6000 Blackwell' not in name:
            continue
        result.append(dict(index=int(index), id=uuid, pci=pci_key(pci), name=name))
    if not result:
        raise RuntimeError('No RTX PRO 6000 Blackwell devices detected')
    return sorted(result, key=lambda g: g['index'])


class Adapter(service.DeviceServiceServicer):
    def __init__(self, devices, readings):
        self.devices, self.readings = devices, readings
        self.started = time.monotonic()

    def Health(self, request, context):
        return health_pb2.HealthResponse(name='nvidia-vram', version='1.0.0',
            status=1 if len(self.readings.current()) == len(self.devices) else 3,
            uptime_seconds=int(time.monotonic() - self.started))

    def ListDevices(self, request, context):
        devices = []
        for g in self.devices:
            info = device_info_pb2.DeviceInfo(
                temps={'vram_max': temp_info_pb2.TempInfo(label='显存最高温度（32 颗粒）', number=1)},
                temp_min=0, temp_max=120, model=f"GPU {g['index']} 显存 · {g['pci']}",
                driver_info=driver_info_pb2.DriverInfo(name='GB202 GDDR7 module reader',
                    version='1.0.0', locations=[g['pci']]))
            devices.append(device_pb2.Device(id=g['id'],
                name=f"GPU {g['index']} 显存 · {g['pci']}", info=info))
        return list_devices_pb2.ListDevicesResponse(devices=devices)

    def Status(self, request, context):
        if request.device_id not in {g['id'] for g in self.devices}:
            context.abort(grpc.StatusCode.NOT_FOUND, 'Unknown GPU')
        value = self.readings.current().get(request.device_id)
        return status_pb2.StatusResponse(status=[] if value is None else [
            metrics.Status(id='vram_max', temp=float(value['maximum']))])

    def InitializeDevice(self, request, context):
        return initialize_device_pb2.InitializeDeviceResponse()

    def Shutdown(self, request, context):
        return shutdown_pb2.ShutdownResponse()


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    devices = inventory()
    readings = Readings()
    previous = None

    def collect():
        nonlocal previous
        try:
            output = subprocess.check_output([str(ROOT / 'vram-reader')], text=True, timeout=8)
            values = validate_sample(json.loads(output), devices)
        except Exception:
            logging.exception('VRAM collection failed')
            values = {}
        readings.replace(values)
        good = tuple(sorted(values))
        if previous != good:
            logging.log(logging.INFO if len(values) == len(devices) else logging.WARNING,
                'VRAM coverage %d/%d GPUs; each accepted GPU has 32/32 modules', len(values), len(devices))
            previous = good
        data = {'sampled_at': time.time(), 'gpus': [dict(g, reading=values.get(g['id'])) for g in devices]}
        tmp = RUNTIME / 'status.tmp'
        tmp.write_text(json.dumps(data, ensure_ascii=False))
        tmp.replace(RUNTIME / 'status.json')
        notify('WATCHDOG=1')

    collect()
    server = grpc.server(concurrent.futures.ThreadPoolExecutor(max_workers=4))
    service.add_DeviceServiceServicer_to_server(Adapter(devices, readings), server)
    sock = RUNTIME / 'device.sock'
    sock.unlink(missing_ok=True)
    if server.add_insecure_port('unix:' + str(sock)) == 0:
        raise RuntimeError('Cannot bind VRAM socket')
    server.start()
    sock.chmod(0o600)

    def loop():
        while not STOP.wait(5):
            collect()
    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    def stop(*args):
        STOP.set()
        server.stop(2)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    notify('READY=1')
    server.wait_for_termination()


if __name__ == '__main__':
    main()
