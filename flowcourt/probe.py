"""Store synthetic service-probe outcomes from local fixture runs."""
from .store import act, one


def handle(db, command):
    if command['op']!='record':
        return {'decision':'unknown_operation'}
    service,probe,at,latency,kind=(command[k] for k in ('service','id','at','latency','kind'))
    if not service or not probe or kind not in ('completed','timeout') or any(type(n) is not int or n<0 for n in (at,latency)):
        return {'decision':'probe_denied'}
    if one(db,'SELECT id FROM service_probes WHERE id=?',(probe,)):
        return {'decision':'probe_conflict'}
    db.execute('INSERT INTO service_probes VALUES(?,?,?,?,?)',(probe,service,at,latency,kind))
    return {'decision':'probe_recorded','kind':kind}


def run(db, command):
    return act(db,'probe',command,handle)
