import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from flowcourt import image, layer, store


class ImageTests(unittest.TestCase):
    def exercise(self, strategy):
        handlers = {'image': image, 'layer': layer}
        events = json.loads(Path(f'fixtures/image_{strategy}.json').read_text(encoding='utf-8'))
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'image.sqlite'
            db = store.connect(path)
            try:
                results = [handlers[event['subsystem']].run(db, event) for event in events]
            finally:
                db.close()
            self.assertEqual(store.replay(path), {'events': len(events), 'verified': True, 'differences': []})
        return [row['tree'] for row in results if row['decision'] == 'image_read']

    def test_opaque_hides_site_files_and_literal_reinstates_wrong_content(self):
        self.assertEqual(self.exercise('opaque')[-2:], [{'agent/run':'v2'}] * 2)
        self.assertEqual(self.exercise('literal')[-2:], [{'agent/run':'v2', 'agent/site':'west'}] * 2)

    def test_explicit_deletes_preserve_each_site(self):
        want = [{'agent/run':'v2', 'agent/site':site} for site in ('west', 'east')]
        self.assertEqual(self.exercise('union')[-2:], want)
        self.assertEqual(self.exercise('base-specific')[-2:], want)

    def test_install_is_conditional_and_leaves_visible_tree_unchanged_on_conflict(self):
        db = store.connect(':memory:')
        try:
            layer.run(db, {'event_id':'publish','op':'publish','id':'pkg','entries':[{'kind':'put','path':'bin/app','data':'payload'}]})
            command = {'event_id':'first','op':'install','id':'device','layer':'pkg','if_revision':0}
            first = image.run(db, command)
            self.assertEqual(first, image.run(db, command))
            self.assertEqual(image.run(db, dict(command, event_id='stale')), {'decision':'image_install_denied','revision':1})
            self.assertEqual(image.run(db, {'event_id':'read','op':'read','id':'device'})['tree'], {'bin/app':'payload'})
        finally:
            db.close()
