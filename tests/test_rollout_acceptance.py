import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from flowcourt import probe, rollout, slo, store

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'fixtures'
SERVICES = {'ingest': 'ingest', 'shape': 'shape', 'archive': 'archive'}


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding='utf-8'))


def seed(db):
    for event in load('stage_probes.json'):
        {'probe': probe, 'slo': slo}[event['subsystem']].run(db, event)


def accept(db, event_id, mode, witnesses=None):
    delegation = {
        'subsystem': 'rollout', 'op': 'accept', 'event_id': event_id,
        'mode': mode, 'batch': 'batch-1', 'services': SERVICES,
        'start': 0, 'stop': 50, 'percent': 75, 'limit': 8}
    if witnesses is not None:
        delegation['witnesses'] = witnesses
    return rollout.run(db, delegation)


WITNESS_4 = {'id': 'w-chain-4', 'batch': 'batch-1',
             'chain': {'ingest': 'i4', 'shape': 's4', 'archive': 'a4'}}


class RolloutAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'rollout.sqlite'
        self.db = store.connect(self.path)
        seed(self.db)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_anonymous_delegation_is_shelved_with_reproducible_paths(self):
        result = accept(self.db, 'anon', 'anonymous')
        self.assertEqual(result['decision'], 'release_shelved')
        self.assertEqual(result['chain_count'], 4)
        # Every chain keeps both forward gaps inside [18,23]; 324 of the
        # 576 unconstrained matchings survive that timing filter.
        self.assertEqual(result['interpretation_count'], 324)
        vectors = {tuple(v['latencies']) for v in result['violating_paths']}
        # The swapped a3/a4 worked example must be reproducible as a violation.
        self.assertIn((3, 3, 12, 21), vectors)
        self.assertTrue(all(v['percentile'] > 8 for v in result['violating_paths']))
        # The same-tail interpretation passes at p75=3, yet cannot save the
        # batch because other full interpretations breach the limit.
        probes = rollout._stage_probes(self.db, SERVICES, 0, 50)
        all_vectors = {tuple(item['latencies'])
                       for item in rollout._enumerate(probes)}
        self.assertIn((3, 3, 3, 30), all_vectors)
        order = store.one(self.db, "SELECT decision FROM rollout_orders WHERE order_id='anon'")
        self.assertEqual(order['decision'], 'release_shelved')

    def test_witnessed_delegation_grants_and_records_the_witness(self):
        result = accept(self.db, 'wit', 'witnessed', [WITNESS_4])
        self.assertEqual(result['decision'], 'release_granted')
        self.assertEqual(result['percentile'], 3)
        self.assertEqual(result['interpretation_count'], 36)
        self.assertEqual(len(result['witnesses']), 1)
        self.assertEqual(result['witnesses'][0]['chain'],
                         {'ingest': 'i4', 'shape': 's4', 'archive': 'a4'})
        row = store.one(
            self.db, "SELECT ingest,shape,archive FROM rollout_witnesses WHERE order_id='wit'")
        self.assertEqual((row['ingest'], row['shape'], row['archive']),
                         ('i4', 's4', 'a4'))

    def test_witness_squatting_on_same_probe_denies_whole_order(self):
        squatter = {'id': 'w-squat', 'batch': 'batch-1',
                    'chain': {'ingest': 'i3', 'shape': 's4', 'archive': 'a3'}}
        result = accept(self.db, 'conflict', 'witnessed', [WITNESS_4, squatter])
        self.assertEqual(result['decision'], 'release_denied')
        self.assertEqual(result['reason'], 'witness_probe_preempted')
        self.assertIsNone(store.one(
            self.db, "SELECT 1 FROM rollout_orders WHERE order_id='conflict'"))
        self.assertEqual(store.one(
            self.db, "SELECT COUNT(*) n FROM rollout_witnesses")['n'], 0)

    def test_witness_with_seventeen_gap_denies_whole_order(self):
        bad = {'id': 'w-gap17', 'batch': 'batch-1',
               'chain': {'ingest': 'i4', 'shape': 's1', 'archive': 'a1'}}
        result = accept(self.db, 'gap', 'witnessed', [bad])
        self.assertEqual(result['decision'], 'release_denied')
        self.assertEqual(result['reason'], 'witness_gap_violation')
        self.assertIsNone(store.one(
            self.db, "SELECT 1 FROM rollout_orders WHERE order_id='gap'"))

    def test_witness_referencing_another_batch_is_rejected(self):
        foreign = dict(WITNESS_4, batch='batch-other')
        result = accept(self.db, 'foreign', 'witnessed', [foreign])
        self.assertEqual(result['reason'], 'witness_batch_mismatch')

    def test_anonymous_delegation_must_not_carry_witnesses(self):
        result = accept(self.db, 'leak', 'anonymous', [WITNESS_4])
        self.assertEqual(result['reason'], 'anonymous_witness_forbidden')

    def test_witnessed_delegation_requires_a_witness(self):
        result = accept(self.db, 'empty', 'witnessed')
        self.assertEqual(result['reason'], 'witness_required')

    def test_grant_retry_returns_original_receipt(self):
        first = accept(self.db, 'wit', 'witnessed', [WITNESS_4])
        second = accept(self.db, 'wit', 'witnessed', [WITNESS_4])
        self.assertEqual(first, second)
        self.assertEqual(store.one(
            self.db, "SELECT COUNT(*) n FROM rollout_witnesses WHERE order_id='wit'")['n'], 1)

    def test_state_survives_a_new_process(self):
        accept(self.db, 'wit', 'witnessed', [WITNESS_4])
        self.db.close()
        code = (
            "import json,sys;"
            "sys.path.insert(0,sys.argv[1]);"
            "from flowcourt import store,rollout;"
            "db=store.connect(sys.argv[2]);"
            "r=rollout.status(db,'wit');"
            "print(json.dumps({'decision':r['decision'],"
            "'witnesses':r['witness_rows']},sort_keys=True));"
            "db.close()")
        out = subprocess.run([sys.executable, '-I', '-c', code, str(ROOT), str(self.path)],
                             cwd=ROOT, capture_output=True, text=True, check=True)
        payload = json.loads(out.stdout.strip())
        self.assertEqual(payload['decision'], 'release_granted')
        self.assertEqual(payload['witnesses'][0]['witness_id'], 'w-chain-4')
        self.db = store.connect(self.path)

    def test_full_database_replays_identically(self):
        accept(self.db, 'anon', 'anonymous')
        accept(self.db, 'wit', 'witnessed', [WITNESS_4])
        self.db.close()
        report = store.replay(self.path)
        self.assertTrue(report['verified'], report)

    def test_no_complete_assignment_blocks_release(self):
        # Remove the only archive probes reachable from one shape so no full
        # allocation of all twelve probes remains possible.
        self.db.execute("DELETE FROM service_probes WHERE service='archive'")
        for pid, at in (('a1', 41), ('a2', 42)):
            self.db.execute(
                "INSERT INTO service_probes VALUES(?,?,?,?,?)",
                (pid, 'archive', at, 1, 'completed'))
        result = accept(self.db, 'partial', 'anonymous')
        self.assertEqual(result['reason'], 'no_complete_assignment')

    def test_more_than_four_probes_per_stage_is_rejected(self):
        self.db.execute(
            "INSERT INTO service_probes VALUES(?,?,?,?,?)",
            ('i5', 'ingest', 5, 1, 'completed'))
        result = accept(self.db, 'fifth', 'anonymous')
        self.assertEqual(result['reason'], 'probe_window_incomplete')

    def test_every_interpretation_pins_each_archive_exactly_once(self):
        # A local per-request partner search could hand the same archive to
        # two chains; the joint whole-batch enumeration must never do that.
        probes = rollout._stage_probes(self.db, SERVICES, 0, 50)
        interpretations = rollout._enumerate(probes)
        archives = sorted(probes['archive'])
        for item in interpretations:
            self.assertEqual(sorted(c['archive'] for c in item['chains']),
                             archives)
            self.assertEqual(len({c['archive'] for c in item['chains']}),
                             len(archives))


if __name__ == '__main__':
    unittest.main()
