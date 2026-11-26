import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from flowcourt import linkinvoice, linkmeter
from flowcourt.store import connect, replay


class LinkBilling(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / 'carrier.sqlite')
        self.db = connect(self.path)
        self.addCleanup(self.db.close)

    def test_statement_and_payment_are_pinned_to_original_samples(self):
        fixture = Path(__file__).resolve().parents[1] / 'fixtures/linkinvoice_normal.json'
        outcomes = []
        for event in json.loads(fixture.read_text(encoding='ascii')):
            module = linkmeter if event.get('subsystem') == 'linkmeter' else linkinvoice
            outcomes.append(module.run(self.db, event))
        self.assertEqual(outcomes[8], {'decision': 'statement_issued', 'billed_units': 9, 'amount': 18})
        self.assertEqual(outcomes[9], {'decision': 'statement_paid', 'amount': 18})
        self.assertEqual(outcomes[12], {'decision': 'statement_issued', 'billed_units': 18, 'amount': 36})
        self.assertEqual(outcomes[13]['amount'], 18)
        self.assertEqual(outcomes[14]['decision'], 'statement_already_paid')
        self.assertTrue(replay(self.path)['verified'])

    def test_missing_samples_cannot_be_inferred_from_zero(self):
        command = dict(event_id='statement', op='issue', id='s', circuits=['a'], start=0,
                       end=1, percentile=75, rate=2)
        self.assertEqual(linkinvoice.run(self.db, command)['decision'], 'statement_missing_readings')
        self.assertEqual(linkmeter.run(self.db, dict(event_id='a0', op='record', circuit='a',
                         bucket=0, revision=1, units=0))['decision'], 'reading_recorded')
        self.assertEqual(linkinvoice.run(self.db, {**command, 'event_id': 'after'})['amount'], 0)
        self.assertTrue(replay(self.path)['verified'])
