"""V10: options valid for one session, ``ork --resume`` after a normal stop, a crash, a computer turned off."""
import json
import os
import unittest
from unittest.mock import patch

from test_v04_menu import MenuCase  # noqa: I001  (sets up the test environment first)
from orchestrator.core import history
from orchestrator.core.config import SESSION_ENV, load_config
from orchestrator.ui import commands, home

BOOT = 1_799_000_000.0


class Case(MenuCase):
    def setUp(self):
        super().setUp()
        self.make_default(self.instance)

    def make_default(self, instance):
        path = self.system().settings
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'default_instance': str(instance)}), encoding='utf-8')
        self.assertEqual(home.default_instance(path), instance)

    def system(self, **over):
        over.setdefault('boot', BOOT)
        return super().system(**over)

    def project(self):
        return json.loads((self.instance / 'project.json').read_text(encoding='utf-8'))

    def last(self, instance=None):
        return history.last_session(instance or self.instance)

    def start(self, *args, **over):
        self.assertEqual(self.ork('start', *args, **over), 0, self.text)
        return self.last()['id']

    def end_normally(self):
        """The engine ended by itself, and the process that looks after it closed the session."""
        from orchestrator.ui import sessions
        self.write_state('service.json', {'status': 'STOPPED', 'plan': {'rev': 1, 'sha': 'x'}})
        sessions.finish_current(self.system(), self.instance)
        self.clock.t += 3600

    def crash(self):
        (self.instance / 'RUNNING.lock').write_text('{}', encoding='utf-8')
        self.write_state('service.json', {'status': 'RUNNING', 'plan': {'rev': 1, 'sha': 'x'}})
        self.clock.t += 3600

    def engine_settings(self):
        """The settings read by the engine launched last, with its environment."""
        with patch.dict(os.environ, {SESSION_ENV: self.popen_calls[-1][1]['env'][SESSION_ENV]}):
            return load_config(self.instance).data


class OnlyThisSession(Case):
    def test_options_reach_the_engine_and_not_the_project(self):
        before = (self.instance / 'project.json').read_bytes()
        self.start('--autonomy', 'supervised', '--coders', '3', '--no-log-window')
        self.assertEqual((self.instance / 'project.json').read_bytes(), before)
        data = self.engine_settings()
        self.assertEqual((data['autonomy'], data['workers']['development']), ('supervised', 3))
        self.assertGreaterEqual(data['agents'][data['roles']['author']]['max_sessions'], 3)
        self.assertEqual(self.window_calls, [])
        self.assertIn('Only for this work session', self.text)
        self.assertNotEqual(load_config(self.instance).data['workers']['development'], 3)   # any other program
        self.end_normally()
        self.start()
        self.assertNotEqual(self.engine_settings()['workers']['development'], 3)

    def test_damaged_session_file_leaves_the_project_settings(self):
        self.start('--coders', '3')
        sid = self.popen_calls[-1][1]['env'][SESSION_ENV]
        for text in ('{', '[]', '{"session": []}', json.dumps({'session': sid, 'options': {'authors': 'x'}}),
                     json.dumps({'session': 'another', 'options': {'authors': 3}})):
            with self.subTest(text=text):
                (self.instance / 'state' / 'session.json').write_text(text, encoding='utf-8')
                self.assertEqual(self.engine_settings()['workers'], load_config(self.instance).data['workers'])

    def test_wrong_number_starts_nothing(self):
        for number in ('0', '4'):
            self.assertEqual(self.ork('start', '--coders', number), 2)
        self.assertEqual(self.popen_calls, [])
        self.assertIsNone(self.last())

    def test_a_setting_changed_meanwhile_replaces_the_option(self):
        self.start('--autonomy', 'supervised', '--coders', '2')
        self.engine_running()
        self.assertEqual(self.ork('settings', '--autonomy', 'autonomous'), 0, self.text)
        data = self.engine_settings()
        self.assertEqual((data['autonomy'], data['workers']['development']), ('autonomous', 2))

    def test_choosing_the_project_value_again_reaches_the_engine(self):
        self.assertEqual(self.ork('settings', '--autonomy', 'balanced'), 0, self.text)
        self.start('--autonomy', 'supervised')
        self.engine_running()
        before = (self.instance / 'project.json').read_bytes()
        self.assertEqual(self.ork('settings', '--autonomy', 'balanced'), 0, self.text)
        self.assertEqual(self.engine_settings()['autonomy'], 'balanced')
        after = (self.instance / 'project.json').read_bytes()
        self.assertNotEqual(after, before)              # so the engine reads the settings again
        self.assertEqual(json.loads(after), json.loads(before))


class Resume(Case):
    def test_after_a_normal_stop(self):
        plan = self.example_plan()
        self.install_plan(plan)
        first = self.start('--autonomy', 'supervised', '--coders', '2', '--no-log-window')
        task = plan['tasks'][0]['id']
        self.write_state(f'tasks/{task}.json', {'status': 'DONE'})
        self.write_questions({'id': 'Q-004', 'status': 'open', 'problem': 'Go?', 'recipient': 'human'})
        self.end_normally()
        self.assertEqual(self.orch_default('--resume'), 0, self.text)
        text = self.text
        self.assertLess(text.index('Last session'), text.index('Starting') if 'Starting' in text else len(text))
        self.assertIn('ended normally', text)
        self.assertIn(f'Tasks finished in it: 1 ({task})', text)
        self.assertIn('Questions waiting for you: 1 (Q-004)', text)
        self.assertIn('Approvals waiting for you:', text)
        self.assertIn('Options of the last session used again', text)
        self.assertEqual(len(self.popen_calls), 2)
        self.assertEqual(self.window_calls, [])
        self.assertNotEqual(self.last()['id'], first)
        self.assertEqual(self.last()['options'], {'autonomy': 'supervised', 'authors': 2, 'log_window': False})
        self.assertEqual(self.engine_settings()['autonomy'], 'supervised')

    def test_resume_twice_keeps_the_options(self):
        self.start('--coders', '3')
        for _ in range(2):
            self.end_normally()
            self.assertEqual(self.orch_default('start', '--resume'), 0, self.text)
        self.assertEqual(self.engine_settings()['workers']['development'], 3)

    def test_explicit_options_win_and_it_is_said(self):
        self.start('--autonomy', 'supervised', '--coders', '2', '--no-log-window')
        self.end_normally()
        self.assertEqual(self.orch_default('--resume', '--coders', '1', '--log-window'), 0, self.text)
        self.assertIn('authors at the same time: 1, as you asked now, instead of 2 of the last session', self.text)
        self.assertIn('activity window: open, as you asked now', self.text)
        self.assertEqual(self.last()['options'], {'autonomy': 'supervised', 'authors': 1, 'log_window': True})
        self.assertEqual(len(self.window_calls), 1)

    def test_options_before_the_word(self):
        self.start('--autonomy', 'supervised')
        self.end_normally()
        self.assertEqual(self.orch_default('--autonomy', 'autonomous', '--resume'), 0, self.text)
        self.assertEqual(self.engine_settings()['autonomy'], 'autonomous')

    def test_after_a_crash(self):
        first = self.start('--coders', '2')
        self.crash()
        self.assertEqual(self.orch_default('--resume'), 0, self.text)
        self.assertIn('did not end normally', self.text)
        self.assertIn('The saved work is kept', self.text)
        # The recovery is the one of the engine: the mark of the crash is left to it.
        self.assertTrue((self.instance / 'RUNNING.lock').exists())
        self.assertEqual(self.popen_calls[-1][0][-1], 'supervise')
        self.assertEqual(self.engine_settings()['workers']['development'], 2)
        [old, _] = history.query(self.instance).sessions
        self.assertEqual((old['id'], old['outcome']), (first, 'crash'))

    def test_after_the_computer_was_turned_off(self):
        self.start('--coders', '2')
        self.crash()
        self.assertEqual(self.orch_default('--resume', boot=BOOT + 5000), 0, self.text)
        self.assertIn('the computer was turned off or restarted', self.text)
        self.assertEqual(len(self.popen_calls), 2)

    def test_a_plain_start_after_a_crash_says_it(self):
        self.start()
        self.crash()
        self.start()
        self.assertIn('The last session did not end normally', self.text)

    def test_an_engine_already_running_is_not_started_again(self):
        self.start('--coders', '2')
        self.engine_running()
        self.window_calls.clear()
        self.assertEqual(self.orch_default('--resume', '--coders', '3'), 0, self.text)
        self.assertIn('already running. No second copy was started', self.text)
        self.assertIn('Tasks in progress', self.text)
        self.assertIn('The options you gave were not applied', self.text)
        self.assertEqual((len(self.popen_calls), len(self.window_calls)), (1, 1))
        self.assertTrue(self.last()['open'])

    def test_paused_work_continues(self):
        self.start()
        self.end_normally()
        self.write_state('service.json', {'status': 'STOPPED', 'paused': True, 'plan': {'rev': 1, 'sha': 'x'}})
        self.assertEqual(self.orch_default('--resume'), 0, self.text)
        self.assertEqual([r['cmd'] for r in self.inbox()], ['resume'])
        self.assertIn('Work was paused: it continues now', self.text)

    def test_a_pause_not_read_yet_continues_too(self):
        self.start()
        self.end_normally()
        self.assertEqual(self.ork('pause'), 0, self.text)
        self.assertEqual(self.orch_default('--resume'), 0, self.text)
        self.assertEqual([r['cmd'] for r in self.inbox()], ['pause', 'resume'])

    def test_a_plain_start_leaves_the_pause(self):
        self.start()
        self.end_normally()
        self.write_state('service.json', {'status': 'STOPPED', 'paused': True, 'plan': {'rev': 1, 'sha': 'x'}})
        self.start()
        self.assertFalse((self.instance / 'control' / 'inbox').exists())

    def test_without_sessions(self):
        for words in (('--resume',), ('start', '--resume')):
            with self.subTest(words=words):
                self.assertEqual(self.orch_default(*words), 1)
                self.assertIn('There is no earlier work session', self.text)
                self.assertIn('ork start', self.text)
                self.assertIn('ork new-project', self.text)
        self.assertEqual(self.popen_calls, [])

    def test_the_project_of_the_last_session_not_the_default_one(self):
        self.start('--coders', '2')
        self.end_normally()
        other = self.root / 'other'
        other.mkdir()
        (other / 'project.json').write_bytes((self.instance / 'project.json').read_bytes())
        self.make_default(other)
        self.assertEqual(self.orch_default('--resume'), 0, self.text)
        self.assertIn('which is not your default project', self.text)
        self.assertIn(str(self.instance), self.popen_calls[-1][0])
        self.assertEqual(home.default_instance(self.system().settings), other)

    def test_a_setting_changed_after_the_session_is_not_undone(self):
        self.start('--coders', '2', '--autonomy', 'supervised')
        self.end_normally()
        self.assertEqual(self.ork('settings', '--coders', '3'), 0, self.text)
        self.assertEqual(self.orch_default('--resume'), 0, self.text)
        self.assertIn('the project setting is used, because you changed it', self.text)
        data = self.engine_settings()
        self.assertEqual((data['workers']['development'], data['autonomy']), (3, 'supervised'))

    def test_lost_options_are_never_guessed(self):
        self.start('--coders', '2')
        self.end_normally()
        self.start('--coders', '3', '--autonomy', 'supervised')
        path = self.instance / 'history.jsonl'
        path.write_bytes(path.read_bytes()[:-3])
        self.assertEqual(self.orch_default('--resume'), 1)
        self.assertIn('The options of the last session are not known', self.text)
        self.assertEqual(len(self.popen_calls), 2)
        self.assertEqual(self.orch_default('--resume', '--coders', '1', '--autonomy', 'balanced'), 0, self.text)
        self.assertEqual(self.engine_settings()['workers']['development'], 1)

    def test_truncated_tail_does_not_stop_it(self):
        self.start('--coders', '2')
        self.end_normally()
        with open(self.instance / 'history.jsonl', 'ab') as f:
            f.write(b'{"v": 1, "ts": "2027-')
        self.assertEqual(self.orch_default('--resume'), 0, self.text)
        self.assertEqual(self.engine_settings()['workers']['development'], 2)


class ApprovalsCounted(Case):
    """The approvals in the summaries follow the level of the session, not only the one of the project."""

    def prepare(self, level):
        plan = self.example_plan()
        plan['tasks'] = plan['tasks'][:1]
        plan['tasks'][0].pop('approval_required', None)     # as ``ork task add`` writes it
        self.install_plan(plan)
        self.assertEqual(self.ork('settings', '--autonomy', level), 0, self.text)
        self.assertEqual(self.project()['autonomy'], level)

    def resume(self, *args):
        self.out.seek(0)
        self.out.truncate()
        self.assertEqual(self.orch_default('--resume', *args), 0, self.text)
        [line] = [x for x in self.text.splitlines() if 'Approvals waiting for you:' in x]
        return line.split('Approvals waiting for you: ')[1].split('.')[0]

    def stop(self):
        from orchestrator.ui import sessions
        service = json.loads((self.instance / 'state' / 'service.json').read_text(encoding='utf-8'))
        self.write_state('service.json', {**service, 'status': 'STOPPED'})
        sessions.finish_current(self.system(), self.instance)
        self.clock.t += 3600
        self.assertFalse(self.last()['open'])
        return self.last()['summary']['approvals']

    def test_session_that_asks_more_than_the_project(self):
        self.prepare('balanced')
        self.start('--autonomy', 'supervised')
        self.assertEqual(self.stop(), 1)
        self.assertEqual(self.resume(), '1')
        self.assertEqual(self.engine_settings()['autonomy'], 'supervised')

    def test_session_that_asks_less_than_the_project(self):
        self.prepare('supervised')
        self.start('--autonomy', 'autonomous')
        self.assertEqual(self.stop(), 0)
        self.assertEqual(self.resume(), 'none')

    def test_session_without_options_uses_the_project(self):
        self.prepare('supervised')
        self.start()
        self.assertEqual(self.stop(), 1)
        self.assertEqual(self.resume(), '1')

    def test_the_level_given_now_wins(self):
        self.prepare('balanced')
        self.start('--autonomy', 'supervised')
        self.stop()
        self.assertEqual(self.resume('--autonomy', 'autonomous'), 'none')
        self.assertEqual(self.stop(), 0)
        self.assertEqual(self.resume('--autonomy', 'supervised'), '1')

    def test_a_level_changed_after_the_session_wins(self):
        self.prepare('balanced')
        self.start('--autonomy', 'supervised')
        self.stop()
        self.assertEqual(self.ork('settings', '--autonomy', 'autonomous'), 0, self.text)
        self.assertEqual(self.resume(), 'none')

    def test_after_a_crash(self):
        self.prepare('balanced')
        self.start('--autonomy', 'supervised')
        (self.instance / 'RUNNING.lock').write_text('{}', encoding='utf-8')
        self.clock.t += 3600
        self.assertEqual(self.resume(), '1')
        self.assertIn('did not end normally', self.text)

    def test_with_the_engine_running(self):
        self.prepare('balanced')
        self.start('--autonomy', 'supervised')
        self.engine_running()
        self.assertEqual(self.resume('--autonomy', 'autonomous'), '1')      # the option is not applied


class AroundTheEngine(Case):
    """``orchestrator supervise`` closes the session, also when nobody waits for the end."""

    def supervise(self, result=0, sid=None, **patches):
        from orchestrator import cli
        ctx = self.system()
        seen = []

        def engine(*a):
            seen.append(os.environ.get(SESSION_ENV))
            if isinstance(result, BaseException):
                raise result
            return result
        with patch('orchestrator.supervisor.supervise', engine), patch('orchestrator.ui.commands.System', lambda: ctx), \
                patch.dict(os.environ, {SESSION_ENV: sid} if sid else {}):
            if not sid:
                os.environ.pop(SESSION_ENV, None)
            try:
                cli.main(['--instance', str(self.instance), 'supervise'])
            except RuntimeError:
                pass
        return seen

    def test_the_session_of_ork_start_is_closed(self):
        sid = self.start('--coders', '2')
        self.assertEqual(self.supervise(sid=sid), [sid])
        self.assertEqual((self.last()['id'], self.last()['outcome']), (sid, 'stopped'))
        self.assertFalse((self.instance / 'state' / 'session.json').exists())

    def test_an_error_is_recorded(self):
        for result in (3, RuntimeError('x')):
            sid = self.start()
            self.supervise(result, sid=sid)
            self.assertEqual((self.last()['id'], self.last()['outcome']), (sid, 'error'))
            self.clock.t += 60

    def test_started_by_hand_it_is_a_session_too(self):
        [sid] = self.supervise()
        self.assertEqual((self.last()['id'], self.last()['open']), (sid, False))


class Words(unittest.TestCase):
    def test_only_the_option_without_a_command_means_start(self):
        for argv, expected in ((['--resume'], ['start', '--resume']), (['answer', 'Q-1', '--resume'], None),
                               (['--instance', 'x', '--resume'], ['start', '--instance', 'x', '--resume']),
                               (['start', '--resume'], None), (['resume'], None), ([], None)):
            self.assertEqual(commands.with_command(argv), expected or argv)


if __name__ == '__main__':
    unittest.main()
