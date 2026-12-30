"""F16: ``ork progress`` and ``ork report`` show the priority and the real state of each task, no limit that is over, and an
estimate that leaves out the time when the project was not running. Fixed clock, fake instances."""
import datetime as dt
import io
import json
import re
import shutil
import tempfile
import threading
import unittest
from pathlib import Path

from test_v04_menu import MenuCase, Terminal, interrupt  # noqa: I001  (sets up the test environment first)
from test_v34_scheduler import SchedulerCase
from orchestrator.core import progress_report as pr
from orchestrator.core.service import Job
from orchestrator.core.util import FakeClock

HOUR = 3600.0
NOW = dt.datetime(2026, 12, 30, 2, 5, tzinfo=dt.timezone.utc).timestamp()      # 03:05 in TZ, as in the report
TZ = dt.timezone(dt.timedelta(hours=1))
CLI = 'both change orchestrator/cli.py'


def iso(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat().replace('+00:00', 'Z')


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding='utf-8')


def task(tid, priority, title, **more):
    return {'id': tid, 'title': title, 'priority': priority, 'repository': 'app', 'integration_branch': 'develop',
            'allowed_paths': [f'{tid}/*'], 'approval_required': [], **more}


LONG = 'Show the progress of every task in one place, with a title that does not fit in any window at all'


def build(root, now=NOW):
    """The status reported by the operator: one task writes, two are tested, one waits for it, one for a test slot."""
    write(root / 'plan.json', {'tasks': []})
    write(root / 'state' / 'plan' / 'current.json', {'priorities': ['P0', 'P1', 'P2', 'P3'], 'tasks': [
        task('A03', 'P1', 'Measure deliveries'), task('F02', 'P0', 'Projects at the same time'),
        task('F03', 'P1', LONG), task('F05', 'P0', 'Windows'), task('F06', 'P2', 'Emails'),
        task('F07', 'P1', 'Guides'), task('F08', 'P3', 'Release', depends_on=['F03', 'F02']),
        task('F09', 'P1', 'Later')]})
    write(root / 'state' / 'service.json', {
        'status': 'RUNNING', 'started': now - 30 * HOUR, 'plan': {'rev': 1}, 'waiting_tasks': [
            f'F03 waits for F05: {CLI}', 'A03 waits for a free test slot (limit: 2)',
            'F07 waits: codex has reached its usage limit']})
    write(root / 'state' / 'heartbeat.json', {'epoch': now - 2})
    busy = {'started': True, 'counters': {'fix_rounds': 3}}
    # Both statuses were left by a limit that has ended: that is why they were shown as waiting for the AI service.
    states = {'A03': {'status': 'WAITING_SERVICE', 'step': 'publish', 'started': True, 'waiting_reason': 'chatgpt: quota'},
              'F03': {'status': 'WAITING_SERVICE', 'step': 'develop', 'waiting_reason': 'chatgpt WAITING_QUOTA'},
              'F02': {'status': 'DONE', 'started': True, 'done_at': iso(now - 56 * 60)},
              'F05': {**busy, 'status': 'DEVELOPING', 'step': 'develop', 'job': {'step': 'develop', 'started': now - 60}},
              'F06': {**busy, 'status': 'VALIDATING', 'step': 'publish', 'job': {'step': 'publish', 'started': now - 60},
                      'counters': {}},
              'F07': {'status': 'WAITING_SERVICE', 'step': 'review', 'started': True, 'waiting_reason': 'codex: quota'}}
    for tid, state in states.items():
        write(root / 'state' / 'tasks' / f'{tid}.json', {'id': tid, **state})
    write(root / 'state' / 'services.json', {
        'chatgpt': {'status': 'WAITING_QUOTA', 'next_attempt': now - 6.5 * HOUR, 'until': now - 6.5 * HOUR, 'tasks': ['A03']},
        'codex': {'status': 'WAITING_QUOTA', 'next_attempt': now + 2 * HOUR + 300, 'until': now + 2 * HOUR}})
    write(root / 'logs' / 'events.jsonl', json.dumps({'ts': iso(now - 30 * HOUR), 'event': 'start', 'pid': 1}) + '\n')


WAITS_AI = 'waiting for the AI service: codex has reached its usage limit (2 h 05 min left)'
STATES = {'F05': 'writing code (correction round 3)', 'F06': 'running tests',
          'A03': 'waits for a free test slot (2 in use)', 'F03': f'waits for F05 ({CLI})', 'F07': WAITS_AI,
          'F09': 'not started', 'F08': 'not started (needs F03 first)', 'F02': 'done 02:09'}
PRIORITY = {'F05': 'P0', 'F06': 'P2', 'A03': 'P1', 'F03': 'P1', 'F07': 'P1', 'F09': 'P1', 'F08': 'P3', 'F02': 'P0'}


class Case(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        write(self.root / 'project.json', {'project': {'id': 'demo', 'name': 'Demo'}})
        self.clock = FakeClock(NOW)

    def model(self, **kw):
        return pr.collect(self.root, self.clock, TZ, home=self.root / 'home', changed_files=None, summary=True, **kw)

    def change(self, name, **values):
        path = self.root / 'state' / name
        write(path, {**json.loads(path.read_text(encoding='utf-8')), **values})

    def states(self, **kw):
        return {t['id']: t['state'] for t in self.model(**kw)['tasks']}

    @staticmethod
    def lines(text):
        """The lines of the tasks: [(id, priority, the rest)]."""
        return re.findall(r'(?m)^  ([AF]\d\d)  (P\d)  (.*)$', text)


class Lines(Case):
    def setUp(self):
        super().setUp()
        build(self.root)

    def test_priority_and_real_state_without_colours(self):
        lines = self.lines(pr.render_screen(self.model()))
        self.assertEqual({tid: prio for tid, prio, _ in lines}, PRIORITY)
        for tid, _, rest in lines:
            self.assertTrue(rest.endswith(': ' + STATES[tid]), (tid, rest))

    def test_order_by_state_then_priority(self):
        self.assertEqual([x[0] for x in self.lines(pr.render_screen(self.model()))],
                         ['F05', 'F06', 'A03', 'F03', 'F07', 'F09', 'F08', 'F02'])

    def test_only_the_title_gives_way_in_a_narrow_window(self):
        for options in ({'width': 80}, {'title_width': 80}):
            lines = pr.render_screen(self.model(), **options).splitlines()
            [line] = [x for x in lines if x.startswith('  F03  ')]
            self.assertLessEqual(len(line), 80)
            self.assertRegex(line, r'^  F03  P1  Show .*\.\.\.: waits for F05 \(both change orchestrator/cli\.py\)$')
        narrow = pr.render_screen(self.model(), width=60).splitlines()
        self.assertIn(f'  F03  P1  waits for F05 ({CLI})', narrow)
        self.assertLessEqual(max(map(len, narrow)), 60)

    def test_a_long_reason_leaves_room_for_the_title(self):
        self.change('tasks/F05.json', status='BLOCKED_TECHNICAL', job=None, blocked={'reason': 'x' * 300})
        [line] = [x for x in pr.render_screen(self.model(), width=70).splitlines() if x.startswith('  F05  ')]
        self.assertRegex(line, r'^  F05  P0  Windows: blocked - x+\.\.\.$')

    def test_the_colours_add_nothing(self):
        shown = pr.render_screen(self.model(), color=True)
        self.assertEqual(re.sub(r'\033\[\d+m', '', shown), pr.render_screen(self.model()))

    def test_a_limit_that_is_over_is_not_shown(self):
        model = self.model()
        [codex] = [x for x in pr.render_screen(model).splitlines() if x.startswith('AI limits')]
        self.assertEqual(codex, 'AI limits: codex: subscription limit reached, available again at '
                                '2026-12-30 05:10 +01:00 (2 h 05 min left)')
        for text in (pr.render_markdown(model), pr.render_html(model), pr.render_terminal(model, color=False)):
            self.assertIn('2 h 05 min left', text)
            self.assertIn('chatgpt: available', text)
            self.assertNotIn('2026-12-29 20:35', text)
        self.clock.t += 3 * HOUR
        self.assertIn('AI limits: none reached', pr.render_screen(self.model()))

    def test_a_limit_without_a_known_end_stays(self):
        write(self.root / 'state' / 'services.json', {'codex': {'status': 'WAITING_QUOTA'}, 'other': {'status': 'REQUIRES_HUMAN'}})
        text = pr.render_screen(self.model())
        self.assertIn('AI limits: codex: subscription limit reached\n', text)
        self.assertIn('AI limits: other: needs your attention\n', text)

    def test_a_limit_of_the_project_has_its_time_left(self):
        window = {'week': {'used_percent': 80, 'resets_at': NOW + 5 * HOUR}}
        self.change('service.json', quota={'roles': {}, 'pools': {'c': {
            'label': 'Claude', 'agents': ['claude'], 'warn_at': [75], 'stop_at': 90, 'limited': ['week'], 'windows': window}}})
        self.assertRegex(pr.render_screen(self.model()), r'AI limits: Claude: 80% of its weekly quota used, .*\(5 h 00 min left\)')

    def test_reports_have_the_same_content(self):
        model = self.model()
        rows = re.findall(r'(?m)^\| ([AF]\d\d) .*? \| (P\d) \| (.*?) \| ', pr.render_markdown(model))
        self.assertEqual([r[0] for r in rows], [x[0] for x in self.lines(pr.render_screen(model))])
        self.assertEqual({r[0]: r[1:] for r in rows}, {tid: (PRIORITY[tid], STATES[tid]) for tid in STATES})
        page = re.findall(r'<tr><td>([AF]\d\d) .*?</td><td>(P\d)</td><td class="\w+">(.*?)</td>', pr.render_html(model))
        self.assertEqual(page, rows)

    def test_every_kind_of_wait_of_the_engine(self):
        for said, shown in (
                ('waits for F05: both change a.py, b.py; and for F06: both use db',
                 'waits for F05 (both change a.py, b.py) and F06 (both use db)'),
                ('waits for F06: only one task at a time is merged into app',
                 'waits for F06 (only one task at a time is merged into app)'),
                ('waits for a free development slot (limit: 1)', 'waits for a free development slot (1 in use)'),
                ('waits: the repository app cannot be reached',) * 2,
                ('waits: claude is busy with other tasks (limit: 1 at a time)',) * 2,
                ('waits: F05 must be reviewed first and codex is not available',) * 2,
                ('waits: claude is not available', 'waiting for the AI service: claude is not available')):
            with self.subTest(said=said):
                self.change('service.json', waiting_tasks=[f'F03 {said}', 5, 'nothing'])
                self.assertEqual(self.states()['F03'], shown)

    def test_a_reserve_of_quota_names_the_assistant(self):
        self.change('tasks/F03.json', development_wait={'agent': 'claude', 'next_attempt': NOW + HOUR})
        self.change('service.json', waiting_tasks=[
            'F03 waits: claude is close to its usage limit; next attempt at 2026-12-30T03:05:00Z'])
        self.assertEqual(self.states()['F03'],
                         'waiting for the AI service: claude is close to its usage limit (1 h 00 min left)')

    def test_engine_not_running(self):
        """Reasons left by an engine that ended suddenly are not true any more, a limit in force still is."""
        shown = self.states(engine_state=lambda i: 'stopped')
        self.assertEqual(shown['A03'], 'ready to continue')
        self.assertEqual(shown['F03'], 'not started')
        self.assertEqual(shown['F07'], WAITS_AI)
        self.assertEqual(shown['F05'], 'writing code (correction round 3), once the work continues')

    def test_held_tasks_in_the_counts_and_in_next_up(self):
        model = self.model()
        g = model['progress']
        self.assertEqual((g['done'], g['in_progress'], g['not_started'], g['total']), (1, 3, 4, 8))
        self.assertEqual([t['id'] for t in model['next_up']], ['F03', 'F09'])

    def test_finished_another_day_has_the_date(self):
        self.change('tasks/F02.json', done_at=iso(NOW - 26 * HOUR))
        self.assertEqual(self.states()['F02'], 'done 2026-12-29 01:05')


class Engine(SchedulerCase):
    """The words above are the ones that the scheduler really saves."""

    def plan(self):
        tasks = [self.task('T1', ['src/*']), self.task('T2', ['src/lib/*'], prio='P2'), self.task('T3', ['doc/*'])]
        return {'schema_version': 1, 'priorities': ['P1', 'P2'], 'tasks': tasks}

    def test_the_reasons_come_from_the_scheduler(self):
        svc = self.service()
        for tid in ('T1', 'T3'):
            state = self.started(svc, tid, status='VALIDATING', step='publish')
            if tid == 'T1':
                state['job'] = {'step': 'publish'}
                svc.store.save_task(state)
                svc.jobs['T1'] = Job('T1', 'publish', svc.task('T1'), state, 0.0, threading.Event())
            else:
                state['status'] = 'READY'
                svc.store.save_task(state)
        svc.config.data['workers']['validation'] = 1
        svc.update_status()
        svc.save_svc()
        model = pr.collect(self.instance, svc.clock, dt.timezone.utc, home=self.root, changed_files=None,
                           engine_state=lambda i: 'running')
        svc.jobs.clear()
        self.assertEqual({t['id']: t['state'] for t in model['tasks']}, {
            'T1': 'running tests', 'T2': 'waits for T1 (both change src/lib/*)',
            'T3': 'waits for a free test slot (1 in use)'})


class Estimate(Case):
    """Four tasks to do; three were finished in 6 hours of work, so 8 hours are needed."""

    def eta(self, *events, beat=2.0, done=(5, 3, 1), state='running', **service):
        """``events``: (hours ago, event, more fields). ``done``: hours ago."""
        tasks = [task(f'D{n}', 'P1', 'x') for n in range(len(done))] + [task(f'N{n}', 'P1', 'x') for n in range(4)]
        write(self.root / 'state' / 'plan' / 'current.json', {'tasks': tasks})
        for n, ago in enumerate(done):
            write(self.root / 'state' / 'tasks' / f'D{n}.json', {'status': 'DONE', 'done_at': iso(NOW - ago * HOUR)})
        write(self.root / 'state' / 'service.json', service)
        write(self.root / 'state' / 'heartbeat.json', {'epoch': NOW - beat})
        write(self.root / 'logs' / 'events.jsonl', ''.join(json.dumps(
            {'ts': iso(NOW - ago * HOUR), 'event': ev, 'pid': 1, **more}) + '\n' for ago, ev, more in events))
        found = {re.match('ETA[^(]*', self.model(engine_state=lambda i: state, times=times)['summary']['eta'])[0].strip()
                 for times in (True, False)}
        self.assertEqual(len(found), 1, 'the screen and the report say the same')
        return found.pop()

    def test_eight_stopped_hours_change_nothing(self):
        self.assertEqual(self.eta((6, 'start', {})), 'ETA ~8 hours remaining')
        self.assertEqual(self.eta((14, 'start', {}), (12, 'stopped', {}), (4, 'start', {'pid': 2}), done=(13, 3, 1)),
                         'ETA ~8 hours remaining')

    def test_two_hours_of_a_limit_do(self):
        wait = {'agent': 'codex', 'task': 'N0', 'data': {'next_attempt': iso(NOW - 2 * HOUR)}}
        self.assertEqual(self.eta((8, 'start', {}), (4, 'service_wait', wait), (2, 'step_start', {'task': 'N0'}),
                                  done=(7, 5, 1)), 'ETA ~11 hours remaining')

    def test_a_crash_or_a_power_off(self):
        self.assertEqual(self.eta((14, 'start', {}), (12, 'step_start', {'task': 'N0'}), (5, 'start_refused', {'pid': 9}),
                                  (4, 'stale_lock', {'pid': 2}), (4, 'start', {'pid': 2}), done=(13, 3, 1)),
                         'ETA ~8 hours remaining')

    def test_the_engine_is_off_now(self):
        for last in ('stopped', 'status'):
            with self.subTest(last=last):
                self.assertEqual(self.eta((14, 'start', {}), (8, last, {}), beat=8 * HOUR, done=(13, 11, 9), state='stopped'),
                                 'ETA ~8 hours once the work continues')

    def test_computer_asleep_during_a_wait(self):
        """The wait ended 8 hours after the time given for it: only an engine that could not run is so late."""
        wait = {'agent': 'codex', 'task': 'N0', 'data': {'next_attempt': iso(NOW - 10 * HOUR)}}
        self.assertEqual(self.eta((14, 'start', {}), (11, 'service_wait', wait), (11, 'status', {}),
                                  (2, 'step_start', {'task': 'N0'}), done=(13, 12, 1)), 'ETA ~8 hours remaining')

    def test_a_long_step_is_work(self):
        self.assertEqual(self.eta((6, 'start', {}), (5.5, 'step_start', {'task': 'N0'}), (0.5, 'develop_done', {'task': 'N0'})),
                         'ETA ~8 hours remaining')

    def test_a_start_missing_from_the_log(self):
        self.assertEqual(self.eta((14, 'start', {}), (12, 'stopped', {}), done=(13, 3, 1), started=NOW - 4 * HOUR),
                         'ETA ~8 hours remaining')

    def test_the_last_24_hours_are_hours_of_work(self):
        stops = [(NOW - 20 * HOUR, NOW - 12 * HOUR)]
        done = [NOW - 30 * HOUR, NOW - 10 * HOUR, NOW - 50 * HOUR]
        self.assertEqual(pr.eta_seconds(done, 4, NOW, NOW - 90 * HOUR, stops=stops), 48 * HOUR)

    def test_the_log_is_read_only_as_far_as_needed(self):
        write(self.root / 'logs' / 'archive' / 'events-1.jsonl', json.dumps({'ts': iso(NOW - 90 * HOUR), 'event': 'start'}))
        rows = [(40, 'start'), (39, 'stopped'), (30, 'start')]
        write(self.root / 'logs' / 'events.jsonl', 'junk\n' + ''.join(
            json.dumps({'ts': iso(NOW - ago * HOUR), 'event': ev}) + '\n' for ago, ev in rows))
        self.assertEqual(pr._Reader(self.root).stops(NOW, True, NOW, None), [(NOW - 39 * HOUR, NOW - 30 * HOUR)])


class Commands(MenuCase):
    def setUp(self):
        super().setUp()
        build(self.instance, now=self.clock.t)

    def tasks_shown(self, text):
        return Case.lines(text)

    def test_once_watch_and_menu_say_the_same(self):
        self.assertEqual(self.ork('progress'), 0)
        once = self.tasks_shown(self.text)
        self.assertEqual({x[0]: x[1] for x in once}, PRIORITY)
        self.out = io.StringIO()
        self.assertEqual(self.ork('progress', '--watch', sleep=lambda s: interrupt()), 0)
        self.assertEqual(self.tasks_shown(self.text), once)
        self.out = io.StringIO()
        self.assertEqual(self.session('p', '', '0'), 0)
        self.assertEqual(self.tasks_shown(self.text), once)
        self.assertNotIn('chatgpt', self.text)

    def test_titles_fit_the_window_also_once(self):
        self.out = Terminal()
        self.env.update(NO_COLOR='1', TERM='xterm')
        self.assertEqual(self.ork('progress', window_size=lambda: (70, 40)), 0)
        [line] = [x for x in self.text.splitlines() if x.startswith('  F03  ')]
        self.assertLessEqual(len(line), 70)
        self.assertRegex(line, r'\.\.\.: ')

    def test_status_leaves_out_a_limit_that_is_over(self):
        self.assertEqual(self.ork('status'), 0)
        self.assertIn('AI codex: subscription limit reached.', self.text)
        self.assertNotIn('chatgpt', self.text)


del MenuCase, SchedulerCase     # the tests of the other files are not run again here

if __name__ == '__main__':
    unittest.main()
