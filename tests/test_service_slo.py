import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from flowcourt import probe,slo,store


class ServiceSloTests(unittest.TestCase):
    def test_quantile_changes_with_real_sample_and_replays(self):
        with TemporaryDirectory() as temp:
            path=Path(temp)/'slo.sqlite'
            db=store.connect(path)
            try:
                fixture=json.loads(Path('fixtures/slo_normal.json').read_text(encoding='utf-8'))
                handlers={'probe':probe,'slo':slo}
                result=[handlers[e['subsystem']].run(db,e) for e in fixture]
                self.assertEqual(result[1]['decision'],'latency_objective_met')
                self.assertEqual((result[3]['latency'],result[3]['timeouts']),(4,1))
                self.assertEqual((result[5]['decision'],result[5]['latency']),('latency_objective_missed',12))
            finally:
                db.close()
            self.assertTrue(store.replay(path)['verified'])
