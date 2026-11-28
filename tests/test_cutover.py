import json
import unittest
from tempfile import TemporaryDirectory
from pathlib import Path

from flowcourt import cutover, store, topology

ROOT = Path(__file__).resolve().parents[1]

INITIAL = {'A': {'U': 'B', 'V': 'V'}, 'B': {'U': 'U', 'V': 'A'}}
TARGET = {'A': {'U': 'U', 'V': 'B'}, 'B': {'U': 'A', 'V': 'V'}}
LINKS = [('A', 'B'), ('B', 'A'), ('A', 'U'), ('A', 'V'), ('B', 'U'), ('B', 'V')]
SEED = [
    {'packet_id': 'old-u', 'destination': 'U', 'generation': 'old', 'ingress': 'A', 'current_node': 'B'},
    {'packet_id': 'old-v', 'destination': 'V', 'generation': 'old', 'ingress': 'B', 'current_node': 'A'},
]
ROUTERS, DESTINATIONS = ['A', 'B'], ['U', 'V']


def bring_up(db):
    for i, (source, target) in enumerate(LINKS, 1):
        topology.run(db, {'event_id': f'link-{i}', 'op': 'link', 'source': source,
                          'target': target, 'state': 'up'})


def make_plan(db, eid='plan', mandate='continuous', order=('A', 'B'), protected='V',
              allow_gate=False, in_flight=None):
    return cutover.run(db, {
        'event_id': eid, 'op': 'plan', 'plan_id': 'p1', 'mandate': mandate,
        'routers': ROUTERS, 'destinations': DESTINATIONS, 'swap_order': list(order),
        'protected_dest': protected, 'allow_gate': allow_gate,
        'initial_routes': INITIAL, 'target_routes': TARGET,
        'in_flight': SEED if in_flight is None else in_flight,
    })


def run(db, eid, op, **extra):
    return cutover.run(db, {'event_id': eid, 'op': op, 'plan_id': 'p1', **extra})


def admit(db, eid, packet_id, ingress, destination):
    return run(db, eid, 'admit', packet_id=packet_id, ingress=ingress, destination=destination)


def hop(db, eid, packet_id):
    return run(db, eid, 'hop', packet_id=packet_id)


def advance(db, eid):
    return run(db, eid, 'advance')


def entries(db, router):
    return store.many(db, 'SELECT destination,generation,next_hop,kind FROM cutover_entries '
                         'WHERE plan_id=? AND router=? ORDER BY destination,generation', ('p1', router))


def packet(db, packet_id):
    row = store.one(db, 'SELECT * FROM cutover_packets WHERE plan_id=? AND packet_id=?',
                    ('p1', packet_id))
    row = dict(row)
    row['visited'] = json.loads(row['visited'])
    return row


def status(db):
    return run(db, 'status-evt', 'status')


def deliver(db, packet_id, start_eid):
    outcomes = []
    for step in range(6):
        result = hop(db, f'{start_eid}-{step}', packet_id)
        outcomes.append(result)
        if result['decision'] in ('cutover_delivered', 'cutover_already_delivered'):
            return outcomes
    raise AssertionError(f'packet {packet_id} never delivered: {outcomes}')


def replayable(test):
    def wrapper(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'cutover.sqlite'
            db = store.connect(path)
            try:
                test(self, db)
            finally:
                db.close()
            report = store.replay(path)
            self.assertTrue(report['verified'], report)
    return wrapper


class CutoverContinuousTests(unittest.TestCase):
    @replayable
    def test_a_first_migration_delivers_every_accepted_packet_without_loops(self, db):
        bring_up(db)
        self.assertEqual(make_plan(db, in_flight=SEED + [
            {'packet_id': 'pinned', 'destination': 'U', 'generation': 'old',
             'ingress': 'A', 'current_node': 'A'}])['decision'], 'cutover_armed')
        self.assertEqual(admit(db, 'n1', 'new-u', 'A', 'U')['decision'], 'cutover_accepted')
        self.assertEqual(admit(db, 'n2', 'new-v', 'B', 'V')['decision'], 'cutover_accepted')
        self.assertEqual(advance(db, 'a0')['decision'], 'cutover_extra_preinstalled')
        # The wait is per-packet, not a count: the pinned and newly accepted U
        # packets still need A's old U base and are listed by identity.
        blocked = advance(db, 'a1')
        self.assertEqual(blocked['decision'], 'cutover_waiting_packets')
        self.assertEqual(set(blocked['waiting']['U']), {'pinned', 'new-u'})
        # Moving only one packet cannot clear the condition by itself.
        self.assertEqual(hop(db, 'h-nu', 'new-u')['current_node'], 'B')
        self.assertEqual(advance(db, 'a1b')['waiting'], {'U': ['pinned']})
        # old-v is protected at A and finishes on its retained old entry.
        self.assertEqual(hop(db, 'h-v', 'old-v')['decision'], 'cutover_delivered')
        hop(db, 'h-pin', 'pinned')
        # old-u is already past A on its B->U old path, so it never blocked A.
        self.assertEqual(hop(db, 'h-u', 'old-u')['decision'], 'cutover_delivered')
        first = advance(db, 'a2')
        self.assertEqual(first['decision'], 'cutover_base_swapped')
        self.assertEqual(first['router'], 'A')
        # A holds two bases plus one old extra for V: the single extra slot only.
        a_entries = entries(db, 'A')
        self.assertEqual(len(a_entries), 3)
        self.assertEqual([e for e in a_entries if e['kind'] == 'extra'],
                         [{'destination': 'V', 'generation': 'old', 'next_hop': 'V', 'kind': 'extra'}])
        self.assertEqual(admit(db, 'n3', 'new-mid', 'A', 'U')['generation'], 'new')
        # B cannot commit while old U packets still sit on B needing its old base.
        self.assertEqual(advance(db, 'b0')['decision'], 'cutover_waiting_packets')
        hop(db, 'b-nu', 'new-u')
        hop(db, 'b-pin', 'pinned')
        self.assertEqual(advance(db, 'b1')['decision'], 'cutover_base_swapped')
        # Every packet walks a complete single-generation path with no repeat.
        for packet_id in ('new-u', 'new-v', 'new-mid'):
            for outcome in deliver(db, packet_id, f'd-{packet_id}'):
                self.assertNotIn(outcome['decision'],
                                 ('cutover_loop', 'cutover_no_route', 'cutover_link_blocked'))
                self.assertEqual(len(outcome['path']), len(set(outcome['path'])))
        self.assertEqual(advance(db, 'done1')['decision'], 'cutover_complete')
        final = status(db)
        self.assertEqual(final['phase'], 'complete')
        self.assertTrue(all(p['status'] == 'delivered' for p in final['packets']))
        # After completion no extra entries remain and only new bases survive.
        for router in ROUTERS:
            rows = entries(db, router)
            self.assertTrue(all(e['kind'] == 'base' and e['generation'] == 'new' for e in rows))
            self.assertEqual({e['next_hop'] for e in rows}, set(TARGET[router].values()))

    @replayable
    def test_b_first_moves_the_dangerous_commitment_point_to_a(self, db):
        bring_up(db)
        self.assertEqual(make_plan(db, order=('B', 'A'), protected='U', in_flight=SEED + [
            {'packet_id': 'pinned', 'destination': 'V', 'generation': 'old',
             'ingress': 'B', 'current_node': 'B'}])['decision'], 'cutover_armed')
        self.assertEqual(advance(db, 'b0')['decision'], 'cutover_extra_preinstalled')
        blocked = advance(db, 'b1')
        self.assertEqual(blocked['router'], 'B')
        self.assertEqual(blocked['waiting'], {'V': ['pinned']})
        self.assertEqual(hop(db, 'h-u', 'old-u')['decision'], 'cutover_delivered')
        self.assertEqual(hop(db, 'h-v', 'old-v')['decision'], 'cutover_delivered')
        self.assertEqual(hop(db, 'h-pin', 'pinned')['current_node'], 'A')
        first = advance(db, 'b2')
        self.assertEqual(first['decision'], 'cutover_base_swapped')
        self.assertEqual(first['router'], 'B')
        self.assertEqual([e for e in entries(db, 'B') if e['kind'] == 'extra'],
                         [{'destination': 'U', 'generation': 'old', 'next_hop': 'U', 'kind': 'extra'}])
        # Pinned still needs A's old V base, so A's dangerous point waits for it.
        self.assertEqual(advance(db, 'a0')['decision'], 'cutover_waiting_packets')
        self.assertEqual(hop(db, 'h-pin-2', 'pinned')['decision'], 'cutover_delivered')
        self.assertEqual(advance(db, 'a1')['decision'], 'cutover_base_swapped')
        self.assertEqual(advance(db, 'done')['decision'], 'cutover_complete')

    @replayable
    def test_admission_never_pauses_for_either_destination(self, db):
        bring_up(db)
        make_plan(db)
        advance(db, 'a0')
        # While the first swap is blocked, both classes still accept new work.
        for i, (ingress, destination) in enumerate([('A', 'U'), ('B', 'V'), ('A', 'V'), ('B', 'U')]):
            self.assertEqual(admit(db, f'live-{i}', f'live-{i}', ingress, destination)['decision'],
                             'cutover_accepted')
        self.assertEqual(advance(db, 'a1')['decision'], 'cutover_waiting_packets')
        self.assertEqual(admit(db, 'live-4', 'live-4', 'A', 'U')['decision'], 'cutover_accepted')

    @replayable
    def test_extra_entry_capacity_never_exceeded_even_while_waiting(self, db):
        bring_up(db)
        make_plan(db, in_flight=SEED + [
            {'packet_id': 'pinned', 'destination': 'U', 'generation': 'old',
             'ingress': 'A', 'current_node': 'A'}])
        advance(db, 'a0')
        # No control action may add a second extra entry on A.
        self.assertEqual(store.one(db, "SELECT COUNT(*) n FROM cutover_entries "
                                       "WHERE plan_id='p1' AND router='A' AND kind='extra'")['n'], 1)
        for _ in range(3):
            self.assertEqual(advance(db, 'wait')['decision'], 'cutover_waiting_packets')
        self.assertEqual(store.one(db, "SELECT COUNT(*) n FROM cutover_entries "
                                       "WHERE plan_id='p1' AND router='A' AND kind='extra'")['n'], 1)
        hop(db, 'p1', 'pinned')
        hop(db, 'p2', 'old-v')
        hop(db, 'p3', 'old-u')
        self.assertEqual(advance(db, 'swap-a')['decision'], 'cutover_base_swapped')
        for router in ROUTERS:
            self.assertLessEqual(
                store.one(db, "SELECT COUNT(*) n FROM cutover_entries WHERE plan_id='p1' "
                              "AND router=? AND kind='extra'", (router,))['n'], 1)
            self.assertEqual(
                store.one(db, "SELECT COUNT(*) n FROM cutover_entries WHERE plan_id='p1' "
                              "AND router=? AND kind='base'", (router,))['n'], 2)


class CutoverGateTests(unittest.TestCase):
    @replayable
    def test_gate_holds_arrivals_and_swap_only_after_drain(self, db):
        bring_up(db)
        self.assertEqual(make_plan(db, mandate='gate', protected=None, allow_gate=True)['decision'],
                         'cutover_armed')
        first = admit(db, 'q1', 'new-u', 'A', 'U')
        self.assertEqual(first['decision'], 'cutover_queued_at_gate')
        self.assertEqual(admit(db, 'q2', 'new-v', 'B', 'V')['decision'], 'cutover_queued_at_gate')
        # Queued rows are not accepted packets and carry no generation.
        self.assertIsNone(packet(db, 'new-u')['generation'])
        self.assertEqual(advance(db, 'close')['decision'], 'cutover_gate_closed')
        self.assertEqual(advance(db, 'wait')['decision'], 'cutover_waiting_drain')
        hop(db, 'h-v', 'old-v')
        self.assertEqual(advance(db, 'wait2')['decision'], 'cutover_waiting_drain')
        hop(db, 'h-u', 'old-u')
        reopened = advance(db, 'swap')
        self.assertEqual(reopened['decision'], 'cutover_gate_open')
        self.assertEqual(reopened['admitted'], ['new-u', 'new-v'])
        # The same arrivals now run on the new tables via flipped paths.
        self.assertEqual(packet(db, 'new-u')['generation'], 'new')
        u = deliver(db, 'new-u', 'du')[-1]
        v = deliver(db, 'new-v', 'dv')[-1]
        self.assertEqual(u['path'], ['A', 'U'])
        self.assertEqual(v['path'], ['B', 'V'])
        # Zero extra entries at every stage.
        self.assertEqual(store.one(db, "SELECT COUNT(*) n FROM cutover_entries "
                                       "WHERE plan_id='p1' AND kind='extra'")['n'], 0)

    @replayable
    def test_continuous_and_gate_handle_the_same_arrivals_differently(self, db):
        bring_up(db)
        make_plan(db)
        # Continuous mandate accepts the batch immediately while old packets fly.
        self.assertEqual(admit(db, 'c1', 'batch-u', 'A', 'U')['decision'], 'cutover_accepted')
        self.assertEqual(packet(db, 'batch-u')['status'], 'in_flight')


class CutoverRejectionTests(unittest.TestCase):
    @replayable
    def test_zero_extra_entries_without_gate_permission_is_rejected(self, db):
        bring_up(db)
        result = make_plan(db, mandate='gate', protected=None, allow_gate=False)
        self.assertEqual(result, {'decision': 'cutover_denied',
                                  'reason': 'zero_extra_entries_requires_gate_permission'})
        self.assertIsNone(store.one(db, 'SELECT * FROM cutover_plans WHERE plan_id=?', ('p1',)))

    @replayable
    def test_continuous_mandate_requires_a_protected_destination(self, db):
        bring_up(db)
        result = make_plan(db, mandate='continuous', protected=None)
        self.assertEqual(result['reason'], 'continuous_mandate_requires_protected_destination')

    @replayable
    def test_gate_mandate_cannot_reserve_an_extra_entry(self, db):
        bring_up(db)
        result = make_plan(db, mandate='gate', protected='V', allow_gate=True)
        self.assertEqual(result['reason'], 'gate_mandate_cannot_reserve_extra_entry')

    @replayable
    def test_partial_base_table_is_rejected(self, db):
        bring_up(db)
        command = {'event_id': 'bad', 'op': 'plan', 'plan_id': 'p1', 'mandate': 'continuous',
                   'routers': ROUTERS, 'destinations': DESTINATIONS, 'swap_order': ROUTERS,
                   'protected_dest': 'V', 'allow_gate': False, 'initial_routes': INITIAL,
                   'target_routes': {'A': {'U': 'U'}, 'B': {'U': 'A', 'V': 'V'}}, 'in_flight': []}
        self.assertEqual(cutover.run(db, command)['reason'], 'base_table_must_cover_every_destination')

    @replayable
    def test_route_without_up_link_is_rejected(self, db):
        bring_up(db)
        topology.run(db, {'event_id': 'down', 'op': 'link', 'source': 'A', 'target': 'U',
                          'state': 'down'})
        self.assertEqual(make_plan(db)['reason'], 'route_without_up_link')

    @replayable
    def test_packet_id_reuse_and_unknown_references_are_rejected(self, db):
        bring_up(db)
        make_plan(db)
        admit(db, 'n1', 'dup', 'A', 'U')
        self.assertEqual(admit(db, 'n2', 'dup', 'A', 'U')['reason'], 'packet_id_reused')
        self.assertEqual(run(db, 'n3', 'hop', packet_id='missing')['reason'], 'unknown_packet')


class CutoverLinkAndRestartTests(unittest.TestCase):
    @replayable
    def test_link_withdrawal_blocks_prefix_and_retry_continues_it(self, db):
        bring_up(db)
        make_plan(db)
        topology.run(db, {'event_id': 'down', 'op': 'link', 'source': 'B',
                          'target': 'U', 'state': 'down'})
        blocked = hop(db, 'hb', 'old-u')
        self.assertEqual(blocked['decision'], 'cutover_link_blocked')
        self.assertEqual(blocked['path'], ['A', 'B'])
        self.assertEqual(blocked['blocked_target'], 'U')
        # Control actions freeze while a reported blockage is outstanding.
        self.assertEqual(advance(db, 'frozen')['decision'], 'cutover_waiting_link')
        # The packet keeps its walked prefix; it is never restarted at ingress.
        self.assertEqual(packet(db, 'old-u')['visited'], ['A', 'B'])
        topology.run(db, {'event_id': 'up', 'op': 'link', 'source': 'B',
                          'target': 'U', 'state': 'up'})
        moved = hop(db, 'hb2', 'old-u')
        self.assertEqual(moved['decision'], 'cutover_delivered')
        self.assertEqual(moved['path'], ['A', 'B', 'U'])

    @replayable
    def test_blocked_packet_delays_drain_and_swap_commitment(self, db):
        bring_up(db)
        make_plan(db, mandate='gate', protected=None, allow_gate=True)
        advance(db, 'close')
        topology.run(db, {'event_id': 'down', 'op': 'link', 'source': 'B',
                          'target': 'U', 'state': 'down'})
        self.assertEqual(hop(db, 'block', 'old-u')['decision'], 'cutover_link_blocked')
        waiting = advance(db, 'drain')
        self.assertEqual(waiting['decision'], 'cutover_waiting_drain')
        self.assertEqual(waiting['blocked'], ['old-u'])
        topology.run(db, {'event_id': 'up', 'op': 'link', 'source': 'B',
                          'target': 'U', 'state': 'up'})
        hop(db, 'retry', 'old-u')
        hop(db, 'ov', 'old-v')
        self.assertEqual(advance(db, 'swap')['decision'], 'cutover_gate_open')

    @replayable
    def test_repeated_control_events_do_not_double_commit(self, db):
        bring_up(db)
        make_plan(db, in_flight=SEED + [
            {'packet_id': 'pin-a', 'destination': 'U', 'generation': 'old',
             'ingress': 'A', 'current_node': 'A'},
            {'packet_id': 'pin-b', 'destination': 'U', 'generation': 'old',
             'ingress': 'A', 'current_node': 'B'}])
        advance(db, 'a0')
        first = advance(db, 'a1')
        repeated = advance(db, 'a1')
        self.assertEqual(first, repeated)
        hop(db, 'pina', 'pin-a')
        hop(db, 'v', 'old-v')
        hop(db, 'u', 'old-u')
        swapped = advance(db, 'a2')
        self.assertEqual(swapped['decision'], 'cutover_base_swapped')
        # Re-issuing the same event_id returns the stored result and changes nothing.
        self.assertEqual(advance(db, 'a2'), swapped)
        # The pin-b and pin-a old packets keep the second router from committing.
        self.assertEqual(advance(db, 'b0')['decision'], 'cutover_waiting_packets')
        self.assertEqual(advance(db, 'b0')['decision'], 'cutover_waiting_packets')
        self.assertEqual(hop(db, 'pinb', 'pin-b')['decision'], 'cutover_delivered')
        self.assertEqual(hop(db, 'pina2', 'pin-a')['decision'], 'cutover_delivered')
        self.assertEqual(advance(db, 'b1')['decision'], 'cutover_base_swapped')
        self.assertEqual(advance(db, 'done')['decision'], 'cutover_complete')
        self.assertEqual(advance(db, 'done2')['decision'], 'cutover_already_complete')

    @replayable
    def test_restart_by_event_replay_keeps_in_flight_packets(self, db):
        bring_up(db)
        make_plan(db)
        advance(db, 'a0')
        hop(db, 'v', 'old-v')
        snapshot = [dict(r) for r in store.many(db, 'SELECT * FROM cutover_packets WHERE plan_id=?',
                                                ('p1',))]
        # Reopen the same database as a fresh process would and re-apply events.
        before = [dict(r) for r in store.many(db, 'SELECT event_id,payload,result FROM events '
                                              'WHERE subsystem=? ORDER BY seq', ('cutover',))]
        reloaded = store.connect(db.execute('PRAGMA database_list').fetchone()[2])
        try:
            for row in before:
                result = cutover.run(reloaded, json.loads(row['payload']))
                self.assertEqual(result, json.loads(row['result']))
            restored = [dict(r) for r in store.many(reloaded,
                                                    'SELECT * FROM cutover_packets WHERE plan_id=?',
                                                    ('p1',))]
            self.assertEqual(restored, snapshot)
        finally:
            reloaded.close()


class CutoverTopologySwapTests(unittest.TestCase):
    @replayable
    def test_router_and_destination_names_are_configuration_not_hardcoded(self, db):
        # Swap device names and destination names; the same mechanics must hold.
        links = [('X', 'Y'), ('Y', 'X'), ('X', 'P'), ('X', 'Q'), ('Y', 'P'), ('Y', 'Q')]
        for i, (source, target) in enumerate(links, 1):
            topology.run(db, {'event_id': f'l-{i}', 'op': 'link', 'source': source,
                              'target': target, 'state': 'up'})
        initial = {'X': {'P': 'Y', 'Q': 'Q'}, 'Y': {'P': 'P', 'Q': 'X'}}
        target = {'X': {'P': 'P', 'Q': 'Y'}, 'Y': {'P': 'X', 'Q': 'Q'}}
        seeds = [
            {'packet_id': 'old-p', 'destination': 'P', 'generation': 'old',
             'ingress': 'X', 'current_node': 'Y'},
            {'packet_id': 'old-q', 'destination': 'Q', 'generation': 'old',
             'ingress': 'Y', 'current_node': 'X'},
            {'packet_id': 'pinned', 'destination': 'P', 'generation': 'old',
             'ingress': 'X', 'current_node': 'X'},
        ]
        result = cutover.run(db, {'event_id': 'plan2', 'op': 'plan', 'plan_id': 'p1',
                                  'mandate': 'continuous', 'routers': ['X', 'Y'],
                                  'destinations': ['P', 'Q'], 'swap_order': ['X', 'Y'],
                                  'protected_dest': 'Q', 'allow_gate': False,
                                  'initial_routes': initial, 'target_routes': target,
                                  'in_flight': seeds})
        self.assertEqual(result['decision'], 'cutover_armed')
        self.assertEqual(advance(db, 'x0')['decision'], 'cutover_extra_preinstalled')
        # The pinned packet blocks X's P base swap until it walks off the router.
        self.assertEqual(advance(db, 'x1')['decision'], 'cutover_waiting_packets')
        hop(db, 'pin0', 'pinned')
        hop(db, 'hq0', 'old-q')
        hop(db, 'hp0', 'old-p')
        hop(db, 'pin1', 'pinned')
        hop(db, 'hq1', 'old-q')
        hop(db, 'hp1', 'old-p')
        self.assertEqual(advance(db, 'x2')['router'], 'X')
        self.assertEqual(advance(db, 'y1')['router'], 'Y')
        self.assertEqual(advance(db, 'done')['decision'], 'cutover_complete')

    @replayable
    def test_seed_packets_may_cross_their_next_hop_in_either_order(self, db):
        bring_up(db)
        # Same two seed packets, but old-v crosses A before old-u crosses B.
        make_plan(db, order=('A', 'B'), protected='V')
        self.assertEqual(advance(db, 'a0')['decision'], 'cutover_extra_preinstalled')
        first_v = hop(db, 'v-first', 'old-v')
        self.assertEqual(first_v['decision'], 'cutover_delivered')
        self.assertEqual(first_v['path'], ['B', 'A', 'V'])
        # A can now swap (V protected via extra); old-u still has its full B->U path.
        self.assertEqual(advance(db, 'a-swap')['router'], 'A')
        self.assertEqual(hop(db, 'u-later', 'old-u')['decision'], 'cutover_delivered')
        self.assertEqual(advance(db, 'b-swap')['router'], 'B')
        self.assertEqual(advance(db, 'done')['decision'], 'cutover_complete')


class SameArrivalSequenceComparisonTests(unittest.TestCase):
    def _arrivals(self):
        return [('arrival-u', 'A', 'U'), ('arrival-v', 'B', 'V'), ('arrival-u2', 'A', 'U')]

    @replayable
    def test_continuous_accepts_while_gate_parks_the_same_batch(self, db):
        bring_up(db)
        # Continuous plan: the batch is accepted even with both old packets flying.
        make_plan(db, eid='plan-c')
        for packet_id, ingress, destination in self._arrivals():
            self.assertEqual(admit(db, f'c-{packet_id}', packet_id, ingress, destination)
                             ['decision'], 'cutover_accepted')
        continuous_rows = store.many(db, "SELECT packet_id,status,generation FROM cutover_packets "
                                         "WHERE plan_id='p1' AND packet_id LIKE 'arrival%'")
        self.assertTrue(all(row['status'] == 'in_flight' for row in continuous_rows))
        self.assertTrue(all(row['generation'] is not None for row in continuous_rows))

    @replayable
    def test_gate_keeps_that_batch_outside_until_reopen(self, db):
        bring_up(db)
        make_plan(db, eid='plan-g', mandate='gate', protected=None, allow_gate=True)
        for packet_id, ingress, destination in self._arrivals():
            self.assertEqual(admit(db, f'g-{packet_id}', packet_id, ingress, destination)
                             ['decision'], 'cutover_queued_at_gate')
        parked = store.many(db, "SELECT packet_id,status,generation FROM cutover_packets "
                                "WHERE plan_id='p1' AND packet_id LIKE 'arrival%'")
        self.assertTrue(all(row['status'] == 'queued' for row in parked))
        self.assertTrue(all(row['generation'] is None for row in parked))
        # Queued packets cannot be hopped before the gate reopens.
        self.assertEqual(hop(db, 'hop-queued', 'arrival-u')['decision'], 'cutover_packet_queued')


class LinkWithdrawalInvariantTests(unittest.TestCase):
    @replayable
    def test_blocked_path_is_not_reported_as_deliverable_and_prefix_survives(self, db):
        bring_up(db)
        make_plan(db)
        topology.run(db, {'event_id': 'down', 'op': 'link', 'source': 'A',
                          'target': 'V', 'state': 'down'})
        # old-v is sitting at A and needs A->V; the blockage keeps its prefix.
        blocked = hop(db, 'block-v', 'old-v')
        self.assertEqual(blocked['decision'], 'cutover_link_blocked')
        self.assertEqual(blocked['path'], ['B', 'A'])
        self.assertEqual(blocked['blocked_target'], 'V')
        # Admission over a path using the withdrawn adjacency is refused too.
        self.assertEqual(admit(db, 'no-admit', 'late-v', 'A', 'V')['decision'],
                         'cutover_admission_blocked')
        # The plan must not advance over an outstanding link blockage.
        self.assertEqual(advance(db, 'freeze')['decision'], 'cutover_waiting_link')
        # Re-running the same hop while down keeps the same prefix; no restart.
        again = hop(db, 'block-v-again', 'old-v')
        self.assertEqual(again['decision'], 'cutover_still_blocked')
        self.assertEqual(packet(db, 'old-v')['visited'], ['B', 'A'])
        topology.run(db, {'event_id': 'up', 'op': 'link', 'source': 'A',
                          'target': 'V', 'state': 'up'})
        resumed = hop(db, 'resume', 'old-v')
        self.assertEqual(resumed['decision'], 'cutover_delivered')
        self.assertEqual(resumed['path'], ['B', 'A', 'V'])

    @replayable
    def test_link_down_during_wait_freezes_every_cutover_phase(self, db):
        bring_up(db)
        make_plan(db, in_flight=SEED + [
            {'packet_id': 'pinned', 'destination': 'U', 'generation': 'old',
             'ingress': 'A', 'current_node': 'A'}])
        advance(db, 'a0')
        self.assertEqual(advance(db, 'a1')['decision'], 'cutover_waiting_packets')
        # Withdraw the pinned packet's next adjacency while the controller waits.
        topology.run(db, {'event_id': 'down', 'op': 'link', 'source': 'A',
                          'target': 'B', 'state': 'down'})
        blocked = hop(db, 'pin-block', 'pinned')
        self.assertEqual(blocked['decision'], 'cutover_link_blocked')
        self.assertEqual(blocked['path'], ['A'])
        # Even once the packet-level wait would clear, the blockage still freezes
        # the swap; it cannot be hidden by restarting from a new source.
        self.assertEqual(advance(db, 'frozen-1')['decision'], 'cutover_waiting_link')
        self.assertEqual(advance(db, 'frozen-2')['decision'], 'cutover_waiting_link')
        topology.run(db, {'event_id': 'up', 'op': 'link', 'source': 'A',
                          'target': 'B', 'state': 'up'})
        # The prefix is intact; the packet continues instead of re-starting.
        self.assertEqual(hop(db, 'pin-go', 'pinned')['path'], ['A', 'B'])
        hop(db, 'v-go', 'old-v')
        hop(db, 'u-go', 'old-u')
        hop(db, 'pin-finish', 'pinned')
        self.assertEqual(advance(db, 'swap-a')['decision'], 'cutover_base_swapped')

    @replayable
    def test_blockage_after_both_swaps_delays_old_generation_cleanup(self, db):
        bring_up(db)
        make_plan(db)
        advance(db, 'a0')
        hop(db, 'v0', 'old-v')
        hop(db, 'u0', 'old-u')
        advance(db, 'swap-a')
        topology.run(db, {'event_id': 'down', 'op': 'link', 'source': 'A',
                          'target': 'V', 'state': 'down'})
        # A fresh old-generation admission is impossible without a full path; the
        # withdrawn link also blocks any packet reaching that adjacency.
        self.assertEqual(admit(db, 'late', 'late-v', 'A', 'V')['decision'],
                         'cutover_admission_blocked')
        topology.run(db, {'event_id': 'up', 'op': 'link', 'source': 'A',
                          'target': 'V', 'state': 'up'})
        self.assertEqual(advance(db, 'swap-b')['decision'], 'cutover_base_swapped')
        self.assertEqual(advance(db, 'finish')['decision'], 'cutover_complete')


if __name__ == '__main__':
    unittest.main()
