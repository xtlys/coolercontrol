import unittest
from unittest.mock import Mock, patch, call
from cooling_runtime import CoolingRuntime, Scheduler, LOOP


class ThermalGateTests(unittest.TestCase):
    def setUp(self):
        rt = self.rt = CoolingRuntime.__new__(CoolingRuntime)
        rt.clock = Mock(return_value=100.)
        rt.scheduler = Scheduler()
        rt.last_fast = rt.last_client = rt.last_scan = rt.last_thermal = 100.
        rt.fail_safe = rt.watchdog_fault = rt.full_verified = False
        rt.set_duty = Mock()
        rt.thermal_evidence = {}
        rt.cpu_input = Mock()
        rt.expected_gpu = {'A', 'B', 'C', 'D'}

    def sample(self, cpu, gpu, age=0):
        self.rt.thermal_evidence = {'cpu': (100.-age,cpu), 'gpu_max': (100.-age,gpu)}

    def expect_full(self):
        self.assertEqual(self.rt.set_duty.call_args_list,[call(name,100) for name in LOOP])
        self.assertTrue(self.rt.fail_safe)

    def test_healthy_even_at_both_limits(self):
        self.sample(76,65)
        self.rt.safety()
        self.rt.set_duty.assert_not_called()
        self.assertFalse(self.rt.watchdog_fault)

    def test_low_temp_timeout_only_trips_watchdog(self):
        self.sample(75.99,64.99)
        self.rt.last_client=91.
        with patch.dict('os.environ',WATCHDOG_USEC='18000000'), patch('cooling_runtime.notify') as ping:
            self.rt.safety()
            ping.assert_not_called()
        self.assertTrue(self.rt.watchdog_fault)
        self.assertFalse(self.rt.fail_safe)
        self.rt.set_duty.assert_not_called()

    def test_cpu_boundary_after_timeout(self):
        self.sample(76,25)
        self.rt.last_fast=94.
        self.rt.safety()
        self.rt.safety()
        self.expect_full()

    def test_heats_up_while_client_is_stalled(self):
        self.sample(32,60)
        self.rt.last_client=91.
        self.rt.safety()
        self.rt.set_duty.assert_not_called()
        self.sample(32,65)
        self.rt.safety()
        self.expect_full()

    def test_expired_hot_sample_cannot_trigger_full(self):
        self.sample(90,80,5.1)
        self.rt.last_thermal=94.
        self.rt.safety()
        self.assertTrue(self.rt.watchdog_fault)
        self.rt.set_duty.assert_not_called()

    def test_first_fault_resolved_before_temperature_rises(self):
        self.sample(55,42)
        self.rt.last_fast=94.
        self.rt.safety()
        self.rt.last_fast=100.
        self.sample(76,65)
        self.rt.safety()
        self.rt.set_duty.assert_not_called()

    def test_partial_telemetry_requires_real_hot_sensor(self):
        self.rt.cpu_input.read_text.return_value='36000'
        with patch('cooling_runtime.subprocess.check_output',return_value='A, 22\nB, 65\nC, N/A\nother, 90\n'):
            with self.assertRaises(RuntimeError):
                self.rt.temperatures()
        self.rt.last_thermal=94.
        self.rt.safety()
        self.expect_full()

    def test_startup_failure_at_low_temperature(self):
        self.sample(75.99,64.99)
        self.rt.clock.side_effect=[94,100]
        self.rt.temperatures=Mock(side_effect=RuntimeError('missing sensor'))
        with self.assertRaises(RuntimeError):
            self.rt.initialize_loop_health()
        self.rt.set_duty.assert_not_called()

    def test_startup_persistent_failure_with_fresh_hot_gpu(self):
        self.sample(55,65)
        self.rt.clock.side_effect=[94,100]
        self.rt.temperatures=Mock()
        self.rt.fast=Mock(side_effect=RuntimeError('IPMI timeout'))
        with self.assertRaises(RuntimeError):
            self.rt.initialize_loop_health()
        self.expect_startup_outputs()

    def expect_startup_outputs(self):
        self.assertEqual(self.rt.set_duty.call_args_list,[call(name,100) for name in LOOP])
