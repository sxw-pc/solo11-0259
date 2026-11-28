"""Publish immutable, ordered layer instructions for offline installation images.

Layer entries are applied strictly in their published order. Four entry kinds
exist:

* ``put``    - write exact bytes (strings model the bytes) to a path;
* ``remove`` - delete one exact path;
* ``opaque`` - hide every path under a directory (a directory may contain files
  that must survive, so opaque masks cannot keep local configuration);
* ``scrub``  - remove every path under a directory except paths listed on the
  install's retain manifest.  This is the layered update semantic that lets one
  package refresh a directory on sites whose local files the publisher never
  sees.

A layer without a ``mandate`` stays a plain layer (the historical behaviour).
A mandated layer is an actual update package a receiver is delegated to take:

* ``mandate: "base"`` binds the package to an exact list of base-tree
  digests; the old receiver only installs when its current tree digest is on
  the list and rejects every other base.
* ``mandate: "family"`` binds the package to an image family name instead; a
  new receiver may install it on every site of that family, relying on the
  scrub instruction and the site's own retain manifest rather than embedded
  site bytes.

Receivers accept at most three instructions per package, so every mandated
layer is rejected at publish time when it exceeds that bound.
"""
import json

from .store import act, one

INSTRUCTION_LIMIT = 3
MAN_KINDS = ('put', 'remove', 'opaque', 'scrub')


def name(value):
    return isinstance(value, str) and bool(value)


def valid_path(value):
    return name(value) and all(part not in ('', '.', '..') for part in value.split('/')) and '\\' not in value


def under(path, directory):
    return path == directory or path.startswith(directory + '/')


def valid_entry(entry):
    if not isinstance(entry, dict) or not valid_path(entry.get('path')):
        return False
    kind = entry.get('kind')
    if kind not in MAN_KINDS:
        return False
    return kind != 'put' or isinstance(entry.get('data'), str)


def _valid_retain_scope(mandate, entries):
    if mandate == 'base':
        # The old receiver's delegation: explicit deletes and writes, or a
        # scrub bounded by the retain manifest. Opaque masks are forbidden in
        # a package that promises to keep local files.
        return all(e['kind'] in ('put', 'remove', 'scrub') for e in entries)
    # One package for every site of the family: the publisher cannot name
    # per-site files, so it must scrub the target directory and write shared
    # payloads inside it.
    scrubs = [e for e in entries if e['kind'] == 'scrub']
    if len(scrubs) != 1:
        return False
    root = scrubs[0]['path']
    return all(e['kind'] in ('put', 'scrub') and under(e['path'], root) for e in entries)


def _validate_mandate(command, entries):
    """Return (mandate, scope) on success or (None, denial_decision) on failure."""
    mandate = command.get('mandate')
    if mandate is None:
        return None, None
    if mandate not in ('base', 'family'):
        return None, 'layer_mandate_denied'
    if len(entries) > INSTRUCTION_LIMIT:
        return None, 'layer_instruction_limit'
    if len({e['path'] for e in entries}) != len(entries):
        return None, 'layer_mandate_denied'
    if mandate == 'base':
        scope = command.get('base_digests')
        if not isinstance(scope, list) or not scope or not all(name(v) for v in scope):
            return None, 'layer_mandate_denied'
        scope = sorted(set(scope))
    else:
        scope = command.get('family')
        if not name(scope):
            return None, 'layer_mandate_denied'
    if not _valid_retain_scope(mandate, entries):
        return None, 'layer_mandate_denied'
    return mandate, scope

def handle(db, command):
    if command.get('op') != 'publish':
        return {'decision': 'unknown_operation'}
    layer, entries = command.get('id'), command.get('entries')
    if not name(layer) or not isinstance(entries, list) or not entries:
        return {'decision': 'layer_denied'}
    if not all(valid_entry(entry) for entry in entries):
        return {'decision': 'layer_denied'}
    mandate, scope_or_denial = _validate_mandate(command, entries)
    if mandate is None and command.get('mandate') is not None:
        result = {'decision': scope_or_denial}
        if scope_or_denial == 'layer_instruction_limit':
            result['limit'] = INSTRUCTION_LIMIT
        return result
    scope = scope_or_denial
    if one(db, 'SELECT id FROM image_layers WHERE id=?', (layer,)):
        return {'decision': 'layer_exists'}
    scope_text = json.dumps(scope, sort_keys=True) if scope is not None else None
    db.execute('INSERT INTO image_layers VALUES(?,?,?,?)',
               (layer, json.dumps(entries, sort_keys=True), mandate, scope_text))
    result = {'decision': 'layer_published', 'entries': len(entries)}
    if mandate:
        result['mandate'] = mandate
        result['scope'] = scope
    return result


def run(db, command):
    return act(db, 'layer', command, handle)
