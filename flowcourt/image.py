"""Install ordered layers onto offline images and expose the resulting tree.

The logical file tree is a flat ``{path: bytes-as-str}`` dictionary kept inside
SQLite; the host file system is never touched.

Two installation shapes exist:

* plain layers (no mandate) keep the historical behaviour - ordered puts,
  removes and opaque masks, fenced by ``if_revision``;
* mandated layers are real update packages.  Such an install carries a retain
  manifest bound to the base-tree digest observed when the install was
  initiated.  Every retained file is compared byte-for-byte against the live
  tree, a path the package must replace cannot appear on the manifest, and the
  produced tree is verified before it is registered.  Any failed check returns
  a denial without touching the visible tree, and a completed (image,
  update_id) pair is recorded so a replay cannot advance the revision twice.
"""
import json
from hashlib import sha256

from .layer import INSTRUCTION_LIMIT, name, under, valid_path
from .store import act, one


def encode(tree):
    return json.dumps(tree, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def digest(tree):
    return sha256(encode(tree).encode('utf-8')).hexdigest()


def byte_digest(data):
    return sha256(data.encode('utf-8')).hexdigest()


def apply(tree, entries, retain=None):
    """Apply ordered entries to a tree.

    ``opaque`` hides a whole directory; ``scrub`` hides a directory while
    keeping the exact retained paths, so local configuration survives a
    package whose publisher never saw its bytes.
    """
    retain = retain or {}
    for entry in entries:
        path, kind = entry['path'], entry['kind']
        if kind in ('opaque', 'scrub'):
            tree = {item: data for item, data in tree.items()
                    if not item.startswith(path + '/')
                    or (kind == 'scrub' and item in retain)}
        elif kind == 'remove':
            tree.pop(path, None)
        else:
            tree[path] = entry['data']
    return tree


def manifest(row):
    """Build the authorized retain manifest from a site's own live tree."""
    tree = json.loads(row['tree'])
    return {
        'decision': 'image_manifest',
        'id': row['id'],
        'revision': row['revision'],
        'family': row['family'],
        'base_digest': row['digest'],
        'retain': [{'path': path, 'sha256': byte_digest(tree[path])}
                   for path in sorted(tree)],
    }


def _parse_retain(value):
    if not isinstance(value, list) or not value:
        return None
    retain, seen = [], set()
    for item in value:
        if not isinstance(item, dict):
            return None
        path, hash_value = item.get('path'), item.get('sha256')
        if not valid_path(path) or not name(hash_value) or path in seen:
            return None
        seen.add(path)
        retain.append({'path': path, 'sha256': hash_value})
    return retain


def _persist(db, image, revision, tree, family):
    encoded = encode(tree)
    tree_digest = sha256(encoded.encode('utf-8')).hexdigest()
    db.execute('INSERT INTO installed_images VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET '
               'revision=excluded.revision, tree=excluded.tree, digest=excluded.digest',
               (image, revision, encoded, tree_digest, family))
    return tree_digest


def _verify(tree, base_tree, retained, entries):
    """Check the produced tree against both constraint groups."""
    issues = []
    touched_dirs = [entry['path'] for entry in entries if entry['kind'] in ('opaque', 'scrub')]
    exact_removed = {entry['path'] for entry in entries if entry['kind'] == 'remove'}
    put_paths = {entry['path'] for entry in entries if entry['kind'] == 'put'}
    for path, data in base_tree.items():
        if path in retained:
            # A retained file must survive byte-for-byte at its original path.
            if tree.get(path) != data:
                issues.append({'path': path, 'reason': 'retain_changed'})
            continue
        if path in put_paths:
            continue
        if any(under(path, directory) for directory in touched_dirs) or path in exact_removed:
            # Every unlisted agent file under an updated directory must be gone.
            if path in tree:
                issues.append({'path': path, 'reason': 'legacy_survived'})
        elif tree.get(path) != data:
            # Files outside the update scope must keep their original bytes.
            issues.append({'path': path, 'reason': 'outside_changed'})
    for entry in entries:
        if entry['kind'] == 'put' and tree.get(entry['path']) != entry['data']:
            issues.append({'path': entry['path'], 'reason': 'put_missing'})
    return issues


def _local_edit(db, command, row):
    expected = command.get('if_revision')
    if type(expected) is not int or row['revision'] != expected:
        return {'decision': 'image_install_denied', 'revision': row['revision']}
    puts = command.get('puts')
    if not isinstance(puts, dict) or not puts or not all(
            valid_path(path) and isinstance(data, str) for path, data in puts.items()):
        return {'decision': 'image_denied'}
    tree = json.loads(row['tree'])
    tree.update(puts)
    tree_digest = _persist(db, row['id'], row['revision'] + 1, tree, row['family'])
    return {'decision': 'image_revised', 'revision': row['revision'] + 1, 'sha256': tree_digest}


def _install_mandated(db, command, row, entries):
    image, layer, update_id = command['id'], command.get('layer'), command.get('update_id')
    if not name(update_id):
        return {'decision': 'update_conflict', 'reason': 'update_id_required'}
    confirmation = one(db, 'SELECT id FROM install_confirmations WHERE image=? AND update_id=?',
                       (image, update_id))
    if confirmation:
        return {'decision': 'update_duplicate', 'revision': row['revision'], 'update_id': update_id}
    if len(entries) > INSTRUCTION_LIMIT:
        return {'decision': 'package_conflict', 'limit': INSTRUCTION_LIMIT}
    base_tree = json.loads(row['tree'])
    base_digest = row['digest']
    if command.get('base_digest') != base_digest:
        # The manifest was built against another revision; re-check against the
        # still-valid base tree before anything is applied.
        return {'decision': 'base_mismatch', 'base_digest': base_digest}
    retain_items = _parse_retain(command.get('retain'))
    if retain_items is None:
        return {'decision': 'retain_denied'}
    layer_row = one(db, 'SELECT * FROM image_layers WHERE id=?', (layer,))
    mandate, scope = layer_row['mandate'], json.loads(layer_row['scope'])
    if mandate == 'base':
        if base_digest not in scope:
            return {'decision': 'mandate_mismatch', 'reason': 'site_package_missing'}
    elif command.get('family') != scope or row['family'] != scope:
        return {'decision': 'mandate_mismatch', 'reason': 'family_mismatch'}
    retained = {}
    for item in retain_items:
        path, hash_value = item['path'], item['sha256']
        if path not in base_tree or byte_digest(base_tree[path]) != hash_value:
            # Another site's same-named file, a stale read or a package
            # constant can never substitute for this site's bytes.
            return {'decision': 'retain_denied', 'path': path}
        retained[path] = base_tree[path]
    for entry in entries:
        if entry['kind'] in ('put', 'remove') and entry['path'] in retained:
            return {'decision': 'retain_conflict', 'path': entry['path']}
    tree = apply(dict(base_tree), entries, retained)
    issues = _verify(tree, base_tree, retained, entries)
    if issues:
        # Refuse to register an intermediate tree that lost local files.
        return {'decision': 'update_conflict', 'violations': issues}
    revision = row['revision'] + 1
    tree_digest = _persist(db, image, revision, tree, row['family'])
    db.execute('INSERT INTO install_confirmations VALUES(?,?,?,?,?,?)',
               (f'{image}:{update_id}', image, update_id, layer, base_digest, revision))
    return {'decision': 'image_installed', 'revision': revision, 'sha256': tree_digest,
            'update_id': update_id}


def handle(db, command):
    op, image = command.get('op'), command.get('id')
    if not name(image):
        return {'decision': 'image_denied'}
    row = one(db, 'SELECT * FROM installed_images WHERE id=?', (image,))
    if op == 'read':
        if not row:
            return {'decision': 'image_missing'}
        return {'decision': 'image_read', 'revision': row['revision'], 'sha256': row['digest'],
                'family': row['family'], 'tree': json.loads(row['tree'])}
    if op == 'manifest':
        if not row:
            return {'decision': 'image_missing'}
        return manifest(row)
    if op == 'local_edit':
        if not row:
            return {'decision': 'image_missing'}
        return _local_edit(db, command, row)
    if op != 'install':
        return {'decision': 'unknown_operation'}
    layer_row = one(db, 'SELECT * FROM image_layers WHERE id=?', (command.get('layer'),))
    revision = row['revision'] if row else 0
    expected = command.get('if_revision')
    if not layer_row or type(expected) is not int or revision != expected:
        return {'decision': 'image_install_denied', 'revision': revision}
    entries = json.loads(layer_row['entries'])
    if not layer_row['mandate']:
        tree = apply(json.loads(row['tree']) if row else {}, entries)
        family = row['family'] if row else (command.get('family') if name(command.get('family')) else None)
        tree_digest = _persist(db, image, revision + 1, tree, family)
        return {'decision': 'image_installed', 'revision': revision + 1, 'sha256': tree_digest}
    if not row:
        return {'decision': 'image_missing'}
    return _install_mandated(db, command, row, entries)


def run(db, command):
    return act(db, 'image', command, handle)
