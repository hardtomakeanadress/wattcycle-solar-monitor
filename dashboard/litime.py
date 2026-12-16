"""LiTime BT-LTMPPT2430. One fixed Modbus read over a brief BlueZ connection."""
import datetime
import logging
import os
import re
import selectors
import struct
import subprocess
import threading
import time

from bluetooth_sensor import RADIO_LOCK

# Keep the original S2 key for saved graph selections and API clients.
DEVICES = {
    'litime': ('LiTime S2', 'LITIME_S2_ADDRESS'),
    'litime_s3': ('LiTime S3', 'LITIME_S3_ADDRESS'),
}
# FFE1 handles and 64 byte MTU verified on this device. Read 0x0101..0x0113.
REQUEST = bytes.fromhex('01 03 01 01 00 13 54 3b')
METRICS = (
    ('charge_W', 'Charging power', 'W'), ('PV_V', 'Panel voltage', 'V'),
    ('charge_A', 'Charging current', 'A'), ('battery_V', 'Battery voltage', 'V'),
    ('today_generation_Wh', 'Generated since reset', 'Wh'), ('today_peak_W', 'Peak power since reset', 'W'),
    ('controller_C', 'Controller temperature', '°C'), ('fault_bits', 'Fault bits', ''),
)


def crc16(data):
    crc = 65535
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ (0xa001 if crc & 1 else 0)
    return struct.pack('<H', crc)


def decode(frame):
    if len(frame) != 43 or frame[:3] != b'\x01\x03\x26' or crc16(frame[:-2]) != frame[-2:]:
        raise ValueError('Invalid LiTime telemetry header, length or CRC')
    words = struct.unpack('>19H', frame[3:-2])
    temp = words[4] >> 8
    stage = words[12] & 255
    return dict(model='BT-LTMPPT2430', all_crc_valid=True,
                battery_V=words[1]/10, charge_A=words[2]/100, charge_W=words[3],
                controller_C=-(temp & 127) if temp & 128 else temp,
                PV_V=words[8]/10, today_peak_W=words[9], today_generation_Wh=words[10],
                charge_status={0:'Idle', 1:'Open', 2:'MPPT', 3:'Equalizing', 4:'Boost',
                               5:'Float', 6:'Limited'}.get(stage, 'Stage %d' % stage),
                fault_bits=words[13])


def read(address):
    # Wait for each acknowledgement, including the notification subscription.
    # No settings, LOAD commands, pairing or authentication are used.
    with subprocess.Popen(['stdbuf', '-oL', 'gatttool', '-b', address, '-I'],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT) as proc, selectors.DefaultSelector() as sel:
        sel.register(proc.stdout, selectors.EVENT_READ)
        deadline = time.monotonic() + 10

        def exchange(command, expected):
            proc.stdin.write(command.encode('ascii') + b'\n')
            proc.stdin.flush()
            buf = b''
            while time.monotonic() < deadline and len(buf) < 32768:
                if not sel.select(max(0, deadline - time.monotonic())):
                    break
                chunk = os.read(proc.stdout.fileno(), 4096)
                if not chunk:
                    raise ConnectionError('LiTime disconnected')
                buf += chunk
                match = re.search(expected, buf, re.I)
                if match:
                    return match
                if b'error' in buf.lower() or b'failed' in buf.lower():
                    raise ConnectionError('LiTime Bluetooth connection failed')
            raise TimeoutError('LiTime Bluetooth read timed out')

        try:
            exchange('connect', rb'Connection successful')
            exchange('mtu 64', rb'MTU was exchanged successfully: 64')
            exchange('char-desc 0x0012 0x0014', rb'handle: 0x0012, uuid: 0000ffe1-0000-1000-8000-00805f9b34fb[\s\S]*?handle: 0x0013, uuid: 00002902-0000-1000-8000-00805f9b34fb')
            exchange('char-write-req 0x0013 0100', rb'Characteristic value was written successfully')
            frame = exchange('char-write-cmd 0x0012 ' + REQUEST.hex(),
                             rb'Notification handle = 0x0012 value: ([0-9a-f ]+)\r?\n')
            return decode(bytes.fromhex(frame[1].decode('ascii')))
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    proc.kill()


class LiTime:
    def __init__(self, interval, name, address):
        self.name, self.address = name, address
        self.interval = interval
        self.lock = threading.Lock()
        self.reading = self.error = self.last_attempt = None
        self.fresh = False

    def restore(self, reading):
        with self.lock:
            self.reading = reading
            self.fresh = False
            self.error = self.last_attempt = None

    def snapshot(self):
        with self.lock:
            age = max(0, time.time() - self.reading['timestamp_seconds']) if self.reading else None
            return dict(reading=self.reading, error=self.error, age_seconds=age,
                        last_attempt=self.last_attempt, poll_interval_seconds=self.interval,
                        stale_after_seconds=2*self.interval, stale=not self.fresh or age is None
                        or age > 2*self.interval)

    def poll(self, stop, save):
        if stop.is_set():
            return
        with self.lock:
            self.last_attempt = time.time()
        try:
            if not RADIO_LOCK.acquire(timeout=32):
                raise TimeoutError('Thermometer radio busy')
            try:
                if stop.is_set():
                    return
                result = read(self.address)
                now = time.time()
            finally:
                RADIO_LOCK.release()
            result.update(timestamp_seconds=now, timestamp_utc=datetime.datetime.fromtimestamp(
                now, datetime.timezone.utc).isoformat())
            save(self.address, result)
        except Exception as exc:
            logging.warning('%s read failed: %s', self.name, exc)
            with self.lock:
                self.error = 'Bluetooth read missed. Retrying automatically.'
        else:
            with self.lock:
                self.reading, self.error, self.fresh = result, None, True


def configured(interval, reserved=()):
    # A BLE address is also the history key. Never count one device twice.
    used = set(reserved)
    controllers = {}
    for source, (name, variable) in DEVICES.items():
        address = os.environ.get(variable, '').strip().upper()
        if not address:
            continue
        if not re.fullmatch(r'(?:[0-9A-F]{2}:){5}[0-9A-F]{2}', address) or address in used:
            logging.error('%s ignored: invalid or duplicate Bluetooth address', variable)
            continue
        used.add(address)
        controllers[source] = LiTime(interval, name, address)
    return controllers
