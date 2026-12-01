import copy
import contextlib
import tempfile
import time
import unittest
from pathlib import Path
import bmc_core as c

class Parsing(unittest.TestCase):
    def test_alarm_directions(self):
        low=c.parse_sensor(['F','120','RPM','cr','0','360','360','2000','2500','3000'])
        self.assertEqual(low['level'],'critical');self.assertIn('lower_critical',low['active_conditions'])
        high=c.parse_sensor(['F','2700','RPM','cr','0','360','360','2000','2500','3000'])
        self.assertEqual(high['status'],'高于上限');self.assertIn('upper_critical',high['active_conditions'])
    def test_absent_is_not_stopped(self):
        self.assertIsNone(c.parse_sensor(['PUMP','na','','na'])['value'])
        self.assertEqual(c.parse_sensor(['VRM','0','RPM','ok'])['level'],'ok')
    def test_hysteresis_and_discrete(self):
        self.assertEqual(c.parse_sensor(['F','500','RPM','lcr','0','360','360'])['level'],'critical')
        s=c.parse_sensor(['PSU','0x0001','discrete','0x0280'])
        self.assertEqual(s['raw_value'],'0x0001');self.assertEqual(s['level'],'warning')
    def test_nonfinite(self):
        self.assertIsNone(c.number('nan'));self.assertIsNone(c.number('inf'))

class Fake(c.BMC):
    def __init__(self):
        super().__init__();self.zone_count=2;self.present=3;self.mapping={'CPU_FAN':0,'CPU_OPT':0,'CHA_FAN1':1}
        self.known_live={'CPU_FAN','CPU_OPT','CHA_FAN1'}
        self.z=[dict(index=i,name='zone'+str(i),mode=0,curve=[(20,20),(45,40),(65,70),(70,100),(100,100)],raw_mode=[0,20,20,45,40,65,70,70,100,100,100]) for i in range(2)]
        self.baseline=copy.deepcopy(self.z);self.fail=False;self.calls=[]
    def zones(self):return copy.deepcopy(self.z)
    def raw(self,*args):
        self.calls.append(args)
        mode,idx=args[2:4]
        for z in self.z:z['mode']=mode;z['raw_mode'][0]=mode
        if not self.fail:self.z[idx]['curve']=list(zip(args[4::2],args[5::2]));self.z[idx]['raw_mode']=[mode,*args[4:]]
        return []
    def collect(self):pass
    def publish(self):pass
    def locked(self):return contextlib.nullcontext()

class Control(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.oldroot=c.ROOT;c.ROOT=Path(self.tmp.name);self.b=Fake()
    def tearDown(self):c.ROOT=self.oldroot;self.tmp.cleanup()
    def test_small_curve_preserves_other_zone_and_restores(self):
        curve=[(20,23),(45,43),(65,73),(70,100),(100,100)]
        self.b.set_curve('CPU_FAN',curve)
        self.assertEqual(self.b.z[0]['curve'],curve)
        self.assertEqual(self.b.z[1]['curve'],self.b.baseline[1]['curve'])
        self.b.reset('CPU_FAN');self.assertEqual(self.b.z,self.b.baseline)
    def test_readback_failure_not_success(self):
        self.b.fail=True
        with self.assertRaises(RuntimeError):self.b.set_duty('CPU_FAN',30)
        self.assertEqual(self.b.managed,{})
    def test_invalid_or_shared_channel_does_not_write(self):
        for val in [0,19,101,float('nan'),20.5]:
            with self.assertRaises(ValueError):self.b.set_duty('CPU_FAN',val)
        with self.assertRaises(ValueError):self.b.set_duty('CPU_OPT',25)
        self.assertEqual(self.b.calls,[])
    def test_reset_one_preserves_other_managed_zone(self):
        self.b.set_duty('CPU_FAN',30);self.b.set_duty('CHA_FAN1',40)
        self.b.reset('CPU_FAN');self.assertEqual(self.b.z[1]['mode'],4)
        self.assertIn('1',self.b.managed)
    def test_stale_is_unhealthy(self):
        self.b.data.update(ok=True,updated_at=time.time()-61)
        self.assertFalse(self.b.current()['ok'])
    def test_alarm_and_recovery_are_recorded(self):
        self.b.data.update(ok=True,sensors=[dict(name='CPU_FAN',status='失去读数',level='critical')])
        self.b.record_events()
        self.assertTrue(self.b.events[-1]['active'])
        self.b.data['sensors']=[];self.b.record_events()
        self.assertFalse(self.b.events[-1]['active'])
    def test_collection_failure_invalidates_old_readings(self):
        def broken(*args,**kwargs):raise RuntimeError('test BMC offline')
        self.b.ipmi=broken;self.b.data.update(ok=True,updated_at=time.time())
        c.BMC.collect(self.b)
        self.assertFalse(self.b.current()['ok'])
        self.assertIn('test BMC offline',self.b.data['error'])
    def test_pump_100_is_hardware_80(self):
        self.b.calibration={'CPU_FAN':{'hardware_max':80}}
        self.b.set_duty('CPU_FAN',100)
        self.assertEqual(self.b.z[0]['curve'],[(20,80),(45,80),(65,80),(70,80),(100,80)])
        self.assertEqual(self.b.display_curve(self.b.z[0]),[(20,100),(45,100),(65,100),(70,100),(100,100)])
        self.assertEqual(self.b.min_display_duty('CPU_FAN'),25)
    def test_pump_scale_and_other_channel_unscaled(self):
        self.b.calibration={'CPU_FAN':{'hardware_max':80}}
        self.b.set_duty('CPU_FAN',50)
        self.assertEqual(self.b.z[0]['curve'][0],(20,40))
        self.b.set_duty('CHA_FAN1',50)
        self.assertEqual(self.b.z[1]['curve'][0],(20,50))
        self.assertEqual(self.b.z[1]['curve'][-1],(100,100))
    def test_pump_reset_keeps_cap(self):
        self.b.calibration={'CPU_FAN':{'hardware_max':80}}
        self.b.set_duty('CPU_FAN',50)
        self.b.reset('CPU_FAN')
        self.assertEqual(self.b.z[0]['mode'],4)
        self.assertEqual(self.b.z[0]['curve'],[(20,20),(45,40),(65,70),(70,80),(100,80)])
        self.assertIn('0',self.b.managed)
    def test_enforcement_does_not_scale_twice(self):
        self.b.calibration={'CPU_FAN':{'hardware_max':80}}
        self.b.enforce_pump_limit(self.b.zones())
        self.assertEqual(self.b.z[0]['curve'][:3],[(20,20),(45,40),(65,70)])
        self.assertLessEqual(max(v for _,v in self.b.z[0]['curve']),80)
        count=len(self.b.calls)
        self.b.enforce_pump_limit(self.b.zones())
        self.assertEqual(len(self.b.calls),count)
    def test_fixed_supply_cannot_be_lowered(self):
        self.b.fixed_outputs={'CHA_FAN1':100}
        self.assertFalse(self.b.can_control('CHA_FAN1'))
        with self.assertRaises(ValueError):self.b.set_duty('CHA_FAN1',50)
        self.assertEqual(self.b.calls,[])
        self.b.enforce_fixed_outputs(self.b.zones())
        self.assertTrue(all(v==100 for _,v in self.b.z[1]['curve']))
        self.b.reset('CHA_FAN1')
        self.assertTrue(all(v==100 for _,v in self.b.z[1]['curve']))
    def test_pump_reset_preserves_fixed_supply(self):
        self.b.calibration={'CPU_FAN':{'hardware_max':80}}
        self.b.fixed_outputs={'CHA_FAN1':100}
        self.b.enforce_fixed_outputs(self.b.zones())
        self.b.set_duty('CPU_FAN',80)
        self.b.reset('CPU_FAN')
        self.assertTrue(all(v==100 for _,v in self.b.z[1]['curve']))
        self.assertEqual(self.b.z[0]['curve'],[(20,20),(45,40),(65,70),(70,80),(100,80)])

if __name__=='__main__':unittest.main()
