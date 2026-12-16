import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from important_events import ImportantEvents, monitor, problems

class EventsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/'events.sqlite3'
        self.events = ImportantEvents(self.path)
    def test_thermometer_fault_follows_only_the_sensor_that_failed(self):
        sensor = dict(name='Battery Box Temperature Sensor', enabled=True, consecutive_failures=1)
        parter = dict(name='Temperatura Parter', enabled=True, consecutive_failures=2)
        self.assertEqual(problems({'sensor': sensor, 'parter': parter}, {}),
                         {'parter_read_failed': 'Temperatura Parter missed repeated Bluetooth readings'})
        self.assertEqual(problems({'sensor': sensor, 'parter': dict(parter, consecutive_failures=0)}, {}), {})

    def test_transitions_are_durable_and_not_repeated(self):
        self.events.update({'disk':'Disk failed'})
        self.events.update({'disk':'Disk failed'})
        self.assertEqual(self.events.sequence,1)
        restored = ImportantEvents(self.path)
        self.assertEqual(restored.response()['active'][0]['code'],'disk')
        restored.update({})
        restored.update({})
        self.assertEqual(restored.sequence,2)
        self.assertFalse(restored.response()['events'][-1]['active'])
    def test_wait_wakes_on_event_and_replay_uses_cursor(self):
        result=[]
        t=threading.Thread(target=lambda:result.append(self.events.response(wait=2)))
        t.start();time.sleep(.02)
        self.events.emit('test','Test',False,'info')
        t.join(1)
        self.assertFalse(t.is_alive())
        self.assertEqual(result[0]['cursor'],1)
        self.assertEqual(self.events.response(after=1)['events'],[])
    def test_disk_failure_keeps_delivery_and_retries(self):
        with patch.object(self.events,'connect',side_effect=OSError('full')):
            self.events.emit('disk','Disk failed')
        self.assertTrue(self.events.response()['storage_error'])
        self.assertEqual(self.events.response()['events'][0]['code'],'disk')
        self.events.update({'disk':'Disk failed'})
        self.assertIsNone(self.events.storage_error)
        self.assertEqual(ImportantEvents(self.path).sequence,1)
    def test_bounded_history_and_gap_detection(self):
        with patch('important_events.LIMIT',3):
            for n in range(6):self.events.emit(str(n),'test',False)
        self.assertEqual(len(self.events.events),3)
        self.assertTrue(self.events.response(after=1)['gap'])
        self.assertTrue(self.events.response(after=10)['reset'])
        self.assertTrue(self.events.response(generation='old')['reset'])
    def test_memory_debounce_and_sticky_power_flags(self):
        status={'shunt':{'enabled':True,'stale':False},'history':{'error':'disk'}}
        values=problems(status,{'throttle_since_boot':['Under-voltage'],'memory_available_bytes':1,'memory_total_bytes':100})
        self.assertIn('pi_power_thermal_since_boot',values)
        with patch('important_events.time.monotonic',return_value=100):self.events.update(values,{'pi_memory_low':60})
        self.assertNotIn('pi_memory_low',self.events.active)
        with patch('important_events.time.monotonic',return_value=161):self.events.update(values,{'pi_memory_low':60})
        self.assertIn('pi_memory_low',self.events.active)

    def test_bad_row_cannot_reuse_ids_or_replace_valid_history(self):
        for code in ('first','second','third'):
            self.events.emit(code,code)
        with self.events.connect() as db:
            db.execute("UPDATE events SET data='truncated' WHERE seq=3")
        restored = ImportantEvents(self.path)
        self.assertEqual(restored.emit('next','after restart')['seq'],4)
        after = ImportantEvents(self.path).response(after=1)
        self.assertTrue(after['storage_error'])
        self.assertTrue(after['gap'])
        self.assertEqual([e['code'] for e in after['events']],['second','next'])
        with self.events.connect() as db:
            self.assertEqual(db.execute('SELECT data FROM events WHERE seq=3').fetchone()[0],'truncated')
        self.assertEqual(restored.events[0]['message'],'first')

    def test_bad_metadata_cannot_be_overwritten(self):
        self.events.emit('first','first')
        with self.events.connect() as db:
            db.execute("UPDATE metadata SET data='[]'")
        with self.assertLogs(level='ERROR'):
            restored = ImportantEvents(self.path)
        restored.emit('next','next')
        self.assertTrue(restored.storage_error)
        with self.events.connect() as db:
            self.assertEqual(db.execute('SELECT data FROM metadata').fetchone()[0],'[]')
            self.assertEqual(db.execute('SELECT count(*) FROM events').fetchone()[0],1)

    def test_outage_restart_does_not_hide_reused_sequence(self):
        self.events.emit('first','saved')
        with patch.object(self.events,'connect',side_effect=OSError('full')):
            transient = self.events.emit('second','volatile')
            cursor = self.events.response(after=1)
        restored = ImportantEvents(self.path)
        new = restored.emit('third','new event')
        replay = restored.response(after=cursor['cursor'],generation=cursor['generation'])
        self.assertEqual(new['seq'],transient['seq'])
        self.assertNotEqual(new['generation'],transient['generation'])
        self.assertTrue(replay['reset'] and replay['gap'])
        self.assertIn(new,replay['events'])

    def test_retry_keeps_in_memory_event_identity(self):
        with patch.object(self.events,'connect',side_effect=OSError('full')):
            first = self.events.emit('first','first').copy()
        self.events.emit('second','second')
        restored = ImportantEvents(self.path)
        self.assertEqual(restored.events[0],first)
        reply = restored.response(after=first['seq'],generation=first['generation'])
        self.assertFalse(reply['reset'] or reply['gap'])
        self.assertEqual([e['code'] for e in reply['events']],['second'])

    def test_litime_stays_missing_until_real_read(self):
        for key in ('litime','litime_s3'):
            self.events.emit(key+'_missing','Data unavailable')
        events = ImportantEvents(self.path)
        state = {k:dict(stale=True,last_attempt=None,reading=None) for k in ('litime','litime_s3')}
        def cycle():
            stop, system = Mock(),Mock()
            stop.is_set.side_effect = [False,True]
            system.snapshot.return_value = {}
            with patch.object(Path,'exists',return_value=False):
                monitor(events,lambda:state,system,stop)
        cycle()
        self.assertEqual(events.sequence,2)
        state['litime'].update(stale=False,last_attempt=1,reading={'fault_bits':0})
        state['litime_s3'].update(error='timeout',last_attempt=1)
        cycle()
        self.assertEqual(list(events.active),['litime_s3_missing'])
        state['litime_s3'].update(stale=False,last_attempt=2,error=None,reading={'fault_bits':0})
        cycle()
        cycle()
        self.assertEqual(events.sequence,4)
        self.assertEqual(events.active,{})

    def test_offline_standby_clears_legacy_alert_without_masking_faults(self):
        old = self.events.emit('standby_backup', 'Standby backup overdue')
        for _ in range(2):
            events = ImportantEvents(self.path)
            stop, system = Mock(), Mock()
            stop.is_set.side_effect = [False, True]
            system.snapshot.return_value = {}
            # Simulate a collecting Pi with no recent backup receipt.
            with patch.object(Path, 'exists', return_value=False), \
                 patch.object(Path, 'is_file', return_value=True), \
                 patch.object(Path, 'stat', return_value=Mock(st_mtime=0)), \
                 patch('subprocess.run', return_value=subprocess.CompletedProcess([], 1, '', '')) as run:
                monitor(events, lambda: {'reading': {'fault_bits': 2}}, system, stop)
            self.assertEqual(set(events.active), {'controller_fault'})
            run.assert_not_called()
        result = ImportantEvents(self.path).response()
        self.assertEqual(result['events'][0], old)
        self.assertEqual(len(result['events']), 3)
        closed = result['events'][1]
        self.assertEqual((closed['code'], closed['active']), ('standby_backup', False))
        self.assertNotIn('recovered', closed['message'])

    def test_shunt_only_loss_is_visible(self):
        lost = problems({'history':{'dropped_shunt_samples':2}}, {})
        self.assertEqual(lost,{'shunt_history_dropped':'SmartShunt history lost 2 readings'})
