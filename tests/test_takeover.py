"""Regression for takeover contracts: purchase, signed evidence, failure walks and retirement."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from flowcourt import capacity, fleet
from flowcourt.store import connect, one, replay

ROOT = Path(__file__).resolve().parents[1]
ROUTES = {'fleet': fleet, 'capacity': capacity}


def run_fixture(database, name, limit=None):
    commands = json.loads((ROOT / 'fixtures' / name).read_text(encoding='utf-8'))
    return [ROUTES[x.get('subsystem', 'capacity')].run(database, x) for x in commands[:limit]]


def walk(evidence):
    """Execute one single-domain failure using only the committed steps.

    Checks the failing seats, that ordering-0 relocations run before any
    ordering-1 takeover and land on a free seat, that takeovers never target a
    dead or still-occupied seat, that survivors without a step stay put, and
    that the final placement is exclusive.  Returns ``(ok, reason)``.
    """
    dead = set(evidence['dead'])
    committed = {c['shard']: c for c in evidence['commitments']}
    state = {step['shard']: step['from'] for step in evidence['steps']}
    dead_shards = {step['shard'] for step in evidence['steps'] if step['from'] in dead}
    if not dead_shards <= set(committed):
        return False, 'uncommitted_failing_shard'
    for shard, commitment in committed.items():
        if shard not in dead_shards and commitment['ordering'] != 0:
            return False, 'unexplained_commitment:%s' % shard
    pending = [step for step in evidence['steps'] if step['kind'] != 'stay']
    phase = 0
    for index, step in enumerate(pending):
        if step['ordering'] < phase:
            return False, 'ordering_violation:%s' % step['shard']
        phase = step['ordering']
        occupied = {seat: shard for shard, seat in state.items()}
        if step['to'] in dead:
            return False, 'takeover_onto_dead_seat:%s' % step['to']
        if step['to'] in occupied and occupied[step['to']] != step['shard']:
            return False, 'seat_double_booked:%s' % step['to']
        if step['kind'] == 'relocate':
            if state[step['shard']] != step['from']:
                return False, 'stale_relocation:%s' % step['shard']
            if any(other['to'] == step['from'] and other['kind'] == 'takeover'
                   for other in pending[:index]):
                return False, 'late_relocation:%s' % step['shard']
        state[step['shard']] = step['to']
    for step in evidence['steps']:
        if step['kind'] == 'stay' and state[step['shard']] != step['from']:
            return False, 'primary_silently_moved:%s' % step['shard']
    final = {seat: shard for shard, seat in state.items()}
    if len(final) != len(state):
        return False, 'seat_double_booked'
    if set(final) & dead:
        return False, 'shard_left_on_dead_seat'
    if set(state) != {step['shard'] for step in evidence['steps']}:
        return False, 'shard_set_changed'
    return True, 'ok'


def assert_evidence(test, result):
    for evidence in result['evidence']:
        ok, reason = walk(evidence)
        test.assertTrue(ok, '%s: %s' % (evidence['failure'], reason))
        final = {step['shard']: step['to'] for step in evidence['steps']}
        test.assertEqual(len(set(final.values())), len(final),
                         'seat reused during %s' % evidence['failure'])
        test.assertFalse({step['to'] for step in evidence['steps']} & set(evidence['dead']),
                         'evidence left a shard on a failing seat')
        order = [step['ordering'] for step in evidence['steps'] if step['kind'] != 'stay']
        if result['mode'] == 'centralized' and set(order) == {0, 1}:
            last_relocation = max(index for index, value in enumerate(order) if value == 0)
            first_takeover = min(index for index, value in enumerate(order) if value == 1)
            test.assertLess(last_relocation, first_takeover)


class TakeoverTest(unittest.TestCase):
    def test_same_sample_yields_two_orders_and_centralized_is_free(self):
        with TemporaryDirectory() as folder:
            path = str(Path(folder) / 'takeover.sqlite')
            database = connect(path)
            results = run_fixture(database, 'capacity_takeover.json')
            database.close()
            self.assertEqual([r['decision'] for r in results[:15]], [
                'seat_provisioned'] * 5 + ['topology_registered'] * 5 +
                ['primary_registered'] * 3 + ['catalog_registered'] * 2)
            self.assertEqual(results[15]['decision'], 'capacity_sampled')
            free, bought = results[16], results[17]
            self.assertEqual((free['mode'], free['add_units'], free['purchases']),
                             ('centralized', 0, []))
            self.assertEqual((bought['mode'], bought['add_units']), ('independent', 1))
            self.assertEqual([p['seat'] for p in bought['purchases']], ['new-x-1'])
            for result in (free, bought):
                self.assertEqual(sorted(e['failure'] for e in result['evidence']), ['A', 'B', 'C'])
                assert_evidence(self, result)
            self.assertTrue(replay(path)['verified'])

    def test_centralized_switch_leaves_z_before_handing_over(self):
        with TemporaryDirectory() as folder:
            path = str(Path(folder) / 'central.sqlite')
            database = connect(path)
            results = run_fixture(database, 'capacity_centralized.json')
            database.close()
            self.assertEqual(results[16]['add_units'], 0)
            self.assertEqual(results[17]['decision'], 'contract_signed')
            self.assertEqual([r['decision'] for r in results[18:21]],
                             ['takeover_executed'] * 3)
            self.assertEqual(results[21]['decision'], 'seat_retired')
            self.assertEqual(results[23]['decision'], 'contract_unfulfillable')
            self.assertEqual(results[23]['add_units'], 0)
            self.assertEqual(results[23]['withdrawn'][0]['contract'], 'contract-centralized')
            self.assertEqual(results[23]['withdrawn'][0]['failures'], ['A', 'B'])
            a = next(e for e in results[16]['evidence'] if e['failure'] == 'A')
            steps = [(s['kind'], s['shard'], s['from'], s['to']) for s in a['steps']
                     if s['kind'] != 'stay']
            self.assertEqual(steps, [
                ('relocate', 'Z', 'b-xz', 'c-z'),
                ('takeover', 'X', 'a-x', 'b-xz'),
                ('takeover', 'Y', 'a-y', 'b-y'),
            ])
            self.assertEqual(a['dead'], ['a-x', 'a-y'])
            self.assertTrue(replay(path)['verified'])

    def test_independent_contract_needs_one_seat_and_withdraws_after_retirement(self):
        with TemporaryDirectory() as folder:
            path = str(Path(folder) / 'independent.sqlite')
            database = connect(path)
            results = run_fixture(database, 'capacity_takeover.json')
            database.close()
            self.assertEqual(results[18]['decision'], 'contract_signed')
            self.assertEqual(results[18]['add_units'], 1)
            self.assertEqual([r['decision'] for r in results[19:22]],
                             ['takeover_executed'] * 3)
            self.assertEqual(results[22]['decision'], 'seat_retired')
            self.assertEqual(results[23]['nodes'], 5)
            self.assertEqual(results[24]['decision'], 'contract_unfulfillable')
            self.assertEqual(results[24]['add_units'], 0)
            self.assertEqual(results[24]['withdrawn'][0]['failures'], ['B'])
            self.assertEqual([c['failure'] for c in
                              results[24]['withdrawn'][0]['commitments']], ['B'])
            self.assertTrue(replay(path)['verified'])

    def test_execute_walks_each_failure_from_the_signed_placement(self):
        with connect(':memory:') as database:
            run_fixture(database, 'capacity_takeover.json', limit=22)
            runs = {row['failure']: row['state'] for row in
                    database.execute('SELECT failure,state FROM takeover_runs').fetchall()}
            self.assertEqual(runs, {'A': 'executed', 'B': 'executed', 'C': 'executed'})
            states = {row['failure']: row['state'] for row in
                      database.execute("SELECT failure,state FROM failure_commitments "
                                       "WHERE contract='contract-independent'").fetchall()}
            self.assertEqual(states, {'A': 'active', 'B': 'active'})
            # An execution receipt is a dry run: it must not silently change
            # the primaries that were in place when the contract was signed.
            final = {row['shard']: row['seat'] for row in
                     database.execute('SELECT shard,seat FROM shard_primaries').fetchall()}
            self.assertEqual(final, {'X': 'a-x', 'Y': 'a-y', 'Z': 'b-xz'})

    def test_independent_contract_never_reuses_one_purchase_for_two_failures(self):
        with connect(':memory:') as database:
            run_fixture(database, 'capacity_takeover.json')
            a = one(database, "SELECT to_seat FROM failure_commitments "
                              "WHERE contract='contract-independent' AND failure='A' AND shard='X'")['to_seat']
            b = one(database, "SELECT to_seat FROM failure_commitments "
                              "WHERE contract='contract-independent' AND failure='B' AND shard='Z'")['to_seat']
            self.assertNotEqual(a, b)
            orders = [(row['seat'], row['shard']) for row in
                      database.execute("SELECT seat,shard FROM capacity_orders "
                                       "WHERE contract='contract-independent'").fetchall()]
            self.assertEqual(orders, [('new-x-1', 'X')])

    def test_retirement_withdraws_only_the_commitments_that_used_the_seat(self):
        with TemporaryDirectory() as folder:
            path = str(Path(folder) / 'withdraw.sqlite')
            database = connect(path)
            results = run_fixture(database, 'capacity_takeover.json')
            contract = one(database, "SELECT state FROM takeover_contracts "
                                     "WHERE id='contract-independent'")
            states = {row['failure']: row['state'] for row in
                      database.execute("SELECT failure,state FROM failure_commitments "
                                       "WHERE contract='contract-independent'").fetchall()}
            order = one(database, "SELECT state FROM capacity_orders "
                                  "WHERE contract='contract-independent'")
            database.close()
            self.assertEqual(results[22]['decision'], 'seat_retired')
            self.assertEqual(contract['state'], 'signed')
            self.assertEqual(states, {'A': 'active', 'B': 'withdrawn'})
            self.assertEqual(order['state'], 'delivered')
            self.assertTrue(replay(path)['verified'])

    def test_execute_refuses_a_partial_commitment_set(self):
        with connect(':memory:') as database:
            run_fixture(database, 'capacity_takeover.json', limit=19)
            baseline = one(database, "SELECT seat FROM takeover_baseline "
                                     "WHERE contract='contract-independent' AND shard='Y'")['seat']
            database.execute("UPDATE failure_commitments SET state='withdrawn' "
                             "WHERE contract='contract-independent' AND failure='A' AND shard='Y'")
            self.assertEqual(baseline, 'a-y')
            result = capacity.run(database, {
                'op': 'execute', 'event_id': 'partial', 'id': 'partial',
                'contract': 'contract-independent', 'failure': 'A', 'at': 4})
            self.assertEqual(result['decision'], 'contract_unfulfillable')
            self.assertEqual(result['missing'], ['Y'])
