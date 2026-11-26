"""Install an ordered layer onto an offline image and expose the resulting tree."""
import json
from hashlib import sha256

from .layer import name
from .store import act, one


def encode(tree):
    return json.dumps(tree, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def apply(tree, entries):
    for entry in entries:
        path, kind = entry['path'], entry['kind']
        if kind == 'opaque':
            tree = {item: data for item, data in tree.items() if not item.startswith(path + '/')}
        elif kind == 'remove':
            tree.pop(path, None)
        else:
            tree[path] = entry['data']
    return tree


def handle(db, command):
    op, image = command.get('op'), command.get('id')
    if not name(image):
        return {'decision': 'image_denied'}
    row = one(db, 'SELECT * FROM installed_images WHERE id=?', (image,))
    if op == 'read':
        if not row:
            return {'decision': 'image_missing'}
        return {'decision': 'image_read', 'revision': row['revision'], 'sha256': row['digest'], 'tree': json.loads(row['tree'])}
    if op != 'install':
        return {'decision': 'unknown_operation'}
    layer = one(db, 'SELECT entries FROM image_layers WHERE id=?', (command.get('layer'),))
    revision = row['revision'] if row else 0
    expected = command.get('if_revision')
    if not layer or type(expected) is not int or revision != expected:
        return {'decision': 'image_install_denied', 'revision': revision}
    tree = apply(json.loads(row['tree']) if row else {}, json.loads(layer['entries']))
    encoded = encode(tree)
    digest = sha256(encoded.encode('utf-8')).hexdigest()
    db.execute('INSERT INTO installed_images VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET '
               'revision=excluded.revision, tree=excluded.tree, digest=excluded.digest',
               (image, revision + 1, encoded, digest))
    return {'decision': 'image_installed', 'revision': revision + 1, 'sha256': digest}


def run(db, command):
    return act(db, 'image', command, handle)
