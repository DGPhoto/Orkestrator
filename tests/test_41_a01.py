"""A01: calendar corrections must not move elapsed-time deadlines."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import DEFAULT, Mock, patch

from orchestrator.core import projects, util


class ClockTests(unittest.TestCase):
    def test_existing_imports_and_real_default(self):
        from orchestrator.core.clock import Clock, FakeClock

        self.assertIs(util.Clock, Clock)
        self.assertIs(util.FakeClock, FakeClock)
        with patch('orchestrator.core.clock.time') as system:
            system.time.return_value = 1.25
            system.monotonic.return_value = 42.5
            clock = Clock()
            self.assertEqual(clock.now(), 1.25)
            self.assertEqual(clock.monotonic(), 42.5)
            self.assertEqual(util.iso(), '1970-01-01T00:00:01Z')
            self.assertEqual(util.stamp(), '19700101T000001250000Z')
            clock.sleep(-1)
            clock.sleep(0)
            clock.sleep(0.5)
            system.sleep.assert_called_once_with(0.5)

    def test_utc_midnight_and_explicit_epoch(self):
        clock = util.FakeClock(start=86399.75)
        self.assertEqual(util.iso(clock=clock), '1970-01-01T23:59:59Z')
        self.assertEqual(util.stamp(clock=clock), '19700101T235959750000Z')
        clock.advance(0.25)
        self.assertEqual(util.iso(clock=clock), '1970-01-02T00:00:00Z')
        self.assertEqual(util.stamp(clock=clock), '19700102T000000000000Z')
        self.assertEqual(util.iso(0, clock=clock), '1970-01-01T00:00:00Z')
        self.assertEqual(util.stamp(0, clock=clock), '19700101T000000000000Z')

    def test_rollback_and_nonpositive_sleep_do_not_rewind_elapsed_time(self):
        clock = util.FakeClock()
        start = clock.now()
        clock.advance(1.25)
        clock.advance(-3600)
        clock.sleep(-1)
        clock.sleep(0)
        self.assertEqual(clock.now(), start + 1.25 - 3600)
        self.assertEqual(clock.monotonic(), 1.25)
        clock.sleep(0.75)
        self.assertEqual(clock.now(), start + 2 - 3600)
        self.assertEqual(clock.monotonic(), 2)

    def test_busy_registry_times_out_on_elapsed_time_despite_calendar_jump(self):
        clock = util.FakeClock(0)
        change = Mock()

        def wait(seconds):
            self.assertLess(clock.monotonic(), 0.1)
            clock.sleep(seconds)
            clock.t += 3600

        with tempfile.TemporaryDirectory() as folder, patch.object(projects, 'ProcessLock') as lock:
            lock.return_value.try_acquire.return_value = False
            path = Path(folder) / 'projects.json'
            with self.assertRaises(projects.RegistryBusy):
                projects.update_registry(path, change, wait=0.1, clock=clock.monotonic, sleep=wait)
            self.assertEqual(clock.monotonic(), 0.1)
            change.assert_not_called()
            self.assertFalse(path.exists())

    def test_atomic_write_retries_with_simulated_sleep(self):
        clock = util.FakeClock(0)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            with patch('time.sleep', side_effect=AssertionError('real sleep')), \
                    patch.object(os, 'replace', wraps=os.replace, side_effect=[PermissionError(), DEFAULT]):
                util.write_json(path, {'ready': True}, clock=clock)
            self.assertEqual(clock.monotonic(), 0.05)
            self.assertEqual(util.read_json(path), {'ready': True})
