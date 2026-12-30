"""F14: the progress view updates itself every 30 seconds, unless --interval says otherwise. Clock and keys are fake."""
import shlex
import unittest

from test_v04_menu import MenuCase, interrupt  # noqa: I001  (sets up the test environment first)
from test_v13a_progress_report import build
from orchestrator.ui import commands


class Interval(MenuCase):
    def setUp(self):
        super().setUp()
        build(self.instance, home=self.home)

    def watched(self, *words):
        """The waits of the view opened by a command, closed with Ctrl+C at the second one."""
        waits = []

        def sleep(seconds):
            waits.append(seconds)
            self.clock.t += seconds
            if len(waits) == 2:
                interrupt()
        self.assertEqual(self.ork(*words, sleep=sleep), 0, self.text)
        return waits

    def test_watch_waits_30_seconds(self):
        self.assertEqual(self.watched('progress', '--watch'), [30, 30])
        for at in ('08:00:00', '08:00:30'):
            self.assertIn(f'Updated at {at}, again every 30 s. Press Ctrl+C to close.', self.text)

    def test_menu_entry_waits_30_seconds(self):
        waits = []

        def wait_enter(seconds):
            waits.append(seconds)
            return len(waits) == 2
        self.assertEqual(self.session('p', 'w', '0', wait_enter=wait_enter), 0)
        self.assertEqual(waits, [30, 30])
        self.assertIn('again every 30 s. Press Enter to go back.', self.text)

    def test_command_entry_uses_the_default(self):
        words = shlex.split(commands.EXAMPLES['progress'])[1:]
        self.assertNotIn('--interval', words)
        self.assertEqual(self.watched(*words), [30, 30])

    def test_explicit_interval_wins(self):
        for words in (('--watch', '--interval', '7'), ('--interval', '7')):
            with self.subTest(words=words):
                self.assertEqual(self.watched('progress', *words), [7, 7])
                self.assertIn('again every 7 s.', self.text)

    def test_bounds_are_the_same(self):
        for value in ('1', '3600'):
            with self.subTest(value=value):
                self.assertEqual(self.watched('progress', '--interval', value), [int(value)] * 2)
        for value in ('0', '3601'):
            with self.subTest(value=value):
                self.assertEqual(self.ork('progress', '--interval', value), 2)
                self.assertIn('from 1 to 3600', self.text)

    def test_help_states_the_default(self):
        self.assertEqual(self.ork('progress', '--help'), 0)
        self.assertIn('(without it: 30)', ' '.join(self.text.split()))
        self.assertEqual(self.ork('help'), 0)
        self.assertIn('without it: every 30 seconds', ' '.join(self.text.split()))


del MenuCase     # the tests of the other file are not run again here

if __name__ == '__main__':
    unittest.main()
