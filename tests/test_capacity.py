import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from flowcourt import fleet, capacity
from flowcourt.store import connect, replay


class CapacityTest(unittest.TestCase):
    def test_only_active_seats_contribute_to_fresh_samples(self):
        with TemporaryDirectory() as folder:
            path = str(Path(folder) / 'capacity.sqlite')
            database = connect(path)
            fixture = Path(__file__).resolve().parents[1] / 'fixtures' / 'capacity_normal.json'
            cmds = json.loads(fixture.read_text(encoding='utf-8'))
            routes = {'capacity':capacity, 'fleet':fleet}
            try:
                results = [routes[x.get('subsystem','capacity')].run(database,x) for x in cmds]
            finally:
                database.close()
            self.assertEqual(results[2]['add_units'], 2)
            self.assertEqual(results[6]['add_units'], 1)
            self.assertEqual(results[7]['decision'], 'capacity_sample_required')
            self.assertTrue(replay(path)['verified'])
