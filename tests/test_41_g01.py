"""G01: spending by task and by calendar day, and the decision at a cost limit. Fake clock, explicit time zones."""
import datetime as dt
import unittest

import helpers  # noqa: F401  (puts the repository on the path)
from orchestrator.core.clock import FakeClock
from orchestrator.core.cost_limit import DAY, TASK, Spend, decide, spend_by_day, spend_by_task

UTC = dt.timezone.utc
EAST = dt.timezone(dt.timedelta(hours=1))


def at(text):
    return dt.datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp()


def rec(task, ts, cost):
    return {'task': task, 'ts': ts, 'cost_usd': cost}


class SpringForward(dt.tzinfo):
    """UTC+1, then UTC+2 from 2026-03-29 01:00 UTC. No system time zone data is needed."""

    def utcoffset(self, value):
        return dt.timedelta(hours=1 if value.replace(tzinfo=None) < dt.datetime(2026, 3, 29, 3) else 2)

    def dst(self, value):
        return self.utcoffset(value) - dt.timedelta(hours=1)

    def tzname(self, value):
        return 'test'

    def fromutc(self, value):
        return value + dt.timedelta(hours=1 if value.replace(tzinfo=None) < dt.datetime(2026, 3, 29, 1) else 2)


class Totals(unittest.TestCase):
    def test_by_task(self):
        records = [rec('A', 0, 1.25), rec('B', 0, 4), rec('A', 90000, 0.5)]
        self.assertEqual(spend_by_task(records), {'A': Spend(1.75, 2), 'B': Spend(4.0, 1)})

    def test_by_day_across_midnight(self):
        records = [rec('A', at('2026-05-01T23:59:59'), 1), rec('A', at('2026-05-02T00:00:00'), 2),
                   rec('B', '2026-05-02T12:00:00Z', 4)]
        self.assertEqual(spend_by_day(records, UTC),
                         {dt.date(2026, 5, 1): Spend(1.0, 1), dt.date(2026, 5, 2): Spend(6.0, 2)})

    def test_the_day_is_the_one_of_the_given_zone(self):
        records = [rec('A', '2026-05-01T23:30:00Z', 1)]
        self.assertEqual(list(spend_by_day(records, UTC)), [dt.date(2026, 5, 1)])
        self.assertEqual(list(spend_by_day(records, EAST)), [dt.date(2026, 5, 2)])

    def test_unknown_costs_are_counted_apart_and_zero_is_known(self):
        bad = [None, '1.0', True, -1, float('nan'), float('inf'), 10 ** 400]
        records = [rec('A', 0, cost) for cost in [0, 2.0, *bad]] + [{'task': 'A', 'ts': 0}]
        self.assertEqual(spend_by_task(records), {'A': Spend(2.0, 2, len(bad) + 1)})

    def test_unreadable_times_are_kept_apart(self):
        records = [rec('A', ts, 1) for ts in (None, 'yesterday', float('nan'), -9e10)]
        self.assertEqual(spend_by_day(records, UTC), {None: Spend(4.0, 4)})


class Decisions(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(at('2026-05-02T10:00:00'))
        self.now = self.clock.now()

    def decide(self, records, task='A', tz=UTC, **limits):
        return decide(records, task, self.clock, tz=tz, **limits)

    def test_without_limits_every_step_is_allowed_and_spending_is_visible(self):
        got = self.decide([rec('A', self.now, 1e9), rec('B', self.now, None)])
        self.assertTrue(got.allowed)
        self.assertEqual((got.scope, got.spent_usd, got.limit_usd, got.resume_at), (None,) * 4)
        self.assertEqual((got.task, got.day), (Spend(1e9, 1), Spend(1e9, 1, 1)))
        self.assertTrue(self.decide([]).allowed)

    def test_task_limit_waits_without_an_end_until_raised(self):
        records = [rec('A', self.now - 5 * 86400, 3), rec('A', self.now, 2), rec('B', self.now, 50)]
        got = self.decide(iter(records), task_limit_usd=5)
        self.assertEqual((got.allowed, got.scope, got.spent_usd, got.limit_usd, got.resume_at),
                         (False, TASK, 5.0, 5, None))
        self.clock.advance(30 * 86400)
        self.assertFalse(self.decide(records, task_limit_usd=5).allowed)
        self.assertTrue(self.decide(records, task_limit_usd=5.01).allowed)
        self.assertTrue(self.decide(records, task='C', task_limit_usd=5).allowed)

    def test_day_limit_covers_all_tasks_and_ends_at_midnight(self):
        records = [rec('A', self.now - 86400, 100), rec('A', self.now, 4), rec('B', self.now, 6)]
        self.assertTrue(self.decide(records, day_limit_usd=10.01).allowed)
        got = self.decide(records, task='C', day_limit_usd=10)
        self.assertEqual((got.allowed, got.scope, got.spent_usd, got.limit_usd, got.resume_at),
                         (False, DAY, 10.0, 10, at('2026-05-03T00:00:00')))
        self.clock.t = got.resume_at - 1
        self.assertFalse(self.decide(records, day_limit_usd=10).allowed)
        self.clock.t = got.resume_at
        self.assertEqual(self.decide(records, day_limit_usd=10).day, Spend())
        self.assertTrue(self.decide(records, day_limit_usd=10).allowed)

    def test_midnight_is_local_also_when_the_clocks_change(self):
        got = self.decide([rec('A', self.now, 1)], day_limit_usd=1, tz=EAST)
        self.assertEqual(got.resume_at, at('2026-05-02T23:00:00'))
        self.clock.t = at('2026-03-28T23:30:00')  # 00:30 local, on a day of 23 hours
        got = self.decide([rec('A', self.clock.t, 1)], day_limit_usd=1, tz=SpringForward())
        self.assertEqual(got.resume_at, at('2026-03-29T22:00:00'))

    def test_the_zone_of_the_computer_is_the_default(self):
        got = decide([rec('A', self.now, 1)], 'A', self.clock, day_limit_usd=1)
        self.assertEqual((got.allowed, got.spent_usd), (False, 1.0))
        end = dt.datetime.fromtimestamp(got.resume_at)
        self.assertEqual(end.date(), dt.datetime.fromtimestamp(self.now).date() + dt.timedelta(days=1))

    def test_when_both_are_reached_the_task_limit_is_reported(self):
        got = self.decide([rec('A', self.now, 9)], task_limit_usd=5, day_limit_usd=5)
        self.assertEqual((got.scope, got.resume_at), (TASK, None))

    def test_unknown_cost_never_reaches_a_limit_but_is_reported(self):
        records = [rec('A', self.now, None)] * 3 + [rec('A', self.now, 1)]
        got = self.decide(records, task_limit_usd=2, day_limit_usd=2)
        self.assertTrue(got.allowed)
        self.assertEqual((got.task, got.day), (Spend(1.0, 1, 3),) * 2)
        self.assertEqual(self.decide(records, task_limit_usd=1).task.unknown_steps, 3)

    def test_a_step_without_a_time_counts_for_the_task_and_is_unknown_for_the_day(self):
        got = self.decide([rec('A', None, 3), rec('A', None, None)], day_limit_usd=1)
        self.assertTrue(got.allowed)
        self.assertEqual((got.task, got.day), (Spend(3.0, 1, 1), Spend(0.0, 0, 2)))

    def test_decimal_amounts_reach_the_limit_exactly(self):
        self.assertFalse(self.decide([rec('A', self.now, 0.1)] * 10, task_limit_usd=1.0).allowed)

    def test_zero_is_a_limit_and_an_invalid_limit_is_refused(self):
        self.assertEqual(self.decide([], task_limit_usd=0).scope, TASK)
        self.assertEqual(self.decide([], day_limit_usd=0).scope, DAY)
        for bad in (-1, True, '5', float('nan'), float('inf')):
            for name in ('task_limit_usd', 'day_limit_usd'):
                with self.subTest(name=name, bad=bad), self.assertRaisesRegex(ValueError, name):
                    self.decide([], **{name: bad})


if __name__ == '__main__':
    unittest.main()
