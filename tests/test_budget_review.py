"""Budget recheck, same-class evidence isolation, receipt safety and sampling SLA.

The fable behind these tests: a short-connection party only has one waiting
slot. Stall A keeps 4 of 10 short visits, stall B keeps 2 of 3. A shines on
long visits while B usually leaves early there. Adding or removing A's long
visit records must never flip the short-lane ranking, because decisions for a
request class only read that class's evidence.

Timeline model: the live feed only accepts strictly increasing frame
sequences and times, so each exposure pushes fresh frames five seconds before
its decision time; the decision clock advances by ten seconds per exposure.
"""
import time
import unittest

from service.domain import events, strategy
from service.errors import ServiceError
from tests.test_operator import OperatorSetup

SHORT_LANE = 'lane-short'
LONG_LANE = 'lane-long'
STAY = strategy.LABELS[0]
LEFT = strategy.LABELS[1]
SLOT = 2000
FIRST_DECISION = 300
DECISION_STEP = 10


class BudgetReviewTests(OperatorSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.prepare()
        self.feed()
        self.sequences = {'stall-a': 1, 'stall-b': 1}
        self.exposure_count = 0
        self.clock = FIRST_DECISION

    def edition(self, budget=180):
        return {
            'name': 'fable-edition',
            'baseline': 'stall-a',
            'ttl': 60,
            'budget': budget,
            'min_sample': 1,
            'scope_floor': 1,
            'holdout_bp': 0,
            'entries': [
                {'key': 'stall-a', 'label': 'stall A', 'craft': 'craft-a',
                 'lanes': [SHORT_LANE, LONG_LANE], 'from': SLOT, 'until': 80_000,
                 'duration_minutes': 10, 'capacity': 50, 'accessible': True},
                {'key': 'stall-b', 'label': 'stall B', 'craft': 'craft-b',
                 'lanes': [SHORT_LANE, LONG_LANE], 'from': SLOT, 'until': 80_000,
                 'duration_minutes': 10, 'capacity': 50, 'accessible': True},
            ],
        }

    def make_request(self, receipt, at, lane=SHORT_LANE, minutes_left=30):
        return {'scope': 'market-street', 'at': at, 'receipt': receipt,
                'lane': lane, 'slot': SLOT, 'minutes_left': minutes_left,
                'party_size': 2, 'accessible': True, 'previous': []}

    def push_frame(self, key, delayed, at):
        self.sequences[key] += 1
        self.invoke('observe', {'scope': 'market-street', 'key': key,
                                'generation': 1, 'sequence': self.sequences[key],
                                'schema': 2, 'at': at,
                                'payload': {'accepting': True, 'current_people': 0,
                                            'minutes_delayed': delayed}})

    def publish_fable(self, budget=180):
        edition = self.edition(budget)
        self.invoke('stage', edition)
        self.invoke('publish', {'edition': 2, 'epoch': 1, 'at': 145})
        for key in ('stall-a', 'stall-b'):
            self.invoke('bind', {'scope': 'market-street', 'key': key,
                                 'expected_generation': 0, 'at': 140})
            self.invoke('observe', {'scope': 'market-street', 'key': key,
                                    'generation': 1, 'sequence': 1, 'schema': 2,
                                    'at': 150,
                                    'payload': {'accepting': True, 'current_people': 0,
                                                'minutes_delayed': 0}})
        # Baseline fresh frame valid for the first standalone decision (at=300).
        self.push_frame('stall-a', 0, FIRST_DECISION - 5)
        self.push_frame('stall-b', 0, FIRST_DECISION - 5)
        return edition

    def fresh_frames(self, frame_at):
        self.push_frame('stall-a', 0, frame_at)
        self.push_frame('stall-b', 0, frame_at)

    def steer(self, target, frame_at):
        """Make `target` win the next decision by delaying the other stall."""
        other = 'stall-b' if target == 'stall-a' else 'stall-a'
        self.push_frame(target, 0, frame_at)
        self.push_frame(other, 10, frame_at)

    def decide(self, receipt, at, **overrides):
        return self.invoke('decide', {**self.make_request(receipt, at), **overrides})

    def exposure(self, lane, target, label):
        self.exposure_count += 1
        self.clock += DECISION_STEP
        decision_at = self.clock
        self.steer(target, decision_at - 5)
        receipt = f'r-{self.exposure_count}'
        output = self.decide(receipt, decision_at, lane=lane, minutes_left=30)
        self.assertEqual(output['selected'], target,
                         f'frame steering failed for {target}: {output["results"]}')
        self.invoke('feedback', {'receipt': receipt, 'event': f'ev-{receipt}',
                                 'at': decision_at + 2,
                                 'received': decision_at + 3, 'label': label})

    def build_history(self, short_a, short_b, long_a):
        """Labeled receipts: short lane 4/10 on A and 2/3 on B, plus A's long run."""
        for _ in range(4):
            self.exposure(SHORT_LANE, 'stall-a', STAY)
        for _ in range(6):
            self.exposure(SHORT_LANE, 'stall-a', LEFT)
        for _ in range(2):
            self.exposure(SHORT_LANE, 'stall-b', STAY)
        if short_b:
            self.exposure(SHORT_LANE, 'stall-b', LEFT)
        for _ in range(long_a):
            self.exposure(LONG_LANE, 'stall-a', STAY)

    def add_long_run(self, count):
        """A's long-lane history only; the short-lane evidence stays untouched."""
        for _ in range(count):
            self.exposure(LONG_LANE, 'stall-a', STAY)

    def neutral_frames(self):
        frame_at = self.clock + 5
        self.push_frame('stall-a', 0, frame_at)
        self.push_frame('stall-b', 0, frame_at)
        return frame_at + 5

    def measure(self, receipt):
        measure_at = self.neutral_frames()
        return self.decide(receipt, measure_at)

    def test_long_visit_records_cannot_flip_short_lane_ranking(self):
        self.publish_fable()
        self.build_history(short_a=10, short_b=3, long_a=0)
        before = self.measure('short-pick-before')
        self.assertEqual(before['selected'], 'stall-b')
        before_rows = {row['key']: row for row in before['results']}

        # Add A's strong long-visit history: the short-lane choice must stay B.
        self.add_long_run(12)
        after = self.measure('short-pick-after')
        self.assertEqual(after['selected'], 'stall-b')
        self.assertEqual([row['key'] for row in after['results']],
                         ['stall-b', 'stall-a'])

        # A pooled-only view (the old behaviour) would now prefer A; segment
        # isolation is what keeps the short-lane ranking on B.
        pooled_a = events.rate({'stayed_for_demo': 16, 'left_early': 6},
                               strategy.LABELS, 2, 2)
        pooled_b = events.rate({'stayed_for_demo': 2, 'left_early': 1},
                               strategy.LABELS, 2, 2)
        self.assertGreater(pooled_a, pooled_b)

        # Removing that long run from the decision basis reproduces the original
        # short-lane numbers exactly: long records never entered the short rate.
        again = self.measure('short-pick-again')
        again_rows = {row['key']: row for row in again['results']}
        self.assertEqual(again['selected'], 'stall-b')
        self.assertEqual(again_rows['stall-a']['segment_labeled'], 10)
        self.assertEqual(again_rows['stall-b']['segment_labeled'], 3)
        self.assertEqual(again_rows['stall-a']['total_labeled'], 22)
        for key in ('stall-a', 'stall-b'):
            self.assertEqual(again_rows[key]['segment_rate'],
                             before_rows[key]['segment_rate'])
            self.assertEqual(again_rows[key]['segment'], SHORT_LANE)

    def test_segment_rates_on_receipt_only_reflect_the_request_lane(self):
        self.publish_fable()
        self.build_history(short_a=10, short_b=3, long_a=12)
        output = self.measure('readback')
        by_key = {row['key']: row for row in output['results']}
        # B: 2 stays of 3 short labels, shrunk toward the pooled prior.
        self.assertEqual(by_key['stall-b']['segment_labeled'], 3)
        self.assertEqual(by_key['stall-a']['segment_labeled'], 10)
        # Long-lane labels count into totals but never into the short rate.
        self.assertEqual(by_key['stall-a']['total_labeled'], 22)
        self.assertEqual(by_key['stall-b']['total_labeled'], 3)
        self.assertIn(SHORT_LANE, output['selection_reason'])
        self.assertIn('segment stay rate', output['selection_reason'])

    def test_retry_returns_original_receipt_without_duplicate_exposure(self):
        self.publish_fable()
        first = self.decide('once', self.clock)
        second = self.decide('once', self.clock)
        self.assertTrue(second['reused'])
        self.assertEqual(second['results'], first['results'])
        self.assertEqual(second['selection_reason'], first['selection_reason'])
        with self.app.storage.connection() as db:
            rows = db.execute(
                "SELECT count(*) FROM dispatch_receipt WHERE receipt='once'").fetchone()[0]
        # Exactly one stored continuation: the retry never created a second one.
        self.assertEqual(rows, 1)
        review = self.invoke('read-decision-receipt', {'receipt': 'once'})
        self.assertEqual(review['receipt']['selection_reason'],
                         first['selection_reason'])

    def test_issued_receipt_survives_a_later_edition_restore(self):
        self.publish_fable()
        issued = self.decide('restorable', self.clock)
        # A new publication moves the head; restoring the old edition must not
        # overwrite or delete the previously issued continuation.
        self.invoke('restore-edition', {'edition': 1, 'epoch': 2,
                                        'at': self.clock + 10})
        review = self.invoke('read-decision-receipt', {'receipt': 'restorable'})
        self.assertFalse(review['is_active_epoch'])
        self.assertEqual(review['receipt']['selected'], issued['selected'])
        self.assertEqual(review['receipt']['results'], issued['results'])

    def test_stay_budget_recheck_rejects_tight_connections_with_reason(self):
        # Slack after a 10-minute demo inside 30 minutes is 1200 s. Requiring a
        # 1300 s connection reserve must reject both stalls with dwell_budget.
        self.publish_fable(budget=1300)
        output = self.decide('tight', self.clock)
        self.assertIsNone(output['selected'])
        self.assertEqual({row['rejected'] for row in output['rejected']},
                         {'dwell_budget'})
        self.assertTrue(all('connection reserve' in row['reason']
                            for row in output['rejected']))
        self.assertEqual(output['selection_reason'], 'no admissible candidate')

    def test_admissible_carries_budget_margin_and_unique_key_tiebreak(self):
        self.publish_fable(budget=180)
        output = self.decide('margins', self.clock)
        for row in output['results']:
            self.assertGreaterEqual(row['stay_margin_seconds'],
                                    row['budget_reserve_seconds'])
            self.assertEqual(row['planned_end'] - row['planned_start'], 600)
        # Deterministic total order across repeated identical requests.
        repeated = self.decide('margins-copy', self.clock)
        self.assertEqual([row['key'] for row in repeated['results']],
                         [row['key'] for row in output['results']])

    def test_preview_explains_rejections_without_writing_exposures(self):
        self.publish_fable(budget=1300)
        data = {'entries': self.edition(1300)['entries'], 'baseline': 'stall-a',
                'context': self.make_request('preview-only', self.clock),
                'budget': 1300, 'holdout_bp': 0}
        for entry in data['entries']:
            entry['frame'] = {'schema': 2,
                              'payload': {'accepting': True, 'current_people': 0,
                                          'minutes_delayed': 0}}
        proof = strategy.preview(data)
        self.assertEqual(proof['results'], [])
        self.assertEqual({row['rejected'] for row in proof['rejected']},
                         {'dwell_budget'})
        with self.app.storage.connection() as db:
            self.assertEqual(
                db.execute('SELECT count(*) FROM dispatch_receipt').fetchone()[0], 0)

    def test_two_hundred_layered_samples_return_well_under_two_seconds(self):
        self.publish_fable()
        for number in range(200):
            self.clock += 1
            self.fresh_frames(self.clock - 5)
            self.decide(f'bulk-{number}', self.clock)
        sample_at = self.clock + 5
        started = time.perf_counter()
        page = self.invoke('sample-outcomes', {'scope': 'market-street', 'epoch': 2,
                                               'at': sample_at, 'limit': 200})
        elapsed = time.perf_counter() - started
        self.assertEqual(len(page['items']), 200)
        self.assertIsNone(page['next'])
        self.assertLess(elapsed, 2.0)
        # The layered view keeps segment attribution on every row.
        self.assertTrue(all(item['segment'] in (SHORT_LANE, LONG_LANE)
                            for item in page['items']))

    def test_sample_limit_above_five_hundred_is_rejected(self):
        self.publish_fable()
        with self.assertRaises(ServiceError) as raised:
            self.invoke('sample-outcomes', {'scope': 'market-street', 'epoch': 2,
                                            'at': self.clock + 5, 'limit': 501})
        self.assertEqual(raised.exception.code, 'invalid_action_input')


if __name__ == '__main__':
    unittest.main()
