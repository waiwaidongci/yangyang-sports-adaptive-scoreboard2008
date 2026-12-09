import time
import unittest
from tempfile import TemporaryDirectory
from pathlib import Path

from service.application import Application
from service.domain import coverage, workflow
from service.errors import ServiceError


def five_zones(small=120, large=80):
    """Five zones sharing one screen: four stands plus a remote wheelchair zone."""
    return {
        'session': 'finals-2026', 'screen': 'main-stand-screen',
        'small_capacity': small, 'large_capacity': large, 'next_session': 'finals-2027',
        'zones': [
            {'zone': 'north-near', 'demand': 60, 'small_capacity': 60, 'large_capacity': 40},
            {'zone': 'south-near', 'demand': 50, 'small_capacity': 50, 'large_capacity': 30},
            {'zone': 'east-stand', 'demand': 30, 'small_capacity': 30, 'large_capacity': 20},
            {'zone': 'west-stand', 'demand': 30, 'small_capacity': 30, 'large_capacity': 20},
            {'zone': 'remote-wheelchair', 'demand': 20, 'small_capacity': 0, 'large_capacity': 20,
             'wheelchair': True},
        ],
    }


class CoverageSetup:
    def start(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / 'coverage.db'
        self.app = Application(self.database, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)

    def invoke(self, action, data, request_id=None):
        return self.app.dispatch(action, data, request_id)


class CoverageReviewTests(CoverageSetup, unittest.TestCase):
    def setUp(self):
        self.start()

    def test_review_reports_coverage_uncovered_zones_and_zone_capacities(self):
        result = self.invoke('submit-coverage-review', five_zones())[0]
        # Near zones are crowded: the small font covers more people, so it is selected.
        self.assertEqual(result['selected_font'], 'small')
        self.assertEqual(result['deferred_font'], 'large')
        self.assertEqual(result['total_demand'], 190)
        self.assertEqual(result['covered_people'], 120)
        self.assertEqual(result['uncovered_people'], 70)
        self.assertEqual(result['uncovered_zones'], ['east-stand', 'west-stand', 'remote-wheelchair'])
        # Each zone reports its demand and both font capacities.
        zones = {row['zone']: row for row in result['zones']}
        self.assertEqual(len(zones), 5)
        self.assertEqual(zones['north-near']['capacities'], {'small': 60, 'large': 40})
        self.assertEqual(zones['north-near']['covered_people'], 60)
        self.assertEqual(zones['remote-wheelchair']['capacities'], {'small': 0, 'large': 20})
        self.assertEqual(zones['remote-wheelchair']['gap_people'], 20)
        # The allocation can never exceed the screen capacity for the chosen font.
        self.assertLessEqual(result['covered_people'],
                             result['screen_capacity'][result['selected_font']])
        self.assertEqual(sum(row['covered_people'] for row in result['zones']),
                         result['covered_people'])

    def test_screen_capacity_caps_coverage_even_when_zone_capacity_is_larger(self):
        # Every zone claims enough capacity, but the screen itself only fits 40 people.
        payload = five_zones(small=40, large=40)
        result = self.invoke('submit-coverage-review', payload)[0]
        self.assertEqual(result['covered_people'], 40)
        self.assertLessEqual(result['covered_people'], result['screen_capacity']['small'])
        self.assertEqual(sum(row['covered_people'] for row in result['zones']), 40)

    def test_disabled_screen_is_excluded_and_not_counted(self):
        payload = five_zones()
        payload['enabled'] = False
        with self.assertRaises(ServiceError) as raised:
            self.invoke('submit-coverage-review', payload)
        self.assertEqual(raised.exception.code, 'screen_disabled')
        # Nothing was written, so the session still has no review.
        with self.assertRaises(ServiceError) as missing:
            self.invoke('read-coverage-review', {'session': payload['session']})
        self.assertEqual(missing.exception.code, 'review_missing')

    def test_wheelchair_zone_rejects_a_small_font_capacity(self):
        payload = five_zones()
        payload['zones'][4]['small_capacity'] = 12
        with self.assertRaises(ServiceError) as raised:
            self.invoke('submit-coverage-review', payload)
        self.assertEqual(raised.exception.status, 422)

    def test_tie_prefers_large_font_to_protect_wheelchair_zone(self):
        # Both fonts fit the same number of people; the wheelchair zone has no
        # alternative screen, so the large font wins the tie.
        payload = five_zones(small=80, large=80)
        result = self.invoke('submit-coverage-review', payload)[0]
        self.assertEqual(result['font_plans']['small']['covered_people'],
                         result['font_plans']['large']['covered_people'])
        self.assertEqual(result['selected_font'], 'large')
        self.assertEqual(result['deferred_font'], 'small')

    def test_selected_font_names_the_other_side_gap_and_defers_to_next_session(self):
        result = self.invoke('submit-coverage-review', five_zones())[0]
        backlog = result['backlog']
        # The deferred (large) font leaves a documented gap in every zone it could not cover.
        by_zone = {row['zone']: row for row in backlog}
        self.assertEqual(by_zone['remote-wheelchair']['gap_people'], 20)
        self.assertEqual(by_zone['remote-wheelchair']['reason'], 'remote_wheelchair_no_alternative')
        self.assertEqual(by_zone['north-near']['reason'], 'font_capacity_gap')
        self.assertTrue(all(row['font'] == 'large' for row in backlog))
        self.assertTrue(all(row['next_session'] == 'finals-2027' for row in backlog))
        read = self.invoke('read-coverage-backlog', {'session': 'finals-2027'})[0]
        self.assertEqual({row['zone'] for row in read['carried']},
                         {row['zone'] for row in backlog})

    def test_same_session_retry_does_not_create_a_second_review(self):
        payload = five_zones()
        first, replayed = self.invoke('submit-coverage-review', payload, 'review-key')
        self.assertFalse(replayed)
        self.assertFalse(first['replayed'])
        # Transport-level replay with the same key returns the stored receipt.
        second, replayed = self.invoke('submit-coverage-review', payload, 'review-key')
        self.assertTrue(replayed)
        self.assertEqual(second, first)
        # A retry without an idempotency key still reuses the single domain review.
        third = self.invoke('submit-coverage-review', payload)[0]
        self.assertTrue(third['replayed'])
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM coverage_review').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM coverage_zone').fetchone()[0], 5)
            self.assertEqual(db.execute('SELECT count(*) FROM coverage_backlog').fetchone()[0],
                             len(first['backlog']))

    def test_retry_with_changed_inputs_conflicts(self):
        payload = five_zones()
        self.invoke('submit-coverage-review', payload, 'review-key')
        with self.assertRaises(ServiceError) as raised:
            self.invoke('submit-coverage-review', {**payload, 'small_capacity': 100})
        self.assertEqual(raised.exception.code, 'review_conflict')

    def test_idempotency_key_reused_for_different_input_is_rejected(self):
        self.invoke('submit-coverage-review', five_zones(), 'shared-key')
        other = five_zones()
        other['session'] = 'other-session'
        with self.assertRaises(ServiceError) as raised:
            self.invoke('submit-coverage-review', other, 'shared-key')
        self.assertEqual(raised.exception.code, 'request_conflict')

    def test_gaps_carry_into_the_next_session_review(self):
        first = self.invoke('submit-coverage-review', five_zones(), 'review-1')[0]
        deferred = {row['zone']: row['gap_people'] for row in first['backlog']}
        # The next session review carries forward the gaps deferred to it.
        next_payload = five_zones()
        next_payload['session'] = 'finals-2027'
        next_payload['next_session'] = 'finals-2028'
        second = self.invoke('submit-coverage-review', next_payload, 'review-2')[0]
        carried = {row['zone']: row['gap_people'] for row in second['carried_backlog']}
        self.assertEqual(carried, deferred)
        self.assertTrue(all(row['origin_session'] == 'finals-2026'
                            for row in second['carried_backlog']))
        read = self.invoke('read-coverage-backlog', {'session': 'finals-2027'})[0]
        self.assertEqual({row['zone'] for row in read['carried']}, set(deferred))

    def test_invalid_inputs_are_rejected(self):
        cases = [
            {'zones': []},
            {'zones': [{'zone': 'only', 'demand': 0, 'small_capacity': 1, 'large_capacity': 1}]},
            {'zones': [{'zone': 'a', 'demand': 5, 'small_capacity': 1, 'large_capacity': 1},
                       {'zone': 'a', 'demand': 5, 'small_capacity': 1, 'large_capacity': 1}]},
            {'small_capacity': 0, 'large_capacity': 0},
            {'next_session': 'finals-2026'},
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                payload = five_zones()
                payload.update(overrides)
                with self.assertRaises((ValueError, ServiceError)):
                    self.invoke('submit-coverage-review', payload)


class TransitionAndDemandTests(CoverageSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.session = 'finals-2026'
        self.next_session = 'finals-2027'

    def transition(self, event, **overrides):
        data = {'event': event, 'session': self.session, 'zone': 'north-near', 'people': 5,
                'observed_at': 100, 'received_at': 105}
        data.update(overrides)
        return self.invoke('record-zone-transition', data, event)[0]

    def test_transition_before_review_stays_in_current_session(self):
        result = self.transition('early-1')
        self.assertEqual(result, {'recorded': True, 'event': 'early-1',
                                  'recorded_session': self.session, 'late': False})

    def test_late_transition_after_review_only_enters_next_session(self):
        # Naming a next session while the review is still open makes no sense.
        with self.assertRaises(ServiceError) as opened:
            self.transition('early-2', next_session=self.next_session)
        self.assertEqual(opened.exception.code, 'review_open')
        self.transition('early-1')
        self.invoke('submit-coverage-review', five_zones(), 'review-key')
        # After the review, a late arrival must name the next session.
        with self.assertRaises(ServiceError) as closed:
            self.transition('late-1', observed_at=200, received_at=210)
        self.assertEqual(closed.exception.code, 'review_closed')
        late = self.transition('late-1', observed_at=200, received_at=210,
                               next_session=self.next_session)
        self.assertEqual(late, {'recorded': True, 'event': 'late-1',
                                'recorded_session': self.next_session, 'late': True})
        old = self.invoke('query-zone-demand', {'session': self.session})[0]
        new = self.invoke('query-zone-demand', {'session': self.next_session})[0]
        self.assertEqual(old['total_records'], 1)
        self.assertEqual(old['late_records'], 0)
        self.assertEqual(new['total_records'], 1)
        self.assertEqual(new['total_people'], 5)
        self.assertEqual(new['late_records'], 1)
        self.assertTrue(new['items'][0]['late'])

    def test_transition_event_is_idempotent(self):
        first = self.transition('dup-1')
        self.assertTrue(first['recorded'])
        again, replayed = self.invoke('record-zone-transition',
                                      {'event': 'dup-1', 'session': self.session, 'zone': 'north-near',
                                       'people': 5, 'observed_at': 100, 'received_at': 105}, 'dup-1')
        self.assertTrue(replayed)
        self.assertEqual(again['event'], 'dup-1')
        with self.assertRaises(ServiceError) as raised:
            self.invoke('record-zone-transition',
                        {'event': 'dup-1', 'session': self.session, 'zone': 'north-near',
                         'people': 9, 'observed_at': 100, 'received_at': 105})
        self.assertEqual(raised.exception.code, 'transition_clash')

    def test_demand_query_paginates_with_a_keyset_cursor(self):
        for index in range(5):
            self.transition(f'e-{index}', people=index + 1)
        page = self.invoke('query-zone-demand', {'session': self.session, 'limit': 2})[0]
        self.assertEqual(len(page['items']), 2)
        self.assertIsNotNone(page['next'])
        self.assertEqual(page['total_records'], 5)
        cursor = page['next']
        rest = self.invoke('query-zone-demand', {'session': self.session, 'limit': 10, 'after': cursor})[0]
        self.assertEqual(len(rest['items']), 3)
        self.assertIsNone(rest['next'])
        self.assertEqual([row['row_id'] for row in rest['items']],
                         sorted(row['row_id'] for row in rest['items']))

    def test_twenty_thousand_demand_rows_query_under_two_seconds(self):
        # Bulk insert through the domain action so every row passes the same validation.
        rows = [{'event': f'arrival-{index}', 'session': self.session, 'zone': 'north-near',
                 'people': 1, 'observed_at': index, 'received_at': index} for index in range(20_000)]
        with self.app.storage.connection() as db:
            with self.app.storage.transaction(db):
                db.executemany('''INSERT INTO coverage_transition(event,session,zone,people,observed_at,
                    received_at,next_session,recorded_session,late) VALUES(?,?,?,?,?,?,?,?,?)''',
                               [(row['event'], row['session'], row['zone'], row['people'],
                                 row['observed_at'], row['received_at'], None, row['session'], 0)
                                for row in rows])
        start = time.perf_counter()
        first = self.invoke('query-zone-demand', {'session': self.session, 'limit': 100})[0]
        cursor = first['next']
        fetched = len(first['items'])
        while cursor is not None:
            page = self.invoke('query-zone-demand',
                               {'session': self.session, 'limit': 100, 'after': cursor})[0]
            fetched += len(page['items'])
            cursor = page['next']
        elapsed = time.perf_counter() - start
        self.assertEqual(fetched, 20_000)
        self.assertEqual(first['total_records'], 20_000)
        self.assertEqual(first['total_people'], 20_000)
        self.assertLess(elapsed, 2.0, f'paginated query took {elapsed:.3f}s')


if __name__ == '__main__':
    unittest.main()
