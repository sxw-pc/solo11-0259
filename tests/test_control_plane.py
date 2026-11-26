import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from flowcourt import fleet, traffic
from flowcourt.store import connect, one, replay


class ControlPlaneTest(unittest.TestCase):
    def test_cli_operations_replay_after_rejected_publication(self):
        with TemporaryDirectory() as folder:
            db_path = str(Path(folder) / 'control.sqlite')
            database = connect(db_path)
            fixtures = Path(__file__).resolve().parents[1] / 'fixtures'
            try:
                commands = json.loads((fixtures / 'traffic_normal.json').read_text(encoding='utf-8'))
                decisions = [traffic.run(database, x)['decision'] for x in commands]
                self.assertEqual(decisions, ['route_observed', 'route_observed', 'rollout_target_denied', 'rollout_published'])
                self.assertEqual(one(database, "SELECT * FROM traffic_assignments WHERE service='api'")['gateway'], 'x')
                commands = json.loads((fixtures / 'fleet_normal.json').read_text(encoding='utf-8'))
                self.assertEqual([fleet.run(database, x)['decision'] for x in commands], ['seat_provisioned', 'seat_retired'])
                self.assertEqual(one(database, "SELECT state FROM queue_seats WHERE id='node-x'")['state'], 'retired')
            finally:
                database.close()
            self.assertTrue(replay(db_path)['verified'])
