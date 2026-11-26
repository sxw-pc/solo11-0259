from .store import act,one
def handle(db,x):
    op=x['op']
    if op=='contract':
        old=one(db,'SELECT * FROM tenant_contracts WHERE tenant=?',(x['tenant'],))
        if old and x['generation']<=old['generation']:return {'decision':'stale_contract'}
        if x['share']<0 or x['priority']<0 or x['expires']<=x['at'] or not x.get('approver'):return {'decision':'invalid_contract'}
        db.execute('INSERT INTO tenant_contracts VALUES(?,?,?,?,?,?,?) ON CONFLICT(tenant) DO UPDATE SET generation=excluded.generation,share=excluded.share,priority=excluded.priority,expires=excluded.expires,state=excluded.state,approver=excluded.approver',(x['tenant'],x['generation'],x['share'],x['priority'],x['expires'],'active',x['approver']))
        if old:db.execute("UPDATE request_tickets SET status='reclassify' WHERE tenant=? AND status='waiting'",(x['tenant'],))
        if old and x['share']<old['share']:
            db.execute("UPDATE burst_pools SET state='frozen' WHERE donor=? AND state='active'",(x['tenant'],))
        return {'decision':'contract_active','reclassify':bool(old)}
    if op=='cost':
        if x['cost']<=0 or x['ceiling']<0:return {'decision':'invalid_cost'}
        old=one(db,'SELECT * FROM action_costs WHERE action=?',(x['action'],))
        if old:return {'decision':'cost_conflict'}
        db.execute('INSERT INTO action_costs VALUES(?,?,?)',(x['action'],x['cost'],x['ceiling']))
        return {'decision':'cost_registered'}
    if op=='exception':
        c=one(db,'SELECT * FROM tenant_contracts WHERE tenant=?',(x['tenant'],))
        cost=one(db,'SELECT * FROM action_costs WHERE action=?',(x['action'],))
        if not c or not cost or c['state']!='active' or x['level']<=c['priority'] or x['level']>cost['priority_ceiling'] or x['expires']<=x['at'] or not x.get('approver'):
            return {'decision':'exception_denied'}
        db.execute('INSERT INTO priority_exceptions VALUES(?,?,?,?,?,?,?)',(x['id'],x['tenant'],x['action'],x['level'],x['expires'],x['approver'],'active'))
        return {'decision':'exception_active'}
    if op=='reclassify':
        t=one(db,'SELECT * FROM request_tickets WHERE id=?',(x['ticket'],))
        c=one(db,'SELECT * FROM tenant_contracts WHERE tenant=?',(t['tenant'],)) if t else None
        if not t or t['status']!='reclassify' or not c or c['expires']<=x['at']:
            return {'decision':'reclassify_denied'}
        db.execute("UPDATE request_tickets SET contract_generation=?,priority=?,status='waiting' WHERE id=?",(c['generation'],c['priority'],t['id']))
        return {'decision':'ticket_reclassified','priority':c['priority']}
    if op=='revoke':
        c=one(db,'SELECT * FROM tenant_contracts WHERE tenant=?',(x['tenant'],))
        if not c or x['generation']<=c['generation']:return {'decision':'stale_revoke'}
        db.execute("UPDATE tenant_contracts SET generation=?,state='revoked' WHERE tenant=?",(x['generation'],x['tenant']))
        db.execute("UPDATE request_tickets SET status='blocked' WHERE tenant=? AND status IN ('waiting','reclassify')",(x['tenant'],))
        db.execute("UPDATE burst_pools SET state='frozen' WHERE donor=? AND state='active'",(x['tenant'],))
        return {'decision':'contract_revoked'}
    return {'decision':'unknown_operation'}
def run(db,x):return act(db,'priority',x,handle)
