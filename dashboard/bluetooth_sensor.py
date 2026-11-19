"""Optional Xiaomi LYWSD03MMC live readings using the host's existing BlueZ tools.

No pairing or firmware change is required. Only the verified measurement
characteristic's notification descriptor is written. Connections are brief.
"""
import datetime
import logging
import os
import re
import selectors
import struct
import subprocess
import threading
import time

MEASUREMENT_UUID = 'ebe0ccc1-7a0a-4b0c-8a1a-6ff2997da3a6'
CCCD_UUID = '00002902-0000-1000-8000-00805f9b34fb'
INTERVAL = 600
FIRST_RETRY_INTERVAL = 15
RETRY_INTERVAL = 60
# The two thermometers share the Pi's Bluetooth adapter.
RADIO_LOCK = threading.Lock()
STALE_AFTER = INTERVAL * 3
CHARACTERISTIC = re.compile(
    r'handle = 0x([\da-f]+), char properties = 0x([\da-f]+), '
    r'char value handle = 0x([\da-f]+), uuid = ([\da-f-]+)', re.I)
DESCRIPTOR = re.compile(r'handle = 0x([\da-f]+), uuid = ([\da-f-]+)', re.I)
NOTIFICATION = re.compile(r'Notification handle = 0x([\da-f]+) value: ([\da-f ]+)\s*', re.I)


def decode(payload):
    """Stock Xiaomi payload: signed centidegrees, RH %, battery millivolts.

    Format: github.com/JsBergbau/MiTemperature2 (handleNotification).
    """
    if len(payload) != 5:
        raise ValueError('Expected a five-byte Xiaomi measurement')
    temperature, humidity, millivolts = struct.unpack('<hBH', payload)
    if not (-5000 <= temperature <= 10000 and 0 <= humidity <= 100 and 1000 <= millivolts <= 4000):
        raise ValueError('Invalid Xiaomi measurement')
    return dict(temperature_C=temperature / 100, humidity_percent=humidity,
                battery_V=millivolts / 1000)


def measurement_range(output):
    entries = [(int(h, 16), int(p, 16), int(v, 16), u.lower())
               for h, p, v, u in CHARACTERISTIC.findall(output)]
    for declaration, properties, value, uuid in entries:
        if uuid == MEASUREMENT_UUID and properties & 0x10:
            end = min((h for h, _, _, _ in entries if h > declaration), default=0x10000) - 1
            return value, end
    raise ValueError('Xiaomi measurement characteristic not found')


def notification_descriptor(output, value, end):
    matches = [int(h, 16) for h, uuid in DESCRIPTOR.findall(output)
               if uuid.lower() == CCCD_UUID and value < int(h, 16) <= end]
    if len(matches) != 1:
        raise ValueError('Xiaomi notification descriptor not found unambiguously')
    return matches[0]


class XiaomiSensor:
    def __init__(self, address='', name='Cabana climate', on_reading=None):
        self.address = address.strip().upper()
        self.name = name
        self.lock = threading.Lock()
        self.state = dict(reading=None, error=None, last_attempt=None)
        self.handles = None
        self.on_reading = on_reading
        self.interval = INTERVAL
        self.received_monotonic = None
        self.wake = threading.Event()
        self.recovery = None
        self.state.update(consecutive_failures=0, consecutive_link_failures=0,
                          link_failure_since_monotonic=None, last_link_failure_monotonic=None,
                          last_gatt_progress_monotonic=None, last_read_error=None)

    def set_interval(self, interval, refresh=False):
        if interval not in (300, INTERVAL):
            raise ValueError('Unsupported sensor interval')
        with self.lock:
            faster = interval < self.interval
            self.interval = interval
        if faster or refresh:
            self.wake.set()

    def restore(self, reading):
        with self.lock:
            self.received_monotonic = None
            self.state.update(reading=reading, error=None,
                              last_attempt=reading['timestamp_seconds'] if reading else None)

    def snapshot(self):
        with self.lock:
            data = dict(self.state)
            interval, received = self.interval, self.received_monotonic
        reading = data['reading']
        age = None if reading is None else max(0, time.time() - reading['timestamp_seconds'])
        return dict(data, enabled=bool(self.address), name=self.name, model='LYWSD03MMC',
                    age_seconds=age, stale=age is None or age > STALE_AFTER,
                    stale_after_seconds=STALE_AFTER, poll_interval_seconds=interval,
                    received_monotonic=received)

    def discover(self):
        if not re.fullmatch(r'(?:[0-9A-F]{2}:){5}[0-9A-F]{2}', self.address):
            raise ValueError('Invalid BLUETOOTH_SENSOR_ADDRESS')
        def query(*args):
            try:
                return subprocess.run(['gatttool', '-b', self.address, *args],
                                      capture_output=True, text=True, timeout=12, check=True).stdout
            except subprocess.CalledProcessError as exc:
                detail = (exc.stderr or exc.stdout or str(exc)).strip()[-240:]
                raise RuntimeError('Xiaomi discovery failed: ' + detail) from exc
        value, end = measurement_range(query('--characteristics'))
        with self.lock:
            self.state['last_gatt_progress_monotonic'] = time.monotonic()
        descriptor = notification_descriptor(
            query('--char-desc', f'--start=0x{value + 1:04x}', f'--end=0x{end:04x}'), value, end)
        self.handles = value, descriptor

    def read(self):
        if self.handles is None:
            self.discover()
        value, descriptor = self.handles
        command = ['stdbuf', '-oL', 'gatttool', '-b', self.address, '--char-write-req',
                   f'--handle=0x{descriptor:04x}', '--value=0100', '--listen']
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                deadline = time.monotonic() + 18
                pending = b''
                last_response = ''
                while time.monotonic() < deadline:
                    if not selector.select(max(0, deadline - time.monotonic())):
                        break
                    chunk = os.read(process.stdout.fileno(), 4096)
                    if not chunk:
                        detail = pending.decode('ascii', errors='replace').strip() or last_response
                        raise RuntimeError('Xiaomi Bluetooth reader exited before a measurement: '
                                           + (detail[-240:] or 'no output'))
                    pending += chunk
                    if len(pending) > 65536:
                        raise ValueError('Unexpected Bluetooth response size')
                    while b'\n' in pending:
                        line, pending = pending.split(b'\n', 1)
                        text = line.decode('ascii', errors='replace').strip()
                        if text:
                            last_response = text[-240:]
                        if text == 'Characteristic value was written successfully':
                            with self.lock:
                                self.state['last_gatt_progress_monotonic'] = time.monotonic()
                        match = NOTIFICATION.fullmatch(text)
                        if match and int(match[1], 16) == value:
                            reading = decode(bytes.fromhex(match[2]))
                            now = time.time()
                            reading.update(timestamp_seconds=now, timestamp_utc=
                                           datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat())
                            return reading
            raise TimeoutError('Xiaomi measurement timed out after 18 seconds; last response: '
                               + (last_response or 'no output'))
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            process.stdout.close()

    def poll_once(self):
        with RADIO_LOCK:
            attempt = time.time()
            try:
                reading = self.read()
            except Exception as exc:
                logging.exception('Bluetooth sensor read failed for %s', self.address)
                # A busy radio still has valid handles. Rediscover on protocol errors
                # or a second missed measurement, including a possible firmware change.
                link_error = isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) or bool(
                    re.search(r'connect error|connection refused|timed out|not connected|connection reset|'
                              r'host is down|connection aborted', str(exc), re.I))
                with self.lock:
                    failures = self.state['consecutive_failures'] + 1
                    link_failures = self.state['consecutive_link_failures'] + 1 if link_error else 0
                    since = self.state['link_failure_since_monotonic']
                    finished = time.monotonic()
                    if link_failures == 1:
                        since = finished
                    self.state.update(error='Sensor unavailable. Retrying automatically.', last_attempt=attempt,
                                      last_read_error=str(exc)[:300], consecutive_failures=failures,
                                      consecutive_link_failures=link_failures,
                                      last_link_failure_monotonic=finished if link_error else None,
                                      link_failure_since_monotonic=since if link_error else None)
                if not link_error or failures >= 2:
                    self.handles = None
                if self.recovery:
                    try:
                        self.recovery.check()
                    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                        logging.exception('Thermometer adapter recovery check failed')
                return False
            received = time.monotonic()
            with self.lock:
                self.state.update(consecutive_failures=0, consecutive_link_failures=0,
                                  link_failure_since_monotonic=None, last_link_failure_monotonic=None,
                                  last_gatt_progress_monotonic=received, last_read_error=None)
        error = None
        if self.on_reading is not None:
            try:
                self.on_reading(self.address, reading)
            except Exception:
                logging.exception('Saving Bluetooth sensor reading failed')
                error = 'Live sensor reading received, but could not save history. Check storage on the Pi.'
        with self.lock:
            self.state.update(reading=reading, error=error, last_attempt=attempt)
            self.received_monotonic = received
        return True

    def poll_loop(self, stop_event=None):
        # A restart must not trigger another radio connection for a recent sample.
        reading = self.snapshot()['reading']
        remaining = min(INTERVAL, max(0, INTERVAL - (time.time() - reading['timestamp_seconds']))) if reading else 0
        due = time.monotonic() + remaining
        while stop_event is None or not stop_event.is_set():
            if self.wake.is_set():
                self.wake.clear()
                due = 0
            if time.monotonic() >= due:
                start = time.monotonic()
                received = self.poll_once()
                with self.lock:
                    interval = self.interval
                    failures = self.state['consecutive_failures']
                if received is False and failures == 1:
                    due = time.monotonic() + FIRST_RETRY_INTERVAL
                else:
                    delay = RETRY_INTERVAL if received is False else interval
                    due = max(time.monotonic() + 1, start + delay)
            self.wake.wait(min(1, max(0, due - time.monotonic())))

    def start(self, stop_event=None):
        if self.address:
            thread = threading.Thread(target=self.poll_loop, args=(stop_event,),
                                      daemon=True, name='bluetooth-sensor')
            thread.start()
            return thread
