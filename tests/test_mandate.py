"""Tests for offline layered update packages with retain manifests.

The same package must refresh the agent directory on sites built from
different base trees: legacy files disappear while each site's own bytes stay
readable at their original paths. All trees live in SQLite.
"""
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from flowcourt import image, layer, store

ROOT = Path(__file__).resolve().parents[1]
FAMILY = 'agent-line'
BASES = {
    'west': {'agent/run': 'v1', 'agent/site': 'west-bytes', 'agent/a': 'stale-a',
             'agent/b': 'stale-b', 'etc/host': 'keep'},
    'east': {'agent/run': 'v1', 'agent/site': 'east-bytes', 'agent/c': 'stale-c',
             'agent/d': 'stale-d', 'etc/host': 'keep'},
    'north': {'agent/run': 'v1', 'agent/a': 'north-config-a',
              'agent/site.d/overrides': 'north-overrides',
              'agent/new-legacy': 'stale-n', 'etc/host': 'keep'},
}
KEEP = {'west': ('agent/site', 'etc/host'),
        'east': ('agent/site', 'etc/host'),
        'north': ('agent/a', 'agent/site.d/overrides', 'etc/host')}
FAMILY_LAYER = [{'kind': 'scrub', 'path': 'agent'},
                {'kind': 'put', 'path': 'agent/run', 'data': 'v2'}]


class MandateTestBase(unittest.TestCase):
    def setUp(self):
        self.db = store.connect(':memory:')
        self.counter = 0

    def tearDown(self):
        self.db.close()

    def call(self, module, **command):
        self.counter += 1
        command['event_id'] = f'evt-{self.counter}'
        return module.run(self.db, command)

    def publish_tree(self, site):
        self.call(layer, op='publish', id=f'base-{site}',
                  entries=[{'kind': 'put', 'path': p, 'data': d}
                           for p, d in sorted(BASES[site].items())])
        result = self.call(image, op='install', id=site, layer=f'base-{site}',
                           if_revision=0, family=FAMILY)
        self.assertEqual(result['decision'], 'image_installed')

    def read(self, site):
        return self.call(image, op='read', id=site)

    def manifest(self, site, keep=None):
        result = self.call(image, op='manifest', id=site)
        self.assertEqual(result['decision'], 'image_manifest')
        keep = set(KEEP[site] if keep is None else keep)
        retain = [r for r in result['retain'] if r['path'] in keep]
        return result['base_digest'], retain

    def publish_family_layer(self):
        result = self.call(layer, op='publish', id='family-v2', entries=FAMILY_LAYER,
                           mandate='family', family=FAMILY)
        self.assertEqual(result['decision'], 'layer_published')

    def family_install(self, site, update_id=None, **overrides):
        base_digest, retain = self.manifest(site)
        command = {'op': 'install', 'id': site, 'layer': 'family-v2', 'if_revision': 1,
                   'update_id': update_id or f'upd-{site}', 'family': FAMILY,
                   'base_digest': base_digest, 'retain': retain}
        command.update(overrides)
        return self.call(image, **command)

    def assert_updated_tree(self, site):
        tree = self.read(site)['tree']
        expected = {'agent/run': 'v2'}
        for path in KEEP[site]:
            expected[path] = BASES[site][path]
        self.assertEqual(tree, expected)


class PublishTests(MandateTestBase):
    def test_mandated_layers_are_capped_at_three_instructions(self):
        four = [{'kind': 'remove', 'path': f'agent/x{i}'} for i in range(3)]
        four.append({'kind': 'put', 'path': 'agent/run', 'data': 'v2'})
        result = self.call(layer, op='publish', id='too-big', entries=four,
                           mandate='base', base_digests=['abc'])
        self.assertEqual(result, {'decision': 'layer_instruction_limit', 'limit': 3})

    def test_base_mandate_requires_digest_allowlist_and_rejectable_kinds(self):
        bad = self.call(layer, op='publish', id='bad', entries=FAMILY_LAYER,
                        mandate='base', base_digests=[])
        self.assertEqual(bad['decision'], 'layer_mandate_denied')
        opaque = self.call(layer, op='publish', id='opaque-pkg',
                           entries=[{'kind': 'opaque', 'path': 'agent'},
                                    {'kind': 'put', 'path': 'agent/run', 'data': 'v2'}],
                           mandate='base', base_digests=['abc'])
        self.assertEqual(opaque['decision'], 'layer_mandate_denied')

    def test_family_mandate_requires_one_scrub_and_puts_under_it(self):
        no_scrub = self.call(layer, op='publish', id='no-scrub',
                             entries=[{'kind': 'put', 'path': 'agent/run', 'data': 'v2'}],
                             mandate='family', family=FAMILY)
        self.assertEqual(no_scrub['decision'], 'layer_mandate_denied')
        escape = self.call(layer, op='publish', id='escape',
                           entries=[{'kind': 'scrub', 'path': 'agent'},
                                    {'kind': 'put', 'path': 'etc/host', 'data': 'x'}],
                           mandate='family', family=FAMILY)
        self.assertEqual(escape['decision'], 'layer_mandate_denied')
        duplicate = self.call(layer, op='publish', id='dup',
                              entries=[{'kind': 'scrub', 'path': 'agent'},
                                       {'kind': 'scrub', 'path': 'agent'},
                                       {'kind': 'put', 'path': 'agent/run', 'data': 'v2'}],
                              mandate='family', family=FAMILY)
        self.assertEqual(duplicate['decision'], 'layer_mandate_denied')

    def test_plain_layer_keeps_legacy_semantics_and_remains_unbounded(self):
        entries = [{'kind': 'remove', 'path': f'f{i}'} for i in range(5)]
        result = self.call(layer, op='publish', id='plain', entries=entries)
        self.assertEqual(result, {'decision': 'layer_published', 'entries': 5})
        row = store.one(self.db, 'SELECT mandate, scope FROM image_layers WHERE id=?', ('plain',))
        self.assertIsNone(row['mandate'])


class FamilyDelegationTests(MandateTestBase):
    def setUp(self):
        super().setUp()
        for site in BASES:
            self.publish_tree(site)
        self.publish_family_layer()

    def test_one_package_updates_west_and_east_keeping_their_own_bytes(self):
        for site in ('west', 'east'):
            result = self.family_install(site)
            self.assertEqual(result['decision'], 'image_installed')
            self.assertEqual(result['revision'], 2)
            self.assert_updated_tree(site)

    def test_same_package_then_installs_on_previously_unseen_north(self):
        result = self.family_install('north')
        self.assertEqual(result['decision'], 'image_installed')
        tree = self.read('north')['tree']
        # The site's own bytes, read from the installed tree rather than any
        # constant carried by the package.
        self.assertEqual(tree['agent/a'], 'north-config-a')
        self.assertEqual(tree['agent/site.d/overrides'], 'north-overrides')
        self.assertEqual(tree['agent/run'], 'v2')
        self.assertNotIn('agent/new-legacy', tree)  # unlisted legacy cleared
        self.assertEqual(tree['etc/host'], 'keep')  # outside the directory intact

    def test_legacy_files_are_gone_but_unlisted_outside_bytes_are_untouched(self):
        self.family_install('west')
        tree = self.read('west')['tree']
        for stale in ('agent/a', 'agent/b'):
            self.assertNotIn(stale, tree)
        self.assertEqual(tree['etc/host'], 'keep')

    def test_old_receiver_base_specific_package_is_refused_on_north(self):
        west_digest, _ = self.manifest('west', keep=('agent/site',))
        self.call(layer, op='publish', id='west-v2',
                  entries=[{'kind': 'remove', 'path': 'agent/a'},
                           {'kind': 'remove', 'path': 'agent/b'},
                           {'kind': 'put', 'path': 'agent/run', 'data': 'v2'}],
                  mandate='base', base_digests=[west_digest])
        north_digest, north_retain = self.manifest('north')
        result = self.call(image, op='install', id='north', layer='west-v2', if_revision=1,
                           update_id='old-path', family=FAMILY,
                           base_digest=north_digest, retain=north_retain)
        self.assertEqual(result, {'decision': 'mandate_mismatch', 'reason': 'site_package_missing'})
        # The un-updated tree stays visible in full.
        self.assertEqual(self.read('north')['tree'], BASES['north'])

    def test_base_specific_three_instruction_package_still_works_without_upgrade(self):
        west_digest, west_retain = self.manifest('west', keep=('agent/site',))
        self.call(layer, op='publish', id='west-v2',
                  entries=[{'kind': 'remove', 'path': 'agent/a'},
                           {'kind': 'remove', 'path': 'agent/b'},
                           {'kind': 'put', 'path': 'agent/run', 'data': 'v2'}],
                  mandate='base', base_digests=[west_digest])
        result = self.call(image, op='install', id='west', layer='west-v2', if_revision=1,
                           update_id='upd-west-base', family=FAMILY,
                           base_digest=west_digest, retain=west_retain)
        self.assertEqual(result['decision'], 'image_installed')
        self.assert_updated_tree('west')
        # The same delegated package still rejects an out-of-allowlist base.
        east_digest, east_retain = self.manifest('east', keep=('agent/site',))
        refused = self.call(image, op='install', id='east', layer='west-v2', if_revision=1,
                            update_id='upd-east-x', family=FAMILY,
                            base_digest=east_digest, retain=east_retain)
        self.assertEqual(refused['decision'], 'mandate_mismatch')

    def test_other_site_bytes_old_reads_and_package_constants_cannot_substitute(self):
        north_digest, north_retain = self.manifest('north')
        # Another site's same-named path (west agent/a held "stale-a").
        foreign = [dict(item) for item in north_retain]
        foreign[0]['sha256'] = image.byte_digest(BASES['west']['agent/a'])
        result = self.call(image, op='install', id='north', layer='family-v2', if_revision=1,
                           update_id='upd-foreign', family=FAMILY,
                           base_digest=north_digest, retain=foreign)
        self.assertEqual(result, {'decision': 'retain_denied', 'path': 'agent/a'})
        # A fabricated constant hash is rejected just the same.
        bogus = [dict(item) for item in north_retain]
        bogus[0]['sha256'] = 'deadbeef'
        result = self.call(image, op='install', id='north', layer='family-v2', if_revision=1,
                           update_id='upd-bogus', family=FAMILY,
                           base_digest=north_digest, retain=bogus)
        self.assertEqual(result['decision'], 'retain_denied')
        self.assertEqual(self.read('north')['tree'], BASES['north'])

    def test_retain_collision_with_a_replaced_path_is_rejected_and_tree_kept(self):
        base_digest, retain = self.manifest('west')
        retain.append({'path': 'agent/run', 'sha256': image.byte_digest('v1')})
        result = self.call(image, op='install', id='west', layer='family-v2', if_revision=1,
                           update_id='upd-collision', family=FAMILY,
                           base_digest=base_digest, retain=retain)
        self.assertEqual(result, {'decision': 'retain_conflict', 'path': 'agent/run'})
        self.assertEqual(self.read('west')['tree'], BASES['west'])

    def test_stale_base_digest_after_local_change_is_rejected_then_new_manifest_succeeds(self):
        approved_digest, approved_retain = self.manifest('west')
        # A retained file changes and a new to-be-retained path appears after precheck.
        edited = self.call(image, op='local_edit', id='west', if_revision=1,
                           puts={'agent/site': 'west-bytes-v2', 'etc/extra': 'added'})
        self.assertEqual(edited['decision'], 'image_revised')
        stale = self.call(image, op='install', id='west', layer='family-v2', if_revision=1,
                          update_id='upd-stale', family=FAMILY,
                          base_digest=approved_digest, retain=approved_retain)
        self.assertEqual(stale, {'decision': 'image_install_denied', 'revision': 2})
        # No intermediate tree leaked: legacy files are still present.
        self.assertEqual(self.read('west')['tree']['agent/a'], 'stale-a')
        fresh_digest, fresh_retain = self.manifest('west')
        fresh_retain = [r for r in fresh_retain
                        if r['path'] in set(KEEP['west']) | {'etc/extra'}]
        refused = self.call(image, op='install', id='west', layer='family-v2', if_revision=2,
                            update_id='upd-wrong-digest', family=FAMILY,
                            base_digest=approved_digest, retain=fresh_retain)
        self.assertEqual(refused['decision'], 'base_mismatch')
        good = self.call(image, op='install', id='west', layer='family-v2', if_revision=2,
                         update_id='upd-good', family=FAMILY,
                         base_digest=fresh_digest, retain=fresh_retain)
        self.assertEqual(good['decision'], 'image_installed')
        tree = self.read('west')['tree']
        self.assertEqual(tree, {'agent/run': 'v2', 'agent/site': 'west-bytes-v2',
                                'etc/host': 'keep', 'etc/extra': 'added'})

    def test_failed_install_does_not_persist_and_replay_never_double_advances(self):
        result = self.family_install('west')
        # Re-send the exact original request: the event ledger returns the
        # stored receipt without touching the revision.
        last_event = store.one(self.db, 'SELECT * FROM events ORDER BY seq DESC LIMIT 1')
        replayed = image.run(self.db, json.loads(last_event['payload']))
        self.assertEqual(replayed, result)
        self.assertEqual(self.read('west')['revision'], 2)
        # A fresh request carrying the same update id is a duplicate.
        duplicate = self.family_install('west', update_id='upd-west', if_revision=2)
        self.assertEqual(duplicate['decision'], 'update_duplicate')
        self.assertEqual(duplicate['revision'], 2)
        confirmation = store.many(self.db, 'SELECT * FROM install_confirmations')
        self.assertEqual(len(confirmation), 1)

    def test_receiver_enforces_the_instruction_cap_even_on_a_bypassed_publish(self):
        base_digest, retain = self.manifest('west')
        # Insert an over-cap mandated layer straight into the table, as if a
        # package had bypassed the publisher-side check.
        entries = [{'kind': 'remove', 'path': f'agent/x{i}'} for i in range(3)]
        entries.append({'kind': 'put', 'path': 'agent/run', 'data': 'v2'})
        self.db.execute('INSERT INTO image_layers VALUES(?,?,?,?)',
                        ('sneaky', json.dumps(entries), 'base',
                         json.dumps([base_digest])))
        result = self.call(image, op='install', id='west', layer='sneaky', if_revision=1,
                           update_id='upd-sneaky', family=FAMILY,
                           base_digest=base_digest, retain=retain)
        self.assertEqual(result, {'decision': 'package_conflict', 'limit': 3})
        self.assertEqual(self.read('west')['tree'], BASES['west'])

    def test_verification_failure_never_publishes_an_intermediate_tree(self):
        base_digest, retain = self.manifest('west')
        # A second retained path (etc/host) exists; ask to retain a non-existent file.
        retain.append({'path': 'agent/ghost', 'sha256': image.byte_digest('x')})
        result = self.call(image, op='install', id='west', layer='family-v2', if_revision=1,
                           update_id='upd-ghost', family=FAMILY,
                           base_digest=base_digest, retain=retain)
        self.assertEqual(result['decision'], 'retain_denied')
        self.assertEqual(self.read('west')['tree'], BASES['west'])
        self.assertEqual(store.many(self.db, 'SELECT * FROM install_confirmations'), [])


class FixtureAndReplayTests(unittest.TestCase):
    def test_family_fixture_matches_module_computed_manifests_and_digests(self):
        events = json.loads((ROOT / 'fixtures' / 'image_family.json').read_text(encoding='utf-8'))
        # The retain hashes baked into the static fixture must equal what the
        # module computes from the site's own base tree.
        by_layer = {e['id']: e for e in events if e.get('op') == 'publish'}
        for site in BASES:
            expected_digest = image.digest(BASES[site])
            install = next(e for e in events
                           if e.get('op') == 'install' and e.get('id') == site
                           and e.get('update_id') == f'upd-{site}')
            self.assertEqual(install['base_digest'], expected_digest)
            for item in install['retain']:
                self.assertEqual(item['sha256'], image.byte_digest(BASES[site][item['path']]))
        self.assertLessEqual(len(by_layer['family-v2']['entries']), 3)

    def test_cli_fixture_install_and_replay(self):
        events = json.loads((ROOT / 'fixtures' / 'image_family.json').read_text(encoding='utf-8'))
        with TemporaryDirectory() as temp:
            db_path = Path(temp) / 'family.sqlite'
            install = subprocess.run(
                [sys.executable, '-B', '-m', 'flowcourt', 'image', '--db', str(db_path),
                 '--fixture', 'fixtures/image_family.json'],
                cwd=ROOT, capture_output=True, text=True, check=True)
            outcomes = json.loads(install.stdout)[0]['outcomes']
            self.assertEqual(len(outcomes), len(events))
            north_reads = [o for o in outcomes if o.get('decision') == 'image_read'
                           and o.get('family') == FAMILY]
            final_north = next(o for o in reversed(north_reads)
                               if o['tree'].get('agent/run') == 'v2')
            self.assertEqual(final_north['tree']['agent/a'], 'north-config-a')
            self.assertEqual(final_north['tree']['agent/site.d/overrides'], 'north-overrides')
            self.assertNotIn('agent/new-legacy', final_north['tree'])
            replay = subprocess.run(
                [sys.executable, '-B', '-m', 'flowcourt', 'replay', '--db', str(db_path)],
                cwd=ROOT, capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(replay.stdout),
                             {'events': len(events), 'verified': True, 'differences': []})


if __name__ == '__main__':
    unittest.main()
