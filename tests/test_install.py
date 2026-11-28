"""Licensed batch installs over conflicting maintenance patches."""
import json
import tempfile
import unittest
from pathlib import Path

from flowcourt import snapshot, store, volume

ROOT = Path(__file__).resolve().parents[1]
P = {'id':'P', 'read_offset':0, 'read_hex':'01', 'write_offset':1, 'write_hex':'01'}
Q = {'id':'Q', 'read_offset':1, 'read_hex':'02', 'write_offset':0, 'write_hex':'02'}
R = {'id':'R', 'read_offset':1, 'read_hex':'01', 'write_offset':1, 'write_hex':'02'}


def seed(db):
    for event in json.loads((ROOT/'fixtures/volume_normal.json').read_text(encoding='utf8')):
        if event['event_id'] > 'v5':
            break
        (snapshot if event.get('subsystem') == 'snapshot' else volume).run(db, event)
    volume.run(db, {'op':'write', 'event_id':'site-write', 'id':'source',
                    'if_revision':2, 'offset':3, 'data_hex':'ff'})
    return db


def install(db, event, tickets, orders, license='original', if_revision=3, volume_id='source'):
    return volume.run(db, {'op':'install', 'event_id':event, 'id':volume_id,
                           'if_revision':if_revision, 'tickets':tickets,
                           'orders':orders, 'license':license})


def run_out_of_order(db, event, tickets, orders, license='original', if_revision=3):
    """Drive the real handler while moving the revision between plan and commit.

    The validated image is read, a plan is made against a private candidate,
    then another writer advances the live revision before confirmation.
    """
    real_plan = volume.plan_batch

    def plan_then_move(image, prepared):
        plan = real_plan(image, prepared)
        db.execute('UPDATE volume_images SET revision=revision+1, data=? WHERE id=?',
                   (b'\xfe' + image['data'][1:], image['id']))
        return plan

    volume.plan_batch = plan_then_move
    try:
        return volume.run(db, {'op':'install', 'event_id':event, 'id':'source',
                               'if_revision':if_revision, 'tickets':tickets,
                               'orders':orders, 'license':license})
    finally:
        volume.plan_batch = real_plan


def read(db, event, volume_id='source'):
    return volume.run(db, {'op':'read', 'event_id':event, 'id':volume_id})


class InstallBatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)/'db.sqlite'
        self.db = seed(store.connect(self.path))

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def test_original_license_refuses_conflicting_pair_and_keeps_volume(self):
        self.assertEqual(read(self.db, 'before')['data_hex'], '010203ff')
        result = install(self.db, 'pair', [P, Q], [['P','original'],['Q','original']])
        self.assertEqual(result['decision'], 'install_conflict')
        self.assertEqual(read(self.db, 'after')['data_hex'], '010203ff')
        self.assertEqual(read(self.db, 'after')['revision'], 3)
        self.assertFalse(store.one(self.db, 'SELECT * FROM volume_install_batches'))

    def test_restore_ticket_completes_original_license_in_true_order(self):
        result = install(self.db, 'triple', [P, Q, R], [['R','original'],['Q','original'],['P','original']])
        self.assertEqual(result['decision'], 'install_committed')
        self.assertEqual(result['data_hex'], '020203ff')
        self.assertEqual(result['order'], ['P','R','Q'])
        self.assertEqual(result['revision'], 4)
        self.assertEqual(read(self.db, 'after')['data_hex'], '020203ff')
        self.assertEqual(read(self.db, 'after')['revision'], 4)
        rows = store.install_receipts(self.db, 'triple')
        self.assertEqual([(row['id'], row['read_hex'], row['write_hex']) for row in rows],
                         [('P','01','01'), ('R','01','02'), ('Q','02','02')])
        self.assertEqual(rows[0]['read_offset'], 0)
        self.assertEqual(rows[1]['read_offset'], 1)

    def test_recompute_license_runs_submitted_order_and_records_actual_read(self):
        result = install(self.db, 'recompute', [P, Q], [['P','recompute'],['Q','recompute']],
                         'recompute')
        self.assertEqual(result['decision'], 'install_committed')
        self.assertEqual(result['data_hex'], '010103ff')
        self.assertEqual(result['order'], ['P','Q'])
        rows = store.install_receipts(self.db, 'recompute')
        self.assertEqual((rows[0]['read_hex'], rows[1]['read_hex']), ('01','01'))
        self.assertEqual((rows[1]['read_offset'], rows[1]['write_offset']), (1,0))
        self.assertEqual(read(self.db, 'after')['data_hex'], '010103ff')

    def test_both_licenses_keep_the_live_site_byte(self):
        first = install(self.db, 'orig', [P, Q, R],
                        [['R','original'],['Q','original'],['P','original']])
        self.assertEqual(first['data_hex'], '020203ff')
        self.assertEqual(first['data_hex'][-2:], 'ff')

    def test_recompute_license_keeps_the_live_site_byte(self):
        first = install(self.db, 'rec', [P, Q], [['P','recompute'],['Q','recompute']],
                        'recompute')
        self.assertEqual(first['data_hex'], '010103ff')

    def test_same_inputs_under_other_license_reach_distinct_results(self):
        original = install(self.db, 'orig-permit', [P, Q, R],
                           [['R','original'],['Q','original'],['P','original']])
        self.assertEqual((original['data_hex'], original['order']), ('020203ff', ['P','R','Q']))
        recompute = install(self.db, 'rec-permit', [P, Q, R],
                            [['R','recompute'],['Q','recompute'],['P','recompute']],
                            'recompute', if_revision=4)
        self.assertEqual(recompute['decision'], 'install_committed')
        self.assertEqual((recompute['data_hex'], recompute['order']),
                         ('020203ff', ['R','Q','P']))
        self.assertEqual([row['read_hex'] for row in recompute['reads']], ['02','02','02'])

    def test_revision_change_before_confirmation_rejects_batch(self):
        # The old revision is validated, then the live image moves underneath
        # the install before it can confirm the validated bytes.
        install(self.db, 'pair', [P, Q], [['P','original'],['Q','original']])
        self.assertEqual(read(self.db, 'moved')['revision'], 3)
        stale = install(self.db, 'stale', [P, Q], [['P','original'],['Q','original']],
                        if_revision=2)
        self.assertEqual(stale['decision'], 'stale_volume_revision')
        self.assertEqual(read(self.db, 'held')['revision'], 3)

    def test_counter_only_confirmation_rejects_after_revision_bump(self):
        result = run_out_of_order(self.db, 'race', [P, Q, R],
                                  [['R','original'],['Q','original'],['P','original']])
        self.assertEqual(result['decision'], 'stale_volume_revision')
        held = read(self.db, 'held')
        self.assertEqual((held['revision'], held['data_hex']), (4, 'fe0203ff'))
        # The failed batch committed neither its receipt nor its bytes.
        self.assertFalse(store.one(self.db, 'SELECT * FROM volume_install_receipts '
                                          "WHERE batch='race'"))
        self.assertFalse(store.one(self.db, 'SELECT * FROM volume_install_batches '
                                          "WHERE event_id='race'"))
        retry = install(self.db, 'race-retry', [P, Q, R],
                        [['R','original'],['Q','original'],['P','original']], if_revision=4)
        self.assertEqual(retry['decision'], 'install_conflict')

    def test_retry_after_reopen_returns_same_receipt_and_revision(self):
        result = install(self.db, 'triple', [P, Q, R], [['R','original'],['Q','original'],['P','original']])
        self.assertEqual(result['revision'], 4)
        self.db.close()
        self.db = seed(store.connect(self.path))
        retry = install(self.db, 'triple-retry', [P, Q, R], [['R','original'],['Q','original'],['P','original']])
        self.assertEqual(retry, result)
        self.assertEqual(read(self.db, 'after')['revision'], 4)
        self.assertEqual(read(self.db, 'after')['data_hex'], '020203ff')
        self.assertEqual(len(store.install_receipts(self.db, 'triple')), 3)

    def test_read_observes_only_whole_commit(self):
        # Every candidate image lives in a private buffer; the live row is
        # rewritten once by a single UPDATE.  The receipt keeps the bytes read
        # from candidates, which must never leak into the live image.
        before = read(self.db, 'before')
        result = install(self.db, 'triple', [P, Q, R], [['R','original'],['Q','original'],['P','original']])
        after = read(self.db, 'after')
        self.assertEqual((before['revision'], after['revision']), (3, 4))
        self.assertEqual(before['data_hex'], '010203ff')
        self.assertEqual(after['data_hex'], '020203ff')
        self.assertEqual([row['read_hex'] for row in store.install_receipts(self.db, 'triple')],
                         [row['read_hex'] for row in result['reads']])

    def test_install_input_is_bounded_and_validated(self):
        too_many = [{'id':f'T{i}', 'read_offset':0, 'read_hex':'01',
                     'write_offset':3, 'write_hex':'aa'} for i in range(7)]
        self.assertEqual(install(self.db, 'big', too_many,
                                 [[t['id'],'original'] for t in too_many])['decision'],
                         'install_denied')
        self.assertEqual(install(self.db, 'bad-off', [dict(P, read_offset=9)], [['P','original']])['decision'],
                         'install_denied')
        self.assertEqual(install(self.db, 'bad-hex', [dict(P, read_hex='zz')], [['P','original']])['decision'],
                         'install_denied')
        self.assertEqual(install(self.db, 'bad-mode', [P], [['P','fuzzy']], 'fuzzy')['decision'],
                         'install_denied')
        self.assertEqual(install(self.db, 'missing', [P], [['X','original']])['decision'],
                         'install_denied')
        self.assertEqual(read(self.db, 'held')['data_hex'], '010203ff')
        self.assertEqual(read(self.db, 'held')['revision'], 3)

    def test_replay_verifies_install_events_and_ledgers(self):
        install(self.db, 'triple', [P, Q, R], [['R','original'],['Q','original'],['P','original']])
        self.db.close()
        self.db = seed(store.connect(self.path))
        install(self.db, 'recompute', [P, Q], [['P','recompute'],['Q','recompute']],
                'recompute', if_revision=4)
        self.db.close()
        self.db = store.connect(self.path)
        self.assertTrue(store.replay(self.path)['verified'])

    def test_failed_pair_keeps_original_bytes_and_reads(self):
        for event in ('once', 'twice'):
            result = install(self.db, event, [P, Q], [['P','original'],['Q','original']])
            self.assertEqual(result['decision'], 'install_conflict')
            self.assertEqual(result['summary'], [
                {'id':'P','mode':'original','read_offset':0,'write_offset':1},
                {'id':'Q','mode':'original','read_offset':1,'write_offset':0}])
        held = read(self.db, 'held')
        self.assertEqual((held['revision'], held['data_hex']), (3, '010203ff'))

    def test_snapshot_still_reads_frozen_bytes(self):
        install(self.db, 'triple', [P, Q, R], [['R','original'],['Q','original'],['P','original']])
        frozen = snapshot.run(self.db, {'op':'read', 'event_id':'snap', 'id':'s1'})
        self.assertEqual(frozen['data_hex'], '01020304')
        self.assertEqual(frozen['source_revision'], 2)

    def test_uncovered_live_bytes_survive_batch(self):
        install(self.db, 'pair-rec', [P, Q], [['P','recompute'],['Q','recompute']],
                'recompute')
        data = read(self.db, 'after')['data_hex']
        self.assertEqual(data[6:], 'ff')
        self.assertEqual(data[4:6], '03')

    def test_event_identity_still_guards_install_receipts(self):
        install(self.db, 'triple', [P, Q, R], [['R','original'],['Q','original'],['P','original']])
        conflict = install(self.db, 'triple', [dict(P, write_hex='02'), Q, R],
                           [['R','original'],['Q','original'],['P','original']])
        self.assertEqual(conflict['decision'], 'event_identity_conflict')
        self.assertEqual(read(self.db, 'after')['data_hex'], '020203ff')


if __name__ == '__main__':
    unittest.main()
