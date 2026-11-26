import json,sqlite3
from contextlib import contextmanager
SCHEMA='''
CREATE TABLE IF NOT EXISTS tenant_contracts(tenant TEXT PRIMARY KEY,generation INTEGER,share INTEGER,priority INTEGER,expires INTEGER,state TEXT,approver TEXT);
CREATE TABLE IF NOT EXISTS action_costs(action TEXT PRIMARY KEY,cost INTEGER,priority_ceiling INTEGER);
CREATE TABLE IF NOT EXISTS priority_exceptions(id TEXT PRIMARY KEY,tenant TEXT,action TEXT,level INTEGER,expires INTEGER,approver TEXT,state TEXT);
CREATE TABLE IF NOT EXISTS queue_seats(id TEXT PRIMARY KEY,capacity INTEGER,generation INTEGER,state TEXT);
CREATE TABLE IF NOT EXISTS request_tickets(id TEXT PRIMARY KEY,tenant TEXT,action TEXT,body_hash TEXT,submitted INTEGER,deadline INTEGER,priority INTEGER,cost INTEGER,contract_generation INTEGER,exception_id TEXT,status TEXT,attempt INTEGER);
CREATE TABLE IF NOT EXISTS dispatch_leases(id TEXT PRIMARY KEY,ticket TEXT,attempt INTEGER,seat TEXT,holder TEXT,expires INTEGER,cost INTEGER,borrow_id TEXT,status TEXT);
CREATE TABLE IF NOT EXISTS fairness_cursors(tenant TEXT PRIMARY KEY,served INTEGER,last_at INTEGER);
CREATE TABLE IF NOT EXISTS burst_pools(id TEXT PRIMARY KEY,donor TEXT,capacity INTEGER,available INTEGER,start INTEGER,expires INTEGER,generation INTEGER,state TEXT);
CREATE TABLE IF NOT EXISTS borrow_ledger(id TEXT PRIMARY KEY,pool TEXT,tenant TEXT,lease TEXT,cost INTEGER,state TEXT);
CREATE TABLE IF NOT EXISTS completion_receipts(id TEXT PRIMARY KEY,lease TEXT,attempt INTEGER,result TEXT,at INTEGER);
CREATE TABLE IF NOT EXISTS seat_maintenance(id TEXT PRIMARY KEY,seat TEXT,start INTEGER,end INTEGER,owner TEXT,state TEXT);
CREATE TABLE IF NOT EXISTS gateways(id TEXT PRIMARY KEY,revision INTEGER,capacity INTEGER,healthy INTEGER,observed_at INTEGER);
CREATE TABLE IF NOT EXISTS traffic_rollouts(service TEXT PRIMARY KEY,revision INTEGER);
CREATE TABLE IF NOT EXISTS traffic_assignments(service TEXT,gateway TEXT,units INTEGER,PRIMARY KEY(service,gateway));
CREATE TABLE IF NOT EXISTS fleet_nodes(seat TEXT PRIMARY KEY,zone TEXT,provisioned_at INTEGER);
CREATE TABLE IF NOT EXISTS ingress_sessions(id TEXT PRIMARY KEY,service TEXT,gateway TEXT,revision INTEGER,state TEXT);
CREATE TABLE IF NOT EXISTS capacity_samples(id TEXT PRIMARY KEY,zone TEXT,at INTEGER,nodes INTEGER,units INTEGER,waiting INTEGER);
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,subsystem TEXT,event_id TEXT UNIQUE,payload TEXT,result TEXT);
'''
TABLES=['tenant_contracts','action_costs','priority_exceptions','queue_seats','request_tickets','dispatch_leases','fairness_cursors','burst_pools','borrow_ledger','completion_receipts','seat_maintenance','gateways','traffic_rollouts','traffic_assignments','fleet_nodes','ingress_sessions','capacity_samples']
def connect(path):
    db=sqlite3.connect(path,isolation_level=None);db.row_factory=sqlite3.Row;db.execute('PRAGMA busy_timeout=5000');db.executescript(SCHEMA);return db
def one(db,sql,args=()):
    row=db.execute(sql,args).fetchone();return dict(row) if row else None
def many(db,sql,args=()):return [dict(row) for row in db.execute(sql,args)]
@contextmanager
def tx(db):
    db.execute('BEGIN IMMEDIATE')
    try:yield;db.execute('COMMIT')
    except Exception:db.execute('ROLLBACK');raise
def act(db,sub,x,handler):
    body=json.dumps(x,sort_keys=True,ensure_ascii=False)
    with tx(db):
        old=one(db,'SELECT * FROM events WHERE event_id=?',(x['event_id'],))
        if old:return json.loads(old['result']) if old['payload']==body else {'decision':'event_identity_conflict'}
        result=handler(db,x)
        db.execute('INSERT INTO events(subsystem,event_id,payload,result) VALUES(?,?,?,?)',(sub,x['event_id'],body,json.dumps(result,sort_keys=True,ensure_ascii=False)))
        return result
def replay(path):
    from . import priority,queue,budget,maintenance,traffic,fleet,ingress,capacity
    a=connect(path);b=connect(':memory:');handlers={'priority':priority.run,'queue':queue.run,'budget':budget.run,'maintenance':maintenance.run,'traffic':traffic.run,'fleet':fleet.run,'ingress':ingress.run,'capacity':capacity.run};errors=[];events=many(a,'SELECT * FROM events ORDER BY seq')
    for i,e in enumerate(events,1):
        got=handlers[e['subsystem']](b,json.loads(e['payload']))
        if got!=json.loads(e['result']):errors.append({'event':i})
    for table in TABLES:
        if [tuple(r) for r in a.execute('SELECT * FROM '+table+' ORDER BY rowid')]!=[tuple(r) for r in b.execute('SELECT * FROM '+table+' ORDER BY rowid')]:errors.append({'table':table})
    a.close();b.close();return {'events':len(events),'verified':not errors,'differences':errors}
