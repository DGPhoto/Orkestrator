"""V10: findings V4RC17-X01...X06 of the history, and ``ork history``."""
import errno
import io
import json
import os
import re
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from test_v03_support import V03Case  # noqa: I001  (sets up the test environment first)
from orchestrator.core import history


class Findings(V03Case):
    def rec(self, session=None, kind='command', **fields):
        return history.record(self.instance, session, kind, clock=self.clock, tz=None, home=self.home, **fields)

    def open(self, **options):
        return history.open_session(self.instance, options, self.clock, home=self.home, boot=1.0)

    def files(self):
        return [(self.instance / name).read_text(encoding='utf-8') for name in ('history.jsonl', 'history.log')]

    def add_line(self, text):
        with open(self.instance / 'history.jsonl', 'ab') as f:
            f.write(text.encode('utf-8') + b'\n')

    def test_x01_values_with_spaces_new_lines_and_headers_are_masked(self):
        for text in ('password=abc\\ MARKER123', '--token\nMARKER123', 'Cookie: "a"; b=MARKER123',
                     'password="abc MARKER123"', '--token MARKER123', 'Cookie: a=1; b=MARKER123'):
            with self.subTest(text=text):
                self.assertIsNotNone(self.rec(kind='answer', question='Q-001', text=text))
                for content in self.files():
                    self.assertIn('Q-001', content)
                    self.assertNotIn('MARKER123', content)

    def test_x02_a_damaged_session_id_does_not_stop_the_next_opening(self):
        for sid in ('[]', '{}', '"ok"'):
            with self.subTest(session=sid):
                self.add_line('{"v": 1, "ts": "2026-12-21T14:04:05Z", "session": ' + sid
                              + ', "kind": "session_open", "data": {}}')
                new = self.open(coders=3)
                self.assertIn(new, self.files()[0])
                self.assertEqual(history.last_session(self.instance)['id'], new)

    def damaged_opening(self, end):
        old = self.open(coders=2)
        history.close_session(self.instance, old, clock=self.clock)
        self.add_line('{"v": 1, "ts": "2027-01-16T08:00:00Z", "session": "NEW", "kind": "session_open", '
                      '"data": {"options": {"coders": 4}}' + end)
        self.add_line('{"v": 1, "ts": "2027-01-16T08:01:00Z", "session": "NEW", "kind": "answer", '
                      '"data": {"question": "Q-001"}}')
        return history.last_session(self.instance)

    def test_x03_options_of_an_older_session_are_never_used_for_a_damaged_one(self):
        last = self.damaged_opening('')         # its last brace is missing
        self.assertEqual((last['id'], last['incomplete'], last['options']), ('NEW', True, {}))

    def test_x03_a_whole_opening_gives_its_options(self):
        last = self.damaged_opening('}')
        self.assertEqual((last['id'], last['incomplete'], last['options']), ('NEW', False, {'coders': 4}))

    def test_x03_a_session_known_only_by_its_damaged_opening(self):
        old = self.open(coders=2)
        history.close_session(self.instance, old, clock=self.clock)
        self.clock.t += 60
        new = self.open(coders=3)
        path = self.instance / 'history.jsonl'
        path.write_bytes(path.read_bytes()[:-4])        # cut in the middle: the computer was turned off
        last = history.last_session(self.instance)
        self.assertEqual((last['id'], last['incomplete'], last['options']), (new, True, {}))

    def test_x04_the_newest_archives_are_kept_whatever_the_clock_does(self):
        for delta in (0, -1, 1):
            with self.subTest(delta=delta):
                folder = self.instance / f'clock{delta}'
                for i in range(7):
                    history.record(folder, None, 'command', clock=lambda i=i: 10000 + i * delta, max_bytes=1,
                                   keep_archives=2, i=i)
                entries, warnings = history.read_entries(folder)
                self.assertEqual(([e['data']['i'] for e in entries], warnings), ([4, 5, 6], []))

    def failing(self, name, number):
        def fail(*a):
            raise OSError(number, os.strerror(number))
        err = io.StringIO()
        with patch.object(history, '_warned', set()), patch.object(history.os, name, fail), redirect_stderr(err):
            return self.rec(argv=['status']), err.getvalue()

    def test_x05_a_full_disk_is_reported(self):
        for name in ('write', 'fsync'):
            with self.subTest(call=name):
                entry, err = self.failing(name, errno.ENOSPC)
                self.assertIsNone(entry)
                self.assertIn('Could not write the history', err)

    def test_x05_a_file_system_without_fsync_is_accepted(self):
        entry, err = self.failing('fsync', errno.EINVAL)
        self.assertIsNotNone(entry)
        self.assertEqual(err, '')

    def test_settings_that_cannot_be_read_do_not_stop_the_history(self):
        (self.instance / 'project.json').write_text('[' * 200_000, encoding='utf-8')
        self.assertIsNotNone(self.rec(argv=['stop']))

    def test_x06_no_escape_sequence_from_a_session_id_reaches_the_screen(self):
        self.add_line('{"v": 1, "ts": "2026-12-21T14:04:05Z", "session": "S-\\u001b[2J1", "kind": "session_open", '
                      '"data": {"options": {}}}')
        self.rec(argv=['status'])
        text = history.render(history.query(self.instance))
        self.assertNotIn('\x1b', text)
        self.assertIn('ork status', text)


class Command(V03Case):
    def setUp(self):
        super().setUp()
        self.ids = []
        for day, title in enumerate(('Login page', 'Monthly report', 'Search')):
            self.clock.t = 1_800_000_000.0 + day * 86400        # 2027-01-15 08:00 UTC and the days after
            sid = history.open_session(self.instance, {'coders': day + 1}, self.clock, home=self.home, boot=1.0)
            history.record(self.instance, sid, 'task_added', clock=self.clock, home=self.home, task=f'T0{day}',
                           title=title)
            self.clock.t += 60
            history.close_session(self.instance, sid, clock=self.clock)
            self.ids.append(sid)

    def shown(self, *args):
        self.assertEqual(self.ork('history', *args), 0, self.text)
        return [sid for sid in self.ids if sid in self.text]

    def test_filters(self):
        one, two, three = self.ids
        self.assertEqual(self.shown(), self.ids)
        self.assertEqual(self.shown('--session', two.lower()), [two])
        self.assertEqual(self.shown('--last', '2'), [two, three])
        self.assertEqual(self.shown('--since', '2027-01-16'), [two, three])
        self.assertEqual(self.shown('--grep', 'MONTHLY'), [two])
        self.assertIn('Task added: T01 "Monthly report".', self.text)
        self.assertNotIn('Login page', self.text)
        self.assertEqual(self.shown('--last', '1', '--grep', 'login'), [one])

    def test_local_time_and_colours(self):
        from datetime import timedelta, timezone
        self.assertEqual(self.ork('history', '--last', '1', tz=timezone(timedelta(hours=2))), 0)
        self.assertIn('2027-01-17 10:00:00 +02:00', self.text)
        self.assertNotIn('\033', self.text)
        with patch('orchestrator.ui.term.supports_color', return_value=True):
            self.assertEqual(self.ork('history', '--last', '1'), 0)
        self.assertRegex(self.text, '\033\\[32m[^\n]*Task added')          # as OK in the activity log

    def test_wrong_filters_are_explained(self):
        for args, code, text in ((('--since', '16/01/2027'), 2, 'Use a date like'),
                                 (('--last', '-1'), 2, '0 or more'), (('--session', 'S-1'), 1, 'There is no session S-1')):
            with self.subTest(args=args):
                self.assertEqual(self.ork('history', *args), code)
                self.assertIn(text, self.text)
                self.assertNotIn('Traceback', self.text)

    def test_damaged_tail_is_skipped_and_said(self):
        with open(self.instance / 'history.jsonl', 'ab') as f:
            f.write(b'{"v": 1, "ts": "2027-01-1')
        self.assertEqual(self.shown(), self.ids)
        self.assertIn('The last line of the history was incomplete and was skipped', self.text)

    def test_only_the_last_ten_without_options(self):
        for _ in range(9):
            sid = history.open_session(self.instance, {}, self.clock, home=self.home, boot=1.0)
            history.close_session(self.instance, sid, clock=self.clock)
        self.assertEqual(self.shown(), self.ids[2:])
        self.assertIn('2 earlier session(s) not shown. See more with: ork history --last 12', self.text)
        self.assertEqual(self.shown('--last', '12'), self.ids)

    def test_reading_never_writes(self):
        sid = history.open_session(self.instance, {}, self.clock, home=self.home, boot=1.0)
        before = (self.instance / 'history.jsonl').read_bytes()
        self.assertEqual(self.ork('history', boot=1.0), 0)
        self.assertIn(sid, self.text)
        self.assertIn('ended unexpectedly', self.text)
        self.assertEqual((self.instance / 'history.jsonl').read_bytes(), before)

    def test_a_project_without_history(self):
        # A project of the previous version.
        for name in ('history.jsonl', 'history.log'):
            (self.instance / name).unlink()
        self.assertEqual(self.ork('history'), 0)
        self.assertIn('No history found.', self.text)


class Recorded(V03Case):
    """What the person does is in the history, and secrets are not."""

    def kinds(self):
        return [(e['kind'], e['session']) for e in history.read_entries(self.instance)[0]]

    def test_session_with_actions_and_summary(self):
        from orchestrator.core.util import ProcessLock
        plan = {'schema_version': 1, 'tasks': [{'id': t, 'title': t, 'status': 'approved'} for t in ('T1', 'T2', 'T3')]}
        self.write_state('plan/current.json', plan)
        self.write_state('tasks/T1.json', {'status': 'DONE'})
        self.assertEqual(self.ork('start', '--autonomy', 'supervised', '--coders', '2', boot=1.0), 0, self.text)
        lock = ProcessLock(self.instance / 'instance.lock')
        self.assertTrue(lock.try_acquire())
        self.addCleanup(lock.release)
        (self.instance / 'questions').mkdir()
        (self.instance / 'questions' / 'questions.json').write_text(json.dumps(
            {'items': [{'id': f'Q-00{n}', 'status': 'open', 'problem': 'Go?', 'recipient': 'human'} for n in (1, 2)]}),
            encoding='utf-8')
        self.assertEqual(self.ork('answer', 'Q-001', 'use password=MARKER123'), 0, self.text)
        self.write_state('tasks/T2.json', {'status': 'DONE'})
        self.write_state('tasks/T3.json', {'status': 'BLOCKED_HUMAN'})
        self.clock.hooks.append(lock.release)
        self.assertEqual(self.ork('stop'), 0, self.text)
        [opening, answer, stop, end] = history.read_entries(self.instance)[0]
        self.assertEqual(opening['data']['options'], {'autonomy': 'supervised', 'authors': 2, 'log_window': True})
        self.assertEqual({e['session'] for e in (answer, stop, end)}, {opening['session']})
        self.assertEqual((answer['kind'], answer['data']['question']), ('answer', 'Q-001'))
        self.assertEqual(stop['data']['argv'], ['stop'])
        self.assertEqual(end['data']['outcome'], 'stopped')
        summary = end['data']['summary']
        self.assertEqual((summary['finished'], summary['blocked']), (['T2'], ['T3']))
        self.assertIn('Q-002', summary['questions'])
        for name in ('history.jsonl', 'history.log'):
            self.assertNotIn('MARKER123', (self.instance / name).read_text(encoding='utf-8'))

    def test_a_start_that_fails_closes_its_session(self):
        from test_v03_support import FakeProc
        self.proc = FakeProc(code=2)
        self.assertEqual(self.ork('start', boot=1.0), 1)
        last = history.last_session(self.instance)
        self.assertEqual((last['open'], last['outcome']), (False, 'error'))

        def refuse(argv, **kw):
            raise OSError(errno.ENOENT, 'not found')
        self.assertEqual(self.ork('start', popen=refuse, boot=1.0), 1)
        last = history.last_session(self.instance)
        self.assertEqual((last['open'], last['outcome']), (False, 'error'))

    def test_a_history_that_cannot_be_written_never_stops_a_command(self):
        (self.instance / 'history.jsonl').mkdir()
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.ork('start', boot=1.0), 0, self.text)
        self.assertEqual(len(self.popen_calls), 1)

    def test_requests_of_the_commands_of_version_3(self):
        from contextlib import redirect_stdout
        from orchestrator import cli
        ctx = self.system()
        with patch('orchestrator.ui.commands.System', lambda: ctx), redirect_stdout(io.StringIO()):
            cli.main(['--instance', str(self.instance), 'pause'])
        [entry] = history.read_entries(self.instance)[0]
        self.assertEqual((entry['kind'], entry['session'], entry['data']['argv']), ('command', None, ['pause']))

    def test_no_environment_variable(self):
        self.env['MY_SETTING'] = 'MARKER123'
        self.assertEqual(self.ork('start', boot=1.0), 0)
        self.assertFalse(re.search('MY_SETTING|MARKER123', (self.instance / 'history.jsonl').read_text(encoding='utf-8')))


if __name__ == '__main__':
    unittest.main()
