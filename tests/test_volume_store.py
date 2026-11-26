import json
from pathlib import Path
import tempfile
import unittest

from flowcourt import snapshot, store, volume


class VolumeStoreTests(unittest.TestCase):
    def test_capture_restore_pool_limits_and_replay(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'replay.sqlite'
            db = store.connect(path)
            try:
                handlers = {'volume': volume.run, 'snapshot': snapshot.run}
                fixture = json.loads(Path('fixtures/volume_normal.json').read_text(encoding='utf-8'))
                outcomes = [handlers[event['subsystem']](db, event) for event in fixture]
                self.assertEqual(outcomes[4]['decision'], 'snapshot_captured')
                self.assertEqual(outcomes[7]['decision'], 'snapshot_restored')
                self.assertEqual(outcomes[8]['decision'], 'storage_quota')
                self.assertEqual(outcomes[9]['data_hex'], '01020304')
                self.assertEqual(outcomes[10]['data_hex'], '01020904')
                self.assertEqual((outcomes[11]['used'], outcomes[13]['used']), (12, 8))
            finally:
                db.close()
            self.assertTrue(store.replay(path)['verified'])

    def test_revision_boundary_and_byte_ranges(self):
        db = store.connect(':memory:')
        self.addCleanup(db.close)
        def write(event, revision, start, patch):
            return volume.run(db,dict(op='write',event_id=event,id='a',if_revision=revision,offset=start,data_hex=patch))
        volume.run(db,dict(op='pool',event_id='1',pool='x',byte_limit=2))
        volume.run(db,dict(op='create',event_id='2',pool='x',id='a',size=2))
        self.assertEqual(write('3',1,1,'12')['decision'],'volume_written')
        self.assertEqual(write('4',1,1,'30')['decision'],'stale_volume_revision')
        self.assertEqual(write('5',2,2,'30')['decision'],'volume_write_denied')
        self.assertEqual(write('6',2,1,'xyz')['decision'],'volume_write_denied')
        capture = snapshot.run(db,dict(op='capture',event_id='7',id='s',volume='a',if_revision=2))
        self.assertEqual(capture['decision'],'storage_quota')
