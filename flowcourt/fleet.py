"""Offline provisioning and removal of controller seats."""
from .store import act, one


def handle(db, command):
    op = command['op']
    if op not in ('provision', 'retire'):
        return {'decision': 'unknown_operation'}
    seat = one(db, 'SELECT * FROM queue_seats WHERE id=?', (command['id'],))
    if op == 'provision':
        if seat or command['capacity'] < 1 or not command.get('zone'):
            return {'decision': 'provision_denied'}
        db.execute('INSERT INTO queue_seats VALUES(?,?,?,?)',
                   (command['id'], command['capacity'], 1, 'active'))
        db.execute('INSERT INTO fleet_nodes VALUES(?,?,?)', (command['id'], command['zone'], command['at']))
        return {'decision': 'seat_provisioned'}
    if not seat or seat['state'] != 'active' or not one(
            db, 'SELECT 1 FROM fleet_nodes WHERE seat=?', (seat['id'],)):
        return {'decision': 'retire_denied'}
    if one(db, "SELECT 1 FROM dispatch_leases WHERE seat=? AND status='active'", (seat['id'],)):
        return {'decision': 'seat_still_in_use'}
    db.execute("UPDATE queue_seats SET state='retired' WHERE id=?", (seat['id'],))
    return {'decision': 'seat_retired'}


def run(db, command):
    return act(db, 'fleet', command, handle)
