import threading
import time
import unittest
from cooling_runtime import Scheduler, Superseded

class SchedulerTests(unittest.TestCase):
    def test_supersede_before_actuation_and_run_increases_first(self):
        gate = Scheduler()
        applied, canceled = [], []
        def write(name,duty,priority):
            try:
                with gate.slot(name, priority):
                    applied.append((name,duty))
            except Superseded:
                canceled.append(duty)
        threads = []
        with gate.slot():
            for name,duty,priority in [('pump',25,1),('fan',9,1),('pump',100,2)]:
                t=threading.Thread(target=write,args=(name,duty,priority));t.start(); threads.append(t)
                until=time.monotonic()+1
                while time.monotonic()<until:
                    with gate.changed:
                        if gate.waiting.get(name,(None,))[0]==priority: break
                    time.sleep(.001)
        for t in threads:t.join(1)
        self.assertEqual(applied,[('pump',100),('fan',9)])
        self.assertEqual(canceled,[25])

    def test_failed_write_and_timeout(self):
        gate=Scheduler()
        for _ in range(2):
            with self.assertRaises(IOError),gate.slot('pump'):
                raise IOError()
        self.assertFalse(gate.write_fault(time.monotonic()))
        self.assertTrue(gate.write_fault(time.monotonic()+6))
        with gate.slot('pump'):
            self.assertTrue(gate.write_fault(time.monotonic()+6))
        self.assertFalse(gate.write_fault(time.monotonic()))

    def test_due_rpm_precedes_queued_writes_and_scans(self):
        gate = Scheduler()
        order = []
        def record(label, name, priority, kind):
            with gate.slot(name, priority, kind=kind):
                order.append(label)
        with gate.slot():
            threads = []
            for label, args in [('lower', ('fan',1,'write')), ('raise',('pump',2,'write')),
                                ('diagnostic',(None,0,'scan')), ('tach',(None,0,'rpm')),
                                ('emergency',('failsafe-pump',4,'write'))]:
                thread=threading.Thread(target=record,args=(label,*args))
                thread.start()
                threads.append(thread)
            with gate.changed:
                self.assertTrue(gate.changed.wait_for(lambda:len(gate.waiting)==5,timeout=1))
        for thread in threads:
            thread.join(2)
        self.assertEqual(order,['emergency','tach','raise','lower','diagnostic'])

    def test_old_scan_gets_a_turn_but_cannot_delay_due_rpm(self):
        rank=Scheduler.rank
        now=10
        old_scan=(0,8,None,'scan')
        self.assertGreater(rank(old_scan,now),rank((2,9,'pump','write'),now))
        self.assertLess(rank(old_scan,now),rank((0,9,None,'rpm'),now))
