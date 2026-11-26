import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from flowcourt import forward, store, topology


class ForwardingTests(unittest.TestCase):
    def exercise(self, first):
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'forward.sqlite'
            db = store.connect(path)
            try:
                fixture = json.loads(Path(f'fixtures/forward_{first}_first.json').read_text(encoding='utf-8'))
                modules = {'forward': forward, 'topology': topology}
                outcomes = [modules[event['subsystem']].run(db, event) for event in fixture]
            finally:
                db.close()
            self.assertEqual(store.replay(path), {'events': 20, 'verified': True, 'differences': []})
            return outcomes

    def test_each_initial_router_causes_a_different_loop(self):
        a_first = self.exercise('a')
        b_first = self.exercise('b')
        self.assertEqual(a_first[8:10], b_first[8:10])
        self.assertEqual(a_first[12], {'decision': 'forwarding_loop', 'path': ['A', 'B', 'A']})
        self.assertEqual(b_first[11], {'decision': 'forwarding_loop', 'path': ['A', 'B', 'A']})
        self.assertEqual(a_first[14:16], b_first[14:16])
        self.assertEqual(a_first[17], {'decision': 'forwarding_link_down', 'path': ['A'], 'blocked_target': 'U'})
        self.assertEqual(a_first[19], {'decision': 'forwarding_delivered', 'path': ['A', 'U']})

    def test_table_install_replaces_routes_and_invalid_input_does_not(self):
        db = store.connect(':memory:')
        try:
            topology.run(db, dict(event_id='1', op='link', source='A', target='U', state='up'))
            first = dict(event_id='2', op='install', router='A', routes={'U': 'U'})
            self.assertEqual(forward.run(db, first), forward.run(db, first))
            self.assertEqual(forward.run(db, dict(first, event_id='3', routes={'U': 'V'}))['decision'], 'forwarding_table_denied')
            self.assertEqual(forward.run(db, dict(event_id='4', op='trace', source='A', destination='U'))['decision'], 'forwarding_delivered')
            self.assertEqual(forward.run(db, dict(first, event_id='5', routes={}))['routes'], 0)
            self.assertEqual(forward.run(db, dict(event_id='6', op='trace', source='A', destination='U'))['decision'], 'forwarding_no_route')
        finally:
            db.close()
