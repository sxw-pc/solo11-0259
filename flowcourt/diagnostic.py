"""Operate offline end-to-end meters without exposing internal route state."""
from .forward import trace, valid_name
from .store import act, one


def handle(db, command):
    operation, meter = command.get('op'), command.get('meter')
    if not valid_name(meter):
        return {'decision': 'diagnostic_denied'}
    if operation == 'attach':
        source, destination = command.get('source'), command.get('destination')
        if not valid_name(source) or not valid_name(destination) or source == destination:
            return {'decision': 'diagnostic_denied'}
        if one(db, 'SELECT 1 FROM diagnostic_meters WHERE id=?', (meter,)):
            return {'decision': 'diagnostic_meter_exists'}
        db.execute('INSERT INTO diagnostic_meters VALUES(?,?,?)', (meter, source, destination))
        return {'decision': 'diagnostic_attached', 'meter': meter}
    if operation != 'measure':
        return {'decision': 'unknown_operation'}
    row = one(db, 'SELECT source,destination FROM diagnostic_meters WHERE id=?', (meter,))
    if not row:
        return {'decision': 'diagnostic_meter_missing'}
    state = 'pass' if trace(db, row)['decision'] == 'forwarding_delivered' else 'fail'
    db.execute('INSERT INTO diagnostic_readings VALUES(?,?,?)', (command['event_id'], meter, state))
    return {'decision': 'diagnostic_measured', 'meter': meter, 'result': state}


def run(db, command):
    return act(db, 'diagnostic', command, handle)
