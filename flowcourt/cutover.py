"""Executable cutover plans for replacing next-hop tables while packets fly.

A cutover works on generation-tagged forwarding entries instead of replacing a
whole table blindly.  Each router keeps one *base* entry per destination (the
atomic whole-table replacement unit) plus at most one *extra* entry, which may
hold a second generation for a single protected destination only.

Two mandates are supported:

* ``continuous``: one extra entry per router, ingress never closes.  New
  packets are admitted on whichever generation currently has a complete path;
  the controller must wait on per-packet in-flight positions before each base
  swap, so every accepted packet keeps either its full old or its full new path.
* ``gate``: zero extra entries.  The ingress is closed while old packets drain,
  base tables are swapped during the quiet window, and queued arrivals only
  become accepted packets once the gate reopens.

Synthetic packets move one hop at a time through ``hop``; an atomic ``trace``
never represents a packet that crosses a table change.  All state changes go
through ``store.act``, so replaying the same event after a restart neither
recommits a control action nor loses an in-flight packet.
"""
import json

from .store import act, many, one
from . import forward

OLD, NEW = 'old', 'new'
BASE, EXTRA = 'base', 'extra'
IN_FLIGHT, DELIVERED, BLOCKED = 'in_flight', 'delivered', 'blocked'
MANDATES = ('continuous', 'gate')


def _denied(reason):
    return {'decision': 'cutover_denied', 'reason': reason}


def _names(values):
    return isinstance(values, list) and values and all(
        isinstance(v, str) and v for v in values) and len(set(values)) == len(values)


def _route_maps(command):
    initial, target = command.get('initial_routes'), command.get('target_routes')
    if not isinstance(initial, dict) or not isinstance(target, dict):
        return None
    if set(initial) != set(target) or not initial:
        return None
    for table in (initial, target):
        for router, routes in table.items():
            if not isinstance(router, str) or not router or not isinstance(routes, dict) or not routes:
                return None
            for destination, next_hop in routes.items():
                if not isinstance(destination, str) or not destination or not isinstance(next_hop, str) \
                        or not next_hop or next_hop == router:
                    return None
    return initial, target


def _plan(db, plan_id):
    row = one(db, 'SELECT * FROM cutover_plans WHERE plan_id=?', (plan_id,))
    if not row:
        return None
    plan = dict(row)
    for key in ('routers', 'destinations', 'swap_order', 'initial_routes', 'target_routes'):
        plan[key] = json.loads(plan[key])
    return plan


def _entry(db, plan_id, router, destination, generation):
    return one(db, 'SELECT * FROM cutover_entries WHERE plan_id=? AND router=? '
                   'AND destination=? AND generation=?', (plan_id, router, destination, generation))


def _extra_count(db, plan_id, router):
    return one(db, "SELECT COUNT(*) n FROM cutover_entries WHERE plan_id=? AND router=? AND kind='extra'",
               (plan_id, router))['n']


def _base_count(db, plan_id, router):
    return one(db, "SELECT COUNT(*) n FROM cutover_entries WHERE plan_id=? AND router=? AND kind='base'",
               (plan_id, router))['n']


def _packets(db, plan_id, status=None):
    sql = 'SELECT * FROM cutover_packets WHERE plan_id=?'
    args = [plan_id]
    if status is not None:
        sql += ' AND status=?'
        args.append(status)
    rows = many(db, sql, tuple(args))
    for row in rows:
        row['visited'] = json.loads(row['visited'])
    return rows


def _load_packet(db, plan_id, packet_id):
    row = one(db, 'SELECT * FROM cutover_packets WHERE plan_id=? AND packet_id=?', (plan_id, packet_id))
    if row:
        row['visited'] = json.loads(row['visited'])
    return row


def _save_packet(db, packet):
    db.execute('UPDATE cutover_packets SET current_node=?,status=?,visited=?,blocked_target=? '
               'WHERE plan_id=? AND packet_id=?',
               (packet['current_node'], packet['status'], json.dumps(packet['visited']),
                packet['blocked_target'], packet['plan_id'], packet['packet_id']))


def _complete_path(db, plan_id, router, destination, generation, seen=None):
    """Follow generation-tagged entries from ``router``; return nodes or None."""
    seen = seen if seen is not None else set()
    node = router
    path = []
    while node != destination:
        if node in seen:
            return None
        seen.add(node)
        entry = _entry(db, plan_id, node, destination, generation)
        if not entry:
            return None
        if forward.link_state(db, node, entry['next_hop']) != 'up':
            return None
        path.append(node)
        node = entry['next_hop']
    path.append(destination)
    return path


def _plan_summary(db, plan):
    return {
        'plan_id': plan['plan_id'],
        'mandate': plan['mandate'],
        'phase': plan['phase'],
        'swap_order': plan['swap_order'],
        'protected_dest': plan['protected_dest'],
        'gate_state': json.loads(plan['gate_state']),
        'entries': many(db, 'SELECT router,destination,generation,next_hop,kind FROM cutover_entries '
                            'WHERE plan_id=? ORDER BY router,destination,generation', (plan['plan_id'],)),
        'packets': many(db, 'SELECT packet_id,destination,generation,ingress,current_node,status,'
                            'visited,blocked_target,queue_order FROM cutover_packets '
                            'WHERE plan_id=? ORDER BY COALESCE(queue_order,0),packet_id', (plan['plan_id'],)),
    }


def plan(db, command):
    plan_id = command.get('plan_id')
    if not isinstance(plan_id, str) or not plan_id or _plan(db, plan_id):
        return _denied('plan_id_invalid_or_reused')
    mandate = command.get('mandate')
    if mandate not in MANDATES:
        return _denied('unknown_mandate')
    routers, destinations = command.get('routers'), command.get('destinations')
    if not _names(routers) or not _names(destinations) or set(routers) & set(destinations):
        return _denied('router_or_destination_invalid')
    swap_order = command.get('swap_order')
    if not _names(swap_order) or set(swap_order) != set(routers):
        return _denied('swap_order_invalid')
    maps = _route_maps(command)
    if not maps:
        return _denied('route_maps_invalid')
    initial, target = maps
    if set(initial) != set(routers) or any(set(routes) != set(destinations) for routes in initial.values()):
        return _denied('base_table_must_cover_every_destination')
    if set(target) != set(routers) or any(set(routes) != set(destinations) for routes in target.values()):
        return _denied('base_table_must_cover_every_destination')
    # Every configured adjacency must currently exist as an up link.
    for table in (initial, target):
        for router, routes in table.items():
            for next_hop in routes.values():
                if forward.link_state(db, router, next_hop) != 'up':
                    return _denied('route_without_up_link')
    protected = command.get('protected_dest')
    if mandate == 'continuous':
        if protected not in destinations:
            return _denied('continuous_mandate_requires_protected_destination')
    else:
        if protected is not None:
            return _denied('gate_mandate_cannot_reserve_extra_entry')
        if not command.get('allow_gate', False):
            return _denied('zero_extra_entries_requires_gate_permission')
    seed = list(command.get('in_flight', []))
    if not isinstance(seed, list):
        return _denied('in_flight_invalid')
    for packet in seed:
        if not isinstance(packet, dict) or not isinstance(packet.get('packet_id'), str) \
                or not packet['packet_id'] or packet.get('destination') not in destinations \
                or packet.get('generation') not in (OLD, NEW) or packet.get('ingress') not in routers:
            return _denied('in_flight_invalid')
        node = packet.get('current_node')
        if node not in routers or node == packet['destination']:
            return _denied('in_flight_invalid')
        next_hop = initial[node].get(packet['destination'])
        if next_hop is None or forward.link_state(db, node, next_hop) != 'up':
            return _denied('in_flight_invalid')
    ids = [packet['packet_id'] for packet in seed]
    if len(set(ids)) != len(ids):
        return _denied('in_flight_invalid')

    gate_state = {router: ('closed' if mandate == 'gate' else 'open') for router in routers}
    db.execute('INSERT INTO cutover_plans VALUES(?,?,?,?,?,?,?,?,?,?,?)',
               (plan_id, mandate, 'armed', json.dumps(routers), json.dumps(destinations),
                json.dumps(swap_order), protected, json.dumps(initial, sort_keys=True),
                json.dumps(target, sort_keys=True), json.dumps(gate_state, sort_keys=True), 0))
    # The base table is the per-router atomic unit: every destination gets one
    # old-generation base entry, and no extra entry is seeded.
    for router in routers:
        for destination in destinations:
            db.execute('INSERT INTO cutover_entries VALUES(?,?,?,?,?,?)',
                       (plan_id, router, destination, OLD, initial[router][destination], BASE))
    for packet in seed:
        visited = [packet['ingress'], packet['current_node']] if packet['ingress'] != packet['current_node'] \
            else [packet['current_node']]
        db.execute('INSERT INTO cutover_packets VALUES(?,?,?,?,?,?,?,?,?,?)',
                   (packet['packet_id'], plan_id, packet['destination'], packet['generation'],
                    packet['ingress'], packet['current_node'], IN_FLIGHT,
                    json.dumps(visited), None, None))
    return {'decision': 'cutover_armed', **_plan_summary(db, _plan(db, plan_id))}


def _admit(db, plan, packet_id, ingress, destination, queue_order, queued=False):
    # Prefer the new generation when it already offers a complete path; the old
    # generation remains selectable until its entries are removed, so neither
    # traffic class ever has admission paused under the continuous mandate.
    chosen = None
    for generation in (NEW, OLD):
        path = _complete_path(db, plan['plan_id'], ingress, destination, generation)
        if path is not None:
            chosen = generation
            break
    if chosen is None:
        return {'decision': 'cutover_admission_blocked', 'packet_id': packet_id}
    if queued:
        # The parked row already exists; it becomes an accepted packet now that
        # the gate is open, keeping its original ingress and arrival order.
        db.execute('UPDATE cutover_packets SET generation=?,status=?,visited=? '
                   'WHERE plan_id=? AND packet_id=?',
                   (chosen, IN_FLIGHT, json.dumps([ingress]), plan['plan_id'], packet_id))
    else:
        db.execute('INSERT INTO cutover_packets VALUES(?,?,?,?,?,?,?,?,?,?)',
                   (packet_id, plan['plan_id'], destination, chosen, ingress, ingress, IN_FLIGHT,
                    json.dumps([ingress]), None, queue_order))
    return {'decision': 'cutover_accepted', 'packet_id': packet_id, 'generation': chosen,
            'current_node': ingress}


def admit(db, command):
    plan = _plan(db, command.get('plan_id'))
    packet_id = command.get('packet_id')
    ingress, destination = command.get('ingress'), command.get('destination')
    if not plan or not isinstance(packet_id, str) or not packet_id:
        return _denied('admit_invalid')
    if _load_packet(db, plan['plan_id'], packet_id):
        return _denied('packet_id_reused')
    if ingress not in plan['routers'] or destination not in plan['destinations']:
        return _denied('admit_invalid')
    gate_state = json.loads(plan['gate_state'])
    if plan['mandate'] == 'gate' and gate_state.get(ingress) == 'closed':
        # Parked arrivals are not accepted packets: they keep no route state and
        # only join the cutover once the gate reopens.
        order = plan['queue_seq'] + 1
        db.execute('UPDATE cutover_plans SET queue_seq=? WHERE plan_id=?', (order, plan['plan_id']))
        db.execute('INSERT INTO cutover_packets VALUES(?,?,?,?,?,?,?,?,?,?)',
                   (packet_id, plan['plan_id'], destination, None, ingress, ingress, 'queued',
                    json.dumps([ingress]), None, order))
        return {'decision': 'cutover_queued_at_gate', 'packet_id': packet_id, 'queue_order': order}
    return _admit(db, plan, packet_id, ingress, destination, None)


def hop(db, command):
    """Move one synthetic packet across exactly one hop under current entries."""
    plan = _plan(db, command.get('plan_id'))
    if not plan:
        return _denied('unknown_plan')
    packet = _load_packet(db, plan['plan_id'], command.get('packet_id'))
    if not packet:
        return _denied('unknown_packet')
    if packet['status'] == DELIVERED:
        return {'decision': 'cutover_already_delivered', 'packet_id': packet['packet_id'],
                'path': packet['visited']}
    if packet['status'] == 'queued':
        return {'decision': 'cutover_packet_queued', 'packet_id': packet['packet_id']}
    if packet['status'] == BLOCKED:
        # A retry re-evaluates the same hop: the walked prefix is retained and
        # the packet is never restarted from its ingress.
        if forward.link_state(db, packet['current_node'], packet['blocked_target']) != 'up':
            return {'decision': 'cutover_still_blocked', 'packet_id': packet['packet_id'],
                    'path': packet['visited'], 'blocked_target': packet['blocked_target']}
        packet['status'] = IN_FLIGHT
        packet['blocked_target'] = None
    entry = _entry(db, plan['plan_id'], packet['current_node'], packet['destination'], packet['generation'])
    if not entry:
        # The controller removed an entry this packet still needed.  A correct
        # plan's wait conditions make this unreachable; report instead of
        # silently re-stamping the packet as a new admission.
        packet['status'] = 'no_route'
        _save_packet(db, packet)
        return {'decision': 'cutover_no_route', 'packet_id': packet['packet_id'], 'path': packet['visited']}
    next_hop = entry['next_hop']
    if forward.link_state(db, packet['current_node'], next_hop) != 'up':
        packet['status'] = BLOCKED
        packet['blocked_target'] = next_hop
        _save_packet(db, packet)
        return {'decision': 'cutover_link_blocked', 'packet_id': packet['packet_id'],
                'path': packet['visited'], 'blocked_target': next_hop}
    if next_hop in packet['visited']:
        packet['status'] = 'loop'
        packet['visited'].append(next_hop)
        _save_packet(db, packet)
        return {'decision': 'cutover_loop', 'packet_id': packet['packet_id'], 'path': packet['visited']}
    packet['visited'].append(next_hop)
    packet['current_node'] = next_hop
    if next_hop == packet['destination']:
        packet['status'] = DELIVERED
    _save_packet(db, packet)
    return {'decision': 'cutover_delivered' if packet['status'] == DELIVERED else 'cutover_hopped',
            'packet_id': packet['packet_id'], 'generation': packet['generation'],
            'current_node': packet['current_node'], 'path': packet['visited']}


def _old_packets_that_reach(db, plan, router, destination):
    """In-flight old packets for ``destination`` whose remaining path reaches ``router``."""
    reachable = []
    for packet in _packets(db, plan['plan_id'], IN_FLIGHT):
        if packet['generation'] != OLD or packet['destination'] != destination:
            continue
        path = _complete_path(db, plan['plan_id'], packet['current_node'], destination, OLD)
        if path is not None and router in path:
            reachable.append(packet['packet_id'])
    return reachable


def _gate_swap_ready(db, plan_id):
    in_flight = _packets(db, plan_id, IN_FLIGHT)
    blocked = _packets(db, plan_id, BLOCKED)
    return not in_flight and not blocked, in_flight, blocked


def _drain_swap(db, plan, router):
    """Gate mandate: swap one whole base table during the quiet window.

    Packets parked behind the closed gate are not in flight, so they do not
    delay the swap; they remain unaccepted until the gate reopens.
    """
    plan_id = plan['plan_id']
    ready, in_flight, blocked = _gate_swap_ready(db, plan_id)
    if not ready:
        return {'decision': 'cutover_waiting_drain', 'plan_id': plan_id, 'router': router,
                'in_flight': [p['packet_id'] for p in in_flight],
                'blocked': [p['packet_id'] for p in blocked]}
    for destination in plan['destinations']:
        db.execute("DELETE FROM cutover_entries WHERE plan_id=? AND router=? AND destination=? AND kind='base'",
                   (plan_id, router, destination))
        db.execute('INSERT INTO cutover_entries VALUES(?,?,?,?,?,?)',
                   (plan_id, router, destination, NEW, plan['target_routes'][router][destination], BASE))
    assert _extra_count(db, plan_id, router) == 0
    assert _base_count(db, plan_id, router) == len(plan['destinations'])
    return {'decision': 'cutover_base_swapped', 'plan_id': plan_id, 'router': router}


def _continuous_swap(db, plan, router, first):
    plan_id, protected = plan['plan_id'], plan['protected_dest']
    # The dangerous commitment point: an old packet for an unprotected
    # destination must have advanced past this router before its old base entry
    # disappears.  Counts alone cannot prove this; each packet's position and
    # remaining old-generation path are checked.
    waiting = {}
    for destination in plan['destinations']:
        if destination == protected:
            continue
        holders = _old_packets_that_reach(db, plan, router, destination)
        if holders:
            waiting[destination] = holders
    if waiting:
        return {'decision': 'cutover_waiting_packets', 'plan_id': plan_id, 'router': router,
                'waiting': waiting}
    if _packets(db, plan_id, BLOCKED):
        return {'decision': 'cutover_waiting_link', 'plan_id': plan_id, 'router': router,
                'blocked': [p['packet_id'] for p in _packets(db, plan_id, BLOCKED)]}
    old_protected = plan['initial_routes'][router][protected]
    # Whole-table atomic replacement inside one transaction.  The protected
    # destination keeps both generations: its old entry moves into the single
    # extra slot, its new entry becomes the base.
    if first:
        # Drop the pre-installed new extra first so the new generation can take
        # over the base slot without colliding on the primary key.
        db.execute("DELETE FROM cutover_entries WHERE plan_id=? AND router=? AND destination=? AND kind='extra'",
                   (plan_id, router, protected))
    for destination in plan['destinations']:
        db.execute("DELETE FROM cutover_entries WHERE plan_id=? AND router=? AND destination=? AND kind='base'",
                   (plan_id, router, destination))
        db.execute('INSERT INTO cutover_entries VALUES(?,?,?,?,?,?)',
                   (plan_id, router, destination, NEW, plan['target_routes'][router][destination], BASE))
    db.execute('INSERT INTO cutover_entries VALUES(?,?,?,?,?,?)',
               (plan_id, router, protected, OLD, old_protected, EXTRA))
    assert _extra_count(db, plan_id, router) <= 1
    assert _base_count(db, plan_id, router) == len(plan['destinations'])
    return {'decision': 'cutover_base_swapped', 'plan_id': plan_id, 'router': router,
            'phase': 'swapping', 'protected_dest': protected}


def advance(db, command):
    plan = _plan(db, command.get('plan_id'))
    if not plan:
        return _denied('unknown_plan')
    plan_id = plan['plan_id']
    order = plan['swap_order']
    phase = plan['phase']
    if phase == 'complete':
        return {'decision': 'cutover_already_complete', 'plan_id': plan_id}

    if plan['mandate'] == 'gate':
        if phase == 'armed':
            gate_state = {router: 'closed' for router in plan['routers']}
            db.execute('UPDATE cutover_plans SET gate_state=?,phase=? WHERE plan_id=?',
                       (json.dumps(gate_state, sort_keys=True), 'draining', plan_id))
            return {'decision': 'cutover_gate_closed', 'plan_id': plan_id, 'phase': 'draining'}
        if phase == 'draining':
            result = _drain_swap(db, plan, order[0])
            if result['decision'] != 'cutover_base_swapped':
                return result
            result2 = _drain_swap(db, plan, order[1])
            if result2['decision'] != 'cutover_base_swapped':
                return result2
            gate_state = {router: 'open' for router in plan['routers']}
            # Queued arrivals become accepted packets only now, in FIFO order,
            # evaluated against the finished new tables.
            admitted = []
            for queued in _packets(db, plan_id, 'queued'):
                accepted = _admit(db, plan, queued['packet_id'], queued['ingress'],
                                  queued['destination'], queued['queue_order'], queued=True)
                if accepted['decision'] != 'cutover_accepted':
                    raise RuntimeError('queued packet could not be admitted after reopen: %r' % accepted)
                admitted.append(queued['packet_id'])
            db.execute('UPDATE cutover_plans SET gate_state=?,phase=? WHERE plan_id=?',
                       (json.dumps(gate_state, sort_keys=True), 'complete', plan_id))
            return {'decision': 'cutover_gate_open', 'plan_id': plan_id, 'phase': 'complete',
                    'admitted': admitted}
        return _denied('unexpected_phase')

    # Continuous mandate.
    first, second = order[0], order[1]
    protected = plan['protected_dest']
    if phase == 'armed':
        # Pre-installing the protected destination's new entry only occupies the
        # spare slot: no base entry is removed, so in-flight old packets keep
        # their exact old path and cannot block this step.  A blocked packet on
        # a down adjacency still freezes the control plane until that link is
        # reported back, matching the link-withdrawal rule.
        if _packets(db, plan_id, BLOCKED):
            return {'decision': 'cutover_waiting_link', 'plan_id': plan_id, 'router': first,
                    'blocked': [p['packet_id'] for p in _packets(db, plan_id, BLOCKED)]}
        db.execute('INSERT INTO cutover_entries VALUES(?,?,?,?,?,?)',
                   (plan_id, first, protected, NEW, plan['target_routes'][first][protected], EXTRA))
        assert _extra_count(db, plan_id, first) <= 1
        db.execute('UPDATE cutover_plans SET phase=? WHERE plan_id=?', ('preinstalled', plan_id))
        return {'decision': 'cutover_extra_preinstalled', 'plan_id': plan_id, 'router': first,
                'protected_dest': protected, 'phase': 'preinstalled'}
    if phase == 'preinstalled':
        result = _continuous_swap(db, plan, first, first=True)
        if result['decision'] == 'cutover_base_swapped':
            db.execute('UPDATE cutover_plans SET phase=? WHERE plan_id=?', ('swapping', plan_id))
        return result
    if phase == 'swapping':
        result = _continuous_swap(db, plan, second, first=False)
        if result['decision'] != 'cutover_base_swapped':
            return result
        # Both base tables are new; the migration finishes once no old packet
        # still depends on the retained old-generation extra entries.
        db.execute('UPDATE cutover_plans SET phase=? WHERE plan_id=?', ('draining_old', plan_id))
        return {'decision': 'cutover_base_swapped', 'plan_id': plan_id, 'router': second,
                'phase': 'draining_old', 'protected_dest': protected}
    if phase == 'draining_old':
        blocked = _packets(db, plan_id, BLOCKED)
        if blocked:
            return {'decision': 'cutover_waiting_link', 'plan_id': plan_id,
                    'blocked': [p['packet_id'] for p in blocked]}
        old_alive = [p['packet_id'] for p in _packets(db, plan_id)
                     if p['generation'] == OLD and p['status'] in (IN_FLIGHT, BLOCKED)]
        if old_alive:
            return {'decision': 'cutover_waiting_packets', 'plan_id': plan_id,
                    'waiting': {'old_generation': old_alive}}
        db.execute("DELETE FROM cutover_entries WHERE plan_id=? AND generation='old'", (plan_id,))
        for router in plan['routers']:
            assert _extra_count(db, plan_id, router) == 0
        db.execute('UPDATE cutover_plans SET phase=? WHERE plan_id=?', ('complete', plan_id))
        return {'decision': 'cutover_complete', 'plan_id': plan_id, 'phase': 'complete'}
    return _denied('unexpected_phase')


def status(db, command):
    plan = _plan(db, command.get('plan_id'))
    if not plan:
        return _denied('unknown_plan')
    return {'decision': 'cutover_status', **_plan_summary(db, plan)}


def handle(db, command):
    op = command.get('op')
    if op == 'plan':
        return plan(db, command)
    if op == 'admit':
        return admit(db, command)
    if op == 'hop':
        return hop(db, command)
    if op == 'advance':
        return advance(db, command)
    if op == 'status':
        return status(db, command)
    return {'decision': 'unknown_operation'}


def run(db, command):
    return act(db, 'cutover', command, handle)
