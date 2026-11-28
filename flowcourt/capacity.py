"""Offline capacity meter and takeover-contract planning for seat expansion."""
import itertools

from .store import act, many, one


def _live(db, zone):
    return many(db, "SELECT q.id AS seat, f.zone AS zone, d.domain AS domain "
                    "FROM fleet_nodes f JOIN queue_seats q ON f.seat=q.id "
                    "LEFT JOIN seat_domains d ON d.seat=q.id "
                    "WHERE f.zone=? AND q.state='active' ORDER BY q.id", (zone,))


def _capabilities(db):
    out = {}
    for row in many(db, 'SELECT seat, shard FROM seat_capabilities ORDER BY seat, shard'):
        out.setdefault(row['seat'], set()).add(row['shard'])
    return out


def _catalog(db, zone):
    return many(db, "SELECT * FROM capacity_catalog WHERE zone=? AND state='active' ORDER BY id", (zone,))


def _seats(db, zone, catalog):
    capabilities = _capabilities(db)
    seats = {}
    for row in _live(db, zone):
        seats[row['seat']] = {'seat': row['seat'], 'zone': row['zone'], 'domain': row['domain'],
                              'shards': set(capabilities.get(row['seat'], ())),
                              'extra': False, 'cost': 0}
    for row in catalog:
        seats[row['id']] = {'seat': row['id'], 'zone': row['zone'], 'domain': row['domain'],
                            'shards': {row['shard']}, 'extra': True, 'cost': row['cost']}
    return seats


def _primaries(db, live_seats):
    """Primary placement.  Retired seats no longer hold their primary shard."""
    return {row['shard']: row['seat']
            for row in many(db, 'SELECT shard, seat FROM shard_primaries ORDER BY shard')
            if row['seat'] in live_seats}


def _options(seats, shard, occupied, used, failing_domain, mode, allowed_extras):
    """Every placement that can host ``shard`` without double-booking a seat.

    Bought seats may receive an ordering-1 takeover but never an ordering-0
    relocation: a relocation is part of the pre-agreed switch that has to run
    before the failure window closes, and the purchase is contracted only for
    the takeover it was bought for.
    """
    out = []
    for seat, row in sorted(seats.items()):
        if row['domain'] == failing_domain or shard not in row['shards']:
            continue
        if row['extra'] and seat not in allowed_extras:
            continue
        if seat not in used:
            out.append((seat, None))
    if mode == 'centralized':
        # A survivor can only make room after its own shard is re-hosted elsewhere.
        for source, carried in sorted(occupied.items()):
            if shard not in seats[source]['shards']:
                continue
            for target, row in sorted(seats.items()):
                if target == source or row['domain'] == failing_domain:
                    continue
                if carried not in row['shards'] or target in used:
                    continue
                if row['extra']:
                    continue
                out.append((source, (carried, target)))
    out.sort(key=lambda item: (seats[item[0]]['extra'], item[1] is not None, item[0],
                               item[1][1] if item[1] else ''))
    return out


def _assign(seats, primaries, failing_domain, mode, allowed_extras):
    """Plan one single-domain failure, honouring physical seat exclusivity.

    A seat hosts at most one shard in any scenario, and a primary only leaves
    its seat when the same plan first re-hosts the shard it carries.  Ordering 0
    steps must complete before ordering 1 steps; nothing outside the failure
    moves.  Purchased seats arrive by their lead time, so ordering 0 steps only
    use seats that were already in service.
    """
    affected = sorted(shard for shard, seat in primaries.items()
                      if seats[seat]['domain'] == failing_domain)
    surviving = {seat: shard for shard, seat in primaries.items()
                 if seats[seat]['domain'] != failing_domain}

    def solve(remaining, occupied, used, steps, extras):
        if not remaining:
            return steps, extras
        shard = remaining[0]
        for destination, displace in _options(seats, shard, occupied, used,
                                              failing_domain, mode, allowed_extras):
            next_steps = list(steps)
            next_used = set(used)
            next_occupied = dict(occupied)
            next_extras = set(extras)
            if displace:
                carried, target = displace
                next_steps.append({'shard': carried, 'from': destination, 'to': target,
                                   'kind': 'relocate', 'ordering': 0})
                next_occupied.pop(destination, None)
                next_occupied[target] = carried
                next_used.discard(destination)
                next_used.add(target)
            next_steps.append({'shard': shard, 'from': primaries[shard], 'to': destination,
                               'kind': 'takeover', 'ordering': 1})
            next_occupied[destination] = shard
            next_used.add(destination)
            if seats[destination]['extra']:
                next_extras.add(destination)
            found = solve(remaining[1:], next_occupied, next_used, next_steps, next_extras)
            if found:
                return found
        return None

    outcome = solve(affected, dict(surviving), set(surviving), [], set())
    if not outcome:
        return {'ok': False, 'failure': failing_domain,
                'uncovered': [{'shard': shard, 'reason': 'no_exclusive_seat'}
                              for shard in affected]}
    steps, extras = outcome
    changed = {step['shard']: step for step in steps}
    ordered = [changed.get(shard) or
               {'shard': shard, 'from': primaries[shard], 'to': primaries[shard],
                'kind': 'stay', 'ordering': None}
               for shard in sorted(primaries)]
    ordered.sort(key=lambda step: (step['ordering'] is not None,
                                   step['ordering'] or 0,
                                   step['kind'] != 'relocate', step['shard']))
    return {'ok': True, 'failure': failing_domain,
            'dead': sorted({seat for shard, seat in primaries.items()
                            if seats[seat]['domain'] == failing_domain}),
            'steps': ordered,
            'extras': sorted(extras),
            'commitments': [{'failure': failing_domain, 'shard': step['shard'],
                             'from': step['from'], 'to': step['to'],
                             'ordering': step['ordering']}
                            for step in ordered if step['kind'] != 'stay']}


def _failure_domains(seats, primaries):
    domains = {row['domain'] for row in seats.values() if not row['extra'] and row['domain']}
    domains.update(seats[seat]['domain'] for seat in primaries.values())
    return sorted(domains)


def _plan(db, zone, mode, catalog):
    seats = _seats(db, zone, catalog)
    live_seats = {row['seat'] for row in seats.values() if not row['extra']}
    primaries = _primaries(db, live_seats)
    if not primaries:
        return None
    failures = _failure_domains(seats, primaries)
    rows = {row['id']: row for row in catalog}
    ids = sorted(rows)
    candidates = [subset for size in range(len(ids) + 1)
                  for subset in itertools.combinations(ids, size)]
    candidates.sort(key=lambda subset: (sum(rows[seat]['cost'] for seat in subset),
                                        len(subset), subset))
    chosen = None
    for subset in candidates:
        allowed = set(subset)
        solutions = [_assign(seats, primaries, domain, mode, allowed) for domain in failures]
        if all(solution['ok'] for solution in solutions):
            chosen = solutions
            break
    if chosen is None:
        # Even the whole catalogue cannot cover every single-domain failure.
        full = set(ids)
        uncovered = [_assign(seats, primaries, domain, mode, full) for domain in failures]
        return {'mode': mode, 'ok': False, 'failures': failures,
                'uncovered': [trial for trial in uncovered if not trial['ok']],
                'purchases': [], 'add_units': 0, 'evidence': [], 'commitments': []}

    purchased = sorted({seat for solution in chosen for seat in solution['extras']})
    purchases = [{'seat': seat, 'shard': rows[seat]['shard'], 'domain': rows[seat]['domain'],
                  'cost': rows[seat]['cost'], 'lead': rows[seat]['lead']} for seat in purchased]
    return {'mode': mode, 'ok': True, 'failures': failures, 'purchases': purchases,
            'add_units': sum(row['cost'] for row in purchases),
            'evidence': chosen,
            'commitments': [commitment for solution in chosen
                            for commitment in solution['commitments']]}


def _withdraw_stale(db, zone):
    """Retire commitments that depended on a seat no longer in service.

    Under a centralized switch the commitments of one failure form a single
    execution sequence, so a dead seat anywhere in it voids the whole sequence:
    a later takeover may only proceed because an earlier relocation freed the
    destination seat.  Independent commitments are withdrawn one by one.
    """
    live = {row['seat'] for row in _live(db, zone)}
    withdrawn = []
    for contract in many(db, "SELECT * FROM takeover_contracts WHERE zone=? AND state='signed' "
                             'ORDER BY id', (zone,)):
        commitments = many(db, "SELECT * FROM failure_commitments WHERE contract=? AND state='active' "
                               'ORDER BY failure,ordering,shard', (contract['id'],))
        if not commitments:
            continue
        dead = {row['failure'] for row in commitments
                if row['from_seat'] not in live or row['to_seat'] not in live}
        if contract['mode'] == 'centralized':
            stale = [row for row in commitments if row['failure'] in dead]
        else:
            stale = [row for row in commitments
                     if row['from_seat'] not in live or row['to_seat'] not in live]
        if not stale:
            continue
        for row in stale:
            db.execute("UPDATE failure_commitments SET state='withdrawn' "
                       'WHERE contract=? AND failure=? AND shard=?',
                       (contract['id'], row['failure'], row['shard']))
        remaining = one(db, "SELECT COUNT(*) n FROM failure_commitments "
                            "WHERE contract=? AND state='active'", (contract['id'],))['n']
        if not remaining:
            db.execute("UPDATE takeover_contracts SET state='invalidated' WHERE id=?", (contract['id'],))
            db.execute("UPDATE capacity_orders SET state='cancelled' WHERE contract=?", (contract['id'],))
        withdrawn.append({'contract': contract['id'], 'sample': contract['sample'],
                          'failures': sorted(dead),
                          'commitments': [{'failure': row['failure'], 'shard': row['shard'],
                                           'from': row['from_seat'], 'to': row['to_seat']}
                                          for row in stale]})
    return withdrawn


def _sample(db, command):
    observed = one(db, 'SELECT * FROM capacity_samples WHERE zone=? AND at<=? '
                       'ORDER BY at DESC,id LIMIT 1', (command['zone'], command['at']))
    if not observed or command['max_age'] < 0 or command['at'] - observed['at'] > command['max_age']:
        return None
    return observed


def _arrive(db, zone, command, plan):
    """Bring purchased seats into service by their contracted lead time.

    A purchased seat joins the fleet but is never made primary: existing
    primaries stay put during normal operation.  It only carries a shard when
    a committed failure plan moves one onto it.
    """
    for row in plan['purchases']:
        arrival = command['at'] + row['lead']
        seat = one(db, 'SELECT * FROM queue_seats WHERE id=?', (row['seat'],))
        if seat:
            db.execute("UPDATE queue_seats SET state='active' WHERE id=?", (row['seat'],))
        else:
            db.execute('INSERT INTO queue_seats VALUES(?,?,?,?)', (row['seat'], 1, 1, 'active'))
            db.execute('INSERT INTO seat_domains VALUES(?,?)', (row['seat'], row['domain']))
            db.execute('INSERT INTO seat_capabilities VALUES(?,?)', (row['seat'], row['shard']))
        db.execute('INSERT OR REPLACE INTO fleet_nodes VALUES(?,?,?)', (row['seat'], zone, arrival))
        db.execute("UPDATE capacity_catalog SET state='ordered' WHERE id=?", (row['seat'],))


def _report(plan, observed, withdrawn, signed=None):
    body = {'sample': observed['id'], 'mode': plan['mode'],
            'expected_add_units': max(0, observed['waiting'] - observed['units']),
            'add_units': plan['add_units'], 'purchases': plan['purchases'],
            'evidence': plan['evidence'], 'commitments': plan['commitments'],
            'withdrawn': withdrawn}
    if plan['ok']:
        if withdrawn and signed:
            body['contract_status'] = 'commitment_withdrawn'
            body['replacement'] = 'recommendation_supersedes_signed_contract'
        return {'decision': 'capacity_recommended', **body}
    return {'decision': 'contract_unfulfillable', **body,
            'uncovered': plan['uncovered']}


def _signed(db, zone):
    return many(db, "SELECT * FROM takeover_contracts WHERE zone=? AND state='signed' ORDER BY id", (zone,))


def _execute(db, command):
    """Walk one single-domain failure from the signed contract and record a run.

    This is a dry-run acceptance check: it validates the committed sequence
    against the placements the contract was signed on and records a receipt.
    It deliberately does not move any primary, because normal-time placement
    must not change behind the operators' back.
    """
    contract = one(db, 'SELECT * FROM takeover_contracts WHERE id=?', (command['contract'],))
    if not contract:
        return {'decision': 'takeover_unknown_contract'}
    if contract['state'] != 'signed':
        return {'decision': 'takeover_unavailable', 'contract_state': contract['state']}
    if one(db, 'SELECT * FROM takeover_runs WHERE id=?', (command['id'],)):
        return {'decision': 'takeover_conflict'}
    failure = command['failure']
    zone = contract['zone']
    live = {row['seat'] for row in _live(db, zone)}
    dead = {row['seat'] for row in _live(db, zone) if row['domain'] == failure}
    baseline = {row['shard']: row['seat'] for row in
                many(db, 'SELECT shard, seat FROM takeover_baseline WHERE contract=? ORDER BY shard',
                     (contract['id'],))}
    commitments = many(db, "SELECT * FROM failure_commitments WHERE contract=? AND failure=? "
                           "AND state='active' ORDER BY ordering, shard", (contract['id'], failure))
    if not dead:
        if commitments:
            return {'decision': 'takeover_overlapping_commitments', 'failure': failure}
        db.execute('INSERT INTO takeover_runs VALUES(?,?,?,?,?)',
                   (command['id'], contract['id'], failure, command['at'], 'executed'))
        return {'decision': 'takeover_executed', 'contract': contract['id'], 'failure': failure,
                'applied': [], 'placements': [{'shard': shard, 'seat': seat}
                                              for shard, seat in sorted(baseline.items())]}
    # Refuse a partial contract: every shard hosted by the failing domain must
    # have a live commitment, otherwise the walk would strand it.
    missing = sorted(shard for shard, seat in baseline.items()
                     if seat in dead and shard not in {row['shard'] for row in commitments})
    if missing:
        return {'decision': 'contract_unfulfillable', 'failure': failure,
                'missing': missing, 'contract': contract['id']}
    primaries = dict(baseline)
    applied = []
    for row in commitments:
        if primaries.get(row['shard']) != row['from_seat']:
            return {'decision': 'takeover_stale', 'shard': row['shard'],
                    'expected': row['from_seat'], 'found': primaries.get(row['shard'])}
        if row['to_seat'] not in live:
            return {'decision': 'takeover_unavailable', 'seat': row['to_seat']}
        holder = next((shard for shard, seat in primaries.items()
                       if seat == row['to_seat'] and shard != row['shard']), None)
        if holder is not None:
            return {'decision': 'takeover_overlap', 'seat': row['to_seat'], 'held_by': holder}
        primaries[row['shard']] = row['to_seat']
        applied.append({'shard': row['shard'], 'from': row['from_seat'],
                        'to': row['to_seat'], 'ordering': row['ordering']})
    if len(set(primaries.values())) != len(primaries):
        return {'decision': 'takeover_overlap', 'detail': 'one_seat_two_shards'}
    db.execute('INSERT INTO takeover_runs VALUES(?,?,?,?,?)',
               (command['id'], contract['id'], failure, command['at'], 'executed'))
    return {'decision': 'takeover_executed', 'contract': contract['id'], 'failure': failure,
            'applied': applied,
            'placements': [{'shard': shard, 'seat': seat}
                           for shard, seat in sorted(primaries.items())]}


def handle(db, command):
    operation = command['op']
    if operation == 'observe':
        zone = command['zone']
        values = one(db, "SELECT COUNT(*) AS nodes, COALESCE(SUM(q.capacity),0) AS units "
                        "FROM fleet_nodes f JOIN queue_seats q ON f.seat=q.id "
                        "WHERE f.zone=? AND q.state='active'", (zone,))
        if not values['nodes'] or command['waiting'] < 0:
            return {'decision': 'capacity_sample_denied'}
        if one(db, 'SELECT id FROM capacity_samples WHERE id=?', (command['id'],)):
            return {'decision': 'capacity_sample_conflict'}
        db.execute('INSERT INTO capacity_samples VALUES(?,?,?,?,?,?)',
                   (command['id'], zone, command['at'], values['nodes'], values['units'], command['waiting']))
        return {'decision': 'capacity_sampled', **values}
    if operation == 'recommend':
        observed = _sample(db, command)
        if not observed:
            return {'decision': 'capacity_sample_required'}
        withdrawn = _withdraw_stale(db, command['zone'])
        plan = _plan(db, command['zone'], command.get('mode', 'centralized'),
                     _catalog(db, command['zone']))
        if plan is None:
            return {'decision': 'capacity_recommended', 'sample': observed['id'],
                    'add_units': max(0, observed['waiting'] - observed['units']),
                    'withdrawn': withdrawn}
        return _report(plan, observed, withdrawn, signed=_signed(db, command['zone']))
    if operation == 'catalog':
        if one(db, 'SELECT 1 FROM capacity_catalog WHERE id=?', (command['id'],)):
            return {'decision': 'catalog_identity_conflict'}
        if command['cost'] < 0 or command['lead'] < 0 or not command.get('domain') \
                or not command.get('shard') or not command.get('zone'):
            return {'decision': 'catalog_denied'}
        db.execute('INSERT INTO capacity_catalog VALUES(?,?,?,?,?,?,?)',
                   (command['id'], command['zone'], command['domain'], command['shard'],
                    command['cost'], command['lead'], 'active'))
        return {'decision': 'catalog_registered', 'seat': command['id']}
    if operation == 'contract':
        observed = _sample(db, command)
        if not observed:
            return {'decision': 'capacity_sample_required'}
        if one(db, 'SELECT * FROM takeover_contracts WHERE id=?', (command['id'],)):
            return {'decision': 'contract_identity_conflict'}
        plan = _plan(db, command['zone'], command['mode'], _catalog(db, command['zone']))
        if plan is None or not plan['ok']:
            return {'decision': 'contract_unfulfillable',
                    'uncovered': [] if plan is None else plan['uncovered']}
        db.execute('INSERT INTO takeover_contracts VALUES(?,?,?,?,?,?)',
                   (command['id'], command['zone'], plan['mode'], observed['id'],
                    command['at'], 'signed'))
        db.executemany('INSERT INTO takeover_baseline VALUES(?,?,?)',
                       [(command['id'], shard, seat)
                        for shard, seat in _primaries(db, {row['seat'] for row in _live(db, command['zone'])}).items()])
        db.executemany('INSERT INTO failure_commitments VALUES(?,?,?,?,?,?,?)',
                       [(command['id'], row['failure'], row['shard'], row['from'],
                         row['to'], row['ordering'], 'active')
                        for row in plan['commitments']])
        db.executemany('INSERT INTO capacity_orders VALUES(?,?,?,?,?,?,?)',
                       [(command['id'], row['seat'], command['zone'], row['domain'],
                         row['shard'], row['cost'], 'delivered') for row in plan['purchases']])
        _arrive(db, command['zone'], command, plan)
        return {'decision': 'contract_signed', 'sample': observed['id'], 'mode': plan['mode'],
                'add_units': plan['add_units'], 'purchases': plan['purchases'],
                'evidence': plan['evidence'], 'commitments': plan['commitments']}
    if operation == 'execute':
        return _execute(db, command)
    return {'decision': 'unknown_operation'}


def run(db, command):
    return act(db, 'capacity', command, handle)
