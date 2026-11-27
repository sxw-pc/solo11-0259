import hashlib,json
from .store import act,one
from .queue import digest
SECRET='local-acceptor-mock'
def write_id(ticket,action,body_hash):return digest({'ticket':ticket,'action':action,'body_hash':body_hash})
def seal(value):return hashlib.sha256((json.dumps(value,sort_keys=True,ensure_ascii=False)+SECRET).encode()).hexdigest()
def issue(db,ticket,action,body_hash,lease,attempt,verdict,at):
    wid=write_id(ticket,action,body_hash)
    material={'write_id':wid,'ticket':ticket,'action':action,'body_hash':body_hash,'lease':lease,'attempt':attempt,'verdict':verdict,'at':at}
    cred=dict(material,seal=seal(material))
    db.execute('INSERT INTO acceptance_credentials VALUES(?,?,?,?,?,?,?,?)',(cred['seal'],wid,ticket,lease,attempt,verdict,at,json.dumps(cred,sort_keys=True,ensure_ascii=False)))
    return cred
def verify(db,cred):
    if not isinstance(cred,dict) or 'seal' not in cred:return None
    row=one(db,'SELECT * FROM acceptance_credentials WHERE seal=?',(cred['seal'],))
    if not row:return None
    raw={k:v for k,v in cred.items() if k!='seal'}
    if seal(raw)!=cred['seal']:return None
    ticket=one(db,'SELECT * FROM request_tickets WHERE id=?',(cred['ticket'],))
    if not ticket or cred['action']!=ticket['action'] or cred['body_hash']!=ticket['body_hash']:return None
    lease=one(db,'SELECT * FROM dispatch_leases WHERE id=?',(cred['lease'],))
    if not lease or lease['ticket']!=cred['ticket'] or lease['attempt']!=cred['attempt']:return None
    if cred['verdict']=='applied' and cred['at']>lease['expires']:return None
    effect=one(db,'SELECT * FROM acceptance_effects WHERE write_id=? AND lease=? AND attempt=? AND verdict=?',(cred['write_id'],cred['lease'],cred['attempt'],cred['verdict']))
    if not effect:return None
    return cred
def handle(db,x):
    op=x['op']
    if op=='inject_effect':
        t=one(db,'SELECT * FROM request_tickets WHERE id=?',(x['ticket'],))
        if not t or x['action']!=t['action'] or x['body_hash']!=t['body_hash']:return {'decision':'effect_identity_conflict'}
        lease=one(db,'SELECT * FROM dispatch_leases WHERE id=?',(x['lease'],))
        if not lease or lease['ticket']!=t['id'] or lease['attempt']!=x['attempt'] or lease['holder']!=x['holder']:return {'decision':'effect_identity_conflict'}
        wid=write_id(t['id'],t['action'],t['body_hash'])
        prior=one(db,'SELECT * FROM acceptance_effects WHERE write_id=?',(wid,))
        if prior:
            if prior['verdict']=='applied':return {'decision':'duplicate_effect','write_id':wid,'verdict':'applied','lease':prior['lease'],'attempt':prior['attempt']}
            return {'decision':'effect_identity_conflict'}
        same=one(db,'SELECT * FROM acceptance_effects WHERE lease=? AND attempt=?',(x['lease'],x['attempt']))
        if same:return {'decision':'effect_identity_conflict'}
        db.execute('INSERT INTO acceptance_effects VALUES(?,?,?,?,?,?,?)',(x['event_id'],wid,t['id'],x['lease'],x['attempt'],'applied',x['at']))
        return {'decision':'effect_recorded','write_id':wid,'verdict':'applied'}
    if op=='inject_void':
        t=one(db,'SELECT * FROM request_tickets WHERE id=?',(x['ticket'],))
        if not t or x['action']!=t['action'] or x['body_hash']!=t['body_hash']:return {'decision':'effect_identity_conflict'}
        lease=one(db,'SELECT * FROM dispatch_leases WHERE id=?',(x['lease'],))
        if not lease or lease['ticket']!=t['id'] or lease['attempt']!=x['attempt']:return {'decision':'effect_identity_conflict'}
        wid=write_id(t['id'],t['action'],t['body_hash'])
        prior=one(db,'SELECT * FROM acceptance_effects WHERE write_id=?',(wid,))
        if prior:
            if prior['verdict']=='void':return {'decision':'duplicate_void','write_id':wid,'lease':prior['lease'],'attempt':prior['attempt']}
            return {'decision':'effect_identity_conflict'}
        same=one(db,'SELECT * FROM acceptance_effects WHERE lease=? AND attempt=?',(x['lease'],x['attempt']))
        if same:return {'decision':'effect_identity_conflict'}
        db.execute('INSERT INTO acceptance_effects VALUES(?,?,?,?,?,?,?)',(x['event_id'],wid,t['id'],x['lease'],x['attempt'],'void',x['at']))
        return {'decision':'void_recorded','write_id':wid,'verdict':'void'}
    if op=='submit_write':
        lease=one(db,'SELECT * FROM dispatch_leases WHERE id=?',(x['lease'],))
        if not lease or lease['id']!=x['lease'] or lease['attempt']!=x['attempt'] or lease['holder']!=x['holder']:return {'decision':'submit_unauthorized'}
        t=one(db,'SELECT * FROM request_tickets WHERE id=?',(lease['ticket'],))
        if x['action']!=t['action'] or x['body_hash']!=t['body_hash']:return {'decision':'effect_identity_conflict'}
        wid=write_id(t['id'],t['action'],t['body_hash'])
        if lease['lease_kind']=='conditional':
            return {'decision':'conditional_lease_cannot_write'}
        same=one(db,'SELECT * FROM acceptance_effects WHERE lease=? AND attempt=? AND verdict=?',(x['lease'],x['attempt'],'applied'))
        if same:return {'decision':'duplicate_effect','write_id':wid,'verdict':'applied','lease':same['lease'],'attempt':same['attempt']}
        prior=one(db,'SELECT * FROM acceptance_effects WHERE write_id=?',(wid,))
        if prior:
            if prior['verdict']=='applied':
                return {'decision':'duplicate_effect','write_id':wid,'verdict':'applied','lease':prior['lease'],'attempt':prior['attempt']}
            # 旧轮未生效证明：只有更晚轮次的 firm 新执行权才能产生首份 applied
            if lease['attempt']<=prior['attempt']:
                return {'decision':'void_blocks_effect','write_id':wid,'verdict':'void','lease':prior['lease'],'attempt':prior['attempt']}
        db.execute('INSERT INTO acceptance_effects VALUES(?,?,?,?,?,?,?)',(x['event_id'],wid,t['id'],x['lease'],x['attempt'],'applied',x['at']))
        return {'decision':'effect_recorded','write_id':wid,'verdict':'applied'}
    if op=='issue_credential':
        t=one(db,'SELECT * FROM request_tickets WHERE id=?',(x['ticket'],))
        if not t:return {'decision':'credential_denied'}
        wid=write_id(t['id'],t['action'],t['body_hash'])
        eff=one(db,'SELECT * FROM acceptance_effects WHERE write_id=? AND lease=? AND attempt=?',(wid,x['lease'],x['attempt']))
        if not eff:return {'decision':'credential_denied'}
        old=one(db,'SELECT * FROM acceptance_credentials WHERE write_id=? AND lease=? AND attempt=?',(wid,x['lease'],x['attempt']))
        if old:return {'decision':'duplicate_credential','credential':json.loads(old['payload'])}
        cred=issue(db,t['id'],t['action'],t['body_hash'],x['lease'],x['attempt'],eff['verdict'],eff['at'])
        return {'decision':'credential_issued','verdict':eff['verdict'],'credential':cred}
    return {'decision':'unknown_operation'}
def run(db,x):return act(db,'acceptor',x,handle)
