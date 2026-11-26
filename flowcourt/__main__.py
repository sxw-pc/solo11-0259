import argparse,json
from pathlib import Path
from .store import connect,replay,many
from . import priority,queue,budget,maintenance,traffic,fleet,ingress,capacity
def main():
    p=argparse.ArgumentParser();p.add_argument('command',choices=['priority','queue','budget','maintenance','traffic','fleet','ingress','capacity','demo','replay','report']);p.add_argument('--db',default='demo.sqlite');p.add_argument('--fixture');a=p.parse_args()
    if a.command=='replay':result=replay(a.db)
    else:
        db=connect(a.db)
        if a.command=='report':result=many(db,'SELECT * FROM events ORDER BY seq')
        else:
            paths=([Path('fixtures')/n for n in ['priority_normal.json','queue_normal.json','budget_normal.json','priority_failure.json','queue_failure.json','budget_failure.json']] if a.command=='demo' else [Path(a.fixture)] if a.fixture else [])
            if not paths:p.error('--fixture required')
            result=[]
            for path in paths:
                default=path.name.split('_')[0] if a.command=='demo' else a.command
                modules={'priority':priority,'queue':queue,'budget':budget,'maintenance':maintenance,'traffic':traffic,'fleet':fleet,'ingress':ingress,'capacity':capacity}
                result.append({'fixture':str(path),'outcomes':[modules[x.get('subsystem',default)].run(db,x) for x in json.loads(path.read_text(encoding='utf8'))]})
        db.close()
    print(json.dumps(result,ensure_ascii=False,indent=2))
    if a.command=='replay' and not result['verified']:raise SystemExit(2)
if __name__=='__main__':main()
