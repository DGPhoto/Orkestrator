"""M04: one project in detail. Tasks, live activity, report, reviews and questions of the project that was given, and
an activity log that is followed through rotations with a limited amount of memory. Clock, window and keys are fake."""
import json
import os
import shutil
import tracemalloc
import unittest
from unittest import mock

from test_v04_menu import MenuCase, Terminal  # noqa: I001  (sets up the test environment first)
from test_v13a_progress_report import NOW, build, iso
from orchestrator.core import progress_report as pr
from orchestrator.ui import project_detail as pd
from orchestrator.ui.commands import Stop


def entry(n, text='Work resumed.', level='INFO'):
    return f'2027-01-15 08:00:00 +00:00  {level:<10}Line {n:06d} {text}'


def gate(tid, who, verdict, at, summary, title='Automatic review'):
    return (f'# {title} ({who})\n\n- Task: {tid}\n- SHA: `{"a" * 40}`\n- UTC: {iso(at)}\n- Verdict: **{verdict}**\n\n'
            f'## Summary\n{summary}\n')


class Case(MenuCase):
    def setUp(self):
        super().setUp()
        build(self.instance, home=self.home)
        self.logs = self.instance / 'logs'
        self.log = self.logs / 'activity.log'
        (self.logs / 'archive').mkdir()

    def add(self, *numbers, path=None):
        with open(path or self.log, 'ab') as f:
            f.write(''.join(entry(n) + '\n' for n in numbers).encode())

    def rotate(self, name='archive/activity-1.log', when=1):
        os.replace(self.log, self.logs / name)
        os.utime(self.logs / name, (when, when))

    def detail(self, view='tasks', instance=None, **over):
        return pd.ProjectDetail(self.system(**over), instance or self.instance, view)

    @staticmethod
    def numbers(lines):
        return [int(x.split('Line ')[1].split()[0]) for x in lines if 'Line ' in x]

    def shown(self, detail, width=100, height=15):
        return self.numbers(detail.screen(width, height).splitlines())

    def review(self, name, text, tid='T01', root=None):
        path = (root or self.instance) / 'reports' / 'gates' / tid / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        return path


class Following(Case):
    """ActivityLog: each line once and in order."""

    def setUp(self):
        super().setUp()
        self.add(1, 2)
        self.reader = pd.ActivityLog(self.instance)
        self.assertEqual(self.read(), [1, 2])

    def read(self, limit=1000):
        out = []
        while True:
            out += self.reader.read(limit)
            if not self.reader.behind:
                return self.numbers(out)

    def test_new_lines_once(self):
        self.add(3, 4)
        self.assertEqual(self.read(), [3, 4])
        self.assertEqual(self.read(), [])

    def test_a_line_is_taken_when_it_is_complete(self):
        whole = (entry(3, 'caffè') + '\n').encode()
        cut = whole.index('è'.encode()) + 1
        with open(self.log, 'ab') as f:
            f.write(whole[:cut])
            f.flush()
            self.assertEqual(self.read(), [])
            f.write(whole[cut:])
        self.assertIn('caffè', self.reader.read(10)[0])

    def test_rotation_keeps_the_lines_written_just_before_it(self):
        for name in ('archive/activity-1.log', 'activity.log.1'):
            with self.subTest(name):
                self.add(3)
                self.rotate(name)
                self.assertEqual(self.read(), [3])          # the new file is not there yet
                self.add(4)
                self.assertEqual(self.read(), [4])
                self.assertEqual(self.read(), [])

    def test_several_rotations_between_two_looks(self):
        self.add(3)
        self.rotate('archive/activity-1.log', when=1)
        self.add(4, 5)
        self.rotate('archive/activity-2.log', when=2)
        self.add(6)
        self.rotate('archive/activity-3.log', when=3)
        self.add(7)
        self.assertEqual(self.read(limit=1), [3, 4, 5, 6, 7])
        self.assertEqual(self.read(), [])

    def test_numbered_files_that_change_name_again(self):
        self.rotate('activity.log.1', when=1)
        self.add(3)
        self.assertEqual(self.read(), [3])
        self.add(4)
        os.replace(self.logs / 'activity.log.1', self.logs / 'activity.log.2')
        self.rotate('activity.log.1', when=2)
        self.add(5)
        self.assertEqual(self.read(), [4, 5])

    def test_copied_and_emptied(self):
        self.add(3)
        shutil.copyfile(self.log, self.logs / 'activity.log.1')
        os.truncate(self.log, 0)
        self.add(4, 5, 6, 7, 8)             # already longer than what was read before
        self.assertEqual(self.read(), [3, 4, 5, 6, 7, 8])
        self.assertEqual(self.read(), [])

    def test_emptied_without_a_copy(self):
        os.truncate(self.log, 0)
        self.assertEqual(self.read(), [])
        self.add(3)
        self.assertEqual(self.read(), [3])
        os.truncate(self.log, 0)
        self.add(*range(4, 40))             # longer than before: only the content tells
        self.assertEqual(self.read(), list(range(4, 40)))

    def test_old_archives_are_not_read(self):
        self.add(90, path=self.logs / 'archive' / 'activity-0.log')
        reader = pd.ActivityLog(self.instance)
        self.assertEqual(self.numbers(reader.read(100)), [1, 2])
        self.add(3)
        self.rotate()
        self.add(4)
        self.assertEqual(self.numbers(reader.read(100)), [3, 4])

    def test_the_log_begins_and_is_rotated_before_the_next_look(self):
        os.unlink(self.log)
        reader = pd.ActivityLog(self.instance)
        self.assertEqual(reader.read(10), [])
        self.add(1)
        self.rotate()
        self.add(2)
        self.assertEqual(self.numbers(reader.read(10)), [1, 2])

    def test_rotation_in_the_moment_when_the_new_file_is_opened(self):
        os.unlink(self.log)
        reader = pd.ActivityLog(self.instance)
        self.add(1)
        real, calls = reader._rotated, []

        def rotated():
            out = real()
            calls.append(1)
            if len(calls) == 1:             # listed, not opened yet
                self.rotate()
                self.add(2)
            return out
        with mock.patch.object(reader, '_rotated', rotated):
            self.assertEqual(self.numbers(reader.read(10)), [1, 2])

    def test_a_file_in_use_is_tried_again(self):
        self.add(3)
        with mock.patch('builtins.open', side_effect=PermissionError(13, 'in use')):
            self.assertEqual(self.reader.read(10), [])
        self.assertTrue(self.reader.trouble)
        self.assertEqual(self.read(), [3])
        self.assertFalse(self.reader.trouble)

    def test_drives_without_file_numbers(self):
        with mock.patch.object(pd, '_key', lambda st, path: str(path)):
            reader = pd.ActivityLog(self.instance)
            self.assertEqual(self.numbers(reader.read(10)), [1, 2])
            self.add(3)
            self.rotate()
            self.add(4, 5, 6, 7)
            self.assertEqual(self.numbers(reader.read(10)), [3, 4, 5, 6, 7])

    def test_a_line_too_long(self):
        with open(self.log, 'ab') as f:
            f.write(b'x' * (3 * pd.CHUNK_BYTES) + b'\n')
        self.add(3)
        lines = self.reader.read(10)
        self.assertEqual(len(lines), 2)
        self.assertIn('too long', lines[0])
        self.assertEqual(self.numbers(lines), [3])


class Memory(Case):
    LINES = 200_000

    def big(self, first=0):
        with open(self.log, 'ab') as f:
            for begin in range(first, first + self.LINES, 10_000):
                f.write(''.join(entry(n) + '\n' for n in range(begin, begin + 10_000)).encode())

    def peak(self, action):
        tracemalloc.start()
        try:
            action()
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    def test_large_log(self):
        self.big()
        size = self.log.stat().st_size
        self.assertGreater(size, 12_000_000)
        found = []
        self.assertLess(self.peak(lambda: found.append(pd.Activity(self.instance))), size / 6)
        [act] = found
        self.assertEqual(self.numbers(act.lines)[-1], self.LINES - 1)
        self.assertLessEqual(len(act.lines), pd.KEEP_LINES)

        act.top = act.end - 5
        self.big(self.LINES)                # a lot more while the person reads

        def read_on():
            for _ in range(50):
                act.pull()
            act.newest()
        self.assertLess(self.peak(read_on), size / 6)
        self.assertLessEqual(len(act.lines), pd.KEEP_LINES)
        kept = self.numbers(act.lines)
        self.assertEqual(kept, list(range(2 * self.LINES - len(kept), 2 * self.LINES)))
        self.assertFalse(act.log.behind)


class Pause(Case):
    def test_paused_then_back_to_the_newest(self):
        self.add(*range(100))
        d = self.detail('activity')
        self.assertEqual(self.shown(d), list(range(90, 100)))
        d.handle('space')
        self.add(100, 101)
        d.tick()
        self.assertEqual(self.shown(d), list(range(90, 100)))
        self.assertIn('Paused. 2 line(s) below.', d.screen(100, 15))
        d.handle('space')
        self.assertEqual(self.shown(d), list(range(92, 102)))
        self.assertIn('Following the newest lines.', d.screen(100, 15))

    def test_reading_on_after_a_pause_shows_every_line(self):
        self.add(*range(20))
        with mock.patch.object(pd, 'KEEP_LINES', 40):       # far fewer than the lines that arrive
            d = self.detail('activity')
            d.screen(100, 15)
            d.handle('pageup')
            seen = self.shown(d)
            self.assertEqual(seen, list(range(0, 10)))
            for n in range(20, 320, 100):
                self.add(*range(n, n + 100))
                if n < 220:
                    self.rotate(f'archive/activity-{n}.log', when=n)
                d.tick()
                self.assertEqual(self.shown(d), seen, 'the text does not move while it is read')
            self.assertIn('30 or more line(s) below', d.screen(100, 15))
            while d.activity.top is not None:
                d.handle('pagedown')
                d.tick()
                self.assertLessEqual(len(d.activity.lines), 40)
                seen += [n for n in self.shown(d) if n > seen[-1]]
            self.assertEqual(seen, list(range(320)))

    def test_one_line_at_a_time(self):
        self.add(*range(30))
        d = self.detail('activity')
        d.screen(100, 15)
        d.handle('up')
        self.assertEqual(self.shown(d), list(range(19, 29)))
        d.handle('down')
        self.assertEqual(self.shown(d), list(range(20, 30)))
        d.handle('down')
        self.assertIsNone(d.activity.top, 'after the last line the newest ones are followed again')
        d.handle('home')
        self.assertEqual(self.shown(d), list(range(10)))
        d.handle('end')
        self.assertEqual(self.shown(d), list(range(20, 30)))

    def test_pause_goes_on_in_another_view(self):
        self.add(*range(30))
        d = self.detail('activity')
        d.screen(100, 15)
        d.handle('space')
        d.handle('1')
        self.add(30)
        d.tick()
        d.handle('2')
        self.assertEqual(self.shown(d), list(range(20, 30)))


class Views(Case):
    def view(self, view, instance=None, **over):
        return self.detail(view, instance, **over).screen(300, 200)

    def test_tasks(self):
        text = self.view('tasks')
        self.assertIn('Project: Demo library', text)
        self.assertIn('[1 Tasks]', text)
        self.assertIn('1/11 tasks', text)
        self.assertIn('T02  P2  Login page: writing code', text)

    def test_report_is_the_one_of_v13(self):
        text = self.view('report')
        for part in ('Goal: Goal of T01', 'Tests: all checks passed', 'Files changed: src/app.py', 'AI services:'):
            self.assertIn(part, text)
        self.assertNotIn('\033', text)
        self.assertIn('Made at 2027-01-15 08:00 +00:00', text)
        rows = self.detail('report').rows['report'][0]
        self.assertIn(('     Tests: all checks passed', 'OK'), rows)

    def test_every_review_the_newest_first(self):
        self.review('1.md', gate('T01', 'codex', 'CHANGES_REQUIRED', NOW - 900, 'A test is missing.'))
        self.review('2.md', gate('T01', 'claude', 'APPROVED', NOW - 300, 'Now it is complete.', 'Automatic second review'))
        state = self.instance / 'state' / 'tasks' / 'T04.json'
        state.write_text(json.dumps({'status': 'REVIEWING', 'started': True, 'verdict': 'APPROVED', 'report': 'Fine.',
                                     'second_review': {'state': 'skipped', 'agent': 'codex', 'reason': 'no quota'}}),
                         encoding='utf-8')
        text = self.view('reviews')
        first = '2027-01-15 07:55 +00:00  Task T01 "Set up": second review: approved (claude)'
        second = '2027-01-15 07:45 +00:00  Task T01 "Set up": review: changes requested (codex)'
        self.assertLess(text.index(first), text.index(second))
        self.assertIn('A test is missing.', text)
        self.assertIn('T04  Second review: skipped, no quota', text)
        self.assertIn('T08  Review: changes requested', text, 'a review without a report file')

    def test_a_new_review_appears(self):
        d = self.detail('reviews')
        self.review('1.md', gate('T01', 'codex', 'APPROVED', NOW, 'Good.'))
        d.tick()
        self.assertNotIn('Good.', d.screen(200, 60))
        self.clock.t += pd.REFRESH_SECONDS
        d.tick()
        self.assertIn('Good.', d.screen(200, 60))

    def test_questions_with_their_answers(self):
        text = self.view('questions')
        self.assertLess(text.index('Q-002  Task T06'), text.index('Q-001  Task T01'), 'those that wait come first')
        self.assertIn('Answer with: ork answer Q-002', text)
        self.assertIn('Which database?', text)
        self.assertIn('Answer (2027-01-15 06:00 +00:00): SQLite', text)

    def test_damaged_or_missing_files(self):
        path = self.instance / 'questions' / 'questions.json'
        path.write_text('{', encoding='utf-8')
        self.assertIn('could not be read', self.view('questions'))
        self.assertNotIn('No questions yet', self.view('questions'))
        self.write_questions({'id': ['x'], 'status': [], 'kind': [], 'alternatives': 3},
                             {'id': 'Q-9', 'status': 'open', 'kind': [], 'problem': 'Still shown'}, 'x')
        self.assertIn('Still shown', self.view('questions'))
        self.review('1.md', '')
        self.assertIn('result not known', self.view('reviews'))
        empty = self.root / 'empty'
        empty.mkdir()
        for view, words in (('tasks', 'no tasks yet'), ('activity', 'No activity yet'), ('reviews', 'No reviews yet'),
                            ('questions', 'No questions yet'), ('report', 'Project: empty')):
            self.assertIn(words, self.view(view, empty))

    def test_only_the_given_project(self):
        other = build(self.root / 'other', home=self.home)
        for path in (other / 'state' / 'plan' / 'current.json', other / 'questions' / 'questions.json',
                     other / 'project.json'):
            text = path.read_text(encoding='utf-8')
            for word in ('Login page', 'Which database?', 'Demo library'):
                text = text.replace(word, 'FOREIGN')
            path.write_text(text, encoding='utf-8')
        self.review('1.md', gate('T01', 'codex', 'APPROVED', NOW, 'FOREIGN'), root=other)
        (other / 'logs' / 'activity.log').write_text(entry(1, 'FOREIGN') + '\n', encoding='utf-8')
        self.add(1)
        # The default project of the person is the other one: it changes nothing here.
        settings = self.system().settings
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps({'default_instance': str(other)}), encoding='utf-8')
        for view in pd.NAMES:
            self.assertIn('FOREIGN', self.view(view, other))
            self.assertNotIn('FOREIGN', self.view(view), view)

    def test_links_to_another_project_are_not_followed(self):
        outside = self.root / 'outside.md'
        outside.write_text(gate('T01', 'codex', 'APPROVED', NOW, 'FOREIGN'), encoding='utf-8')
        link = self.review('1.md', 'x')
        link.unlink()
        try:
            link.symlink_to(outside)
        except OSError:
            self.skipTest('links are not allowed here')
        self.assertNotIn('FOREIGN', self.view('reviews'))

    def test_private_and_control_text(self):
        bad = f'password: MARKER123 \x1b[2J\x1b]0;title\x07 \u202e {self.home}/x'
        self.review('1.md', gate('T01', 'codex', 'APPROVED', NOW, bad))
        self.write_questions({'id': 'Q-1', 'status': 'answered', 'problem': bad, 'answer': bad})
        self.log.write_text(entry(1, bad) + '\n', encoding='utf-8')
        plan = self.instance / 'state' / 'plan' / 'current.json'
        data = json.loads(plan.read_text(encoding='utf-8'))
        data['tasks'][0]['title'] = bad
        plan.write_text(json.dumps(data), encoding='utf-8')
        for view in pd.NAMES:
            text = self.view(view)
            for private in ('MARKER123', '\x1b', '\x07', '\u202e', str(self.home)):
                self.assertNotIn(private, text, view)
            self.assertIn('~/x', text, view)

    def test_nothing_is_written(self):
        self.add(1)

        def files():
            return sorted((str(p), p.stat().st_mtime_ns) for p in self.instance.rglob('*') if p.is_file())
        before = files()
        for view in pd.NAMES:
            self.view(view)
        self.assertEqual(files(), before)


class Screen(Case):
    def test_it_fits_in_the_window(self):
        self.log.write_text(''.join(entry(n, '漢字 ' * 60) + '\n' for n in range(9)), encoding='utf-8')
        for width, height in ((40, 12), (12, 6), (200, 50)):
            for view in pd.NAMES:
                with self.subTest(view, width=width, height=height):
                    rows = self.detail(view).frame(width, height)
                    self.assertEqual(len(rows), height)
                    self.assertLessEqual(max(pr._columns(t) for t, _ in rows), width)

    def test_wrap_loses_nothing(self):
        text = '  ' + ' '.join(f'word{n}' for n in range(40)) + ' ' + 'x' * 70
        rows = pd.wrap(text, 30)
        self.assertEqual(''.join(rows).replace(' ', ''), text.replace(' ', ''))

    def test_scroll_of_a_list(self):
        d = self.detail('tasks')
        first = d.screen(100, 10)
        d.handle('pagedown')
        self.assertNotEqual(d.screen(100, 10), first)
        d.handle('end')
        self.assertIn('End of the list.', d.screen(100, 10))
        d.handle('home')
        self.assertEqual(d.screen(100, 10), first)


class Loop(Case):
    def keys(self, *items):
        items, self.waits = list(items), []

        def read_key(seconds):
            self.waits.append(seconds)
            item = items.pop(0)
            if isinstance(item, type):
                raise item
            return item() if callable(item) else item
        return read_key

    def run_detail(self, *keys, **over):
        return pd.run(self.system(**over), self.instance, self.keys(*keys))

    def test_views_and_live_lines_until_back(self):
        self.add(1)
        self.assertEqual(self.run_detail('2', lambda: self.add(2), '5', 'q'), 0)
        for text in ('Login page', 'Line 000002', 'Which database?'):
            self.assertIn(text, self.text)
        self.assertEqual(self.waits, [1.0] * 4)
        self.assertNotIn('\033', self.text)

    def test_window_with_colours_and_no_useless_drawing(self):
        self.out = Terminal()
        with mock.patch.object(pd.term, 'can_redraw', return_value=True), \
                mock.patch.object(pr, 'use_color', return_value=True):
            self.run_detail(None, None, 'q')
        self.assertEqual(self.text.count('\033[H'), 1)
        self.assertIn('\033[32m', self.text)

    def test_end_of_the_keyboard(self):
        for end in (EOFError, KeyboardInterrupt):
            self.assertEqual(self.run_detail(end), 0)

    def test_project_moved_away(self):
        with self.assertRaisesRegex(Stop, 'moved or deleted'):
            self.run_detail(lambda: os.unlink(self.instance / 'project.json'))


if __name__ == '__main__':
    unittest.main()
