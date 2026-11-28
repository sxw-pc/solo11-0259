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
CREATE TABLE IF NOT EXISTS fabric_links(source TEXT NOT NULL,target TEXT NOT NULL,state TEXT NOT NULL,PRIMARY KEY(source,target));
CREATE TABLE IF NOT EXISTS forwarding_tables(router TEXT PRIMARY KEY,routes TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cutover_plans(plan_id TEXT PRIMARY KEY,mandate TEXT NOT NULL,phase TEXT NOT NULL,routers TEXT NOT NULL,destinations TEXT NOT NULL,swap_order TEXT NOT NULL,protected_dest TEXT,initial_routes TEXT NOT NULL,target_routes TEXT NOT NULL,gate_state TEXT NOT NULL,queue_seq INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS cutover_entries(plan_id TEXT NOT NULL,router TEXT NOT NULL,destination TEXT NOT NULL,generation TEXT NOT NULL,next_hop TEXT NOT NULL,kind TEXT NOT NULL,PRIMARY KEY(plan_id,router,destination,generation));
CREATE TABLE IF NOT EXISTS cutover_packets(packet_id TEXT NOT NULL,plan_id TEXT NOT NULL,destination TEXT NOT NULL,generation TEXT,ingress TEXT NOT NULL,current_node TEXT NOT NULL,status TEXT NOT NULL,visited TEXT NOT NULL,blocked_target TEXT,queue_order INTEGER,PRIMARY KEY(plan_id,packet_id));
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,subsystem TEXT,event_id TEXT UNIQUE,payload TEXT,result TEXT);
'''
TABLES=['tenant_contracts','action_costs','priority_exceptions','queue_seats','request_tickets','dispatch_leases','fairness_cursors','burst_pools','borrow_ledger','completion_receipts','fabric_links','forwarding_tables','cutover_plans','cutover_entries','cutover_packets']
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
    from . import priority,queue,budget,topology,forward,cutover
    a=connect(path);b=connect(':memory:');handlers={'priority':priority.run,'queue':queue.run,'budget':budget.run,'topology':topology.run,'forward':forward.run,'cutover':cutover.run};errors=[];events=many(a,'SELECT * FROM events ORDER BY seq')
    for i,e in enumerate(events,1):
        got=handlers[e['subsystem']](b,json.loads(e['payload']))
        if got!=json.loads(e['result']):errors.append({'event':i})
    for table in TABLES:
        if [tuple(r) for r in a.execute('SELECT * FROM '+table+' ORDER BY rowid')]!=[tuple(r) for r in b.execute('SELECT * FROM '+table+' ORDER BY rowid')]:errors.append({'table':table})
    a.close();b.close();return {'events':len(events),'verified':not errors,'differences':errors}
