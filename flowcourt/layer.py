"""Store immutable layers for synthetic installation images."""
import json

from .store import act, one


def name(value):
    return isinstance(value, str) and bool(value)


def valid_path(value):
    return name(value) and all(part not in ('', '.', '..') for part in value.split('/')) and '\\' not in value


def handle(db, command):
    if command.get('op') != 'publish':
        return {'decision': 'unknown_operation'}
    layer, entries = command.get('id'), command.get('entries')
    if not name(layer) or not isinstance(entries, list):
        return {'decision': 'layer_denied'}
    for entry in entries:
        if not isinstance(entry, dict) or not valid_path(entry.get('path')):
            return {'decision': 'layer_denied'}
        kind = entry.get('kind')
        if kind not in ('put', 'remove', 'opaque') or (kind == 'put' and not isinstance(entry.get('data'), str)):
            return {'decision': 'layer_denied'}
    if one(db, 'SELECT id FROM image_layers WHERE id=?', (layer,)):
        return {'decision': 'layer_exists'}
    db.execute('INSERT INTO image_layers VALUES(?,?)', (layer, json.dumps(entries, sort_keys=True)))
    return {'decision': 'layer_published', 'entries': len(entries)}


def run(db, command):
    return act(db, 'layer', command, handle)
