"""Book planned downtime for a physical seat in the offline queue."""
from .store import act, many, one


def closed_for(db, seat, start, end):
    return one(
        db,
        "SELECT id FROM seat_maintenance WHERE seat=? AND state='booked' "
        "AND start<? AND end>? ORDER BY start,id LIMIT 1",
        (seat, end, start),
    )


def handle(db, command):
    operation = command['op']
    if operation == 'calendar':
        entries = many(db, 'SELECT * FROM seat_maintenance WHERE seat=? ORDER BY start,id',
                       (command['seat'],))
        return {'decision': 'maintenance_calendar', 'entries': entries}

    booking = one(db, 'SELECT * FROM seat_maintenance WHERE id=?', (command['id'],))
    if operation == 'cancel':
        if not booking or booking['state'] != 'booked' or command['at'] >= booking['start']:
            return {'decision': 'maintenance_cancel_denied'}
        db.execute("UPDATE seat_maintenance SET state='cancelled' WHERE id=?", (booking['id'],))
        return {'decision': 'maintenance_cancelled'}
    if operation != 'reserve':
        return {'decision': 'unknown_operation'}
    seat = one(db, 'SELECT * FROM queue_seats WHERE id=?', (command['seat'],))
    start, end = command['start'], command['end']
    if booking or not seat or seat['state'] != 'active' or not command.get('owner'):
        return {'decision': 'invalid_maintenance_booking'}
    if command['at'] > start or start >= end:
        return {'decision': 'invalid_maintenance_window'}
    conflict = closed_for(db, seat['id'], start, end)
    if conflict:
        return {'decision': 'maintenance_overlaps', 'booking': conflict['id']}
    lease = one(db, "SELECT id FROM dispatch_leases WHERE seat=? AND status='active' "
                    'AND expires>? ORDER BY expires DESC,id LIMIT 1', (seat['id'], start))
    if lease:
        return {'decision': 'maintenance_seat_busy', 'lease': lease['id']}
    db.execute('INSERT INTO seat_maintenance VALUES(?,?,?,?,?,?)',
               (command['id'], seat['id'], start, end, command['owner'], 'booked'))
    return {'decision': 'maintenance_booked'}


def run(db, command):
    return act(db, 'maintenance', command, handle)
