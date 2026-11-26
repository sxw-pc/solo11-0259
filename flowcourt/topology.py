"""Maintain directed links in an offline forwarding exercise."""
from .store import act


def handle(db, command):
    if command['op'] != 'link':
        return {'decision': 'unknown_operation'}
    source, target, state = (command.get(key) for key in ('source', 'target', 'state'))
    if (not isinstance(source, str) or not source or not isinstance(target, str)
            or not target or target == source or state not in ('up', 'down')):
        return {'decision': 'link_denied'}
    db.execute('INSERT INTO fabric_links VALUES(?,?,?) '
               'ON CONFLICT(source,target) DO UPDATE SET state=excluded.state',
               (source, target, state))
    return {'decision': 'link_recorded', 'state': state}


def run(db, command):
    return act(db, 'topology', command, handle)
