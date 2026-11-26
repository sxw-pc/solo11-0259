"""Persist revisioned bandwidth samples for an offline carrier statement."""
from .store import act, one

SCHEMA = '''
CREATE TABLE IF NOT EXISTS link_readings (
    circuit TEXT NOT NULL, bucket INTEGER NOT NULL, revision INTEGER NOT NULL,
    units INTEGER NOT NULL, PRIMARY KEY(circuit, bucket)
);
'''


def handle(db, event):
    if event['op'] != 'record':
        return {'decision': 'unknown_operation'}
    circuit = event['circuit']
    bucket, revision, units = (event[field] for field in ('bucket', 'revision', 'units'))
    if not isinstance(circuit, str) or not circuit or any(type(value) is not int for value in (bucket, revision, units)):
        return {'decision': 'reading_invalid'}
    if bucket < 0 or revision < 1 or units < 0:
        return {'decision': 'reading_invalid'}
    old = one(db, 'SELECT revision FROM link_readings WHERE circuit=? AND bucket=?', (circuit, bucket))
    if old and revision <= old['revision']:
        return {'decision': 'reading_stale'}
    db.execute('INSERT INTO link_readings VALUES(?,?,?,?) ON CONFLICT(circuit,bucket) '
               'DO UPDATE SET revision=excluded.revision,units=excluded.units',
               (circuit, bucket, revision, units))
    return {'decision': 'reading_recorded', 'revision': revision}


def run(db, event):
    return act(db, 'linkmeter', event, handle)
