"""M05 (D23): the actions of the menu on one project. Same options and same requests as the command line, the project
named in every confirmation, one line in the activity log, and no old choice applied after another window was faster.
Fake clock and streams, temporary projects, no real engine process."""
import argparse
import io
import json
import shutil
import unittest
from datetime import timezone
from unittest.mock import patch

import test_v04_menu as menus  # noqa: I001  (sets up the test environment first; a module: its tests do not run again)
from helpers import Env
from orchestrator import cli
from orchestrator.core import history
from orchestrator.core.util import ProcessLock, read_json, write_json
from orchestrator.ui import commands, menu, menu_actions as ma

QUESTION = {'id': 'Q-007', 'status': 'open', 'problem': 'Which colour?', 'recipient': 'human',
            'alternatives': ['Blue', 'Green']}


class ActionsCase(menus.MenuCase):
    def setUp(self):
        super().setUp()
        self.write_state('service.json', {'project_name': 'Demo'})

    def example_plan(self):
        return {**super().example_plan(), 'priorities': ['P1', 'P2', 'P3']}

    def install_plan(self, plan, rev=3):
        super().install_plan(plan, rev)
        write_json(self.instance / 'plan.json', plan)

    def actions(self, *keys, instance=None, **over):
        return ma.Actions(self.system(stdin=menus.Keys(*keys), **over), instance or self.instance)

    def requests(self):
        return [(r['cmd'], r['args']) for r in self.inbox()]

    def activity(self):
        path = self.instance / 'logs' / 'activity.log'
        return path.read_text(encoding='utf-8').splitlines() if path.is_file() else []

    def history(self, kind):
        return [e['data'] for e in history.read_entries(self.instance)[0] if e['kind'] == kind]

    def changed(self, words, call, *args, **kw):
        with self.assertRaises(ma.Changed) as caught:
            call(*args, **kw)
        for word in ('Project "Demo"', *words):
            self.assertIn(word, str(caught.exception))

    def with_approval(self):
        plan = self.example_plan()
        plan['tasks'][0]['approval_required'] = [{'id': 'OK-START', 'role': 'operator', 'stage': 'start'}]
        self.install_plan(plan)


class EveryAction(ActionsCase):
    """Each listed action: confirmation with the project, the request of the command line, the activity log."""

    def check(self, key, words, command, prepare=None, logged=None):
        """Returns the requests. ``command``: the same thing typed in the command line, in the same project."""
        if prepare:
            prepare()
        start = shutil.copytree(self.instance, self.root / f'copy-{key}')
        self.assertEqual(self.ork(*command), 0, self.text)
        expected = self.requests()
        shutil.rmtree(self.instance)
        shutil.copytree(start, self.instance)
        self.assertEqual(self.actions('y').run(key, words), 0, self.text)
        self.assertEqual(self.requests(), expected)
        [prompt] = [x for x in self.text.splitlines() if 'Type y for yes' in x]
        self.assertTrue(prompt.startswith('Project "Demo": '), prompt)
        [line] = [x for x in self.activity() if 'Operator command, from the menu. Project "Demo": ' in x]
        self.assertTrue(line.endswith(logged or ' '.join([*command])), line)
        return expected

    def test_answer(self):
        [(cmd, args)] = self.check('answer', ['q7', '2'], ['answer', 'Q-007', '2'],
                                   lambda: self.write_questions(QUESTION), 'answer Q-007')
        self.assertEqual((cmd, args['text']), ('answer', 'Green'))
        self.assertIn('send this answer to Q-007: "Green"?', self.text)
        self.assertEqual(len(self.history('answer')), 1)

    def test_answer_from_a_file(self):
        path = self.root / 'answer.txt'
        path.write_text('In my words', encoding='utf-8')
        [(_, args)] = self.check('answer', ['Q-007', '--file', path], ['answer', 'Q-007', '--file', str(path)],
                                 lambda: self.write_questions(QUESTION), 'answer Q-007')
        self.assertEqual(args['text'], 'In my words')

    def test_answer_that_begins_with_a_dash(self):
        self.write_questions(QUESTION)
        self.assertEqual(self.actions('y').run('answer', ['--', 'Q-007', '-no']), 0)
        self.assertEqual(self.requests()[0][1]['text'], '-no')

    def test_approve(self):
        [(cmd, args)] = self.check('approve', ['A1', '--note', 'seen'], ['approve', 'A1', '--note', 'seen'],
                                   self.with_approval, 'approve OK-START --task A1 --stage start')
        self.assertEqual((cmd, args['note']), ('approve', 'seen'))
        self.assertIn('permission to start the work on this task (task A1)?', self.text)

    def test_pause(self):
        self.assertEqual(self.check('pause', [], ['pause']), [('pause', {})])

    def test_resume(self):
        self.assertEqual(self.check('resume', [], ['resume']), [('resume', {})])

    def test_new_task_with_options(self):
        words = ['--title', 'Report', '--description', 'Print it', '--criteria', 'It prints', '--paths', 'src/',
                 '--priority', 'P1']
        [(cmd, args)] = self.check('new-task', words, ['task', 'add', *words],
                                   lambda: self.install_plan(self.example_plan()), 'task add --title Report')
        self.assertEqual((cmd, args['plan']['tasks'][-1]['title']), ('plan-apply', 'Report'))
        self.assertEqual(len(self.history('task_added')), 1)

    def test_stop(self):
        for words in ([], ['--now']):
            with self.subTest(words=words):
                lock = ProcessLock(self.instance / 'instance.lock')
                self.assertTrue(lock.try_acquire())
                self.addCleanup(lock.release)
                self.clock.hooks[:] = [lock.release]
                self.assertEqual(self.actions('y').run('stop', words), 0)
                self.assertEqual(self.requests()[-1], ('stop', {'now': bool(words)}))
                self.assertIn('Project "Demo": stop', self.text)
                self.assertTrue(self.activity()[-1].endswith(' '.join(['Project "Demo": stop', *words])))
        self.changed(['not running'], self.actions('y').run, 'stop')

    def test_priority_as_the_advanced_command(self):
        self.install_plan(self.example_plan())
        copy = shutil.copytree(self.instance, self.root / 'copy')
        ctx = self.system()
        with patch('orchestrator.ui.commands.System', lambda: ctx), patch('sys.stdout', io.StringIO()):
            self.assertEqual(cli.main(['--instance', str(self.instance), 'task', 'priority', 'A1', 'P3', '--reason',
                                       'later']), 0)
        [(cmd, expected)] = self.requests()
        shutil.rmtree(self.instance)
        shutil.copytree(copy, self.instance)
        self.assertEqual(self.actions('y').run('priority', ['a1', 'p3', '--reason', 'later']), 0)
        [(mine, args)] = self.requests()
        self.assertEqual(args.pop('expected_sha'), menu.installed_plan(self.instance)[2])
        self.assertEqual((mine, args), (cmd, expected))
        self.assertIn('Project "Demo": change the priority of the task A1', self.text)
        self.assertTrue(self.activity()[-1].endswith('Project "Demo": task priority A1 P3'))
        self.assertEqual(self.history('command'), [{'argv': ['priority-set', 'A1', 'P3']}])

    def test_settings(self):
        self.assertEqual(self.actions('y').run('settings', ['--autonomy', 'supervised', '--authors', '2']), 0)
        data = read_json(self.instance / 'project.json')
        self.assertEqual((data['autonomy'], data['workers']['development']), ('supervised', 2))
        self.assertIn('Project "Demo": change the settings: --autonomy supervised --authors 2?', self.text)
        self.assertTrue(self.activity()[-1].endswith('Project "Demo": settings --autonomy supervised --authors 2'))
        self.assertEqual(len(self.history('settings')), 1)

    def test_settings_without_options_only_shows_them(self):
        self.assertEqual(self.actions().run('settings'), 0)
        self.assertIn("Orkestrator's files for this project:", self.text)
        self.assertEqual(self.activity(), [])

    def test_replacing_several_checks_is_asked_once_with_the_project(self):
        data = read_json(self.instance / 'project.json')
        data['validation'] = {'steps': [{'name': 'a', 'command': ['a']}, {'name': 'b', 'command': ['b']}]}
        write_json(self.instance / 'project.json', data)
        self.assertEqual(self.actions('y').run('settings', ['--validation', 'python -m pytest']), 0)
        [prompt] = [x for x in self.text.splitlines() if 'Type y for yes' in x]
        self.assertIn('Project "Demo"', prompt)
        self.assertIn('takes the place of the 2 automatic checks', prompt)
        self.assertEqual(len(read_json(self.instance / 'project.json')['validation']['steps']), 1)

    def test_a_secret_is_not_written_in_the_activity_log(self):
        self.actions('y').run('settings', ['--validation', 'check --password hunter22'])
        self.assertNotIn('hunter22', '\n'.join(self.activity()))

    def test_a_command_that_cannot_be_applied_is_logged_as_such(self):
        with self.assertRaises(commands.Stop):
            self.actions('y').run('settings', ['--author', 'nobody'])
        self.assertIn('Operator command not applied, from the menu. Project "Demo": settings', self.activity()[-1])


class Options(ActionsCase):
    def test_the_options_are_those_of_the_command_line(self):
        for key, option in (('answer', '--file'), ('approve', '--note'), ('stop', '--now'), ('stop', '--wait'),
                            ('new-task', '--criteria'), ('priority', '--reason'), ('settings', '--second-review')):
            self.assertIn(option, self.actions().help(key))
        self.assertEqual(self.actions().run('stop', ['--help']), 0)
        self.assertIn('ork stop --now', self.text)

    def test_no_other_project_can_be_given(self):
        for words in (['--all'], ['--project', 'other'], ['--instance', str(self.root)]):
            with self.assertRaisesRegex(commands.Stop, 'only on this project'):
                self.actions('y').run('stop', words)

    def test_a_wrong_option_is_a_message(self):
        with self.assertRaisesRegex(commands.Stop, 'cannot be used: .*--what'):
            self.actions('y').run('pause', ['--what'])

    def test_no_and_custom_confirmation(self):
        asked = []
        self.assertEqual(self.actions('n').run('pause'), 0)
        self.assertEqual(self.actions().run('pause', confirm=lambda text: asked.append(text)), 0)
        self.assertEqual((self.requests(), self.activity()), ([], []))
        self.assertTrue(asked[0].startswith('Project "Demo": pause'))

    def test_the_project_never_changes(self):
        other = shutil.copytree(self.instance, self.root / 'other')
        self.env['ORCH_INSTANCE'] = str(other)
        actions = self.actions('y', cwd=other)
        actions.run('pause')
        self.assertEqual(self.requests(), [('pause', {})])
        self.assertFalse((other / 'control').exists())
        self.instance.rename(self.root / 'moved')
        with self.assertRaisesRegex(commands.Stop, 'No project was found'):
            actions.run('resume')
        self.assertFalse(self.instance.exists())


class TwoMenus(ActionsCase):
    """What another window did meanwhile is reported, and the old choice is not applied."""

    def test_two_answers_to_the_same_question(self):
        self.write_questions(QUESTION)
        first, second = self.actions(), self.actions()
        blue, green = first.prepare('answer', ['Q-007', '1']), second.prepare('answer', ['Q-007', '2'])
        self.assertEqual(first.apply(blue), 0)
        self.changed(['already sent: "Blue"', 'was not sent'], second.apply, green)
        self.changed(['already sent: "Blue"'], second.prepare, 'answer', ['Q-007', '2'])
        self.assertEqual([args['text'] for _, args in self.requests()], ['Blue'])
        self.assertEqual(len(self.activity()), 1)

    def test_both_at_the_same_moment(self):
        # The second one arrives while the first one is between its check and the end of its request.
        self.write_questions(QUESTION)
        self.engine_running()
        first, second = self.actions(), self.actions()
        blue, green = first.prepare('answer', ['Q-007', '1']), second.prepare('answer', ['Q-007', '2'])
        real, seen = cli.post, []

        def post(*args):
            if not seen:
                seen.append(1)
                self.clock.hooks[:] = [send]       # the second one is waiting: only now the first one is saved
                self.changed(['already sent: "Blue"'], second.apply, green)
            return 'the request of the first menu'

        def send():
            self.clock.hooks.clear()
            real(self.instance, 'answer', 'human', {'question': 'Q-007', 'text': 'Blue'})
        with patch('orchestrator.cli.post', post):
            first.apply(blue)
        self.assertTrue(seen)
        self.assertEqual([args['text'] for _, args in self.requests()], ['Blue'])

    def test_a_window_that_does_not_end_is_not_waited_for_ever(self):
        self.write_questions(QUESTION)
        lock = ProcessLock(self.instance / 'state' / ma.LOCK)
        self.assertTrue(lock.try_acquire())
        self.addCleanup(lock.release)
        with self.assertRaisesRegex(commands.Stop, 'another window is still changing it'):
            self.actions('y').run('answer', ['Q-007', '1'])
        self.assertEqual(self.requests(), [])

    def test_question_already_answered_or_different(self):
        self.write_questions(QUESTION)
        actions = self.actions()
        choice = actions.prepare('answer', ['Q-007', '1'], shown=QUESTION)
        self.write_questions({**QUESTION, 'alternatives': ['Green', 'Blue']})
        self.changed(['not the one you were reading'], actions.apply, choice)
        self.changed(['not the one you were reading'], actions.prepare, 'answer', ['Q-007', '1'], shown=QUESTION)
        self.write_questions({**QUESTION, 'status': 'answered', 'answer': 'Red', 'answered_by': 'anna'})
        self.changed(['already answered by anna: "Red"'], actions.apply, choice)
        self.write_questions({**QUESTION, 'status': 'withdrawn'})
        self.changed(['is closed'], actions.apply, choice)
        self.assertEqual((self.requests(), self.activity()), ([], []))

    def test_approval(self):
        self.with_approval()
        first, second = self.actions(), self.actions()
        [shown] = menu.pending_approvals(self.instance)
        one, two = (x.prepare('approve', ['A1'], shown=shown) for x in (first, second))
        self.assertEqual(first.apply(one), 0)
        self.changed(['already sent'], second.apply, two)
        self.assertEqual(len(self.requests()), 1)

    def test_approval_of_an_earlier_plan(self):
        self.with_approval()
        [shown] = menu.pending_approvals(self.instance)
        actions = self.actions()
        choice = actions.prepare('approve', ['A1'], shown=shown)
        self.install_plan(read_json(self.instance / 'state' / 'plan' / 'current.json'), rev=4)
        self.changed(['approval changed'], actions.apply, choice)
        self.changed(['approval changed'], actions.prepare, 'approve', ['A1'], shown=shown)
        self.assertEqual(self.requests(), [])

    def test_priority(self):
        plan = self.example_plan()
        self.install_plan(plan)
        shown = ma.task_shown(self.instance, 'A1')
        actions = self.actions()
        choice = actions.prepare('priority', ['A1', 'P3'], shown=shown)
        plan['tasks'][0]['priority'] = 'P2'
        self.install_plan(plan, rev=4)
        self.changed(['Now its priority is P2'], actions.apply, choice)
        self.changed(['Now its priority is P2'], actions.prepare, 'priority', ['A1', 'P3'], shown=shown)
        self.changed(['already P2'], actions.prepare, 'priority', ['A1', 'P2'])
        self.write_state('tasks/A1.json', {'id': 'A1', 'status': 'DONE'})
        self.changed(['already finished'], actions.apply, choice)
        self.assertEqual(self.requests(), [])

    def test_priority_after_another_request(self):
        self.install_plan(self.example_plan())
        first, second = self.actions(), self.actions()
        one, two = first.prepare('priority', ['A1', 'P3']), second.prepare('priority', ['A1', 'P2'])
        first.apply(one)
        self.changed(['earlier change to the plan'], second.apply, two)
        self.assertEqual(len(self.requests()), 1)

    def test_priority_names_the_approvals_that_are_lost(self):
        self.with_approval()
        key = json.dumps([3, 'A1', 'OK-START', 'start'], separators=(',', ':'))
        self.write_state('approvals.json', {key: {'by': 'human'}})
        prompt = self.actions().prepare('priority', ['A1', 'P3']).prompt
        self.assertIn('You will be asked again for: Approval OK-START for task A1.', prompt)

    def test_settings(self):
        first, second = self.actions(), self.actions()
        one = first.prepare('settings', ['--authors', '2'])
        two = second.prepare('settings', ['--authors', '3'])
        self.assertEqual(first.apply(one), 0)
        self.changed(['settings were changed'], second.apply, two)
        self.assertEqual(read_json(self.instance / 'project.json')['workers']['development'], 2)

    def test_new_tasks_before_the_first_start(self):
        # The plan is only a file here: the second window must not write over the task of the first one.
        write_json(self.instance / 'plan.json', self.example_plan())
        words = ['--description', 'Print it', '--criteria', 'It prints', '--title']

        def other():
            self.assertEqual(self.actions('y').run('new-task', [*words, 'First']), 0)
        keys = ['Second', 'Do it', 'Done', '', '', '1', self.key(other, 'y')]
        self.changed(['your task was not added'], self.actions(*keys).run, 'new-task')
        self.assertEqual([t['title'] for t in read_json(self.instance / 'plan.json')['tasks']][-1], 'First')
        self.assertEqual(len(self.activity()), 1)

    def test_new_task_step_by_step_names_the_project(self):
        self.install_plan(self.example_plan())
        self.assertEqual(self.actions('Second', 'Do it', 'Done', '', '', '1', 'y').run('new-task'), 0)
        self.assertIn('Project "Demo": Save this task?', self.text)
        self.assertEqual([cmd for cmd, _ in self.requests()], ['plan-apply'])
        self.assertTrue(self.activity()[-1].endswith('task add --title Second'))


class SeparateTaskCommands(ActionsCase):
    """D21 has its own task: here it is only used, when the command line has it."""

    def test_not_available(self):
        real = commands.parser

        def without():
            p = real()
            [sub] = [x for x in p._actions if isinstance(x, argparse._SubParsersAction)]
            [action] = [x for x in sub.choices['task']._actions if x.dest == 'action']
            action.choices = tuple(x for x in action.choices if x not in ma.SEPARATE)
            return p
        self.install_plan(self.example_plan())
        with patch.object(commands, 'parser', without):
            for key in ma.SEPARATE:
                self.assertFalse(ma.available(key))
                with self.assertRaisesRegex(commands.Stop, 'not available in this version'):
                    self.actions('y').run(key, ['A1'])
        self.assertEqual((self.requests(), self.activity()), ([], []))
        self.assertTrue(all(ma.available(a.key) for a in ma.ACTIONS if a.key not in ma.SEPARATE))

    def with_commands(self):
        real, calls = commands.parser, []

        def parser():
            p = real()
            [sub] = [x for x in p._actions if isinstance(x, argparse._SubParsersAction)]
            task = sub.choices['task']
            [action] = [x for x in task._actions if x.dest == 'action']
            action.choices = tuple(dict.fromkeys((*action.choices, *ma.SEPARATE)))
            if '--agent' not in task._option_string_actions:
                task.add_argument('--agent')
            return p
        for p in (patch.object(commands, 'parser', parser), patch.dict(
                commands.COMMANDS, task=lambda a, ctx: calls.append((a.action, a.task, a.agent, a.instance)) or 0)):
            p.start()
            self.addCleanup(p.stop)
        return calls

    def test_used_when_present(self):
        calls = self.with_commands()
        self.install_plan(self.example_plan())
        self.assertEqual(self.actions('y').run('kill', ['a1']), 0)
        self.assertEqual(self.actions('y').run('restart', ['A1', '--agent', 'codex']), 0)
        self.assertEqual(calls, [('kill', 'A1', None, str(self.instance)), ('restart', 'A1', 'codex', str(self.instance))])
        self.assertIn('Project "Demo": stop the task A1 immediately and start it again with codex?', self.text)
        self.assertTrue(self.activity()[-1].endswith('task restart A1 --agent codex'))

    def test_a_task_already_started_again_elsewhere(self):
        calls = self.with_commands()
        self.install_plan(self.example_plan())
        state = {'id': 'A1', 'status': 'DEVELOPING', 'step': 'develop', 'job': {'started': 1}}
        self.write_state('tasks/A1.json', state)
        actions = self.actions()
        choice = actions.prepare('restart', ['A1'], shown=ma.task_shown(self.instance, 'A1'))
        self.write_state('tasks/A1.json', {**state, 'job': {'started': 2}})
        self.changed(['its state is DEVELOPING'], actions.apply, choice)
        self.write_state('tasks/A1.json', {**state, 'status': 'DONE'})
        self.changed(['already finished'], actions.apply, choice)
        self.assertEqual(calls, [])


class WithTheEngine(Env):
    """The requests of the menu as the engine reads them."""

    def project(self, **over):
        data = super().project(**over)
        data['governance']['default_human'] = 'op'
        return data

    def actions(self, svc):
        ctx = commands.System(env={}, home_dir=self.root, stdin=menus.Keys(), stdout=io.StringIO(), stderr=io.StringIO(),
                              now=self.clock.now, sleep=lambda s: (self.clock.advance(s), svc.process_control()),
                              tz=timezone.utc, engine=self.root / 'engine')
        return ma.Actions(ctx, self.instance)

    def test_priority_and_answers(self):
        svc = self.service()
        one, two = self.actions(svc), self.actions(svc)
        self.assertEqual(one.run('priority', ['T1', 'P3'], confirm=lambda text: True), 0, one.ctx.stdout.getvalue())
        self.assertEqual(svc.plan['tasks'][0]['priority'], 'P3')
        q, _ = svc.questions.ask(task='T1', recipient='technical_lead', problem='Which colour?',
                                 choices=(('Blue', 'retry'), ('Green', 'retry')))
        qid = q['id']
        blue, green = one.prepare('answer', [qid, '1']), two.prepare('answer', [qid, '2'])
        self.assertEqual(one.apply(blue), 0, one.ctx.stdout.getvalue())
        with self.assertRaisesRegex(ma.Changed, 'already answered by op: "Blue"'):
            two.apply(green)
        self.assertEqual(svc.questions.get(qid)['answer'], 'Blue')
        processed = [read_json(p) for p in sorted((self.instance / 'control' / 'processed').glob('*.json'))]
        self.assertEqual([(p['request']['cmd'], p['result']['ok']) for p in processed],
                         [('priority-set', True), ('answer', True)])


if __name__ == '__main__':
    unittest.main()
