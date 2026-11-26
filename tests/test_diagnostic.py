import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from flowcourt import diagnostic, forward, store, topology


class DiagnosticTests(unittest.TestCase):
    def test_fault_signatures_and_replay(self):
        expected = [('fail','fail','pass','pass'), ('fail','pass','pass','pass'),
                    ('pass','pass','fail','pass'), ('pass','pass','pass','fail')]
        handlers = {'diagnostic': diagnostic, 'forward': forward, 'topology': topology}
        for index, signature in enumerate(expected, 1):
            with self.subTest(fault=index), TemporaryDirectory() as temp:
                path = Path(temp) / 'diagnostic.sqlite'
                with store.connect(path) as db:
                    events = json.loads(Path(f'fixtures/diagnostic_fault_{index}.json').read_text(encoding='utf-8'))
                    results = [handlers[event['subsystem']].run(db, event) for event in events]
                    self.assertEqual(tuple(row['result'] for row in results[12:16]), signature)
                    self.assertEqual(tuple(row['result'] for row in results[17:21]), ('pass',) * 4)
                    self.assertEqual(diagnostic.run(db, events[12]), results[12])
                    self.assertEqual(set(results[12]), {'decision', 'meter', 'result'})
                db.close()
                self.assertEqual(store.replay(path), {'events': 21, 'verified': True, 'differences': []})

    def test_unknown_meter_returns_no_measurement(self):
        db = store.connect(':memory:')
        try:
            result = diagnostic.run(db, {'event_id': 'missing', 'op': 'measure', 'meter': 'unknown'})
            self.assertEqual(result, {'decision': 'diagnostic_meter_missing'})
            self.assertEqual(store.many(db, 'SELECT * FROM diagnostic_readings'), [])
        finally:
            db.close()
