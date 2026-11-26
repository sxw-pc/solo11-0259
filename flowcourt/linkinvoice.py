"""Write a local bandwidth invoice using shared carrier bucket numbers."""
import json

from .store import act, many, one

SCHEMA = '''
CREATE TABLE IF NOT EXISTS link_statements (
    id TEXT PRIMARY KEY, start_bucket INTEGER NOT NULL, end_bucket INTEGER NOT NULL,
    billed_units INTEGER NOT NULL, rate INTEGER NOT NULL, readings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS link_payments (
    statement TEXT PRIMARY KEY REFERENCES link_statements(id), payer TEXT NOT NULL, amount INTEGER NOT NULL
);
'''


def handle(db, event):
    if event['op'] == 'pay':
        statement = one(db, 'SELECT billed_units,rate FROM link_statements WHERE id=?', (event['id'],))
        if not statement or not isinstance(event['payer'], str) or not event['payer']:
            return {'decision': 'payment_denied'}
        if one(db, 'SELECT statement FROM link_payments WHERE statement=?', (event['id'],)):
            return {'decision': 'statement_already_paid'}
        amount = statement['billed_units'] * statement['rate']
        if type(event['amount']) is not int or event['amount'] != amount:
            return {'decision': 'payment_denied'}
        db.execute('INSERT INTO link_payments VALUES(?,?,?)', (event['id'], event['payer'], amount))
        return {'decision': 'statement_paid', 'amount': amount}
    if event['op'] == 'read':
        row = one(db, 'SELECT * FROM link_statements WHERE id=?', (event['id'],))
        if not row:
            return {'decision': 'statement_missing'}
        return {'decision': 'statement_ready', 'billed_units': row['billed_units'],
                'amount': row['rate'] * row['billed_units'], 'readings': json.loads(row['readings'])}
    if event['op'] != 'issue':
        return {'decision': 'unknown_operation'}
    start, end, percentile, rate = (event[field] for field in ('start', 'end', 'percentile', 'rate'))
    circuits = event['circuits']
    if (any(type(value) is not int for value in (start, end, percentile, rate))
            or not (0 <= start < end and 1 <= percentile <= 100 and rate >= 0)
            or not isinstance(circuits, list) or not circuits
            or any(not isinstance(circuit, str) or not circuit for circuit in circuits)
            or len(set(circuits)) != len(circuits)):
        return {'decision': 'statement_invalid'}
    if one(db, 'SELECT id FROM link_statements WHERE id=?', (event['id'],)):
        return {'decision': 'statement_exists'}
    totals = [0] * (end - start)
    readings = []
    for circuit in sorted(circuits):
        rows = many(db, 'SELECT * FROM link_readings WHERE circuit=? AND bucket>=? AND bucket<? ORDER BY bucket',
                    (circuit, start, end))
        if len(rows) != end - start:
            return {'decision': 'statement_missing_readings', 'circuit': circuit}
        for reading in rows:
            totals[reading['bucket'] - start] += reading['units']
            readings.append(reading)
    rank = (len(totals) * percentile + 99) // 100
    billed = sorted(totals)[rank - 1]
    db.execute('INSERT INTO link_statements VALUES(?,?,?,?,?,?)',
               (event['id'], start, end, billed, rate, json.dumps(readings, sort_keys=True)))
    return {'decision': 'statement_issued', 'billed_units': billed, 'amount': billed * rate}


def run(db, event):
    return act(db, 'linkinvoice', event, handle)
