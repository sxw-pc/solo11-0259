import hashlib,json
from .store import act,one,many
def digest(value):return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
def handle(db,x):
    op=x['op']
    if op=='seat':
        old=one(db,'SELECT * FROM queue_seats WHERE id=?',(x['id'],))
        if old and x['generation']<=old['generation']:return {'decision':'stale_seat'}
        if x['capacity']<1:return {'decision':'invalid_seat'}
        db.execute('INSERT INTO queue_seats VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET capacity=excluded.capacity,generation=excluded.generation,state=excluded.state',(x['id'],x['capacity'],x['generation'],'active'))
        return {'decision':'seat_ready'}
    if op=='submit':
        old=one(db,'SELECT * FROM request_tickets WHERE id=?',(x['id'],))
        body=digest(x['body'])
        if old:return {'decision':'ticket_reused' if old['body_hash']==body and old['tenant']==x['tenant'] and old['action']==x['action'] else 'ticket_identity_conflict'}
        c=one(db,'SELECT * FROM tenant_contracts WHERE tenant=?',(x['tenant'],))
        cost=one(db,'SELECT * FROM action_costs WHERE action=?',(x['action'],))
        if not c or c['state']!='active' or c['expires']<=x['at'] or not cost or x['deadline']<=x['at']:
            return {'decision':'ticket_denied'}
        exception=one(db,"SELECT * FROM priority_exceptions WHERE id=? AND tenant=? AND action=? AND state='active' AND expires>?",(x.get('exception'),x['tenant'],x['action'],x['at'])) if x.get('exception') else None
        if x.get('exception') and not exception:return {'decision':'exception_unavailable'}
        level=exception['level'] if exception else c['priority']
        db.execute('INSERT INTO request_tickets VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(x['id'],x['tenant'],x['action'],body,x['at'],x['deadline'],level,cost['cost'],c['generation'],exception['id'] if exception else None,'waiting',1))
        return {'decision':'queued','priority':level}
    if op=='grant':
        t=one(db,'SELECT * FROM request_tickets WHERE id=?',(x['ticket'],))
        if not t:return {'decision':'grant_denied'}
        if x['mode'] not in ('renew','exclusive'):return {'decision':'grant_denied'}
        g=one(db,'SELECT * FROM ticket_grants WHERE ticket=?',(t['id'],))
        if g:
            if g['mode']==x['mode']:return {'decision':'grant_duplicate','mode':g['mode']}
            return {'decision':'grant_conflict'}
        db.execute('INSERT INTO ticket_grants VALUES(?,?,?)',(t['id'],x['mode'],x['at']))
        return {'decision':'grant_active','mode':x['mode']}
    if op=='query':
        t=one(db,'SELECT * FROM request_tickets WHERE id=?',(x['ticket'],))
        if not t:return {'decision':'query_unknown'}
        g=one(db,'SELECT * FROM ticket_grants WHERE ticket=?',(t['id'],))
        claim=one(db,'SELECT * FROM evidence_claims WHERE ticket=?',(t['id'],))
        return {'decision':'ticket_state','ticket':t['id'],'status':t['status'],'attempt':t['attempt'],'grant':g['mode'] if g else None,'evidence':claim['verdict'] if claim else None}
    if op=='dispatch':
        seat=one(db,'SELECT * FROM queue_seats WHERE id=?',(x['seat'],))
        if not seat or seat['state']!='active' or x['expires']<=x['at']:return {'decision':'seat_unavailable'}
        occupied=one(db,"SELECT COUNT(*) n FROM dispatch_leases WHERE seat=? AND status='active'",(x['seat'],))['n']
        if occupied>=seat['capacity']:return {'decision':'seat_full'}
        candidates=many(db,"SELECT t.*,COALESCE(f.served,0) served FROM request_tickets t LEFT JOIN fairness_cursors f ON f.tenant=t.tenant WHERE t.status='waiting' AND t.deadline>=? ORDER BY t.priority DESC,served ASC,t.submitted ASC,t.id ASC",(x['at'],))
        if not candidates:return {'decision':'no_waiting_ticket'}
        t=None
        for candidate in candidates:
            contract=one(db,'SELECT * FROM tenant_contracts WHERE tenant=?',(candidate['tenant'],))
            if not contract or contract['state']!='active' or contract['generation']!=candidate['contract_generation']:
                t=candidate;break
            used=one(db,"SELECT COALESCE(SUM(l.cost),0) n FROM dispatch_leases l JOIN request_tickets q ON q.id=l.ticket WHERE q.tenant=? AND l.status='active'",(candidate['tenant'],))['n']
            lent=one(db,"SELECT COALESCE(SUM(capacity),0) n FROM burst_pools WHERE donor=? AND state='active' AND expires>?",(candidate['tenant'],x['at']))['n']
            pool=one(db,'SELECT * FROM burst_pools WHERE id=?',(x.get('pool'),)) if x.get('pool') else None
            can_borrow=(pool and pool['state']=='active' and pool['donor']!=candidate['tenant'] and pool['start']<=x['at']<pool['expires'] and pool['available']>=candidate['cost'])
            if used+lent+candidate['cost']<=contract['share'] or can_borrow:
                t=candidate;break
        if t is None:return {'decision':'share_exhausted','ticket':candidates[0]['id']}
        c=one(db,'SELECT * FROM tenant_contracts WHERE tenant=?',(t['tenant'],))
        if not c or c['state']!='active' or c['expires']<=x['at']:
            db.execute("UPDATE request_tickets SET status='reclassify' WHERE id=?",(t['id'],))
            return {'decision':'contract_changed','ticket':t['id']}
        if c['generation']!=t['contract_generation']:
            if t['attempt']>1:
                db.execute("UPDATE request_tickets SET contract_generation=? WHERE id=?",(c['generation'],t['id']))
                t=one(db,'SELECT * FROM request_tickets WHERE id=?',(t['id'],))
            else:
                db.execute("UPDATE request_tickets SET status='reclassify' WHERE id=?",(t['id'],))
                return {'decision':'contract_changed','ticket':t['id']}
        if t['exception_id']:
            e=one(db,'SELECT * FROM priority_exceptions WHERE id=?',(t['exception_id'],))
            if not e or e['state']!='active' or e['expires']<=x['at']:
                if t['attempt']>1:
                    db.execute("UPDATE request_tickets SET exception_id=NULL,priority=? WHERE id=?",(c['priority'],t['id']))
                    t=one(db,'SELECT * FROM request_tickets WHERE id=?',(t['id'],))
                else:
                    db.execute("UPDATE request_tickets SET status='reclassify' WHERE id=?",(t['id'],))
                    return {'decision':'exception_expired','ticket':t['id']}
        tenant_used=one(db,"SELECT COALESCE(SUM(l.cost),0) n FROM dispatch_leases l JOIN request_tickets t ON t.id=l.ticket WHERE t.tenant=? AND l.status='active'",(t['tenant'],))['n']
        donor_reserved=one(db,"SELECT COALESCE(SUM(capacity),0) n FROM burst_pools WHERE donor=? AND state='active' AND expires>?",(t['tenant'],x['at']))['n']
        borrow=None
        if tenant_used+donor_reserved+t['cost']>c['share']:
            pool=one(db,'SELECT * FROM burst_pools WHERE id=?',(x.get('pool'),)) if x.get('pool') else None
            if not pool or pool['state']!='active' or pool['donor']==t['tenant'] or not pool['start']<=x['at']<pool['expires'] or pool['available']<t['cost']:
                return {'decision':'share_exhausted','ticket':t['id']}
            borrow=x['id']+'-borrow'
            db.execute('UPDATE burst_pools SET available=available-? WHERE id=?',(t['cost'],pool['id']))
            db.execute('INSERT INTO borrow_ledger VALUES(?,?,?,?,?,?)',(borrow,pool['id'],t['tenant'],x['id'],t['cost'],'active'))
        g=one(db,'SELECT * FROM ticket_grants WHERE ticket=?',(t['id'],))
        claim=one(db,"SELECT * FROM evidence_claims WHERE ticket=? AND verdict='void'",(t['id'],))
        lease_kind='firm' if claim or not g or g['mode']!='renew' else 'conditional'
        db.execute("INSERT INTO dispatch_leases VALUES(?,?,?,?,?,?,?,?,?,?)",(x['id'],t['id'],t['attempt'],seat['id'],x['holder'],x['expires'],t['cost'],borrow,'active',lease_kind))
        db.execute("UPDATE request_tickets SET status='dispatched' WHERE id=?",(t['id'],))
        db.execute('INSERT INTO fairness_cursors VALUES(?,?,?) ON CONFLICT(tenant) DO UPDATE SET served=served+excluded.served,last_at=excluded.last_at',(t['tenant'],t['cost'],x['at']))
        return {'decision':'dispatched','ticket':t['id'],'borrow':borrow,'lease_kind':lease_kind}
    if op=='retry':
        t=one(db,'SELECT * FROM request_tickets WHERE id=?',(x['ticket'],))
        if not t or t['status']!='timed_out' or t['deadline']<=x['at']:return {'decision':'retry_denied'}
        claim=one(db,'SELECT * FROM evidence_claims WHERE ticket=?',(t['id'],))
        if claim and claim['verdict']=='applied':return {'decision':'retry_denied','reason':'effect_claimed'}
        g=one(db,'SELECT * FROM ticket_grants WHERE ticket=?',(t['id'],))
        mode=g['mode'] if g else 'renew'
        if claim and claim['verdict']=='void':
            db.execute("UPDATE request_tickets SET status='waiting',attempt=attempt+1 WHERE id=?",(t['id'],))
            return {'decision':'retry_queued','attempt':t['attempt']+1,'lease_kind':'firm','mode':mode}
        if mode=='exclusive':
            return {'decision':'retry_held','mode':'exclusive','reason':'awaiting_void_proof'}
        db.execute("UPDATE request_tickets SET status='waiting',attempt=attempt+1 WHERE id=?",(t['id'],))
        return {'decision':'retry_queued','attempt':t['attempt']+1,'lease_kind':'conditional','mode':'renew'}
    return {'decision':'unknown_operation'}
def run(db,x):return act(db,'queue',x,handle)
