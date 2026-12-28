"""V15: the two problems left by V15A (V4C8B-X04, X05) and the key of a shared subscription."""
import datetime as dt
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import helpers  # noqa: F401  (audit guard: no real AI tools, no real home)
from orchestrator.adapters.provider_limits import quota_pool
from orchestrator.core import quota_policy as qp

NOW = 1_800_000_000


class ClocksForward(dt.tzinfo):
    """One hour ahead of UTC, two from Sunday March 28 2027, 01:00 UTC (no time zone data needed on Windows)."""
    CHANGE = dt.datetime(2027, 3, 28, 1)

    def fromutc(self, when):
        hours = 2 if when.replace(tzinfo=None) >= self.CHANGE else 1
        return when + dt.timedelta(hours=hours)

    def utcoffset(self, when):
        return dt.timedelta(hours=2 if when.replace(tzinfo=None) >= self.CHANGE + dt.timedelta(hours=2) else 1)

    def dst(self, when):
        return dt.timedelta(0)

    def tzname(self, when):
        return 'test'


class ResetText(unittest.TestCase):
    def test_the_date_is_shown_in_the_week_when_the_clocks_change(self):
        """Six days on the wall clock are an hour shorter: without the date "Wed 12:00" could be read as today."""
        now = dt.datetime(2027, 3, 24, 11, tzinfo=dt.timezone.utc).timestamp()     # Wed 12:00
        self.assertEqual(qp.format_reset(now + 6 * 86400 - 3600, now, ClocksForward()), 'Tue Mar 30 12:00')
        self.assertEqual(qp.format_reset(now + 7 * 86400 - 3600, now, ClocksForward()), 'Wed Mar 31 12:00')
        self.assertEqual(qp.format_reset(now + 6 * 86400 - 3660, now, ClocksForward()), 'Tue 11:59')


class AbandonedLock(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / 'quota.json'
        self.lock = Path(str(self.state) + '.lock')

    def evaluate(self):
        return qp.evaluate(self.state, usage={}, agents={'a': 'p'}, roles={'author': 'a'}, settings=qp.QuotaSettings(),
                           now=NOW)

    def test_the_lock_of_a_crashed_engine_costs_no_wait(self):
        self.lock.write_text('4242')
        with patch.object(qp, 'pid_alive', lambda pid: False), \
                patch.object(qp.time, 'sleep', side_effect=AssertionError('it waited')):
            self.assertTrue(self.evaluate().saved)
        self.assertFalse(self.lock.exists())

    def test_the_lock_of_a_living_process_or_without_a_number_is_respected(self):
        for text in (str(os.getpid()), ''):
            with self.subTest(text=text), patch.object(qp._StateLock, 'WAIT', 0):
                self.lock.write_text(text)
                self.assertTrue(self.evaluate().saved)      # it goes on anyway, after the wait
                self.assertEqual(self.lock.read_text(), text)

    def test_a_lock_dated_in_the_future_is_abandoned_too(self):
        self.lock.write_text('')
        later = qp.time.time() + 3600
        os.utime(self.lock, (later, later))
        with patch.object(qp.time, 'sleep', side_effect=AssertionError('it waited')):
            self.evaluate()
        self.assertFalse(self.lock.exists())


class Pools(unittest.TestCase):
    def test_who_shares_a_subscription(self):
        codex, claude = {'adapter': 'codex'}, {'adapter': 'claude-code'}
        self.assertEqual(quota_pool('a', codex), quota_pool('b', codex))
        self.assertNotEqual(quota_pool('a', codex), quota_pool('a', claude))
        self.assertNotEqual(quota_pool('a', codex), quota_pool('b', {**codex, 'quota': {'sessions_dir': '/other'}}))
        private = {'agent_private': {'b': ['OTHER_ACCOUNT']}}
        self.assertNotEqual(quota_pool('a', claude, private), quota_pool('b', claude, private))
        self.assertNotEqual(quota_pool('a', {'command': ['x']}), quota_pool('b', {'command': ['x']}))


if __name__ == '__main__':
    unittest.main()
