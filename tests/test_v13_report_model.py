"""V13: bar and estimate, the findings V4RC17-X18..X21 on the report, the renderings with the summary."""
import datetime as dt
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from test_v13a_progress_report import NOW, TZ, build, iso, task, write  # noqa: I001  (functions only)
from orchestrator.core import progress_report as pr
from orchestrator.core.util import FakeClock

HOUR = 3600.0


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / 'home'
        self.inst = self.home / 'demo'
        self.clock = FakeClock(NOW)

    def plan(self, *tasks, **project):
        write(self.inst / 'project.json', {'project': {'name': 'Demo'}, **project})
        write(self.inst / 'state' / 'plan' / 'current.json', {'tasks': list(tasks)})

    def state(self, tid, data):
        write(self.inst / 'state' / 'tasks' / f'{tid}.json', data)

    def model(self, **kw):
        kw.setdefault('changed_files', None)
        return pr.collect(self.inst, self.clock, TZ, home=self.home, **kw)

    def renderings(self, model):
        return {'terminal': pr.render_terminal(model, color=False), 'screen': pr.render_screen(model),
                'markdown': pr.render_markdown(model), 'html': pr.render_html(model)}

    def problems(self, model):
        return ' '.join(model['problems'])


class BarAndEstimate(Case):
    def test_percentage(self):
        for done, total, wanted in ((0, 0, 0), (0, 7, 0), (23, 40, 58), (1, 3, 33), (2, 3, 67), (1, 8, 13),
                                    (199, 200, 99), (999, 1000, 99), (40, 40, 100)):
            self.assertEqual(pr.percent_done(done, total), wanted, (done, total))

    def test_bar(self):
        self.assertEqual(pr.progress_bar(23, 40), '[' + '#' * 24 + '.' * 16 + ']  58%  23/40 tasks')
        self.assertEqual(pr.progress_bar(0, 40), '[' + '.' * 40 + ']  0%  0/40 tasks')
        self.assertEqual(pr.progress_bar(40, 40), '[' + '#' * 40 + ']  100%  40/40 tasks')
        self.assertIn('#.', pr.progress_bar(1, 1000), 'some work is seen')
        self.assertIn('#.]', pr.progress_bar(999, 1000), 'never full before the end')
        self.assertTrue(pr.progress_bar(3, 9).isascii())

    def test_pace_of_the_last_24_hours(self):
        old = [NOW - 50 * HOUR] * 5
        # 12 tasks in a day: 2 hours each
        self.assertEqual(pr.eta_seconds(old + [NOW - HOUR] * 12, 6, NOW, NOW - 90 * HOUR), 12 * HOUR)

    def test_pace_from_the_start_when_it_was_less_than_a_day_ago(self):
        self.assertEqual(pr.eta_seconds([NOW - HOUR] * 3, 4, NOW, NOW - 6 * HOUR), 8 * HOUR)

    def test_pause_for_a_limit(self):
        self.assertEqual(pr.eta_seconds([NOW - HOUR] * 3, 4, NOW, NOW - 6 * HOUR, NOW + 5 * HOUR), 13 * HOUR)
        self.assertEqual(pr.eta_seconds([NOW - HOUR] * 3, 4, NOW, NOW - 6 * HOUR, NOW - HOUR), 8 * HOUR, 'already over')

    def test_not_enough_data(self):
        for done, start in (([], NOW - 6 * HOUR), ([NOW - 30 * HOUR], NOW - 90 * HOUR), ([NOW - HOUR], None),
                            ([NOW], NOW), ([NOW + HOUR], NOW - HOUR)):
            self.assertIsNone(pr.eta_seconds(done, 4, NOW, start))
        self.assertEqual(pr.eta_text(None, NOW, TZ), 'ETA: not enough data yet')
        self.assertIsNone(pr.eta_seconds([NOW - HOUR], 10 ** 9, NOW, NOW - 2 * HOUR), 'a time that means nothing')

    def test_words(self):
        self.assertEqual(pr.eta_text(24 * HOUR, NOW, TZ), 'ETA ~24 hours remaining (Sat 16/01/2027 09:00)')
        self.assertEqual(pr.eta_text(24 * HOUR, NOW, TZ, '%m/%d/%Y'), 'ETA ~24 hours remaining (Sat 01/16/2027 09:00)')
        self.assertEqual(pr.eta_text(24 * HOUR, NOW, dt.timezone(dt.timedelta(hours=-5))),
                         'ETA ~24 hours remaining (Sat 16/01/2027 03:00)')
        self.assertEqual(pr.eta_text(24 * HOUR, NOW, TZ, working=False), 'ETA ~24 hours once the work continues')
        for seconds, words in ((60, '~5 minutes'), (40 * 60, '~40 minutes'), (85 * 60, '~85 minutes'),
                               (90 * 60, '~2 hours'), (47 * HOUR, '~47 hours'), (72 * HOUR, '~3 days')):
            self.assertEqual(pr.about(seconds), words)

    def done(self, *ages, more=0):
        """A plan with a finished task for each age in hours, and ``more`` tasks to do."""
        names = [f'D{n}' for n in range(len(ages))]
        self.plan(*[task(t, t, approval_required=[]) for t in names + [f'N{n}' for n in range(more)]])
        for t, age in zip(names, ages):
            self.state(t, {'status': 'DONE', 'done_at': iso(NOW - age * HOUR)})
        write(self.inst / 'state' / 'heartbeat.json', {'epoch': NOW - 5})
        write(self.inst / 'logs' / 'events.jsonl', json.dumps({'ts': iso(NOW - 6 * HOUR), 'event': 'start'}) + '\n')

    def summary(self):
        return self.model(summary=True)['summary']

    def test_in_the_model(self):
        self.done(1, 2, 3, more=3)
        self.assertEqual(self.summary()['eta'], 'ETA ~6 hours remaining (Fri 15/01/2027 15:00)')
        self.assertTrue(self.summary()['bar'].endswith('50%  3/6 tasks'))
        write(self.inst / 'state' / 'service.json', {'status': 'WAITING_QUOTA'})
        write(self.inst / 'state' / 'services.json', {
            'a': {'status': 'WAITING_QUOTA', 'next_attempt': NOW + 2 * HOUR},
            'b': {'status': 'WAITING_QUOTA', 'next_attempt': NOW + 9 * HOUR}})
        self.assertEqual(self.summary()['eta'], 'ETA ~8 hours remaining (Fri 15/01/2027 17:00)')
        write(self.inst / 'state' / 'service.json', {'status': 'STOPPED'})
        self.assertEqual(self.summary()['eta'], 'ETA ~6 hours once the work continues')

    def test_nothing_done_or_all_done(self):
        self.done(more=2)
        self.assertEqual(self.summary()['eta'], 'ETA: not enough data yet')
        self.done(1, 2)
        self.assertEqual(self.summary()['eta'], 'All tasks done')
        self.assertIn('100%', self.summary()['bar'])

    def test_tasks_taken_out_of_the_plan_do_not_count(self):
        self.done(1, 2, 3, more=1)
        self.plan(task('D0', 'D0'), task('N0', 'N0'), task('D1', 'D1', status='suspended'))
        self.assertTrue(self.summary()['bar'].endswith('50%  1/2 tasks'))


class Secrets(Case):
    """V4RC17-X18."""
    TEXTS = ('{"token":"MARKER123"}', 'Authorization: Basic MARKER123', '{\\"password\\": \\"MARKER123\\"}',
             "{'api_key': 'MARKER123 with spaces'}", 'see https://me:MARKER123' + '@' + 'example.invalid/x',
             'https://MARKER123' + '@' + 'example.invalid/x', 'https://me:a/MARKER123' + '@' + 'example.invalid',
             'password=MARKER123',
             'Authorization: Digest username="u", response="MARKER123"', 'Cookie: a=1; b=MARKER123',
             'run --password MARKER123 now', 'https://example.invalid/f?X-Amz-Signature=MARKER123&x=1',
             '-----BEGIN RSA PRIVATE KEY-----\nMARKER123\n-----END RSA PRIVATE KEY-----',
             '<password>MARKER123</password>', 'pass\u200bword=MARKER123', 'pass\x1b[0mword=MARKER123',
             'login with basic MARKER123==')

    def test_no_known_form_is_shown(self):
        for text in self.TEXTS:
            with self.subTest(text=text):
                self.plan(task('A', text, objective=text, acceptance_criteria=[text]))
                self.state('A', {'status': 'BLOCKED_HUMAN', 'started': True, 'blocked': {'reason': text},
                                 'verdict': 'CHANGES_REQUIRED', 'report': text, 'changed_files': [text],
                                 'validation': [{'name': text, 'exit': 1}]})
                write(self.inst / 'questions' / 'questions.json', {'items': [
                    {'id': 'Q-1', 'task': 'A', 'status': 'open', 'problem': text},
                    {'id': 'Q-2', 'task': 'A', 'status': 'answered', 'problem': text, 'answer': text}]})
                model = self.model(summary=True)
                self.assertNotIn('MARKER123', json.dumps(model))
                for name, shown in self.renderings(model).items():
                    self.assertNotIn('MARKER123', shown, name)

    def test_normal_words_stay(self):
        clean = pr._Cleaner(self.home)
        for text in ('Reset the password by email', 'Basic functionality of the page', 'The key: a small detail',
                     'max_tokens: 4000', 'See https://example.invalid/a?b=1', 'T01: count the tokens'):
            self.assertEqual(clean(text), text)


class VerdictAndCommit(Case):
    """V4RC17-X19."""

    def shown(self, verdict, sha):
        self.plan(task('A', 'A'))
        self.state('A', {'status': 'DONE', 'verdict': verdict, 'integrated_sha': sha})
        return self.model()

    def test_strange_values_are_cleaned(self):
        model = self.shown('\x1b[2Jpassword=marker123', '`<b>\nxx')
        for name, text in self.renderings(model).items():
            self.assertNotIn('\x1b', text, name)
            self.assertNotIn('marker123', text, name)
            self.assertNotIn('<b>\n', text, name)
        self.assertNotIn('<b>', pr.render_markdown(model))
        self.assertIsNone(model['tasks'][0]['merged'])
        self.assertIn('The version merged for task A could not be read.', self.problems(model))

    def test_good_values(self):
        model = self.shown('APPROVED', 'ab12' * 10)
        self.assertEqual((model['tasks'][0]['review']['verdict'], model['tasks'][0]['merged']), ('approved', 'ab12ab12ab12'))
        self.assertIn('version `ab12ab12ab12`', pr.render_markdown(model))
        self.assertEqual(model['problems'], [])

    def test_text_between_backticks_cannot_leave_them(self):
        self.assertEqual(pr.code('a`b\n# c'), '`ab # c`')


class DamagedSettings(Case):
    """V4RC17-X20."""

    def test_groups_of_the_wrong_kind(self):
        for value in ('manual', ['x'], 5):
            with self.subTest(value=value):
                self.plan(task('A', 'A'), governance=value)
                model = self.model()
                self.assertEqual([t['id'] for t in model['tasks']], ['A'])
                self.assertIn('"governance" in project.json', self.problems(model))
        self.plan(task('A', 'A'), governance={})
        self.assertEqual(self.model()['problems'], [])
        self.plan(task('A', 'A'), autonomy=['balanced'])
        self.assertIn('"autonomy"', self.problems(self.model()))

    def test_priority_with_thousands_of_digits(self):
        self.plan(task('A', 'A', priority='P' + '1' * 5000), task('B', 'B', priority='P2'))
        model = self.model()
        self.assertEqual([t['id'] for t in model['next_up']], ['B', 'A'])
        self.assertIn('priority', self.problems(model))
        self.assertIn('task(s) A ', self.problems(model))

    def test_fields_of_a_task(self):
        self.plan(task('A', 'A', approval_required=5), task('B', 'B', depends_on='A', approval_required=[]))
        model = self.model()
        self.assertIn('The approvals of task(s) A', self.problems(model))
        self.assertIn('"depends_on") of task(s) B', self.problems(model))
        self.assertEqual(model['tasks'][1]['phase'], pr.WAITING_TASKS, 'never proposed as ready')

    def test_nesting_too_deep(self):
        self.plan(task('A', 'A'))
        write(self.inst / 'state' / 'tasks' / 'A.json', '[' * 100000)
        self.assertEqual(self.model()['tasks'][0]['phase'], pr.UNKNOWN)


class PartialState(Case):
    """V4RC17-X21."""

    def test_a_file_without_a_known_status_is_not_new_work(self):
        self.plan(task('A', 'A', approval_required=[]), task('B', 'B', approval_required=[]))
        write(self.inst / 'state' / 'tasks' / 'B.json', '{')
        for data in ({}, {'status': 'ZZZ'}, {'status': None}):
            with self.subTest(data=data):
                self.state('A', data)
                model = self.model()
                self.assertEqual([t['phase'] for t in model['tasks']], ['unknown', 'unknown'])
                self.assertEqual(model['next_up'], [])
                self.assertIn('task(s) A, B', self.problems(model))
        self.state('A', {'status': 'DONE'})
        self.assertEqual(self.model()['tasks'][0]['phase'], 'done')
        (self.inst / 'state' / 'tasks' / 'A.json').unlink()
        model = self.model()
        self.assertEqual((model['tasks'][0]['phase'], [t['id'] for t in model['next_up']]), ('not started', ['A']))


class Renderings(Case):
    def setUp(self):
        super().setUp()
        build(self.inst, home=self.home)
        self.m = self.model(summary=True)

    def test_top_of_the_reports(self):
        bar = pr.progress_bar(1, 11)
        md, page = pr.render_markdown(self.m), pr.render_html(self.m)
        top = ['# Progress: Demo library', '', '```text', bar, self.m['summary']['eta'], '```', '']
        self.assertEqual(md.splitlines()[:7], top)
        self.assertRegex(self.m['summary']['eta'], r'^ETA ~\d+ (hours|days) remaining \(')
        self.assertIn(f'<pre class="top">{bar}\n{self.m["summary"]["eta"]}</pre>', page)
        for text in (md, page):
            self.assertIn('Waiting for you: 1 question(s), 1 approval(s)', text)
            self.assertIn('AI limits: codex: subscription limit reached, available again at 2027-01-15 11:00 +01:00', text)
            self.assertIn('Time worked on all the tasks: 30 min', text)
            self.assertIn('Acceptance criteria (all accepted by the review):', text)
        self.assertEqual(md.count('all accepted by the review'), 1, 'only for the finished task')

    def test_page_needs_nothing_else(self):
        page = pr.render_html(self.m).lower()
        for bad in ('<script', 'src=', 'href=', '@import', 'url(', 'http-equiv', '<link'):
            self.assertNotIn(bad, page)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', page)

    def test_screen_has_one_line_for_each_task(self):
        lines = pr.render_screen(self.m).splitlines()
        self.assertEqual(lines[0], 'Project: Demo library')
        self.assertTrue(lines[1].startswith('[####'))
        self.assertTrue(lines[2].startswith('ETA '))
        for tid, phase in (('T01', 'done'), ('T02', 'writing code'), ('T03', 'running tests'), ('T04', 'being reviewed'),
                           ('T05', 'merging'), ('T06', 'waiting for your answer'), ('T07', 'blocked'),
                           ('T10', 'not started')):
            [line] = [x for x in lines if x.startswith(f'  {tid} ')]
            self.assertIn(': ' + phase, line)
        self.assertTrue(any('Q-002' in x for x in lines))
        self.assertIn('Next up: T10 Next first, T09 Later', lines)

    def test_screen_colours(self):
        shown = pr.render_screen(self.m, color=True).splitlines()
        for tid, code in (('T01', '32'), ('T02', '36'), ('T07', '31'), ('T06', '94'), ('T10', '90')):
            [line] = [x for x in shown if f'  {tid}  ' in x]
            self.assertIn(f'\033[{code}m  {tid}', line)
        plain = re.sub(r'\033\[\d+m', '', '\n'.join(shown)) + '\n'
        self.assertEqual(plain, pr.render_screen(self.m))

    def test_screen_fits_the_window(self):
        full = pr.render_screen(self.m).splitlines()
        for height in (len(full) - 1, 12, 5):
            shown = pr.render_screen(self.m, width=40, height=height).splitlines()
            self.assertLessEqual(len(shown), height)
            self.assertLessEqual(max(map(len, shown)), 40)
            self.assertIn('Demo', shown[0])
        self.assertLessEqual(sum(map(pr._width, pr._cut('進捗' * 30, 20))), 20)


if __name__ == '__main__':
    unittest.main()
