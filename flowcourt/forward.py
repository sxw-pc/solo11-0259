"""Install local next-hop tables and trace synthetic packets."""
import json

from .store import act, one


def valid_name(value):
    return isinstance(value, str) and bool(value)


def table_routes(db, router):
    """Return one router's installed route map, or None when no table exists."""
    table = one(db, 'SELECT routes FROM forwarding_tables WHERE router=?', (router,))
    return json.loads(table['routes']) if table else None


def link_state(db, source, target):
    """Single-hop adjacency lookup shared by atomic traces and hop-by-hop moves."""
    link = one(db, 'SELECT state FROM fabric_links WHERE source=? AND target=?', (source, target))
    return link['state'] if link else None


def install(db, command):
    router, routes = command.get('router'), command.get('routes')
    if not valid_name(router) or not isinstance(routes, dict):
        return {'decision': 'forwarding_table_denied'}
    for destination, target in routes.items():
        if not valid_name(destination) or not valid_name(target) or router == target:
            return {'decision': 'forwarding_table_denied'}
        if link_state(db, router, target) != 'up':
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
        routes = table_routes(db, current)
        target = routes.get(destination) if routes else None
        if target is None:
            return {'decision': 'forwarding_no_route', 'path': path}
        if link_state(db, current, target) != 'up':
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
