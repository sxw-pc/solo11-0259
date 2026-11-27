from .store import act,one
from . import acceptor
def release_borrow(db,lease):
    if not lease['borrow_id']:return
    b=one(db,'SELECT * FROM borrow_ledger WHERE id=?',(lease['borrow_id'],))
    if b and b['state']=='active':
        db.execute("UPDATE borrow_ledger SET state='returned' WHERE id=?",(b['id'],))
        db.execute('UPDATE burst_pools SET available=available+? WHERE id=?',(b['cost'],b['pool']))
def apply_claim(db,ticket_id,cred,at):
    t=one(db,'SELECT * FROM request_tickets WHERE id=?',(ticket_id,))
    if t['status'] in ('done','failed'):return {'decision':'ticket_settled'}
    prior=one(db,'SELECT * FROM evidence_claims WHERE ticket=?',(ticket_id,))
    if prior:
        if prior['seal']==cred['seal']:return {'decision':'evidence_duplicate','verdict':prior['verdict']}
        return {'decision':'evidence_conflict'}
    if t['status']=='claimed':return {'decision':'evidence_conflict'}
    db.execute('INSERT INTO evidence_claims VALUES(?,?,?,?,?,?)',(ticket_id,cred['seal'],cred['verdict'],cred['lease'],cred['attempt'],at))
    if cred['verdict']=='applied':
        db.execute("UPDATE request_tickets SET status='claimed' WHERE id=?",(ticket_id,))
        return {'decision':'evidence_claimed','verdict':'applied'}
    return {'decision':'evidence_noted','verdict':'void'}
def handle(db,x):
    op=x['op']
    if op=='pool':
        c=one(db,'SELECT * FROM tenant_contracts WHERE tenant=?',(x['donor'],))
        if not c or c['state']!='active' or x['capacity']<1 or x['expires']<=x['start'] or x['capacity']>c['share']:
            return {'decision':'pool_denied'}
        used=one(db,"SELECT COALESCE(SUM(l.cost),0) n FROM dispatch_leases l JOIN request_tickets t ON t.id=l.ticket WHERE t.tenant=? AND l.status='active'",(x['donor'],))['n']
        lent=one(db,"SELECT COALESCE(SUM(capacity),0) n FROM burst_pools WHERE donor=? AND state='active' AND expires>?",(x['donor'],x['start']))['n']
        if used+lent+x['capacity']>c['share']:
            return {'decision':'donor_share_in_use'}
        old=one(db,'SELECT * FROM burst_pools WHERE id=?',(x['id'],))
        if old:return {'decision':'pool_identity_conflict'}
        db.execute('INSERT INTO burst_pools VALUES(?,?,?,?,?,?,?,?)',(x['id'],x['donor'],x['capacity'],x['capacity'],x['start'],x['expires'],1,'active'))
        return {'decision':'pool_open'}
    if op=='confirm_credential':
        cred=acceptor.verify(db,x['credential'])
        if not cred:return {'decision':'credential_denied'}
        return apply_claim(db,cred['ticket'],cred,x['at'])
    if op=='complete':
        lease=one(db,'SELECT * FROM dispatch_leases WHERE id=?',(x['lease'],))
        if not lease or lease['status']!='active' or lease['attempt']!=x['attempt'] or x['at']>lease['expires'] or x['holder']!=lease['holder'] or x['result'] not in ('success','failed'):
            return {'decision':'receipt_denied'}
        if x['result']=='success' and lease['lease_kind']=='conditional':
            ct=one(db,'SELECT * FROM request_tickets WHERE id=?',(lease['ticket'],))
            if ct['status']=='claimed':return {'decision':'evidence_conflict'}
            cred=acceptor.verify(db,x.get('credential'))
            # 条件执行权只能认领更早轮次已生效的首份效果，不得为自己制造新效果
            if not cred or cred['ticket']!=lease['ticket'] or cred['attempt']>=lease['attempt'] or cred['verdict']!='applied':return {'decision':'credential_denied'}
            claim=apply_claim(db,lease['ticket'],cred,x['at'])
            if claim['decision']=='evidence_conflict':return {'decision':'evidence_conflict'}
            db.execute('INSERT INTO completion_receipts VALUES(?,?,?,?,?)',(x['id'],lease['id'],x['attempt'],'success',x['at']))
            db.execute("UPDATE dispatch_leases SET status='complete' WHERE id=?",(lease['id'],))
            db.execute("UPDATE request_tickets SET status='claimed' WHERE id=?",(lease['ticket'],))
            release_borrow(db,lease)
            return {'decision':'completed','result':'claimed','verdict':cred['verdict']}
        db.execute('INSERT INTO completion_receipts VALUES(?,?,?,?,?)',(x['id'],lease['id'],x['attempt'],x['result'],x['at']))
        db.execute("UPDATE dispatch_leases SET status='complete' WHERE id=?",(lease['id'],))
        db.execute('UPDATE request_tickets SET status=? WHERE id=?',('done' if x['result']=='success' else 'failed',lease['ticket']))
        release_borrow(db,lease)
        return {'decision':'completed','result':x['result']}
    if op=='timeout':
        lease=one(db,'SELECT * FROM dispatch_leases WHERE id=?',(x['lease'],))
        if not lease or lease['status']!='active' or x['at']<=lease['expires']:return {'decision':'not_timed_out'}
        t=one(db,'SELECT * FROM request_tickets WHERE id=?',(lease['ticket'],))
        if t['status']=='claimed':return {'decision':'claim_holds'}
        db.execute("UPDATE dispatch_leases SET status='timed_out' WHERE id=?",(lease['id'],))
        db.execute("UPDATE request_tickets SET status='timed_out' WHERE id=?",(lease['ticket'],))
        release_borrow(db,lease)
        return {'decision':'timed_out'}
    if op=='freeze_pool':
        p=one(db,'SELECT * FROM burst_pools WHERE id=?',(x['id'],))
        if not p or p['state']!='active' or x['generation']<=p['generation']:return {'decision':'freeze_denied'}
        db.execute("UPDATE burst_pools SET state='frozen',generation=? WHERE id=?",(x['generation'],x['id']))
        return {'decision':'pool_frozen','outstanding':one(db,"SELECT COUNT(*) n FROM borrow_ledger WHERE pool=? AND state='active'",(x['id'],))['n']}
    return {'decision':'unknown_operation'}
def run(db,x):return act(db,'budget',x,handle)
