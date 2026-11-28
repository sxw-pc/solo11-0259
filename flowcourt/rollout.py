"""Offline release acceptance over whole-batch cross-stage probe interpretations.

A release ticket may only be written when *every* feasible interpretation of the
batch — a full allocation of every completed ingest/shape/archive probe into
complete request chains — keeps the nearest-rank total-latency percentile at or
under the limit.  Witnessed delegations may additionally pin collector-signed
cross-stage chains before the main verdict enumerates the remaining probes.
"""
import json

from .store import act, many, nearest_rank, one

STAGES = ('ingest', 'shape', 'archive')
GAP_MIN, GAP_MAX = 18, 23


def _gap_ok(left, right):
    gap = right['at'] - left['at']
    return GAP_MIN <= gap <= GAP_MAX


def _stage_probes(db, services, start, stop):
    probes = {}
    for stage in STAGES:
        rows = many(
            db,
            'SELECT id,service,at,latency,kind FROM service_probes '
            'WHERE service=? AND at>=? AND at<? AND kind=? ORDER BY id',
            (services[stage], start, stop, 'completed'))
        if not rows or len(rows) > 4:
            return None
        probes[stage] = {row['id']: row for row in rows}
    return probes


def _chain_id(chain):
    return [chain['ingest'], chain['shape'], chain['archive']]


def _enumerate(probes):
    """Build every full allocation of the three stages into request chains.

    A single depth-first search assigns, for each ingest probe in turn, one
    unused shape and one unused archive whose timestamps keep both forward
    gaps inside the allowed band.  Every interpretation therefore uses every
    probe of every stage exactly once, and no probe can testify for two chains
    inside one interpretation.
    """
    i_rows = list(probes['ingest'].values())
    s_rows = list(probes['shape'].values())
    a_rows = list(probes['archive'].values())
    width = len(i_rows)
    if not (len(s_rows) == width and len(a_rows) == width) or width == 0:
        return []
    interpretations = []

    def walk(ri, used_s, used_a, picked):
        if ri == width:
            chains = []
            for i, si, ai in picked:
                total = i_rows[i]['latency'] + s_rows[si]['latency'] \
                    + a_rows[ai]['latency']
                chains.append({'ingest': i_rows[i]['id'],
                               'shape': s_rows[si]['id'],
                               'archive': a_rows[ai]['id'],
                               'total_latency': total})
            interpretations.append({
                'chains': chains,
                'latencies': sorted(c['total_latency'] for c in chains)})
            return
        ingest = i_rows[ri]
        for si, shape in enumerate(s_rows):
            if si in used_s or not _gap_ok(ingest, shape):
                continue
            for ai, archive in enumerate(a_rows):
                if ai in used_a or not _gap_ok(shape, archive):
                    continue
                used_s.add(si)
                used_a.add(ai)
                picked.append((ri, si, ai))
                walk(ri + 1, used_s, used_a, picked)
                picked.pop()
                used_a.discard(ai)
                used_s.discard(si)

    walk(0, set(), set(), [])
    interpretations.sort(key=lambda item: json.dumps(
        item['chains'], sort_keys=True, ensure_ascii=False))
    return interpretations


def _validate_witnesses(raw, batch, services, start, stop, probes):
    if not isinstance(raw, list) or not raw:
        return None, {'decision': 'release_denied', 'reason': 'witness_required'}
    seen = set()
    adopted = []
    for witness in raw:
        if not isinstance(witness, dict) or not witness.get('id') or not witness.get('batch'):
            return None, {'decision': 'release_denied', 'reason': 'malformed_witness'}
        if witness['batch'] != batch:
            return None, {'decision': 'release_denied',
                          'reason': 'witness_batch_mismatch', 'witness': witness['id']}
        chain = witness.get('chain')
        if not isinstance(chain, dict) or any(not isinstance(chain.get(s), str) for s in STAGES):
            return None, {'decision': 'release_denied', 'reason': 'malformed_witness'}
        rows = []
        for stage in STAGES:
            probe = probes[stage].get(chain[stage])
            if probe is None or probe['service'] != services[stage] \
                    or not (start <= probe['at'] < stop):
                return None, {'decision': 'release_denied',
                              'reason': 'witness_probe_unknown', 'witness': witness['id']}
            rows.append(probe)
        if not (_gap_ok(rows[0], rows[1]) and _gap_ok(rows[1], rows[2])):
            return None, {'decision': 'release_denied',
                          'reason': 'witness_gap_violation', 'witness': witness['id']}
        occupied = {(STAGES[k], rows[k]['id']) for k in range(3)}
        if seen & occupied:
            return None, {'decision': 'release_denied',
                          'reason': 'witness_probe_preempted', 'witness': witness['id']}
        seen |= occupied
        adopted.append({'id': witness['id'], 'batch': witness['batch'],
                        'chain': {s: chain[s] for s in STAGES},
                        'total_latency': sum(row['latency'] for row in rows)})
    return adopted, None


def _verdict(interpretations, percent, limit):
    scored = []
    for item in interpretations:
        value = nearest_rank(item['latencies'], percent)
        scored.append((value <= limit, value, item))
    passing = [
        {'chains': item['chains'], 'latencies': item['latencies'],
         'percentile': value}
        for ok, value, item in scored if ok]
    violations = [
        {'chains': [_chain_id(chain) for chain in item['chains']],
         'latencies': item['latencies'], 'percentile': value}
        for ok, value, item in scored if not ok]
    return passing, violations


def handle(db, x):
    if x.get('op') != 'accept':
        return {'decision': 'unknown_operation'}
    batch, services = x.get('batch'), x.get('services')
    start, stop = x.get('start'), x.get('stop')
    percent, limit = x.get('percent'), x.get('limit')
    witnesses = x.get('witnesses', [])
    if not isinstance(batch, str) or not batch or not isinstance(services, dict) \
            or set(services) != set(STAGES) or len(set(services.values())) != 3 \
            or any(type(n) is not int for n in (start, stop, percent, limit)) \
            or not (0 <= start < stop and 0 < percent <= 100 and limit >= 0):
        return {'decision': 'release_denied', 'reason': 'invalid_delegation'}
    if witnesses and not isinstance(witnesses, list):
        return {'decision': 'release_denied', 'reason': 'invalid_delegation'}
    if not witnesses and x.get('mode') == 'witnessed':
        return {'decision': 'release_denied', 'reason': 'witness_required'}
    if witnesses and x.get('mode') == 'anonymous':
        return {'decision': 'release_denied', 'reason': 'anonymous_witness_forbidden'}
    probes = _stage_probes(db, services, start, stop)
    if probes is None:
        return {'decision': 'release_denied', 'reason': 'probe_window_incomplete'}

    adopted = []
    if witnesses:
        adopted, denied = _validate_witnesses(witnesses, batch, services, start, stop, probes)
        if denied:
            return denied
        occupied = {(stage, item['chain'][stage]) for item in adopted for stage in STAGES}
        remaining = {stage: {pid: row for pid, row in probes[stage].items()
                             if (stage, pid) not in occupied} for stage in STAGES}
        widths = {len(remaining[stage]) for stage in STAGES}
        if len(widths) != 1:
            return {'decision': 'release_denied', 'reason': 'witness_probe_preempted'}
        width = widths.pop()
        if width:
            interpretations = _enumerate(remaining)
        else:
            # Every probe is pinned by a witness: the only interpretation is
            # the witnessed chains themselves.
            interpretations = [{
                'chains': [{'ingest': w['chain']['ingest'],
                            'shape': w['chain']['shape'],
                            'archive': w['chain']['archive'],
                            'total_latency': w['total_latency']} for w in adopted],
                'latencies': sorted(w['total_latency'] for w in adopted)}]
    else:
        width = len(probes[STAGES[0]])
        interpretations = _enumerate(probes)

    if not interpretations:
        return {'decision': 'release_denied', 'reason': 'no_complete_assignment'}
    passing, violations = _verdict(interpretations, percent, limit)
    base = {'batch': batch, 'mode': 'witnessed' if adopted else 'anonymous',
            'services': services, 'window': [start, stop],
            'percent': percent, 'limit': limit,
            'chain_count': width + len(adopted),
            'interpretation_count': len(interpretations)}
    if violations:
        result = dict(base, decision='release_shelved',
                      violating_paths=violations)
    else:
        result = dict(base, decision='release_granted',
                      percentile=passing[0]['percentile'],
                      witnesses=adopted)
    _persist(db, x, result, adopted)
    return result


def _persist(db, x, result, adopted):
    db.execute(
        'INSERT INTO rollout_orders VALUES(?,?,?,?,?,?,?)',
        (x['event_id'], result['batch'], result['mode'], result['decision'],
         result['percent'], result['limit'],
         json.dumps(result, sort_keys=True, ensure_ascii=False)))
    for witness in adopted:
        db.execute('INSERT INTO rollout_witnesses VALUES(?,?,?,?,?,?)',
                   (x['event_id'], witness['id'], witness['batch'],
                    witness['chain']['ingest'], witness['chain']['shape'],
                    witness['chain']['archive']))


def status(db, order_id):
    order = one(db, 'SELECT * FROM rollout_orders WHERE order_id=?', (order_id,))
    if not order:
        return {'decision': 'order_unknown', 'order_id': order_id}
    result = json.loads(order['receipt'])
    result['witness_rows'] = many(
        db,
        'SELECT witness_id,batch,ingest,shape,archive FROM rollout_witnesses '
        'WHERE order_id=? ORDER BY witness_id', (order_id,))
    return result


def run(db, x):
    if x.get('op') == 'status':
        return status(db, x['order_id'])
    return act(db, 'rollout', x, handle)
