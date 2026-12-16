import json
import os
import subprocess
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import litime
import server
import important_events


FRAME = bytes.fromhex('010326006401100132005308ff00000000000001c80257007900000002000000030000011100000000b0c5')


S2 = '02:00:00:00:00:02'
S3 = '02:00:00:00:00:03'


class LiTimeTest(unittest.TestCase):
    def setUp(self):
        with patch.dict(os.environ, LITIME_S2_ADDRESS=S2, LITIME_S3_ADDRESS=S3):
            controllers = litime.configured(300)
        devices = patch.object(server, 'LITIMES', controllers)
        devices.start()
        self.addCleanup(devices.stop)

    def test_optional_addresses(self):
        with patch.dict(os.environ, LITIME_S2_ADDRESS='', LITIME_S3_ADDRESS=''):
            self.assertEqual(litime.configured(300), {})
            os.environ['LITIME_S3_ADDRESS'] = S3
            self.assertEqual(list(litime.configured(300)), ['litime_s3'])
            with self.assertLogs(level='ERROR'):
                os.environ['LITIME_S2_ADDRESS'] = S3
                self.assertEqual(list(litime.configured(300)), ['litime'])
                os.environ['LITIME_S2_ADDRESS'] = 'invalid'
                self.assertEqual(litime.configured(300, (S3,)), {})

    def test_device_sample(self):
        self.assertEqual(litime.REQUEST[:6], bytes.fromhex('010301010013'))
        self.assertEqual(litime.crc16(litime.REQUEST[:-2]), litime.REQUEST[-2:])
        r = litime.decode(FRAME)
        self.assertEqual((r['PV_V'], r['charge_W'], r['charge_A'], r['battery_V']), (45.6, 83, 3.06, 27.2))
        self.assertEqual((r['today_generation_Wh'], r['today_peak_W'], r['fault_bits']), (121,599,0))

    def test_invalid_frame(self):
        for frame in (FRAME[:-1], FRAME[:-2]+b'xx', FRAME[1:], FRAME+FRAME):
            with self.assertRaises(ValueError):
                litime.decode(frame)

    def test_missed_read_and_recovery(self):
        c = server.LITIMES['litime']
        saved = []
        def save(_, r):
            saved.append(r)
        with patch.object(litime, 'read', side_effect=[litime.decode(FRAME), TimeoutError(), litime.decode(FRAME)]):
            c.poll(threading.Event(), save)
            self.assertFalse(c.snapshot()['stale'])
            with self.assertLogs(level='WARNING'):
                c.poll(threading.Event(), save)
            self.assertTrue(c.snapshot()['error'])
            self.assertEqual(c.snapshot()['reading'], saved[0])
            self.assertEqual(len(saved), 1)
            with patch.object(time, 'time', return_value=time.time()+650):
                self.assertIn('litime_missing', important_events.problems({'litime': c.snapshot()}, {}))
            c.poll(threading.Event(), save)
            self.assertIsNone(c.snapshot()['error'])
            self.assertEqual(len(saved), 2)

    def collect(self, read):
        server.LITIME_DUE.set()
        flush = server.flush_history
        with patch.object(server, 'STOP', threading.Event()), \
             patch.object(litime, 'read', side_effect=read), \
             patch.object(server, 'flush_history', side_effect=lambda: (server.STOP.set(), flush())):
            server.poll_litime()

    def test_separate_series_and_restore(self):
        def read(address):
            watts = {S2: 83, S3: 30}
            return dict(litime.decode(FRAME), charge_W=watts[address])

        with tempfile.TemporaryDirectory() as d, patch.object(server, 'DB', Path(d)/'db'), \
             patch.object(server, 'STATE', {}), patch.object(server, 'LITIME_DUE', threading.Event()), \
             patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '{"charge_W":10}')):
            server.initialize()
            previous = time.time() - 86400
            old = dict(litime.decode(FRAME), timestamp_seconds=previous, charge_W=19)
            with server.database() as db:
                db.execute('INSERT INTO sensor_samples VALUES (?, ?, ?)',
                           (S2, previous, json.dumps(old)))
            server.initialize()
            self.assertEqual(server.snapshot()['litime']['reading']['charge_W'], 19)
            self.assertIsNone(server.snapshot()['litime_s3']['reading'])
            server.poll_once()
            self.assertTrue(server.LITIME_DUE.is_set())
            self.collect(read)
            data = server.history_range('range=all')
            self.assertEqual(data['rows'][0]['charge_W'], 10)
            self.assertEqual(data['sensor_sample_count'], 0)
            labels = {m['key']: m['label'] for m in data['metrics']}
            server.initialize()
            for source, name, watts in [('litime', 'LiTime S2', [19, 83]), ('litime_s3', 'LiTime S3', [30])]:
                key = source + '_charge_W'
                self.assertEqual(labels[key], name + ' · Charging power')
                self.assertEqual(data[source + '_sample_count'], len(watts))
                self.assertEqual([row[key] for row in data[source + '_rows']], watts)
                state = server.snapshot()[source]
                self.assertEqual(state['reading']['charge_W'], watts[-1])
                self.assertTrue(state['stale'])

    def test_one_missing_does_not_block_the_other(self):
        with tempfile.TemporaryDirectory() as d, patch.object(server, 'DB', Path(d)/'db'), \
             patch.object(server, 'STATE', {}), patch.object(server, 'LITIME_DUE', threading.Event()):
            server.initialize()
            with self.assertLogs(level='WARNING'):
                self.collect([TimeoutError(), dict(litime.decode(FRAME), fault_bits=4)])
            state = server.snapshot()
            self.assertTrue(state['litime']['error'])
            self.assertFalse(state['litime_s3']['stale'])
            self.assertEqual(important_events.problems({k: state[k] for k in ('litime', 'litime_s3')}, {}),
                             {'litime_missing': 'LiTime S2 Bluetooth data is stale',
                              'litime_s3_fault': 'LiTime S3 fault code 4'})
            with self.assertLogs(level='WARNING'):
                self.collect([litime.decode(FRAME), TimeoutError()])
            state = server.snapshot()
            self.assertIsNone(state['litime']['error'])
            self.assertTrue(state['litime_s3']['error'])
            self.assertEqual(server.history_range('range=all')['litime_s3_sample_count'], 1)
