"""ASUS BMC monitoring/control. All hardware access is serialized; no shell commands."""
import contextlib
import csv
import fcntl
import html
import json
import logging
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time

ROOT = Path('/var/lib/coolercontrol/bmc-adapter')
WEB = Path('/var/lib/coolercontrol/plugins/custom-device/ui')
STALE = 60
LIMITS = ['lower_nonrecoverable', 'lower_critical', 'lower_noncritical',
          'upper_noncritical', 'upper_critical', 'upper_nonrecoverable']

def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600 if path.parent == ROOT else 0o644)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

def number(value):
    try:
        v = float(value)
        return v if math.isfinite(v) else None
    except (ValueError, TypeError): return None

def parse_sensor(row):
    name, raw, unit, status = (x.strip() for x in row[:4])
    limits = {k: number(v.strip()) for k, v in zip(LIMITS, row[4:10])}
    value = number(raw)
    discrete = unit == 'discrete'
    active = []
    if discrete:
        # Keep the actual bitmask; do not guess vendor-specific event semantics.
        try: bits = int(raw, 0)
        except ValueError: bits = None
        if bits: active.append('离散事件位图 ' + hex(bits))
        label = '离散事件待核对' if bits else ('正常' if bits == 0 else '暂无读数')
        level = 'warning' if bits else ('ok' if bits == 0 else 'unavailable')
    elif value is None:
        label, level = '暂无读数', 'unavailable'
    else:
        for key, threshold in limits.items():
            if threshold is None: continue
            if (key.startswith('lower') and value <= threshold) or (key.startswith('upper') and value >= threshold):
                active.append(key)
        # A BMC deassertion hysteresis can retain an alarm inside the numeric range.
        if status not in ('ok', 'na', 'ns', '') and not active:
            active.append('BMC ' + status)
        if active:
            level = 'critical' if any('critical' in x and 'noncritical' not in x or 'nonrecoverable' in x for x in active) or status in ('cr','lcr','ucr','nr','lnr','unr') else 'warning'
            label = '低于下限' if any(x.startswith('lower') for x in active) else ('高于上限' if any(x.startswith('upper') for x in active) else 'BMC 告警')
        else: label, level = '正常', 'ok'
    return dict(name=name, value=value, raw_value=raw, unit=unit, raw_status=status,
                thresholds=limits, active_conditions=active, status=label, level=level)

class BMC:
    def __init__(self):
        ROOT.mkdir(parents=True, exist_ok=True)
        WEB.mkdir(parents=True, exist_ok=True)
        self.mutex = threading.RLock()
        self.stall_protection = set()
        self.data = dict(updated_at=0, ok=False, sensors=[], zones=[], temperatures=[])
        self.fans = []
        self.zone_count = 0
        self.present = 0
        self.known_live = set(self.load('known-live.json', []))
        self.stopping = threading.Event()
        self.last_events = {}
        self.managed = self.load('managed.json', {})
        self.baseline = self.load('baseline.json', None)
        self.calibration = self.load('calibration.json', {})
        self.fixed_outputs = self.load('fixed-outputs.json', {})
        self.hidden_names = set(self.load('visibility.json', {}).get('hidden_channels', []))
        if any(not isinstance(v,int) or not 20<=v<=100 for v in self.fixed_outputs.values()):
            raise ValueError('Invalid fixed supply duty')
        limit=self.pump_limit()
        if limit is not None and (not isinstance(limit,int) or not 20<=limit<=100):
            raise ValueError('Invalid PUMP hardware duty limit')
        self.events = self.load('events.json', [])

    def load(self, file, default):
        p = ROOT / file
        return json.loads(p.read_text()) if p.exists() else default

    @contextlib.contextmanager
    def locked(self):
        with self.mutex, open('/run/lock/cc-bmc-adapter.lock', 'a') as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    def ipmi(self, *args, timeout=35):
        p = subprocess.run(['/usr/bin/ipmitool', *map(str,args)], text=True,
                           capture_output=True, timeout=timeout)
        if p.returncode: raise RuntimeError(p.stderr.strip() or 'IPMI returned '+str(p.returncode))
        return p.stdout

    def raw(self, *args):
        return list(bytes.fromhex(self.ipmi('raw', *[hex(x) for x in args], timeout=10)))

    def zones(self):
        result = []
        for i in range(self.zone_count):
            c = self.raw(0x30, 0x13, 0, i)
            m = self.raw(0x30, 0x0f, i)
            if len(c) != 54 or len(m) != 11: raise RuntimeError('Unexpected ASUS BMC reply size')
            result.append(dict(index=i, name=bytes(c[:32]).split(b'\0')[0].decode('ascii'),
                               present=bool(self.present & (1 << i)), mode=m[0],
                               curve=list(zip(m[1::2],m[2::2])), raw_mode=m, raw_config=c,
                               generic_curve=list(zip(c[44::2], c[45::2]))))
        return result

    def discover(self):
        with self.locked():
            count=self.raw(0x30,0x13,1,0)
            existence=self.raw(0x30,0x13,3,0)
            if len(count)!=1 or not 1<=count[0]<=8 or not existence:
                raise RuntimeError('Unsupported BMC PWM topology; no controls enabled')
            self.zone_count=count[0]; self.present=existence[0]
            self.fans=[]
            for row in csv.reader(self.ipmi('-c','sdr','type','Fan').splitlines()):
                if row: self.fans.append(row[0].strip())
            zones=self.zones()
            if self.baseline is None:
                self.baseline=zones
                atomic(ROOT/'baseline.json',zones)
            if [z['name'] for z in self.baseline] != [z['name'] for z in zones]:
                raise RuntimeError('BMC topology changed; saved control configuration cannot be applied')
            self.mapping={}
            for z in zones:
                names=re.search(r'\((.*)\)',z['name'])
                if names:
                    for n in names.group(1).split('&'):self.mapping[n.strip()]=z['index']
            self.enforce_fixed_outputs(self.enforce_pump_limit(zones))

    def enforce_fixed_outputs(self, zones):
        for name, duty in self.fixed_outputs.items():
            idx=self.mapping.get(name)
            if idx is None or not self.present & (1<<idx):
                raise RuntimeError('固定供电接口没有可确认的控制区：'+name)
            z=zones[idx]
            curve=[(t,duty) for t,_ in z['curve']]
            if z['mode']!=4 or z['curve']!=curve:
                self.raw(0x30,0x0e,4,idx,*[v for p in curve for v in p])
                zones=self.zones()
                if zones[idx]['mode']!=4 or zones[idx]['curve']!=curve:
                    raise RuntimeError('固定供电接口回读不一致：'+name)
            if self.managed.get(str(idx),{}).get('kind')!='fixed_supply':
                self.managed[str(idx)]=dict(name=name,curve=curve,requested_curve=curve,kind='fixed_supply',time=time.time())
                atomic(ROOT/'managed.json',self.managed)
        return zones

    def pump_limit(self):
        return self.calibration.get('CPU_FAN', {}).get('hardware_max')

    def min_display_duty(self, name):
        limit=self.pump_limit()
        pump_zone = limit and self.mapping.get(name) == self.mapping.get('CPU_FAN')
        channel = 'CPU_FAN' if pump_zone else name
        minimum = self.calibration.get(channel, {}).get('hardware_min', 20)
        maximum = limit if pump_zone else 100
        if type(minimum) is not int or not 1 <= minimum <= maximum:
            raise ValueError('Invalid calibrated minimum duty for ' + channel)
        return math.ceil(minimum * 100 / maximum)

    def hardware_curve(self, name, curve):
        limit=self.pump_limit()
        if limit and self.mapping.get(name)==self.mapping.get('CPU_FAN'):
            return [(t,min(limit,int(math.floor(v*limit/100+0.5)))) for t,v in curve]
        return list(curve)

    def display_curve(self, zone):
        limit=self.pump_limit()
        if limit and zone['index']==self.mapping.get('CPU_FAN'):
            managed=self.managed.get(str(zone['index']),{})
            if managed.get('requested_curve') and list(map(tuple,managed.get('curve',[])))==list(map(tuple,zone['curve'])):
                return managed['requested_curve']
            return [(t,min(100,round(v*100/limit,2))) for t,v in zone['curve']]
        return zone['curve']

    def enforce_pump_limit(self, zones):
        # Generic/full mode is shared and could otherwise bypass the pump's cap.
        limit=self.pump_limit();idx=self.mapping.get('CPU_FAN')
        if not limit or idx is None:return zones
        z=zones[idx]
        if z['mode']!=4 or any(v>limit for _,v in z['curve']):
            safe=[(t,min(limit,v)) for t,v in z['curve']]
            self.raw(0x30,0x0e,4,idx,*[v for p in safe for v in p])
            zones=self.zones()
            if zones[idx]['mode']!=4 or zones[idx]['curve']!=safe:
                raise RuntimeError('PUMP 80% 限制回读失败')
            self.managed[str(idx)]=dict(name='CPU_FAN',curve=safe,kind='capped_default',time=time.time())
            atomic(ROOT/'managed.json',self.managed)
            logging.warning('PUMP_LIMIT enforced: actual duty <= %s%%',limit)
        return zones

    def collect(self, rows=None):
        try:
            with self.locked():
                if rows is None:
                    rows={r[0].strip():r for r in csv.reader(self.ipmi('-c','sensor','list').splitlines()) if len(r)>=4}
                if 'CPU_FAN' not in rows: raise RuntimeError('CPU_FAN missing from BMC response')
                zones=self.enforce_fixed_outputs(self.enforce_pump_limit(self.zones()))
                sensors=[]
                for i,name in enumerate(self.fans):
                    r=rows.get(name,[name,'na','','na'])
                    s=parse_sensor(r);s['id']='fan'+str(i+1)
                    s['zone']=self.mapping.get(name)
                    s['controllable']=self.can_control(name,zones)
                    if s['value'] is not None:self.known_live.add(name)
                    if s['level']=='unavailable' and name in self.known_live:
                        s.update(status='已连接传感器失去读数',level='critical')
                    if rows is not None and name in getattr(self,'fast_values',{}):
                        s.update(self.fast_values[name])
                    sensors.append(s)
                temps=[parse_sensor(r) for r in rows.values() if r[2].strip()=='degrees C']
                self.data=dict(updated_at=time.time(),ok=True,sensors=sensors,zones=zones,temperatures=temps,
                               mode_scope='shared',managed=dict(self.managed),calibration=dict(self.calibration),fixed_outputs=dict(self.fixed_outputs))
                atomic(ROOT/'known-live.json', sorted(self.known_live))
                self.record_events()
                self.publish()
        except Exception as e:
            logging.exception('BMC collection failed')
            with self.mutex:
                self.data.update(ok=False,error=str(e))
                self.record_events();self.publish()

    def can_control(self,name,zones=None):
        z=self.mapping.get(name)
        return z is not None and bool(self.present & (1<<z)) and name!='CPU_OPT' and name in self.known_live and name not in self.fixed_outputs

    def accepts_control(self, name):
        return self.can_control(name) or name in self.fixed_outputs

    def record_events(self):
        current={s['name']:s['status'] for s in self.data['sensors'] if s['level'] in ('warning','critical')}
        if not self.data['ok']:current['BMC']='采集失败'
        for name in set(current)|set(self.last_events):
            if current.get(name)!=self.last_events.get(name):
                item=dict(time=time.time(),source=name,message=current.get(name,'已恢复'),active=name in current)
                self.events.append(item)
                logging.warning('BMC_ALERT %s',json.dumps(item,ensure_ascii=False))
        self.last_events=current;self.events=self.events[-200:]
        atomic(ROOT/'events.json',self.events)

    def current(self):
        with self.mutex:
            data=json.loads(json.dumps(self.data))
        data['age_seconds']=time.time()-data['updated_at']
        data['ok']=data['ok'] and data['age_seconds']<STALE
        return data

    def publish(self):
        atomic(WEB/'bmc-status.json',self.data)
        d=self.data
        rows=[]
        for s in d['sensors']:
            if s['name'] in self.hidden_names:continue
            value=s['raw_value'] if s['unit']=='discrete' else ('—' if s['value'] is None else str(round(s['value']))+' RPM')
            z=d['zones'][s['zone']] if s['zone'] is not None else None
            mode={0:'自动',3:'全速',4:'自定义曲线'}.get(z['mode'],'未知') if z else '只读'
            if s['name'] in self.fixed_outputs:mode=f"固定供电 {self.fixed_outputs[s['name']]}%"
            curve=' / '.join(str(t)+'°C→'+str(v)+'%' for t,v in z['curve']) if z else '—'
            display=' / '.join(str(t)+'°C→'+str(v)+'%' for t,v in self.display_curve(z)) if z else '—'
            rows.append('<tr>'+''.join('<td>'+html.escape(str(v))+'</td>' for v in [s['name'],value,s['status'],mode,display,curve])+'</tr>')
        events=''.join('<li>'+html.escape(time.strftime('%H:%M:%S',time.localtime(e['time']))+' '+e['source']+'：'+e['message'])+'</li>' for e in reversed(self.events[-12:]))
        page='''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="10"><title>ASUS BMC 风扇</title><style>body{font:15px system-ui;background:#15181e;color:#e4e8ef;margin:24px}main{max-width:1150px;margin:auto}p,li{line-height:1.7}table{border-collapse:collapse;width:100%;background:#1e232c}td,th{text-align:left;border-bottom:1px solid #394251;padding:12px}.table{overflow-x:auto}td:last-child{font-size:13px}footer{color:#aeb9c8;margin:20px 0}.bad{color:#ffb375}@media(max-width:500px){body{margin:12px}td,th{padding:8px}}</style><main><h1>ASUS BMC 风扇</h1><p>自动/手动模式由整板共享，曲线按控制区保存。CPU_FAN 与 CPU_OPT 共用控制区。转速来自测速反馈；曲线百分比为配置值，并非实时 PWM 测量。</p><p>调速与恢复入口：CoolerControl 的“冷却 → ASUS BMC Fans”。无映射或未接入的接口保留为只读。</p>'''
        stamp=time.strftime('%Y-%m-%d %H:%M:%S %Z',time.localtime(d['updated_at']))
        if self.pump_limit():
            page+='<p><strong>PUMP 校准：显示占空比 × 0.8 = 实际下发占空比；显示 100% = 实际 80%。水泵上限优先，默认曲线及高温点也不超过实际 80%。其他风扇不缩放。</strong></p>'
        page+='<div id="health" data-time="'+str(d['updated_at'])+'" data-ok="'+str(d['ok']).lower()+'">'+('采集正常' if d['ok'] else '采集失败：'+html.escape(d.get('error','')))+'</div>'
        page+='<div class="table"><table><tr><th>接口</th><th>读数</th><th>状态</th><th>模式</th><th>显示曲线</th><th>实际回读曲线</th></tr>'+''.join(rows)+'</table></div><footer>数据时间：'+stamp+' · 暂无读数不等于 0 RPM</footer><h2>告警与恢复记录</h2><ul>'+events+'</ul></main>'
        page+='''<script>setInterval(()=>{let e=document.getElementById('health');if(e.dataset.ok!=='true'||Date.now()/1000-Number(e.dataset.time)>60){e.textContent='采集失败或数据已过期，以下是最后一次读数';e.className='bad'}},1000)</script></html>'''
        fd,tmp=tempfile.mkstemp(dir=WEB)
        with os.fdopen(fd,'w') as f:f.write(page)
        os.chmod(tmp,0o644);os.replace(tmp,WEB/'index.html')

    def loop_plateau(self, name, duty):
        # Firmware independently follows the CPU envelope if host updates pause.
        # The third point is where the CPU curve overtakes the host demand.
        if not self.calibration.get(name, {}).get('shared_loop'):
            return None
        knee = max(40, min(74, round(40 + (duty - 9) * 35 / 91)))
        return [(20, duty), (35, duty), (knee, duty), (75, 100), (100, 100)]

    def set_curve(self, name, curve):
        if not self.accepts_control(name):raise ValueError('该接口无独立、已确认的 BMC 控制区')
        if any(not math.isfinite(float(t)) or float(t)!=int(t) or not math.isfinite(float(v)) or float(v)!=int(v) for t,v in curve):
            raise ValueError('温度和占空比需要有限整数')
        curve=[(int(t),int(v)) for t,v in curve]
        if name in self.fixed_outputs and any(v!=self.fixed_outputs[name] for _,v in curve):
            raise ValueError(f'{name} 已锁定 {self.fixed_outputs[name]}% 为流量计供电')
        minimum=self.min_display_duty(name)
        if len(curve)!=5 or any(not 0<=t<=100 or not minimum<=v<=100 for t,v in curve):
            raise ValueError(f'需要五个温度/占空比点，显示占空比范围 {minimum}–100%')
        if any(curve[i][0]>=curve[i+1][0] or curve[i][1]>curve[i+1][1] for i in range(4)):
            raise ValueError('温度必须递增，占空比不能随温度降低')
        if curve != self.loop_plateau(name, curve[0][1]) and (curve[-2][0]>70 or curve[-2][1]!=100 or curve[-1]!=(100,100)):
            raise ValueError('保留 70°C 或更低温度的全速保护，以及 100°C→100% 终点')
        requested_curve=list(curve)
        curve=self.hardware_curve(name,curve)
        with self.locked():
            if name in self.stall_protection:
                requested_curve = [(t, 100) for t, _ in requested_curve]
                curve = self.hardware_curve(name, requested_curve)
            before=self.zones();idx=self.mapping[name]
            if before[idx]['mode']==4 and before[idx]['curve']==curve:
                self.managed[str(idx)]=dict(name=name,curve=curve,requested_curve=requested_curve,time=time.time())
                atomic(ROOT/'managed.json',self.managed)
                self.data['zones']=before;self.data['managed']=dict(self.managed);self.publish()
                return
            atomic(ROOT/('before-control-'+str(time.time_ns())+'.json'),before)
            for old in sorted(ROOT.glob('before-control-*.json'))[:-50]:old.unlink()
            try:
                self.raw(0x30,0x0e,4,idx,*[v for p in curve for v in p])
                after=self.zones()
                if after[idx]['mode']!=4 or (after[idx]['curve']!=[list(p) for p in curve] and after[idx]['curve']!=curve):
                    raise RuntimeError('BMC 回读不等于请求曲线；未报告成功')
                if any(after[i]['curve']!=before[i]['curve'] for i in range(self.zone_count) if i!=idx):
                    raise RuntimeError('检测到其他控制区的曲线发生变化')
            except Exception:
                mode=4 if self.pump_limit() else before[idx]['mode']
                rollback=before[idx]['curve']
                if self.pump_limit() and idx==self.mapping.get('CPU_FAN'):
                    rollback=[(t,min(self.pump_limit(),v)) for t,v in rollback]
                self.raw(0x30,0x0e,mode,idx,*[v for p in rollback for v in p])
                raise
            self.managed[str(idx)]=dict(name=name,curve=curve,requested_curve=requested_curve,time=time.time())
            atomic(ROOT/'managed.json',self.managed)
            logging.warning('BMC_CONTROL verified %s %s',name,curve)
            self.data['zones']=after;self.data['managed']=dict(self.managed)
            self.publish()

    def set_duty(self,name,duty):
        minimum=self.min_display_duty(name)
        if not math.isfinite(float(duty)) or float(duty)!=int(duty) or not minimum<=int(duty)<=100:
            raise ValueError(f'支持的显示设定范围为整数 {minimum}–100%')
        duty=int(duty)
        self.set_curve(name, self.loop_plateau(name, duty) or [(20,duty),(45,duty),(65,duty),(70,100),(100,100)])

    def reset(self,name):
        if name in self.fixed_outputs:
            self.set_duty(name,self.fixed_outputs[name])
            return
        if not self.can_control(name):raise ValueError('接口只读')
        with self.locked():
            idx=self.mapping[name];original=self.baseline[idx]
            # Shared manual mode must remain while another zone is managed.
            others={k:v for k,v in self.managed.items() if k!=str(idx)}
            mode=4 if others or self.pump_limit() else self.baseline[0]['mode']
            restored_curve=original['curve']
            if self.pump_limit() and idx==self.mapping.get('CPU_FAN'):
                restored_curve=[(t,min(self.pump_limit(),v)) for t,v in restored_curve]
                others[str(idx)]=dict(name=name,curve=restored_curve,kind='capped_default',time=time.time())
            flat=[v for p in restored_curve for v in p]
            self.raw(0x30,0x0e,mode,idx,*flat)
            after=self.zones()
            if after[idx]['curve']!=restored_curve and after[idx]['curve']!=[tuple(p) for p in restored_curve]:
                raise RuntimeError('恢复曲线回读不匹配')
            if not others and any(z['mode']!=mode for z in after):raise RuntimeError('恢复共享模式失败')
            self.managed=others;atomic(ROOT/'managed.json',others)
            logging.warning('BMC_CONTROL restored %s',name)
            self.data['zones']=after;self.data['managed']=dict(self.managed)
            self.publish()

    def protect_loop_outputs(self):
        sample = self.current()
        if not sample['ok']:
            return
        rpm = {sensor['name']: sensor['value'] for sensor in sample['sensors']}
        for name, required in [('CPU_FAN', ('CPU_FAN',)), ('CHA_FAN4', ('CHA_FAN4',))]:
            if not self.can_control(name):
                continue
            if any((rpm.get(sensor) or 0) <= 0 for sensor in required):
                if name not in self.stall_protection:
                    logging.error('BMC_STALL %s lost feedback, holding calibrated full speed until adapter restart', name)
                self.stall_protection.add(name)
            if name in self.stall_protection:
                maximum = self.hardware_curve(name, [(0, 100)])[0][1]
                zone = sample['zones'][self.mapping[name]]
                if zone['mode'] != 4 or any(d != maximum for _, d in zone['curve']):
                    self.set_duty(name, 100)

    def loop(self):
        while not self.stopping.is_set():
            try:
                self.protect_loop_outputs()
            except Exception:
                logging.exception('BMC stall recovery failed, will retry')
            if self.stopping.wait(10):
                return
            self.collect()
