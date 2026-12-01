"""Priority scheduling and health supervision for the blackwell0 BMC adapter."""
import contextlib
import csv
import json
import logging
import os
import socket
import subprocess
import threading
import time
from pathlib import Path

from bmc_core import ROOT, BMC, atomic, parse_sensor

LOOP = ('CPU_FAN', 'CHA_FAN4')
SDR = ROOT / 'sensor-records.bin'
CPU_FAILSAFE_C = 76.0
GPU_FAILSAFE_C = 65.0
CONTROL_TIMEOUT = 5.0


class Superseded(Exception):
    pass


class Scheduler:
    """Serialize BMC operations, prefer controls, coalesce waiting writes per header."""
    def __init__(self):
        self.changed = threading.Condition()
        self.active = None
        self.waiting = {}
        self.last_good = {}
        self.failures = {}
        self.failure_since = {}

    @staticmethod
    def rank(entry, now):
        priority, queued, name, kind = entry
        if kind == 'rpm':
            priority = 3
        elif kind == 'scan' and now - queued >= 1:
            # Bound diagnostic starvation one small batch at a time.
            priority = 2.5
        return priority, -queued

    @contextlib.contextmanager
    def slot(self, name=None, priority=0, valid=lambda: True, *, kind='scan'):
        entry = (priority, time.monotonic(), name, "write" if name else kind)
        key = name if name is not None else object()
        with self.changed:
            self.waiting[key] = entry
            self.changed.notify_all()
            try:
                while True:
                    if name and (self.waiting.get(name) is not entry or not valid()):
                        raise Superseded(name)
                    now = time.monotonic()
                    best = max(self.waiting.values(), key=lambda e: self.rank(e, now), default=None)
                    if self.active is None and (best is None or best is entry):
                        self.active = entry
                        break
                    self.changed.wait(.15)
            finally:
                if self.waiting.get(key) is entry:
                    del self.waiting[key]
                self.changed.notify_all()
        try:
            yield
        except Exception:
            if name:
                with self.changed:
                    self.failures[name] = self.failures.get(name, 0) + 1
                    self.failure_since.setdefault(name, time.monotonic())
            raise
        else:
            if name:
                with self.changed:
                    self.failures[name] = 0
                    self.failure_since.pop(name, None)
                    self.last_good[name] = time.monotonic()
        finally:
            with self.changed:
                self.active = None
                self.changed.notify_all()

    def write_fault(self, now):
        with self.changed:
            requests = [r for r in self.waiting.values() if r[2] is not None]
            if self.active and self.active[2]:
                requests.append(self.active)
            return (any(now - r[1] > CONTROL_TIMEOUT for r in requests)
                    or any(self.failures[name] >= 2 and now - since > CONTROL_TIMEOUT
                           for name, since in self.failure_since.items()))


class CoolingRuntime(BMC):
    def __init__(self):
        super().__init__()
        self.scheduler = Scheduler()
        self.snapshot = None
        self.clock = time.monotonic
        now = self.clock()
        self.last_fast = self.last_thermal = self.last_client = now
        self.last_scan = now
        self.watchdog_fault = False
        self.fail_safe = False
        self.full_verified = False
        self.expected_gpu = set((Path(__file__).parent/'loop-gpus.txt').read_text().split())
        self.cpu_input = next(p.with_name(p.name.replace('_label','_input'))
                              for p in Path('/sys/class/hwmon').glob('hwmon*/temp*_label')
                              if p.read_text().strip() == 'Package id 0')
        self.fast_values = {}
        self.fast_at = 0
        self.temp_values = {}
        self.thermal_evidence = {}

    def publish(self):
        self.data['rpm_sample_time'] = self.fast_at
        self.data['host_temperatures'] = self.temp_values
        self.data['control_fault'] = self.watchdog_fault
        self.data['control_failsafe'] = self.fail_safe
        # An immutable snapshot allows Status RPCs during hardware I/O.
        self.snapshot = json.dumps(self.data)
        super().publish()

    def current(self):
        if self.snapshot is None:
            return super().current()
        d = json.loads(self.snapshot)
        d['age_seconds'] = time.time() - d['updated_at']
        d['ok'] = d['ok'] and d['age_seconds'] < 60
        return d

    def zones(self):
        cached = self.data.get('zones')
        if not cached:
            return super().zones()
        result = []
        for z in cached:
            m = self.raw(0x30, 0x0f, z['index'])
            if len(m) != 11:
                raise RuntimeError('Invalid BMC zone readback')
            cfg = list(z['raw_config'])
            cfg[34:44] = m[1:]
            result.append(dict(z, mode=m[0], raw_mode=m, raw_config=cfg, curve=list(zip(m[1::2],m[2::2]))))
        return result

    def control(self, name, method, argument, valid):
        priority = 2 if method == 'set_duty' and argument > self.managed.get(
            str(self.mapping[name]), {}).get('requested_curve', [[0,0]])[0][1] else 1
        started = self.clock()
        logging.info('CONTROL_REQUEST %s %s %s',name,method,argument)
        with self.scheduler.slot(name,priority,valid):
            if self.fail_safe and name in LOOP:
                self.set_duty(name,100)
                if method != 'set_duty' or argument != 100:
                    raise Superseded('thermal failsafe active')
            elif method == 'reset':
                self.reset(name)
            else:
                getattr(self,method)(name,argument)
        logging.info('CONTROL_ACK %s %s %.3fs', name, argument, self.clock()-started)

    def read_batch(self, names):
        p = subprocess.run(['/usr/bin/ipmitool','-S',str(SDR),'-c','sensor','get',*names],
                           capture_output=True,text=True,timeout=3)
        rows = {r[0].strip():r for r in csv.reader(p.stdout.splitlines()) if len(r)>=10}
        # ipmitool returns 1 for a valid batch containing unavailable sensors.
        if p.returncode not in (0,1) or set(rows) != set(names):
            raise RuntimeError('Incomplete BMC batch '+str(names)+' '+p.stderr.strip())
        return rows

    def fast(self):
        with self.scheduler.slot(kind='rpm'):
            rows = self.read_batch(LOOP)
            with self.mutex:
                for s in self.data['sensors']:
                    if s['name'] in rows:
                        s.update(parse_sensor(rows[s['name']]))
                        self.fast_values[s['name']] = dict(s)
                self.fast_at = time.time()
                self.publish()
                self.last_fast = self.clock()
        self.protect_loop_outputs()

    def scan(self):
        logging.info("DIAGNOSTIC_SCAN start")
        names = self.fans + [s['name'] for s in self.data['temperatures']]
        rows = {}
        for i in range(0,len(names),4):
            with self.scheduler.slot():
                rows.update(self.read_batch(names[i:i+4]))
            if self.stopping.wait(.06):
                return
        with self.scheduler.slot():
            self.collect(rows)
            if self.data['ok']:
                self.last_scan = self.clock()
                logging.info("DIAGNOSTIC_SCAN complete")

    def temperatures(self):
        evidence = {}
        try:
            cpu = int(self.cpu_input.read_text()) / 1000
            if -20 < cpu < 130:
                evidence['cpu'] = (self.clock(), cpu)
        except (OSError, ValueError):
            pass
        gpu = {}
        try:
            readings = subprocess.check_output(['nvidia-smi','--query-gpu=uuid,temperature.gpu',
                                                '--format=csv,noheader,nounits'],timeout=2,text=True)
            for row in csv.reader(readings.splitlines()):
                if len(row) != 2 or row[0].strip() not in self.expected_gpu:
                    continue
                try:
                    value = float(row[1])
                except ValueError:
                    continue
                if -20 < value < 130:
                    gpu[row[0].strip()] = value
            if gpu:
                evidence['gpu_max'] = (self.clock(), max(gpu.values()))
        except (OSError, subprocess.SubprocessError):
            pass
        self.thermal_evidence = evidence
        if 'cpu' not in evidence or set(gpu) != self.expected_gpu:
            raise RuntimeError('Missing or invalid loop temperature')
        self.temp_values = dict(time=time.time(), cpu=cpu, gpu_max=max(gpu.values()))
        self.last_thermal = self.clock()

    def hot_source(self, now):
        readings = self.thermal_evidence
        for name, threshold in [('cpu', CPU_FAILSAFE_C), ('gpu_max', GPU_FAILSAFE_C)]:
            sample = readings.get(name)
            if sample and now - sample[0] <= CONTROL_TIMEOUT and sample[1] >= threshold:
                return name, sample[1]
        return None

    def initialize_loop_health(self):
        started = self.clock()
        while True:
            try:
                self.temperatures()
                self.fast()
                return
            except Exception:
                now = self.clock()
                if now - started < CONTROL_TIMEOUT:
                    time.sleep(.25)
                    continue
                hot = self.hot_source(now)
                logging.exception('Initial loop health timed out; hot source=%s', hot)
                if hot:
                    for name in LOOP:
                        self.set_duty(name, 100)
                raise

    def safety(self):
        now = self.clock()
        unhealthy = (now-self.last_fast>CONTROL_TIMEOUT or now-self.last_thermal>CONTROL_TIMEOUT
                     or now-self.last_client>8 or now-self.last_scan>55 or self.scheduler.write_fault(now))
        if unhealthy and not self.watchdog_fault:
            self.watchdog_fault = True
            logging.error('CONTROL_TIMEOUT fast_age=%.2f temp_age=%.2f client_age=%.2f scan_age=%.2f temperatures=%s',
                          now-self.last_fast, now-self.last_thermal, now-self.last_client,
                          now-self.last_scan, self.thermal_evidence)
        if unhealthy and not self.fail_safe:
            hot = self.hot_source(now)
            if hot:
                self.fail_safe = True
                logging.error('COOLING_FAILSAFE control fault and %s=%.2f C', *hot)
        if self.fail_safe and not self.full_verified:
            for name in LOOP:
                with self.scheduler.slot('failsafe-'+name,4):
                    self.set_duty(name,100)
            self.full_verified = True
            logging.error('COOLING_FAILSAFE both calibrated outputs verified at full speed')
        # Latch until supervisor restart. Never ping through a stalled recovery.
        if not self.watchdog_fault and os.environ.get('WATCHDOG_USEC'):
            notify('WATCHDOG=1')

    def worker(self, action, interval):
        while not self.stopping.is_set():
            start = self.clock()
            try:
                action()
            except Exception:
                logging.exception('Cooling worker %s failed',action.__name__)
            self.stopping.wait(max(.05,interval-(self.clock()-start)))

    def loop(self):
        for action,interval in [(self.fast,1),(self.scan,25),(self.temperatures,1),(self.safety,1)]:
            threading.Thread(target=self.worker,args=(action,interval),daemon=True).start()


def notify(message):
    address = os.getenv('NOTIFY_SOCKET')
    if address:
        if address.startswith('@'):
            address = '\0'+address[1:]
        with socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as sock:
            sock.connect(address)
            sock.sendall(message.encode())
