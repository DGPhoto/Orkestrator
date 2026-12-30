"""F12: a suite's UTC directory name must not affect the history grep fixture."""
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import test_v10a_history as v10a
from orchestrator.core import history
from orchestrator.core.util import FakeClock, stamp


class HistoryGrepTests(unittest.TestCase):
    def test_exposed_suite_stamp_matches_all_three_sessions(self):
        # Leave the stamp visible in data.instance, as in the original fixture.
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            instance = home / '20261227T010000000000Z' / 'inst'
            clock = FakeClock(start=v10a.T0)
            options = dict(clock=clock, home=home, tz=timezone.utc)
            first = history.open_session(instance, boot=1.0, **options)
            history.record(instance, first, 'task_added', task='T01', **options)
            second = history.open_session(instance, boot=1.0, **options)
            third = history.open_session(instance, boot=1.0, **options)

            result = history.query(instance, grep='T01', tz=timezone.utc)
            self.assertEqual([g['id'] for g in result.groups], [first, second, third])
            self.assertEqual([[e['kind'] for e in g['events']] for g in result.groups],
                             [['session_open', 'task_added'], ['session_open'], ['session_open']])

    def test_grep_at_suite_hour_boundaries(self):
        for hour, minute, second in [(0, 59, 59), (1, 0, 0), (1, 59, 59), (2, 0, 0)]:
            start = datetime(2026, 12, 27, hour, minute, second, tzinfo=timezone.utc)
            with self.subTest(start=start):
                case = v10a.QueryTests('test_grep')
                self.addCleanup(case.doCleanups)
                case.setUp()
                case.instance = case.instance.parent / stamp(start.timestamp()) / 'inst'
                case.instance.mkdir(parents=True)
                case.test_grep()

                result = history.query(case.instance, grep='T01', tz=timezone.utc)
                self.assertEqual([(g['id'], e['kind']) for g in result.groups for e in g['events']],
                                 [(case.s1, 'task_added')])
