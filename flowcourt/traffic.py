"""Offline observation of route health and rollout traffic assignments."""
from .store import act, one


def handle(db, command):
    op = command['op']
    if op == 'observe':
        prior = one(db, 'SELECT * FROM gateways WHERE id=?', (command['id'],))
        if (prior and command['revision'] <= prior['revision']) or command['capacity'] < 0:
            return {'decision': 'route_observation_denied'}
        db.execute('INSERT INTO gateways VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET '
                   'revision=excluded.revision,capacity=excluded.capacity,healthy=excluded.healthy,'
                   'observed_at=excluded.observed_at',
                   (command['id'], command['revision'], command['capacity'],
                    int(command['healthy']), command['at']))
        return {'decision': 'route_observed'}
    if op == 'publish':
        if not command['targets'] or sum(command['targets'].values()) != command['demand']:
            return {'decision': 'rollout_demand_mismatch'}
        current = one(db, 'SELECT * FROM traffic_rollouts WHERE service=?', (command['service'],))
        if current and command['revision'] <= current['revision']:
            return {'decision': 'stale_rollout'}
        for name, assigned in command['targets'].items():
            target = one(db, 'SELECT * FROM gateways WHERE id=?', (name,))
            if not target or not target['healthy'] or not 0 < assigned <= target['capacity']:
                return {'decision': 'rollout_target_denied', 'gateway': name}
        db.execute('INSERT INTO traffic_rollouts VALUES(?,?) ON CONFLICT(service) DO UPDATE SET '
                   'revision=excluded.revision', (command['service'], command['revision']))
        db.execute('DELETE FROM traffic_assignments WHERE service=?', (command['service'],))
        db.executemany('INSERT INTO traffic_assignments VALUES(?,?,?)',
                       [(command['service'], name, units) for name, units in sorted(command['targets'].items())])
        return {'decision': 'rollout_published'}
    return {'decision': 'unknown_operation'}


def run(db, command):
    return act(db, 'traffic', command, handle)
