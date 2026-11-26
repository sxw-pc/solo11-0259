"""Bounded, local block volumes for the control-plane simulator."""
from hashlib import sha256
from .store import act, one


MAX_IMAGE_BYTES = 1024 * 1024


def digest(data):
    return sha256(data).hexdigest()


def used_bytes(db, pool):
    return one(db, "SELECT COALESCE((SELECT SUM(length(data)) FROM volume_images WHERE pool=?),0) "
               "+ COALESCE((SELECT SUM(length(data)) FROM volume_snapshots WHERE pool=?),0) AS used",
               (pool, pool))['used']


def create(db, volume, pool, data):
    target = one(db, 'SELECT * FROM storage_pools WHERE name=?', (pool,))
    if not target or one(db,'SELECT id FROM volume_images WHERE id=?',(volume,)):
        return {'decision':'volume_create_denied'}
    if used_bytes(db, pool) + len(data) > target['byte_limit']:
        return {'decision':'storage_quota'}
    db.execute('INSERT INTO volume_images VALUES(?,?,?,?)', (volume, pool, 1, data))
    return {'decision':'volume_created','id':volume,'revision':1,'sha256':digest(data)}


def handle(db, command):
    op = command['op']
    if op == 'pool':
        name, limit = command['pool'], command['byte_limit']
        if not name or type(limit) is not int or limit < 1:
            return {'decision':'storage_pool_denied'}
        if one(db,'SELECT name FROM storage_pools WHERE name=?',(name,)):
            return {'decision':'storage_pool_exists'}
        db.execute('INSERT INTO storage_pools VALUES(?,?)',(name,limit))
        return {'decision':'storage_pool_created'}
    if op == 'usage':
        pool = one(db,'SELECT * FROM storage_pools WHERE name=?',(command['pool'],))
        if not pool:
            return {'decision':'storage_pool_missing'}
        return {'decision':'storage_usage','used':used_bytes(db,pool['name']),'limit':pool['byte_limit']}
    if op == 'create':
        size=command['size']
        if type(size) is not int or not 0 < size <= MAX_IMAGE_BYTES:
            return {'decision':'volume_create_denied'}
        return create(db,command['id'],command['pool'],bytes(size))
    if op not in ('read','write'):
        return {'decision':'unknown_operation'}
    image=one(db,'SELECT * FROM volume_images WHERE id=?',(command['id'],))
    if not image:
        return {'decision':'volume_missing'}
    if op == 'read':
        return {'decision':'volume_read','revision':image['revision'],'data_hex':image['data'].hex(),
                'sha256':digest(image['data'])}
    if image['revision'] != command['if_revision']:
        return {'decision':'stale_volume_revision','revision':image['revision']}
    start=command['offset']
    try:
        patch=bytes.fromhex(command['data_hex'])
    except (ValueError, TypeError):
        return {'decision':'volume_write_denied'}
    if type(start) is not int or start<0 or not patch or start+len(patch)>len(image['data']):
        return {'decision':'volume_write_denied'}
    data=image['data'][:start]+patch+image['data'][start+len(patch):]
    revision=image['revision']+1
    db.execute('UPDATE volume_images SET revision=?,data=? WHERE id=?',(revision,data,image['id']))
    return {'decision':'volume_written','revision':revision,'sha256':digest(data)}


def run(db, command):
    return act(db,'volume',command,handle)
