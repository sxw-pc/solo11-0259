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
CREATE TABLE IF NOT EXISTS ticket_grants(ticket TEXT PRIMARY KEY,mode TEXT,granted_at INTEGER);
CREATE TABLE IF NOT EXISTS evidence_claims(ticket TEXT PRIMARY KEY,seal TEXT,verdict TEXT,lease TEXT,attempt INTEGER,claimed_at INTEGER);
CREATE TABLE IF NOT EXISTS acceptance_effects(event_id TEXT PRIMARY KEY,write_id TEXT,ticket TEXT,lease TEXT,attempt INTEGER,verdict TEXT,at INTEGER);
CREATE TABLE IF NOT EXISTS acceptance_credentials(seal TEXT PRIMARY KEY,write_id TEXT,ticket TEXT,lease TEXT,attempt INTEGER,verdict TEXT,at INTEGER,payload TEXT);
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,subsystem TEXT,event_id TEXT UNIQUE,payload TEXT,result TEXT);
'''
UNIQUE_INDEX='CREATE UNIQUE INDEX IF NOT EXISTS idx_effect_lease_applied ON acceptance_effects(lease,attempt) WHERE verdict=\'applied\''
TABLES=['tenant_contracts','action_costs','priority_exceptions','queue_seats','request_tickets','dispatch_leases','fairness_cursors','burst_pools','borrow_ledger','completion_receipts','ticket_grants','evidence_claims','acceptance_effects','acceptance_credentials']
def connect(path):
    db=sqlite3.connect(path,isolation_level=None);db.row_factory=sqlite3.Row;db.execute('PRAGMA busy_timeout=5000');db.executescript(SCHEMA)
    cols={r['name'] for r in db.execute('PRAGMA table_info(dispatch_leases)')}
    if 'lease_kind' not in cols:db.execute("ALTER TABLE dispatch_leases ADD COLUMN lease_kind TEXT NOT NULL DEFAULT 'firm'")
    db.execute(UNIQUE_INDEX)
    return db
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
    from . import priority,queue,budget,acceptor
    a=connect(path);b=connect(':memory:');handlers={'priority':priority.run,'queue':queue.run,'budget':budget.run,'acceptor':acceptor.run};errors=[];events=many(a,'SELECT * FROM events ORDER BY seq')
    for i,e in enumerate(events,1):
        got=handlers[e['subsystem']](b,json.loads(e['payload']))
        if got!=json.loads(e['result']):errors.append({'event':i})
    for table in TABLES:
        acols=[r['name'] for r in a.execute('PRAGMA table_info('+table+')')]
        bcols=[r['name'] for r in b.execute('PRAGMA table_info('+table+')')]
        common=[c for c in bcols if c in acols]
        sel=','.join(common)
        if [tuple(r) for r in a.execute('SELECT '+sel+' FROM '+table+' ORDER BY rowid')]!=[tuple(r) for r in b.execute('SELECT '+sel+' FROM '+table+' ORDER BY rowid')]:errors.append({'table':table})
    a.close();b.close();return {'events':len(events),'verified':not errors,'differences':errors}
