"""V13: ork progress, --watch, ork report, their windows and the menu. Clock, keys, windows and programs are fake."""
import json
import unittest
from pathlib import Path

from test_v04_menu import Keys, MenuCase, Terminal, interrupt  # noqa: I001  (sets up the test environment first)
from test_v10_parity import ParityCase as _Parity
from test_v13a_progress_report import build
import test_v14_projects as several
from orchestrator.core.util import ProcessLock
from orchestrator.ui import menu, platform_open, progress


class Case(MenuCase):
    def setUp(self):
        super().setUp()
        build(self.instance, home=self.home)
        self.opened = []

    def system(self, **over):
        over.setdefault('open_file', lambda path: bool(self.opened.append(path)) or True)
        return super().system(**over)

    def reports(self):
        return sorted(p.name for p in (self.instance / 'reports').iterdir())


class Progress(Case):
    def test_one_screen_without_colours_in_a_pipe(self):
        self.assertEqual(self.ork('progress'), 0)
        for text in ('Project: Demo library', '1/11 tasks', 'ETA ', 'Orkestrator: stopped', 'T02  P2  Login page: writing code',
                     'AI limits: codex: subscription limit reached, available again at 2027-01-15 10:00 +00:00'):
            self.assertIn(text, self.text)
        self.assertNotIn('\033', self.text)
        self.assertFalse((self.instance / 'instance.lock').exists(), 'looking creates nothing')

    def test_running_engine_and_colours_in_a_terminal(self):
        lock = ProcessLock(self.instance / 'instance.lock')
        self.assertTrue(lock.try_acquire())
        self.addCleanup(lock.release)
        self.out = Terminal()
        self.assertEqual(self.ork('progress', platform='linux'), 0)
        self.assertIn('Orkestrator: running, working', self.text)
        self.assertIn('\033[32m', self.text)
        self.env['NO_COLOR'] = '1'
        self.assertEqual(self.ork('progress'), 0)
        self.assertNotIn('\033[', self.text)

    def test_full_disk_is_the_reason_of_a_pause(self):
        lock = ProcessLock(self.instance / 'instance.lock')
        self.assertTrue(lock.try_acquire())
        self.addCleanup(lock.release)
        self.assertEqual(self.ork('progress', disk_free=lambda path: 1), 0)
        self.assertIn('Orkestrator: paused, ', self.text)

    def test_watch_until_ctrl_c(self):
        ticks = []

        def sleep(seconds):
            ticks.append(seconds)
            self.clock.t += seconds
            if len(ticks) == 3:
                interrupt()
        self.assertEqual(self.ork('progress', '--watch', sleep=sleep), 0)
        self.assertEqual(ticks, [30, 30, 30])
        for at in ('08:00:00', '08:00:30', '08:01:00'):
            self.assertIn(f'Updated at {at}, again every 30 s. Press Ctrl+C to close.', self.text)
        self.assertNotIn('\033', self.text)
        self.assertNotIn('Traceback', self.text)

    def test_watch_draws_in_the_window(self):
        self.out = Terminal()
        self.env.update(NO_COLOR='1', TERM='xterm')

        def sleep(seconds):
            self.assertEqual(seconds, 9)
            if self.out.getvalue().count('\033[H') == 2:
                interrupt()
        self.assertEqual(self.ork('progress', '--interval', '9', sleep=sleep, window_size=lambda: (50, 14)), 0)
        self.assertEqual(self.text.count('\033[2J'), 1, 'later the lines are written over the old ones')
        frame = self.text.split('\033[H')[1].split('\033[J')[0].replace('\033[K', '')
        self.assertLessEqual(len(frame.splitlines()), 13)
        self.assertLessEqual(max(map(len, frame.splitlines())), 50)

    def test_wrong_interval(self):
        self.assertEqual(self.ork('progress', '--interval', '0'), 2)
        self.assertIn('--interval', self.text)


class Report(Case):
    def test_default_file(self):
        self.assertEqual(self.ork('report'), 0)
        self.assertEqual(self.reports(), ['progress-20270115-0800.md'])
        self.assertIn('Report saved: ', self.text)
        text = (self.instance / 'reports' / self.reports()[0]).read_text(encoding='utf-8')
        self.assertTrue(text.startswith('# Progress: Demo library\n\n```text\n[####'))
        self.assertIn('### T01', text)
        self.assertEqual(self.opened, [])

    def test_name_has_the_local_time(self):
        from datetime import timedelta, timezone
        self.assertEqual(self.ork('report', tz=timezone(timedelta(hours=-9))), 0)
        self.assertEqual(self.reports(), ['progress-20270114-2300.md'])

    def test_html_open_and_out(self):
        self.assertEqual(self.ork('report', '--format', 'html', '--open'), 0)
        [path] = self.opened
        self.assertEqual(path.name, 'progress-20270115-0800.html')
        self.assertTrue(path.read_text(encoding='utf-8').startswith('<!doctype html>'))
        self.assertEqual(self.ork('report', '--out', 'mine.html', cwd=self.root), 0)
        self.assertTrue((self.root / 'mine.html').read_text(encoding='utf-8').startswith('<!doctype html>'))
        self.assertEqual(self.ork('report', '--out', str(self.root)), 0)
        self.assertTrue((self.root / 'progress-20270115-0800.md').is_file())
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.endswith('.tmp')], [])

    def test_problems_are_explained(self):
        self.assertEqual(self.ork('report', '--out', 'missing/x.md', cwd=self.root), 2)
        self.assertIn('does not exist', self.text)
        self.assertEqual(self.ork('report', '--open', open_file=lambda path: False), 0)
        self.assertIn('Open that file yourself', self.text)

    def test_nothing_private(self):
        (self.instance / 'state' / 'tasks' / 'T07.json').write_text(json.dumps({
            'status': 'BLOCKED_TECHNICAL', 'started': True,
            'blocked': {'reason': f'token: MARKER123 in {self.home}/x'}}), encoding='utf-8')
        self.env['SOME_VARIABLE'] = 'VALUE456'
        for kind in ('md', 'html'):
            self.assertEqual(self.ork('report', '--format', kind), 0)
            text = (self.instance / 'reports' / f'progress-20270115-0800.{kind}').read_text(encoding='utf-8')
            for private in ('MARKER123', 'VALUE456', str(self.home)):
                self.assertNotIn(private, text)
            self.assertIn('~/x' if kind == 'html' else '\\~/x', text)


class Menu(Case):
    def test_entries_are_shown(self):
        self.assertEqual(self.session('0'), 0)
        for line in ('  P) Progress', '  R) Report'):
            self.assertIn(line, self.text)
        self.assertLess(self.text.index('H) History'), self.text.index('P) Progress'))

    def test_progress_once_and_updated_until_enter(self):
        self.assertEqual(self.session('p', '', '0'), 0)
        self.assertEqual(self.text.count('T02  P2  Login page'), 1)
        waits = []

        def wait_enter(seconds):
            waits.append(seconds)
            return len(waits) == 2
        self.assertEqual(self.session('p', 'w', '0', wait_enter=wait_enter), 0)
        self.assertEqual((waits, self.text.count('Press Enter to go back.')), ([30, 30], 2))
        self.assertEqual(self.menus_shown(), 2)

    def test_enter_from_a_script(self):
        self.assertEqual(self.session('P', 'W', '', '0'), 0)
        self.assertEqual(self.text.count('Updated at'), 1)
        self.assertEqual(self.menus_shown(), 2)

    def test_report(self):
        self.assertEqual(self.session('r', '2', 'o', '0'), 0)
        self.assertEqual([p.name for p in self.opened], ['progress-20270115-0800.html'])


class Parity(_Parity):
    """The entries of ``menu.REPORTS`` follow the rule of V10: each one has a command that does the same."""
    MENU = {'P': (('p', ''), ('progress',), 'tasks'), 'R': (('r', '', ''), ('report',), 'Report saved')}

    def test_every_entry_has_its_command(self):
        self.assertEqual(set(self.MENU), {item[0] for item in menu.REPORTS})
        for key, (keys, words, text) in self.MENU.items():
            with self.subTest(entry=key):
                both = self.same(keys, words, different=False)
                for case in both:
                    self.assertIn(text, case.text)
                if key == 'R':
                    one, two = [next((c.instance / 'reports').iterdir()) for c in both]
                    self.assertEqual((one.name, one.read_bytes()), (two.name, two.read_bytes()))


class ProgressWindow(MenuCase):
    def start(self, *words):
        plan = self.instance / 'plan.json'
        plan.write_text(json.dumps(self.example_plan()), encoding='utf-8')
        self.env['DISPLAY'] = ':0'
        self.which_map['xterm'] = '/usr/bin/xterm'
        self.assertEqual(self.ork('start', '--no-log-window', *words), 0, self.text)
        return [argv for argv, _ in self.popen_calls if argv[0] == '/usr/bin/xterm']

    def test_only_when_asked(self):
        self.assertEqual(self.start(), [])

    def test_opens_the_view(self):
        [argv] = self.start('--progress-window')
        self.assertEqual(argv[-5:], ['ork', '--instance', str(self.instance), 'progress', '--watch'])
        self.assertIn('The progress view opened in a new window.', self.text)

    def test_without_a_window_the_command_is_told(self):
        opened, text = platform_open.open_progress_window(self.instance, platform='linux', which=lambda n: None, env={})
        self.assertFalse(opened)
        self.assertIn(f'ork progress --watch --instance "{self.instance}"', text)


class OpenFile(unittest.TestCase):
    def test_each_system(self):
        calls = []

        def popen(argv, **kw):
            calls.append(argv)
            return object()

        def opened(platform, env=None, found=(), **kw):
            calls.clear()
            return platform_open.open_file(Path('r.md'), platform, lambda n: n if n in found else None, popen,
                                           env or {}, lambda s: None, **kw)
        self.assertTrue(opened('win32', startfile=calls.append))
        self.assertEqual(calls, ['r.md'])
        self.assertTrue(opened('darwin'))
        self.assertEqual(calls, [['/usr/bin/open', 'r.md']])
        self.assertTrue(opened('linux', {'DISPLAY': ':0'}, ('xdg-open',)))
        self.assertEqual(calls, [['xdg-open', 'r.md']])
        self.assertFalse(opened('linux', {}, ('xdg-open',)))
        self.assertTrue(opened('linux', {'WSL_DISTRO_NAME': 'x'}, ('wslview',)))

        def refused(path):
            raise OSError('no program for this file')
        self.assertFalse(opened('win32', startfile=refused))


class Dates(unittest.TestCase):
    def test_local_format(self):
        for env, windows, wanted in (({'LANG': 'it_IT.UTF-8'}, None, '%d/%m/%Y'), ({}, None, '%d/%m/%Y'),
                                     ({'LANG': 'en_US.UTF-8'}, None, '%m/%d/%Y'),
                                     ({'LANG': 'en_US.UTF-8', 'LC_ALL': 'de_DE'}, None, '%d.%m.%Y'),
                                     ({'LANG': 'ja_JP'}, None, '%Y-%m-%d'), ({}, 'M/d/yyyy', '%m/%d/%Y'),
                                     ({}, 'dd/MM/yyyy', '%d/%m/%Y'), ({}, 'yyyy-MM-dd', '%Y-%m-%d'),
                                     ({}, 'dd.MM.yyyy', '%d.%m.%Y')):
            self.assertEqual(progress.date_format(env, windows), wanted, (env, windows))


class SeveralProjects(MenuCase):
    make, register = several.Case.make, several.Case.register

    def setUp(self):
        super().setUp()
        for name in ('alpha', 'beta'):
            folder = self.make(name)
            settings = json.loads((folder / 'project.json').read_text(encoding='utf-8'))
            build(folder, home=self.home)
            settings['project'] = {'id': name, 'name': name.title()}
            (folder / 'project.json').write_text(json.dumps(settings), encoding='utf-8')
            self.register(folder)

    def test_all_and_one(self):
        self.assertEqual(self.orch_default('progress', '--all'), 0, self.text)
        self.assertIn('Project: Alpha', self.text)
        self.assertIn('Project: Beta', self.text)
        self.assertEqual(self.orch_default('progress', '--project', 'beta'), 0)
        self.assertNotIn('Project: Alpha', self.text)
        self.assertEqual(self.orch_default('progress', '--all', '--project', 'beta'), 2)

    def test_one_report_with_all(self):
        self.assertEqual(self.orch_default('report', '--all'), 0, self.text)
        path = Path(self.text.split('Report saved: ')[1].strip())
        self.assertEqual((path.parent.name, path.name), ('reports', 'progress-20270115-0800.md'))
        self.assertEqual(path.read_text(encoding='utf-8').count('\n## Progress: '), 2)


del Keys, MenuCase, _Parity     # the tests of the other files are not run again here

if __name__ == '__main__':
    unittest.main()
