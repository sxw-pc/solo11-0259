"""Compute a sample latency objective from completed synthetic probes."""
from .store import act, many


def handle(db, command):
    if command['op']!='evaluate':
        return {'decision':'unknown_operation'}
    start,stop,percent,limit=(command[k] for k in ('start','stop','percent','limit'))
    if any(type(n) is not int for n in (start,stop,percent,limit)) or not (0<=start<stop and 0<percent<=100 and limit>=0):
        return {'decision':'slo_denied'}
    records=many(db,'SELECT latency,kind FROM service_probes WHERE service=? AND at>=? AND at<? ORDER BY latency,id',
                 (command['service'],start,stop))
    ages=[row['latency'] for row in records if row['kind']=='completed']
    if not ages:
        return {'decision':'slo_probe_required','timeouts':len(records)}
    nearest_rank=(len(ages)*percent+99)//100
    percentile=ages[nearest_rank-1]
    return {'decision':'latency_objective_met' if percentile<=limit else 'latency_objective_missed',
            'latency':percentile,'completions':len(ages),'timeouts':len(records)-len(ages)}


def run(db, command):
    return act(db,'slo',command,handle)
