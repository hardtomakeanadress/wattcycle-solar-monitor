"""Recover the configured BlueZ adapter only after a shared thermometer outage."""
import json
import logging
import os
import re
import subprocess
import time

STALL_SECONDS = 180
COOLDOWN_SECONDS = 1800
ADAPTER = '/org/bluez/hci0'
ANSI = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
RSSI = re.compile(r'^\[CHG\] Device ([\dA-F:]{17}) RSSI: .*?\((-?\d+)\)', re.M)


def command(*args, timeout=6):
    return subprocess.run(args, capture_output=True, text=True, check=True, timeout=timeout).stdout.strip()


def bluez_property(name):
    return command('busctl', 'get-property', 'org.bluez', ADAPTER, 'org.bluez.Adapter1', name)


def set_power(enabled):
    command('busctl', 'set-property', 'org.bluez', ADAPTER, 'org.bluez.Adapter1', 'Powered',
            'b', 'true' if enabled else 'false')
    if bluez_property('Powered') != ('b true' if enabled else 'b false'):
        raise RuntimeError('BlueZ did not confirm the requested adapter power state')


def recent_advertisers():
    output = command('bluetoothctl', '--timeout', '20', 'scan', 'le', timeout=25)
    return {address for address, rssi in RSSI.findall(ANSI.sub('', output)) if -127 <= int(rssi) < 0}


class ThermometerRecovery:
    """Called under the thermometer radio lock after a failed physical read."""

    def __init__(self, adapter_address, sensors, state_file, can_cycle, restart_scan):
        self.adapter = adapter_address.upper()
        self.sensors = sensors
        self.state_file = state_file
        self.can_cycle = can_cycle
        self.restart_scan = restart_scan
        self.next_probe = 0
        self.state = {}
        try:
            self.state = json.loads(state_file.read_text())
            if not isinstance(self.state, dict) or self.state.get('adapter') != self.adapter:
                raise ValueError('Recovery record does not match the configured adapter')
            self.state['attempt_time'] = float(self.state['attempt_time'])
        except FileNotFoundError:
            pass
        except (ValueError, OSError, KeyError, TypeError):
            # Keep polling both sensors if the saved cooldown cannot be trusted.
            logging.exception('Cannot read Bluetooth recovery record')
            self.state = {'adapter': self.adapter, 'attempt_time': time.time(), 'result': 'unreadable record'}

    def record(self, **changes):
        state = dict(self.state, adapter=self.adapter, **changes)
        temporary = self.state_file.with_suffix('.tmp')
        temporary.write_text(json.dumps(state))
        os.replace(temporary, self.state_file)
        self.state = state

    def restore_power(self):
        if bluez_property('Powered') != 'b true':
            set_power(True)
        self.restart_scan()
        self.record(power_on_pending=False, result='adapter powered on')
        logging.warning('Bluetooth adapter %s powered on; awaiting fresh measurements', self.adapter)

    def check(self):
        now = time.monotonic()
        if now < self.next_probe:
            return
        if self.state.get('power_on_pending'):
            self.next_probe = now + 60
            if bluez_property('Address') == f's "{self.adapter}"':
                self.restore_power()
            return
        if time.time() - self.state.get('attempt_time', 0) < COOLDOWN_SECONDS or not self.can_cycle():
            return
        addresses = {s.address for s in self.sensors if s.address}
        if len(addresses) != 2:
            return
        for sensor in self.sensors:
            data = sensor.snapshot()
            since = data['link_failure_since_monotonic']
            latest = data['last_link_failure_monotonic']
            progress = data['last_gatt_progress_monotonic']
            if (data['consecutive_link_failures'] < 3 or since is None or now - since < STALL_SECONDS
                    or latest is None or now - latest > 120
                    or (progress is not None and now - progress < STALL_SECONDS)):
                return
        self.next_probe = now + STALL_SECONDS
        # bluetoothctl's default scanner is unambiguous only with one controller.
        if (re.findall(r'^Controller ([\dA-F:]{17}) ', command('bluetoothctl', 'list'), re.M) != [self.adapter]
                or bluez_property('Address') != f's "{self.adapter}"' or bluez_property('Powered') != 'b true'):
            return
        if not addresses.issubset(recent_advertisers()) or not self.can_cycle():
            return
        if command('hcitool', '-i', 'hci0', 'con') != 'Connections:':
            return
        if bluez_property('Address') != f's "{self.adapter}"' or bluez_property('Powered') != 'b true':
            return
        # Save the cooldown and the obligation to restore power before touching BlueZ.
        self.record(attempt_time=time.time(), power_on_pending=True, result='cycling adapter')
        logging.warning('Both advertising thermometers have repeated GATT failures; cycling %s', self.adapter)
        try:
            set_power(False)
        finally:
            for attempt in range(3):
                try:
                    self.restore_power()
                    break
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    if attempt == 2:
                        self.next_probe = 0
                        raise
                    time.sleep(1)
