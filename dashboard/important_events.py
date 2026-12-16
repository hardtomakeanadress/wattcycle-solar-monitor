"""Durable, bounded fault transitions and resumable long polling; no hardware writes."""
from contextlib import contextmanager
import datetime
import json
import logging
from pathlib import Path
import sqlite3
import subprocess
import threading
import time
import uuid

import litime

LIMIT = 2000


def valid_event(item, sequence):
    return (isinstance(item, dict) and type(item.get('seq')) is int and item['seq'] == sequence
            and isinstance(item.get('active'), bool)
            and all(isinstance(item.get(key), str) for key in
                    ('code', 'generation', 'message', 'timestamp_utc', 'severity')))


class ImportantEvents:
    def __init__(self, path):
        self.path = Path(path)
        self.condition = threading.Condition()
        self.active = {}
        self.events = []
        self.generation = str(uuid.uuid4())
        self.sequence = 0
        self.storage_error = None
        self.pending = []
        self.damaged = set()
        self.writable = False
        self.previous_generation = None
        self.started = time.monotonic()
        self.candidates = {}
        try:
            with self.connect() as db:
                db.execute('CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY, data TEXT NOT NULL)')
                db.execute('CREATE TABLE IF NOT EXISTS metadata (id INTEGER PRIMARY KEY, data TEXT NOT NULL)')
                # SQLite keys, including damaged rows, reserve their original IDs.
                for seq, raw in db.execute('SELECT seq, data FROM events ORDER BY seq'):
                    self.sequence = max(self.sequence, seq)
                    try:
                        item = json.loads(raw)
                        if not valid_event(item, seq):
                            raise ValueError('Invalid event')
                    except (TypeError, ValueError):
                        self.damaged.add(seq)
                        continue
                    self.events.append(item)
                row = db.execute('SELECT data FROM metadata WHERE id=1').fetchone()
                if row:
                    data = json.loads(row[0])
                    generation, active = data['generation'], data['active']
                    if (not isinstance(generation, str) or not generation or not isinstance(active, dict)
                            or not all(isinstance(item, dict) and valid_event(item, item.get('seq'))
                                       and item['code'] == code and item['active'] for code, item in active.items())):
                        raise ValueError('Invalid event metadata')
                    self.generation, self.active = generation, active
                elif self.sequence:
                    raise ValueError('Event metadata missing')
            self.writable = True
            self.storage_error = self.damage_warning()
        except (OSError, sqlite3.Error, TypeError, ValueError, KeyError):
            # Never replace unknown metadata or reuse IDs if startup failed.
            self.storage_error = 'Event database unreadable. New alerts are in memory only.'
            logging.exception('Cannot load important-event history')

    def damage_warning(self):
        if self.damaged:
            return f'Unreadable event records: {len(self.damaged)}. Check the database backup.'
        return None

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=2)
        db.execute('PRAGMA synchronous=FULL')
        try:
            with db:
                yield db
        finally:
            db.close()

    def persist(self):
        if not self.writable:
            self.pending = self.pending[-LIMIT:]
            return
        try:
            with self.connect() as db:
                db.executemany('INSERT INTO events VALUES (?,?)',
                               [(e['seq'], json.dumps(e)) for e in self.pending])
                db.execute('INSERT OR REPLACE INTO metadata VALUES (1,?)',
                           (json.dumps(dict(generation=self.generation, active=self.active)),))
                db.execute('DELETE FROM events WHERE seq <= ?', (self.sequence - LIMIT,))
            self.pending.clear()
            self.damaged = {seq for seq in self.damaged if seq > self.sequence - LIMIT}
            self.storage_error = self.damage_warning()
        except (OSError, sqlite3.Error):
            self.storage_error = 'Important-event storage unavailable; HA delivery continues'
            self.pending = self.pending[-LIMIT:]

    def emit(self, code, message, active=True, severity='error', timestamp_utc=None):
        with self.condition:
            self.sequence += 1
            event = dict(seq=self.sequence, generation=self.generation, code=code,
                         message=str(message)[:500], active=active, severity=severity,
                         timestamp_utc=timestamp_utc or datetime.datetime.now(datetime.timezone.utc).isoformat())
            if active:
                self.active[code] = event
            else:
                self.active.pop(code, None)
            self.events.append(event)
            self.events = self.events[-LIMIT:]
            first_pending = not self.pending
            self.pending.append(event)
            self.persist()
            if first_pending and self.pending:
                # A client may see this event before its SQLite commit. Give the
                # volatile batch a new generation before publishing it. On a
                # restart the durable generation can then safely reuse the ID.
                self.previous_generation = self.generation
                self.generation = event['generation'] = str(uuid.uuid4())
            self.condition.notify_all()
            return event

    def update(self, problems, delays=None, unconfirmed=()):
        now = time.monotonic()
        delays = delays or {}
        with self.condition:
            for code in set(self.candidates) - set(problems):
                self.candidates.pop(code, None)
            for code, message in problems.items():
                since = self.candidates.setdefault(code, now)
                if code not in self.active and now - since >= delays.get(code, 0):
                    self.emit(code, message)
                elif code in self.active and self.active[code]['message'] != message:
                    self.emit(code, message)
            for code in set(self.active) - set(problems) - set(unconfirmed):
                # Kernel/recovery events are historical incidents, not persistent conditions.
                if not code.startswith(('kernel_', 'recovery_')):
                    self.emit(code, self.active[code]['message'] + ' — recovered', False, 'info')
            if self.pending:
                self.persist()

    def response(self, after=0, generation=None, wait=0):
        with self.condition:
            reset = bool(generation and generation != self.generation) or after > self.sequence
            if not reset and after == self.sequence and wait:
                self.condition.wait(timeout=min(wait, 25))
                reset = bool(generation and generation != self.generation) or after > self.sequence
            oldest = self.events[0]['seq'] if self.events else self.sequence + 1
            changed = reset and generation != self.previous_generation
            gap = after > 0 and (after < oldest - 1 or after > self.sequence or changed)
            gap = gap or any(reset or seq > after for seq in self.damaged)
            selected = [e for e in self.events if reset or e['seq'] > after][:200]
            return dict(generation=self.generation, cursor=selected[-1]['seq'] if selected else self.sequence,
                        events=selected, active=list(self.active.values()), reset=reset, gap=gap,
                        storage_error=self.storage_error)


def problems(status, system):
    result = {}
    reading = status.get('reading') or {}
    if reading.get('fault_bits'):
        result['controller_fault'] = 'Solar controller fault code: ' + str(reading['fault_bits'])
    if status.get('stale'):
        result['controller_missing'] = 'Solar controller data is stale'
    for source, (name, _) in litime.DEVICES.items():
        controller = status.get(source) or {}
        fault = (controller.get('reading') or {}).get('fault_bits')
        if fault:
            result[source + '_fault'] = f'{name} fault code {fault}'
        if controller.get('stale') and controller.get('last_attempt') is not None:
            result[source + '_missing'] = f'{name} Bluetooth data is stale'
    shunt = status.get('shunt') or {}
    sr = shunt.get('reading') or {}
    if sr.get('alarm_bits'):
        result['battery_alarm'] = 'Battery alarm: ' + (', '.join(sr.get('alarms') or []) or str(sr['alarm_bits']))
    if shunt.get('enabled') and shunt.get('stale'):
        result['shunt_missing'] = 'SmartShunt data is stale'
    for source in ('sensor', 'parter'):
        sensor = status.get(source) or {}
        if sensor.get('enabled') and sensor.get('consecutive_failures', 0) >= 2:
            result[source + '_read_failed'] = sensor['name'] + ' missed repeated Bluetooth readings'
    history = status.get('history') or {}
    if history.get('error'):
        result['history_storage'] = 'Solar/climate history cannot be saved'
    dropped = (history.get('dropped_solar_samples') or 0) + (history.get('dropped_sensor_samples') or 0)
    if dropped:
        result['history_dropped'] = f'History buffer lost {dropped} readings'
    shunt_lost = history.get('dropped_shunt_samples') or 0
    if shunt_lost:
        result['shunt_history_dropped'] = f'SmartShunt history lost {shunt_lost} readings'
    heating = status.get('heating') or {}
    if heating.get('alarm'):
        result['heating_alarm'] = str(heating['alarm'])
    if system.get('throttle_current'):
        result['pi_power_thermal'] = 'Pi: ' + ', '.join(system['throttle_current'])
    if system.get('throttle_since_boot'):
        result['pi_power_thermal_since_boot'] = 'Pi fault recorded since boot: ' + ', '.join(system['throttle_since_boot'])
    free, total = system.get('storage_free_bytes'), system.get('storage_total_bytes')
    if free is not None and total and free < max(200 * 1024**2, total * .02):
        result['pi_disk_low'] = 'Pi storage critically low'
    free, total = system.get('memory_available_bytes'), system.get('memory_total_bytes')
    if free is not None and total and free < total * .05:
        result['pi_memory_low'] = 'Pi available memory below 5%'
    return result


def backup_problem():
    """Only the collecting Pi runs the timer. The receiver verifies before publication."""
    timer = Path('/etc/systemd/system/cabana-solar-backup.timer')
    ready = Path('/run/cabana-solar-primary-ready')
    if not timer.is_file() or not ready.is_file():
        return None
    try:
        now = time.time()
        if now - ready.stat().st_mtime < 300:
            return None
        result = subprocess.run(
            ['journalctl', '-u', 'cabana-solar-backup.service', '--no-pager', '-o', 'cat',
             '-n', '1', '--since', '5 minutes ago', '--grep', '^Verified backup [0-9]+$'],
            capture_output=True, text=True, timeout=3)
        if result.returncode not in (0, 1) or result.stderr.strip():
            return 'Cannot verify the standby backup log'
        if result.returncode == 0 and result.stdout.startswith('Verified backup '):
            age = now - int(result.stdout.split()[-1])
            if 0 <= age <= 300:
                return None
        return 'Standby backup overdue. No verified copy in 5 minutes.'
    except (OSError, ValueError, subprocess.SubprocessError):
        return 'Cannot verify the standby backup log'


def monitor(events, snapshot, system, stop):
    next_backup_check = 0
    backup = None
    while not stop.is_set():
        try:
            # Allow collectors to start before diagnosing missing data after a restart.
            status = snapshot()
            values = problems(status, system.snapshot())
            unconfirmed = set()
            for source in litime.DEVICES:
                controller = status.get(source)
                if controller is not None and (controller.get('stale') or controller.get('error')
                                               or not controller.get('reading') or controller.get('last_attempt') is None):
                    unconfirmed.update((source + '_missing', source + '_fault'))
            if time.monotonic() >= next_backup_check:
                backup = backup_problem()
                next_backup_check = time.monotonic() + 60
            if backup:
                values['standby_backup'] = backup
            if time.monotonic() - events.started < 60:
                values.pop('shunt_missing', None)
                values.pop('controller_missing', None)
                for source in litime.DEVICES:
                    values.pop(source + '_missing', None)
            recovery_path = Path('/run/cabana-recovery/status.json')
            if recovery_path.exists():
                recovery = json.loads(recovery_path.read_text())
                if time.time() - recovery['checked_at'] > 90:
                    values['pi_recovery_missing'] = 'Pi automatic recovery monitor is not responding'
                else:
                    for name in recovery.get('failed_probes', []):
                        values['pi_' + name + '_health'] = 'Pi ' + name + ' health check failing'
            events.update(values, {'pi_memory_low': 60, 'history_storage': 10}, unconfirmed)
            incident_file = Path('/var/lib/cabana-recovery/events.json')
            if incident_file.exists():
                incidents = json.loads(incident_file.read_text())
                known = {e['code'] for e in events.events}
                for incident in incidents[-100:]:
                    code = 'recovery_' + incident['id']
                    if code not in known:
                        events.emit(code, incident['message'], False, incident.get('severity', 'error'),
                                    datetime.datetime.fromtimestamp(incident['timestamp'], datetime.timezone.utc).isoformat())
        except Exception:
            logging.exception('Important-event monitor failed')
        stop.wait(1)
