"""Independent full-image snapshots and offline materialized restores."""
from . import volume
from .store import act, one


def handle(db, command):
    op = command['op']
    if op not in ('capture','read','restore','drop'):
        return {'decision':'unknown_operation'}
    sid=command['id']
    snapshot=one(db,'SELECT * FROM volume_snapshots WHERE id=?',(sid,))
    if op == 'capture':
        image=one(db,'SELECT * FROM volume_images WHERE id=?',(command['volume'],))
        if snapshot or not image or image['revision']!=command['if_revision']:
            return {'decision':'snapshot_capture_denied'}
        pool=one(db,'SELECT * FROM storage_pools WHERE name=?',(image['pool'],))
        data=image['data']
        if volume.used_bytes(db, image['pool']) + len(data) > pool['byte_limit']:
            return {'decision':'storage_quota'}
        checksum=volume.digest(data)
        db.execute('INSERT INTO volume_snapshots VALUES(?,?,?,?,?,?)',
                   (sid,image['id'],image['pool'],image['revision'],data,checksum))
        return {'decision':'snapshot_captured','source_revision':image['revision'],'sha256':checksum}
    if not snapshot:
        return {'decision':'snapshot_missing'}
    if op == 'drop':
        db.execute('DELETE FROM volume_snapshots WHERE id=?',(sid,))
        return {'decision':'snapshot_dropped'}
    if volume.digest(snapshot['data']) != snapshot['digest']:
        return {'decision':'snapshot_corrupt'}
    if op == 'read':
        return {'decision':'snapshot_read','sha256':snapshot['digest'],
                'data_hex':snapshot['data'].hex(),'source_revision':snapshot['source_revision']}
    result=volume.create(db,command['target_volume'],command['target_pool'],snapshot['data'])
    if result['decision']=='volume_created':
        return {**result,'decision':'snapshot_restored','source_revision':snapshot['source_revision']}
    return result


def run(db, command):
    return act(db,'snapshot',command,handle)
