"""M03: the overview of one project, from a fake project. Clock, programs and folders are fake."""
import json
import unittest
from unittest.mock import patch

from test_v04_menu import MenuCase  # noqa: I001  (sets up the test environment first)
from test_v13a_progress_report import INTEGRATE_ID, NOW, build, write
from orchestrator.core import progress_report as pr
from orchestrator.core.util import ProcessLock
from orchestrator.ui import progress, project_overview as overview

LOG = ('2027-01-15 05:00:00 +00:00 ERROR Task T02 An error before the last start.\n'
       '2027-01-15 06:00:00 +00:00 INFO  Orkestrator started.\n'
       '2027-01-15 06:10:00 +00:00 ERROR Task T01 The error of a finished task.\n'
       '2027-01-15 07:10:00 +00:00 ERROR Task T07 The first error.\n'
       '2027-01-15 07:20:00 +00:00 ERROR Task T07 The second error.\n'
       '2027-01-15 07:25:00 +00:00 WARN  Task T07 Only a warning.\n')
WEEK = {'used_percent': 42, 'resets_at': NOW + 3 * 86400}


class Case(MenuCase):
    def setUp(self):
        super().setUp()
        build(self.instance, home=self.home)
        write(self.instance / 'project.json', {
            'project': {'id': 'demo', 'name': 'Demo library'}, 'autonomy': 'balanced',
            'agents': {'claude': {'adapter': 'claude-code'}, 'codex': {'adapter': 'codex'}}})
        self.change('state/service.json', quota={'pools': {'claude-code': {
            'label': 'Claude', 'agents': ['claude'], 'warn_at': [80], 'limited': ['week'], 'windows': {'week': WEEK}}}})
        write(self.instance / 'logs' / 'activity.log', LOG)

    def change(self, rel, **values):
        path = self.instance / rel
        write(path, {**json.loads(path.read_text(encoding='utf-8')), **values})

    def view(self, usage=None, **over):
        def forbidden(*args, **kw):
            raise AssertionError('the overview starts no program')
        for name in ('run', 'popen', 'read_limits', 'sleep'):
            over.setdefault(name, forbidden)
        return overview.snapshot(self.system(**over), self.instance, usage)

    def show(self, width=200, height=None, **over):
        return overview.render(self.view(**over), width, height)

    def files(self):
        return {str(p.relative_to(self.instance)): (p.read_bytes(), p.stat().st_mtime_ns) if p.is_file() else None
                for p in self.instance.rglob('*')}


class Content(Case):
    def test_every_element_is_shown(self):
        lock = ProcessLock(self.instance / 'instance.lock')
        self.assertTrue(lock.try_acquire())
        self.addCleanup(lock.release)
        text = self.show()
        for part in ('Project: Demo library', 'Status: running, working',                             # state
                     'T02 Login page: writing code', 'T04 Review me: being reviewed', 'T07 Broken: blocked - ',  # tasks
                     '1/11 tasks', 'ETA ~', 'remaining',                                             # progress, ETA
                     '>>> WAITING FOR YOU: 1 question and 1 approval',
                     'Q-002 Task T06: Which colour', 'Approval, task T08 "Ready to merge": permission to put',
                     'claude: available; week 42% used, resets ',                                    # quota
                     'codex: subscription limit reached, available again at 2027-01-15 10:00 +00:00 (2 h 00 min left)',
                     'Last errors:', '07:20 Task T07 The second error.', '07:10 Task T07 The first error.'):
            self.assertIn(part, text)
        self.assertLess(text.index('second error'), text.index('first error'), 'newest first')
        for old in ('before the last start', 'finished task', 'Only a warning'):
            self.assertNotIn(old, text)
        self.assertNotIn('not available', text)
        json.dumps(self.view())

    def test_progress_and_eta_are_those_of_ork_progress(self):
        ctx = self.system()
        summary = progress.collect(ctx, [self.instance], changed_files=None, times=False)['summary']
        self.assertEqual(self.view()['eta'], summary['eta'])
        self.assertIn(summary['bar'], self.show(80))
        with patch.object(pr, 'eta_text', return_value='ETA from the public function'):
            self.assertIn('ETA from the public function', self.show())

    def test_what_waits_for_the_person_comes_before_the_tasks(self):
        text = self.show(80)
        self.assertLess(text.index('WAITING FOR YOU'), text.index('Current tasks'))
        self.assertIn('\033[34m\033[94m>>> WAITING', overview.render(self.view(), 80, color=True))
        self.assertNotIn('\033', text)

    def test_replies_already_sent_are_not_asked_again(self):
        inbox = self.instance / 'control' / 'inbox'
        write(inbox / '1.json', {'cmd': 'answer', 'args': {'question': 'Q-002', 'text': 'red'}})
        text = self.show()
        self.assertIn('WAITING FOR YOU: 1 approval.', text)
        self.assertIn('Already sent, not read by Orkestrator yet: Q-002', text)
        write(inbox / '2.json', {'cmd': 'approve', 'args': {'id': INTEGRATE_ID, 'task': 'T08', 'stage': 'integrate'}})
        text = self.show()
        self.assertIn('Waiting for you: nothing', text)
        self.assertIn('Q-002, approval of T08', text)

    def test_quota_read_by_the_caller(self):
        self.assertNotIn('session', self.show())
        text = self.show(usage={'codex': {'session': (7.0, NOW + 3600)}, 'claude-code': {'week': (55.0, NOW + 86400)}})
        self.assertIn('session 7% used', text)
        self.assertIn('week 55% used', text)

    def test_nothing_private(self):
        write(self.instance / 'logs' / 'activity.log', LOG + (
            f'2027-01-15 07:30:00 +00:00 ERROR token: MARKER123 in {self.home}/x \x1b[31mred\n'))
        text = self.show()
        for private in ('MARKER123', str(self.home), '\x1b'):
            self.assertNotIn(private, text)
        self.assertIn('~/x', text)

    def test_a_new_project_misses_nothing(self):
        self.instance = self.root / 'new'
        write(self.instance / 'project.json', {'project': {'name': 'New one'}})
        view = self.view()
        self.assertEqual(view['unavailable'], {})
        text = overview.render(view)
        for part in ('Project: New one', 'Status: stopped', 'Waiting for you: nothing', 'no tasks yet', 'Last errors: none'):
            self.assertIn(part, text)


class ReadOnly(Case):
    def test_no_file_is_created_or_changed(self):
        lock = self.instance / 'supervisor.lock'
        lock.write_bytes(b'')
        before = self.files()
        for size in ((80, None), (30, 10)):
            overview.render(self.view(), *size)
        self.assertEqual(self.files(), before)

    def test_nor_when_everything_is_missing(self):
        self.instance = self.root / 'gone'
        self.assertIn('Project: gone', self.show())
        self.assertFalse(self.instance.exists())


class Unavailable(Case):
    PARTS = {
        'questions/questions.json': ('Questions: not available now', 'Q-002'),
        'state/services.json': ('AI limits: not available now', 'subscription limit reached'),
        'state/plan/current.json': ('Progress and ETA: not available now', 'Login page'),
        'logs/activity.log': ('Last errors: not available now', 'second error'),
        'state/service.json': ('state/service.json', '42% used'),
        'project.json': ('project.json', 'Demo library'),
    }
    OTHERS = ('Status: stopped', 'Q-002', 'Login page', 'subscription limit reached', 'second error')

    def check(self, rel):
        text = self.show()
        said, lost = self.PARTS[rel]
        self.assertIn(said, text)
        self.assertNotIn(lost, text)
        for other in self.OTHERS:
            if other != lost:
                self.assertIn(other, text, rel)
        self.assertEqual('ETA ~' in text, rel != 'state/plan/current.json')     # it is computed from the plan
        self.assertIn(rel, self.view()['unavailable'])

    def test_missing(self):
        for rel in self.PARTS:
            with self.subTest(file=rel):
                path = self.instance / rel
                saved = path.read_bytes()
                path.unlink()
                try:
                    self.check(rel)
                finally:
                    path.write_bytes(saved)
        self.assertEqual(self.view()['unavailable'], {})

    def test_half_written(self):
        for rel in self.PARTS:
            if rel == 'logs/activity.log':
                continue
            with self.subTest(file=rel):
                path = self.instance / rel
                saved = path.read_bytes()
                path.write_bytes(saved[:len(saved) // 2])
                try:
                    self.check(rel)
                finally:
                    path.write_bytes(saved)

    def test_questions_not_readable_are_never_nothing_to_do(self):
        (self.instance / 'state' / 'tasks' / 'T08.json').unlink()
        for content in ('{"items": [', '{"items": 5}', '[]'):
            write(self.instance / 'questions' / 'questions.json', content)
            with self.subTest(content=content):
                self.assertIn('Waiting for you: not known completely', self.show())

    def test_approvals_not_readable(self):
        write(self.instance / 'state' / 'approvals.json', '{"half')
        text = self.show()
        self.assertIn('Some approvals may already be given', text)
        self.assertIn('Approval, task T08', text)

    def test_log_line_half_written(self):
        write(self.instance / 'logs' / 'activity.log', LOG + '2027-01-15 07:30:00 +00:00 ERROR Task T07 The thi')
        text = self.show()
        self.assertNotIn('The thi', text)
        self.assertIn('second error', text)

    def test_log_that_cannot_be_opened(self):
        path = self.instance / 'logs' / 'activity.log'
        path.unlink()
        path.mkdir()            # refused on every system, as a file held by another program on Windows
        text = self.show()
        self.assertIn('Last errors: not available now (logs/activity.log could not be read', text)
        self.assertIn('Login page', text)

    def test_report_that_fails(self):
        with patch.object(pr, 'collect', side_effect=RuntimeError('broken')):
            text = self.show()
        for part in ('Status: not available now', 'Progress and ETA: not available now', 'Approvals: not available now',
                     'Project: Demo library', 'Which colour', '42% used', 'second error'):
            self.assertIn(part, text)

    def test_damaged_values(self):
        for quota in ('x', {'pools': 3}, {'pools': {'p': {'agents': 1, 'windows': []}}}):
            with self.subTest(quota=quota):
                self.change('state/service.json', quota=quota)
                self.assertIn('claude: available; quota used not known', self.show())


class Size(Case):
    def setUp(self):
        super().setUp()
        self.change('questions/questions.json', items=[
            {'id': f'Q-{n:03}', 'task': 'T06', 'status': 'open', 'problem': f'Question {n}: ' + 'a long text \u6f22\u5b57 ' * 20}
            for n in range(1, 13)])

    def fits(self, text, width, height=None):
        lines = text.splitlines()
        self.assertLessEqual(max(map(pr._columns, lines)), width)
        if height:
            self.assertLessEqual(len(lines), height)

    def test_every_width(self):
        view = self.view()
        for width in (10, 20, 30, 40, 60, 80, 120, 250):
            with self.subTest(width=width):
                text = overview.render(view, width)
                self.fits(text, width)
                flat = ' '.join(text.split())
                if width >= 30:
                    for part in ('Status:', 'WAITING FOR YOU: 12 questions', 'Q-012', 'tasks', 'ETA', 'T02', 'claude:',
                                 'codex:', 'Last errors:'):
                        self.assertIn(part, flat)

    def test_low_windows(self):
        view = self.view()
        for width, height in ((40, 24), (80, 24), (80, 16), (200, 50)):
            with self.subTest(size=(width, height)):
                text = overview.render(view, width, height)
                self.fits(text, width, height)
                for part in ('Status:', 'WAITING FOR YOU', 'ETA', 'Current tasks:', 'AI assistants:', 'Last errors:'):
                    self.assertIn(part, text)
        for height in (1, 2, 3, 6):
            self.fits(overview.render(view, 40, height), 40, height)
        self.assertIn('WAITING FOR YOU', overview.render(view, 80, 6))
        self.assertIn('make this window taller', overview.render(view, 80, 6))

    def test_what_is_left_out_is_counted(self):
        text = overview.render(self.view(), 200, 30)
        self.assertIn('12 questions and 1 approval', text)
        self.assertIn('  9 more', text)         # four of the thirteen are shown


if __name__ == '__main__':
    unittest.main()
