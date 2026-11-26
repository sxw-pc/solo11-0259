"""Install local next-hop tables and trace synthetic packets."""
import json

from .store import act, one


def valid_name(value):
    return isinstance(value, str) and bool(value)


def install(db, command):
    router, routes = command.get('router'), command.get('routes')
    if not valid_name(router) or not isinstance(routes, dict):
        return {'decision': 'forwarding_table_denied'}
    for destination, target in routes.items():
        if not valid_name(destination) or not valid_name(target) or router == target:
            return {'decision': 'forwarding_table_denied'}
        if not one(db, 'SELECT 1 FROM fabric_links WHERE source=? AND target=?', (router, target)):
            return {'decision': 'forwarding_table_denied'}
    db.execute('INSERT INTO forwarding_tables VALUES(?,?) '
               'ON CONFLICT(router) DO UPDATE SET routes=excluded.routes',
               (router, json.dumps(routes, sort_keys=True)))
    return {'decision': 'forwarding_table_installed', 'router': router, 'routes': len(routes)}


def trace(db, command):
    current, destination = command.get('source'), command.get('destination')
    if not valid_name(current) or not valid_name(destination):
        return {'decision': 'forwarding_trace_denied'}
    path = [current]
    visited = {current}
    while current != destination:
        table = one(db, 'SELECT routes FROM forwarding_tables WHERE router=?', (current,))
        target = json.loads(table['routes']).get(destination) if table else None
        if target is None:
            return {'decision': 'forwarding_no_route', 'path': path}
        link = one(db, 'SELECT state FROM fabric_links WHERE source=? AND target=?', (current, target))
        if not link or link['state'] != 'up':
            return {'decision': 'forwarding_link_down', 'path': path, 'blocked_target': target}
        path.append(target)
        if target in visited:
            return {'decision': 'forwarding_loop', 'path': path}
        visited.add(target)
        current = target
    return {'decision': 'forwarding_delivered', 'path': path}


def handle(db, command):
    operation = command['op']
    if operation == 'install':
        return install(db, command)
    if operation == 'trace':
        return trace(db, command)
    return {'decision': 'unknown_operation'}


def run(db, command):
    return act(db, 'forward', command, handle)
