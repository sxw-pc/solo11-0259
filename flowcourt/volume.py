"""Bounded, local block volumes and licensed batch installs.

Two maintenance patches can carry different bytes and still depend on the
value the other one writes.  ``install`` therefore reasons over candidate
volume images only: it never exposes a half-applied volume through
``read``, and it commits one order that satisfies the whole license.
"""
from hashlib import sha256
from itertools import permutations
import json
from .store import act, install_receipts, one


MAX_IMAGE_BYTES = 1024 * 1024
MAX_BATCH_TICKETS = 6
LICENSES = ('original', 'recompute')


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


def _valid_offset(value, size):
    return type(value) is int and 0 <= value < size


def _byte(value):
    try:
        data = bytes.fromhex(value)
    except (ValueError, TypeError):
        return None
    return data if len(data) == 1 else None


def prepare_batch(image, command):
    """Validate the license and every patch ticket before simulation.

    A ticket declares the offset it may read, the original byte approved for
    that offset and the offset it may write.  Validation deliberately does
    not treat distinct write offsets as independent: only running the
    tickets in order can prove whether one patch changes another's read.
    """
    size = len(image['data'])
    license = command.get('license', 'original')
    if license not in LICENSES:
        return None, {'decision':'install_denied','reason':'license'}
    raw_tickets = command.get('tickets')
    if type(raw_tickets) is not list or not raw_tickets:
        return None, {'decision':'install_denied','reason':'ticket_shape'}
    if len(raw_tickets) > MAX_BATCH_TICKETS:
        return None, {'decision':'install_denied','reason':'ticket_shape'}
    tickets = []
    ids = set()
    for raw in raw_tickets:
        if type(raw) is not dict:
            return None, {'decision':'install_denied','reason':'ticket_shape'}
        tid = raw.get('id', raw.get('ticket'))
        if type(tid) is not str or not tid or tid in ids:
            return None, {'decision':'install_denied','reason':'ticket_identity'}
        ids.add(tid)
        read_at = raw.get('read_offset')
        write_at = raw.get('write_offset')
        approved = _byte(raw.get('read_hex'))
        proposed = _byte(raw.get('write_hex'))
        if not _valid_offset(read_at, size):
            return None, {'decision':'install_denied','reason':'read_offset'}
        if not _valid_offset(write_at, size):
            return None, {'decision':'install_denied','reason':'write_offset'}
        if approved is None or proposed is None:
            return None, {'decision':'install_denied','reason':'byte_payload'}
        tickets.append({'id':tid, 'read_offset':read_at, 'write_offset':write_at,
                        'read_approved':approved, 'write_proposed':proposed})
    raw_orders = command.get('orders', command.get('order'))
    if type(raw_orders) is not list or not raw_orders:
        return None, {'decision':'install_denied','reason':'order_shape'}
    if len(raw_orders) > MAX_BATCH_TICKETS or len(raw_orders) != len(tickets):
        return None, {'decision':'install_denied','reason':'order_coverage'}
    sequence = []
    for entry in raw_orders:
        tid = entry[0] if type(entry) in (list, tuple) and entry else entry
        if type(tid) is not str or not tid or tid in sequence:
            return None, {'decision':'install_denied','reason':'order_identity'}
        sequence.append(tid)
    if set(sequence) != ids:
        return None, {'decision':'install_denied','reason':'order_coverage'}
    return {'license':license, 'sequence':sequence, 'tickets':tickets}, None


def run_order(base, tickets, order):
    """Execute one order against a private candidate image.

    An ``original`` ticket fires only when the byte it approved is present at
    the moment it runs, and writes only its approved proposed byte.  A
    ``recompute`` ticket rereads the byte present at its own turn and copies
    that byte, so its approved read is evidence rather than a precondition.
    """
    data = bytearray(base)
    reads = []
    for tid in order:
        ticket = tickets[tid]
        read_at, write_at = ticket['read_offset'], ticket['write_offset']
        seen = bytes(data[read_at:read_at+1])
        if ticket['mode'] == 'original':
            if seen != ticket['read_approved']:
                return None
            copied = ticket['write_proposed']
        else:
            copied = seen
        data[write_at:write_at+1] = copied
        reads.append({'id':tid, 'mode':ticket['mode'], 'read_offset':read_at,
                      'read_hex':seen.hex(), 'write_offset':write_at,
                      'write_hex':copied.hex()})
    return {'data':bytes(data), 'order':list(order), 'reads':reads}


def plan_batch(image, prepared):
    """Find an executable order for the authorization held by the batch.

    An original-value license may be re-ordered to honor every approval; each
    permutation is simulated and the first one whose every original read
    matches wins.  A recompute license authorizes exactly the submitted
    sequence, so only that sequence is executed.  Live bytes are untouched.
    """
    tickets = {ticket['id']: {**ticket, 'mode':prepared['license']}
               for ticket in prepared['tickets']}
    if prepared['license'] == 'recompute':
        candidates = [prepared['sequence']]
    else:
        candidates = permutations(prepared['sequence'])
    for order in candidates:
        result = run_order(image['data'], tickets, order)
        if result is not None:
            return result
    return None


def _batch_key(image, command):
    body = {'id':image['id'], 'if_revision':command.get('if_revision'),
            'tickets':command.get('tickets'),
            'orders':command.get('orders', command.get('order')),
            'license':command.get('license', 'original')}
    return digest(json.dumps(body, sort_keys=True, ensure_ascii=False).encode())


def _receipt(db, batch):
    return install_receipts(db, batch)


def install(db, image, command):
    """Atomically install one licensed batch and keep an executable receipt.

    The caller already holds the ``act`` transaction; this function re-reads
    the live image inside it so a revision or byte change between validation
    and confirmation rejects the batch instead of merging into it.
    """
    prepared, denial = prepare_batch(image, command)
    if denial:
        return denial
    key = _batch_key(image, command)
    previous = one(db, 'SELECT * FROM volume_install_batches WHERE batch_key=?', (key,))
    if previous:
        # A retry of a committed batch returns the original receipt and never
        # advances the volume revision again.
        return json.loads(previous['result'])
    fresh = one(db, 'SELECT * FROM volume_images WHERE id=?', (image['id'],))
    if not fresh or fresh['data'] != image['data']:
        return {'decision':'stale_volume_revision',
                'revision':fresh['revision'] if fresh else None}
    if fresh['revision'] != command.get('if_revision'):
        return {'decision':'stale_volume_revision','revision':fresh['revision']}
    result = plan_batch(fresh, prepared)
    if result is None:
        return {'decision':'install_conflict','revision':fresh['revision'],
                'license':prepared['license'],
                'summary':[{'id':ticket['id'],'mode':prepared['license'],
                            'read_offset':ticket['read_offset'],
                            'write_offset':ticket['write_offset']}
                           for ticket in prepared['tickets']]}
    revision = fresh['revision'] + 1
    updated = db.execute(
        'UPDATE volume_images SET revision=?,data=? WHERE id=? AND revision=? AND data=?',
        (revision, result['data'], image['id'], fresh['revision'], fresh['data']))
    if updated.rowcount != 1:
        current = one(db, 'SELECT revision FROM volume_images WHERE id=?', (image['id'],)) or {}
        return {'decision':'stale_volume_revision','revision':current.get('revision')}
    rows = [(command['event_id'], item['id'], item['mode'], item['read_offset'],
             item['read_hex'], item['write_offset'], item['write_hex'])
            for item in result['reads']]
    db.executemany('INSERT INTO volume_install_receipts VALUES(?,?,?,?,?,?,?)', rows)
    receipt = {'license':prepared['license'], 'order':result['order'],
               'reads':_receipt(db, command['event_id']), 'revision':revision,
               'data_hex':result['data'].hex(), 'sha256':digest(result['data'])}
    response = {'decision':'install_committed', 'id':image['id'], 'revision':revision,
                'data_hex':result['data'].hex(), 'sha256':digest(result['data']),
                'order':result['order'], 'license':prepared['license'],
                'reads':receipt['reads'], 'receipt':receipt}
    db.execute('INSERT INTO volume_install_batches VALUES(?,?,?,?)',
               (key, command['event_id'], revision,
                json.dumps(response, sort_keys=True, ensure_ascii=False)))
    return response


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
    if op not in ('read','write','install'):
        return {'decision':'unknown_operation'}
    image=one(db,'SELECT * FROM volume_images WHERE id=?',(command.get('id'),))
    if not image:
        return {'decision':'volume_missing'}
    if op == 'install':
        return install(db,image,command)
    if op == 'read':
        return {'decision':'volume_read','revision':image['revision'],
                'data_hex':image['data'].hex(),'sha256':digest(image['data'])}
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
