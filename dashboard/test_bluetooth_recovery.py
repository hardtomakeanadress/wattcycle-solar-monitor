"""Exercise recovery boundaries without interrupting a real Bluetooth controller."""
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import bluetooth_recovery as br
from bluetooth_recovery import recent_advertisers as scan_advertisers
import bluetooth_sensor as ble


class ThermometerRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.primary = ble.XiaomiSensor('AA:BB:CC:00:00:01')
        self.parter = ble.XiaomiSensor('AA:BB:CC:00:00:02')
        self.sensors = (self.primary, self.parter)
        self.adapter = '00:11:22:33:44:55'
        self.addresses = {sensor.address for sensor in self.sensors}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / 'state.json'
        self.safe = Mock(return_value=True)
        self.restart_scan = Mock()
        self.guard = self.make_guard()
        self.powered = True
        self.commands = []
        self.connected = 'Connections:'
        self.controllers = 'Controller ' + self.adapter + ' test [default]'
        self.fail_on = False

        def command(*args, **kwargs):
            self.commands.append(args)
            if args[:2] == ('bluetoothctl', 'list'):
                return self.controllers
            if args[0] == 'hcitool':
                return self.connected
            if args[:2] == ('busctl', 'get-property'):
                if args[-1] == 'Address':
                    return f's "{self.adapter}"'
                if args[-1] == 'Powered':
                    return 'b true' if self.powered else 'b false'
            if args[:2] == ('busctl', 'set-property'):
                if args[-1] == 'true' and self.fail_on:
                    raise OSError('BlueZ busy')
                self.powered = args[-1] == 'true'
                return ''
            raise AssertionError(args)
        for target, value in [('command', Mock(side_effect=command)),
                              ('recent_advertisers', Mock(return_value=self.addresses))]:
            patched = patch.object(br, target, value)
            patched.start()
            self.addCleanup(patched.stop)
        for target in ('monotonic', 'time'):
            patched = patch.object(br.time, target, return_value=10000)
            patched.start()
            self.addCleanup(patched.stop)
        for sensor in self.sensors:
            sensor.state.update(consecutive_link_failures=4, link_failure_since_monotonic=9780,
                                last_link_failure_monotonic=9980, last_gatt_progress_monotonic=9600)

    def make_guard(self):
        return br.ThermometerRecovery(self.adapter, self.sensors, self.file, self.safe, self.restart_scan)

    def power_commands(self):
        return [a[-1] for a in self.commands if a[:2] == ('busctl', 'set-property')]

    def test_one_failed_sensor_recent_progress_or_short_outage_cannot_trigger(self):
        for change in (dict(consecutive_link_failures=0), dict(link_failure_since_monotonic=9900),
                       dict(last_link_failure_monotonic=9700), dict(last_gatt_progress_monotonic=9985)):
            with self.subTest(change=change), patch.dict(self.primary.state, change):
                self.guard.check()
                self.assertEqual(self.commands, [])

    def test_missing_advertisement_busy_adapter_heating_and_wrong_identity(self):
        for condition in ('missing', 'connected', 'heating', 'multiple', 'powered off'):
            with self.subTest(condition=condition):
                br.recent_advertisers.return_value = {self.primary.address} if condition == 'missing' else self.addresses
                self.connected = 'Connections:\n live peer' if condition == 'connected' else 'Connections:'
                self.safe.return_value = condition != 'heating'
                self.powered = condition != 'powered off'
                if condition == 'multiple':
                    self.controllers += '\nController 11:11:11:11:11:11 another'
                else:
                    self.controllers = 'Controller ' + self.adapter + ' test [default]'
                self.guard.next_probe = 0
                self.guard.check()
                self.assertFalse(self.power_commands())
                self.assertFalse(self.file.exists())

    def test_shared_stall_cycles_once_and_cooldown_survives_restart(self):
        self.guard.check()
        self.assertEqual(self.power_commands(), ['false', 'true'])
        self.restart_scan.assert_called_once()
        self.assertFalse(self.guard.state['power_on_pending'])
        self.make_guard().check()
        self.assertEqual(self.power_commands(), ['false', 'true'])

    def test_interrupted_power_restoration_retries_without_another_power_off(self):
        self.fail_on = True
        with patch.object(br.time, 'sleep'), self.assertRaises(OSError):
            self.guard.check()
        self.assertTrue(self.guard.state['power_on_pending'])
        self.assertFalse(self.powered)
        self.fail_on = False
        restarted = self.make_guard()
        restarted.check()
        self.assertTrue(self.powered)
        self.assertFalse(restarted.state['power_on_pending'])
        self.assertEqual(self.power_commands().count('false'), 1)
        self.restart_scan.assert_called_once()

    def test_scan_requires_a_fresh_valid_signal_for_each_address(self):
        output = ('Device AA:BB:CC:00:00:02 cached sensor\n'
                  '[CHG] Device AA:BB:CC:00:00:02 RSSI: 0x7f (127)\n'
                  '[\x1b[0;93mCHG\x1b[0m] Device AA:BB:CC:00:00:01 RSSI: 0xffffffc4 (-60)\n')
        with patch.object(br, 'command', return_value=output):
            self.assertEqual(scan_advertisers(), {self.primary.address})

    def test_failed_session_releases_radio_for_the_other_sensor(self):
        entered, release, peer_started = threading.Event(), threading.Event(), threading.Event()
        def miss():
            entered.set()
            if not release.wait(2):
                raise AssertionError('test timed out')
            raise TimeoutError('No measurement')
        def success():
            peer_started.set()
            return dict(timestamp_seconds=10, temperature_C=5, humidity_percent=65, battery_V=3)
        self.primary.state.update(consecutive_link_failures=0, link_failure_since_monotonic=None)
        self.primary.handles = (0x33, 0x35)
        with patch.object(self.primary, 'read', side_effect=miss), patch.object(self.parter, 'read', side_effect=success), self.assertLogs(level='ERROR'):
            first, second = (threading.Thread(target=s.poll_once) for s in self.sensors)
            first.start()
            self.assertTrue(entered.wait(1))
            second.start()
            try:
                self.assertFalse(peer_started.wait(.08))
            finally:
                release.set()
                first.join(2)
                second.join(2)
        self.assertTrue(peer_started.is_set())
        self.assertEqual(self.primary.handles, (0x33, 0x35))
        self.assertEqual(self.primary.snapshot()['consecutive_link_failures'], 1)
        self.assertEqual(self.parter.snapshot()['consecutive_failures'], 0)
        self.assertEqual(self.parter.snapshot()['reading']['humidity_percent'], 65)
