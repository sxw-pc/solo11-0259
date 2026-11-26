"""An offline ingress client with one explicit gateway assignment per session."""
from .store import act, one


def handle(db, command):
    operation = command['op']
    session = one(db, 'SELECT * FROM ingress_sessions WHERE id=?', (command['id'],))
    if operation == 'close':
        if not session or session['state'] != 'active':
            return {'decision': 'session_not_active'}
        db.execute("UPDATE ingress_sessions SET state='closed' WHERE id=?", (session['id'],))
        return {'decision': 'session_closed'}
    if operation == 'request':
        if not session or session['state'] != 'active':
            return {'decision': 'session_not_active'}
        gateway = one(db, 'SELECT * FROM gateways WHERE id=?', (session['gateway'],))
        if not gateway['healthy']:
            return {'decision': 'gateway_unavailable'}
        return {'decision':'served', 'gateway':session['gateway'], 'revision':session['revision']}
    if operation != 'open':
        return {'decision': 'unknown_operation'}
    if session:
        return {'decision': 'session_identity_conflict'}
    service, gateway_id = command['service'], command['gateway']
    rollout = one(db, 'SELECT revision FROM traffic_rollouts WHERE service=?', (service,))
    allocation = one(db, 'SELECT units FROM traffic_assignments WHERE service=? AND gateway=?',
                     (service, gateway_id))
    gateway = one(db, 'SELECT healthy FROM gateways WHERE id=?', (gateway_id,))
    if not rollout or not allocation or not gateway or not gateway['healthy']:
        return {'decision': 'no_ingress_route'}
    active = one(db, "SELECT COUNT(*) n FROM ingress_sessions WHERE service=? AND gateway=? AND state='active'",
                 (service, gateway_id))['n']
    if active >= allocation['units']:
        return {'decision': 'ingress_limit'}
    db.execute('INSERT INTO ingress_sessions VALUES(?,?,?,?,?)',
               (command['id'], service, gateway_id, rollout['revision'], 'active'))
    return {'decision': 'session_opened', 'revision': rollout['revision']}


def run(db, command):
    return act(db, 'ingress', command, handle)
