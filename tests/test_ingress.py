import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from flowcourt import traffic, ingress
from flowcourt.store import connect, replay


class IngressTest(unittest.TestCase):
    def test_ingress_honors_published_units_and_health(self):
        with TemporaryDirectory() as folder:
            path = str(Path(folder) / 'edge.sqlite')
            db = connect(path)
            fixture = Path(__file__).resolve().parents[1] / 'fixtures' / 'ingress_normal.json'
            commands = json.loads(fixture.read_text(encoding='utf-8'))
            handlers = {'traffic': traffic, 'ingress': ingress}
            try:
                decisions = [handlers[x.get('subsystem','ingress')].run(db,x)['decision'] for x in commands]
            finally:
                db.close()
            self.assertEqual(decisions, ['route_observed', 'route_observed', 'rollout_published',
                             'session_opened', 'ingress_limit', 'served', 'route_observed', 'gateway_unavailable'])
            self.assertTrue(replay(path)['verified'])
