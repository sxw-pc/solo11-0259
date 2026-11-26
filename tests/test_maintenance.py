import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from flowcourt import maintenance, queue
from flowcourt.store import connect, replay


class MaintenanceTest(unittest.TestCase):
    def test_normal_fixture_and_replay(self):
        with TemporaryDirectory() as folder:
            path = str(Path(folder) / 'maintenance.sqlite')
            database = connect(path)
            fixture = Path(__file__).resolve().parents[1] / 'fixtures' / 'maintenance_normal.json'
            commands = json.loads(fixture.read_text(encoding='utf-8'))
            modules = {'queue': queue, 'maintenance': maintenance}
            results = [modules[x.get('subsystem', 'maintenance')].run(database, x) for x in commands]
            database.close()
            self.assertEqual([x['decision'] for x in results], [
                'seat_ready', 'maintenance_booked', 'maintenance_overlaps',
                'seat_maintenance', 'maintenance_cancelled', 'maintenance_calendar',
            ])
            self.assertEqual(results[-1]['entries'][0]['state'], 'cancelled')
            self.assertTrue(replay(path)['verified'])

    def test_adjacent_bookings_do_not_overlap(self):
        with connect(':memory:') as database:
            queue.run(database, {'op':'seat', 'event_id':'seat', 'id':'s', 'capacity':1, 'generation':1})
            booking = {'op':'reserve', 'event_id':'first', 'id':'first', 'seat':'s',
                       'start':30, 'end':40, 'at':10, 'owner':'ops'}
            self.assertEqual(maintenance.run(database, booking)['decision'], 'maintenance_booked')
            adjacent = dict(booking, start=40, end=50, event_id='second', id='second')
            self.assertEqual(maintenance.run(database, adjacent)['decision'], 'maintenance_booked')
            self.assertIsNone(maintenance.closed_for(database, 's', 20, 30))
            self.assertEqual(maintenance.closed_for(database, 's', 39, 40)['id'], 'first')
