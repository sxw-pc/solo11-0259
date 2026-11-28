import json,sqlite3
from contextlib import contextmanager
def nearest_rank(values,percent):
    """Nearest-rank percentile (ceil(n*p/100)) of a numeric sample."""
    ordered=sorted(values);rank=(len(ordered)*percent+99)//100
    return ordered[rank-1]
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
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,subsystem TEXT,event_id TEXT UNIQUE,payload TEXT,result TEXT);
CREATE TABLE IF NOT EXISTS service_probes(id TEXT PRIMARY KEY,service TEXT NOT NULL,at INTEGER NOT NULL,latency INTEGER NOT NULL,kind TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rollout_orders(order_id TEXT PRIMARY KEY,batch TEXT NOT NULL,mode TEXT NOT NULL,decision TEXT NOT NULL,percent INTEGER NOT NULL,"limit" INTEGER NOT NULL,receipt TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rollout_witnesses(order_id TEXT NOT NULL,witness_id TEXT NOT NULL,batch TEXT NOT NULL,ingest TEXT NOT NULL,shape TEXT NOT NULL,archive TEXT NOT NULL,PRIMARY KEY(order_id,witness_id));
'''
TABLES=['tenant_contracts','action_costs','priority_exceptions','queue_seats','request_tickets','dispatch_leases','fairness_cursors','burst_pools','borrow_ledger','completion_receipts','service_probes','rollout_orders','rollout_witnesses']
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
    from . import priority,queue,budget,probe,slo,rollout
    a=connect(path);b=connect(':memory:');handlers={'priority':priority.run,'queue':queue.run,'budget':budget.run,'probe':probe.run,'slo':slo.run,'rollout':rollout.run};errors=[];events=many(a,'SELECT * FROM events ORDER BY seq')
    for i,e in enumerate(events,1):
        got=handlers[e['subsystem']](b,json.loads(e['payload']))
        if got!=json.loads(e['result']):errors.append({'event':i})
    for table in TABLES:
        if [tuple(r) for r in a.execute('SELECT * FROM '+table+' ORDER BY rowid')]!=[tuple(r) for r in b.execute('SELECT * FROM '+table+' ORDER BY rowid')]:errors.append({'table':table})
    a.close();b.close();return {'events':len(events),'verified':not errors,'differences':errors}
