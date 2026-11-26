"""Offline capacity meter and a simple controller for local seat expansion."""
from .store import act, one


def handle(db, command):
    operation = command['op']
    if operation == 'observe':
        zone = command['zone']
        values = one(db, "SELECT COUNT(*) AS nodes, COALESCE(SUM(q.capacity),0) AS units "
                        "FROM fleet_nodes f JOIN queue_seats q ON f.seat=q.id "
                        "WHERE f.zone=? AND q.state='active'", (zone,))
        if not values['nodes'] or command['waiting'] < 0:
            return {'decision': 'capacity_sample_denied'}
        if one(db,'SELECT id FROM capacity_samples WHERE id=?', (command['id'],)):
            return {'decision': 'capacity_sample_conflict'}
        db.execute('INSERT INTO capacity_samples VALUES(?,?,?,?,?,?)',
                   (command['id'], zone, command['at'], values['nodes'], values['units'], command['waiting']))
        return {'decision':'capacity_sampled', **values}
    if operation == 'recommend':
        observed = one(db, 'SELECT * FROM capacity_samples WHERE zone=? AND at<=? '
                           'ORDER BY at DESC,id LIMIT 1', (command['zone'], command['at']))
        if not observed or command['max_age'] < 0 or command['at'] - observed['at'] > command['max_age']:
            return {'decision': 'capacity_sample_required'}
        return {'decision':'capacity_recommended', 'sample':observed['id'],
                'add_units':max(0, observed['waiting']-observed['units'])}
    return {'decision': 'unknown_operation'}


def run(db, command):
    return act(db, 'capacity', command, handle)
