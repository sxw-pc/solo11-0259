"""Offline provisioning, placement and removal of controller seats."""
from .store import act, one


def _capable(db, seat, shard):
    return one(db, 'SELECT 1 FROM seat_capabilities WHERE seat=? AND shard=?', (seat, shard)) is not None


def handle(db, command):
    op = command['op']
    if op not in ('provision', 'retire', 'topology', 'primary'):
        return {'decision': 'unknown_operation'}
    if op == 'provision':
        seat = one(db, 'SELECT * FROM queue_seats WHERE id=?', (command['id'],))
        if seat or command['capacity'] < 1 or not command.get('zone'):
            return {'decision': 'provision_denied'}
        db.execute('INSERT INTO queue_seats VALUES(?,?,?,?)',
                   (command['id'], command['capacity'], 1, 'active'))
        db.execute('INSERT INTO fleet_nodes VALUES(?,?,?)', (command['id'], command['zone'], command['at']))
        return {'decision': 'seat_provisioned'}
    if op == 'topology':
        seat = one(db, 'SELECT * FROM queue_seats WHERE id=?', (command['id'],))
        if not seat or seat['state'] != 'active' or not command.get('domain') or not command.get('shards'):
            return {'decision': 'topology_denied'}
        if one(db, 'SELECT 1 FROM seat_domains WHERE seat=?', (seat['id'],)):
            return {'decision': 'topology_conflict'}
        db.execute('INSERT INTO seat_domains VALUES(?,?)', (seat['id'], command['domain']))
        db.executemany('INSERT INTO seat_capabilities VALUES(?,?)',
                       [(seat['id'], shard) for shard in sorted(set(command['shards']))])
        return {'decision': 'topology_registered',
                'shards': sorted(set(command['shards']))}
    if op == 'primary':
        seat = one(db, 'SELECT * FROM queue_seats WHERE id=?', (command['id'],))
        if not seat or seat['state'] != 'active' or not _capable(db, seat['id'], command['shard']):
            return {'decision': 'primary_denied'}
        old = one(db, 'SELECT * FROM shard_primaries WHERE shard=?', (command['shard'],))
        if old and old['seat'] == seat['id']:
            return {'decision': 'primary_unchanged', 'shard': command['shard']}
        db.execute('INSERT INTO shard_primaries VALUES(?,?) ON CONFLICT(shard) DO UPDATE SET seat=excluded.seat',
                   (command['shard'], seat['id']))
        return {'decision': 'primary_registered', 'shard': command['shard'], 'seat': seat['id']}
    seat = one(db, 'SELECT * FROM queue_seats WHERE id=?', (command['id'],))
    if not seat or seat['state'] != 'active' or not one(
            db, 'SELECT 1 FROM fleet_nodes WHERE seat=?', (seat['id'],)):
        return {'decision': 'retire_denied'}
    primary = one(db, 'SELECT shard FROM shard_primaries WHERE seat=? ORDER BY shard LIMIT 1', (seat['id'],))
    if primary:
        return {'decision': 'seat_still_primary', 'shard': primary['shard']}
    if one(db, "SELECT 1 FROM dispatch_leases WHERE seat=? AND status='active'", (seat['id'],)):
        return {'decision': 'seat_still_in_use'}
    db.execute("UPDATE queue_seats SET state='retired' WHERE id=?", (seat['id'],))
    return {'decision': 'seat_retired'}


def run(db, command):
    return act(db, 'fleet', command, handle)
