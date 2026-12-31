"""V10: ork settings, task add, approvals and approve without questions; help of every command."""
import json
import unittest

from test_v04_menu import Keys, MenuCase  # noqa: I001  (sets up the test environment first)
from orchestrator.core import history
from orchestrator.core.config import load_config
from orchestrator.ui import commands


class Settings(MenuCase):
    def setUp(self):
        super().setUp()
        self.path = self.instance / 'project.json'
        self.which_map = {'codex': '/bin/codex', 'claude': '/bin/claude'}

    def data(self):
        return load_config(self.instance).data

    def test_all_at_once(self):
        self.assertEqual(self.ork('settings', '--autonomy', 'supervised', '--coders', '3', '--coder', 'claude',
                                  '--reviewer', 'codex', '--validation', 'python -m pytest "my tests"', '--yes'), 0,
                         self.text)
        data = self.data()
        roles, agents = data['roles'], data['agents']
        self.assertEqual((data['autonomy'], data['workers']['development']), ('supervised', 3))
        self.assertEqual((agents[roles['author']]['command'][0], agents[roles['reviewer']]['command'][0]),
                         ('claude', 'codex'))
        self.assertGreaterEqual(agents[roles['author']]['max_sessions'], 3)
        self.assertEqual([s['command'] for s in data['validation']['steps']], [['python', '-m', 'pytest', 'my tests']])
        [entry] = history.read_entries(self.instance)[0]
        self.assertEqual(entry['kind'], 'settings')
        self.assertEqual(entry['data']['changes']['authors'][1], 3)
        self.assertEqual(self.ork('settings'), 0)
        self.assertIn('supervised', self.text)

    def test_what_cannot_work_changes_nothing(self):
        before = self.path.read_bytes()
        for args in (('--coders', '0'), ('--coders', '4'), ('--coder', 'nobody'), ('--validation', 'say "x'),
                     ('--validation', ' ')):
            with self.subTest(args=args):
                self.assertNotEqual(self.ork('settings', *args), 0)
                self.assertNotIn('Traceback', self.text)
                self.assertEqual(self.path.read_bytes(), before)

    def test_one_program_for_both_makes_two_separate_assistants(self):
        # As in the wizard, when only one program is on the computer.
        self.assertEqual(self.ork('settings', '--coder', 'claude', '--reviewer', 'claude'), 0, self.text)
        data = self.data()
        author, reviewer = data['roles']['author'], data['roles']['reviewer']
        self.assertNotEqual(author, reviewer)
        self.assertEqual({data['agents'][n]['command'][0] for n in (author, reviewer)}, {'claude'})
        self.assertNotEqual(data['agents'][author]['command'], data['agents'][reviewer]['command'])

    def test_a_program_that_is_not_installed_is_not_chosen(self):
        self.which_map = {}
        before = self.path.read_bytes()
        reviewer = self.data()['roles']['reviewer']
        self.assertNotEqual(self.ork('settings', '--coder', reviewer), 0)
        self.assertIn('was not found on this computer', self.text)
        self.assertEqual(self.path.read_bytes(), before)

    def test_several_checks_are_replaced_only_after_a_yes(self):
        raw = json.loads(self.path.read_text(encoding='utf-8'))
        raw['validation']['steps'] = [{'name': n, 'command': ['make', n]} for n in ('lint', 'test')]
        self.path.write_text(json.dumps(raw), encoding='utf-8')
        before = self.path.read_bytes()
        self.assertEqual(self.ork('settings', '--validation', 'make all', stdin=Keys()), 1)
        self.assertIn('--yes', self.text)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.ork('settings', '--validation', 'make all', '--yes', stdin=Keys()), 0, self.text)
        self.assertEqual([s['command'] for s in self.data()['validation']['steps']], [['make', 'all']])

    def test_no_change_is_said(self):
        self.assertEqual(self.ork('settings', '--autonomy', 'balanced'), 0)
        self.assertEqual(self.ork('settings', '--autonomy', 'balanced'), 0)
        self.assertIn('Nothing was changed', self.text)


class TaskAdd(MenuCase):
    ARGS = ('task', 'add', '--title', 'Report', '--description', 'Print it', '--criteria', 'It prints')
    WHOLE = (*ARGS, '--whole-project')

    def setUp(self):
        super().setUp()
        self.plan = self.instance / 'plan.json'
        self.plan.write_text(json.dumps(self.example_plan()), encoding='utf-8')

    def test_added_and_recorded(self):
        self.assertEqual(self.ork(*self.ARGS, '--paths', 'src/', 'docs/', stdin=Keys()), 0, self.text)
        task = json.loads(self.plan.read_text(encoding='utf-8'))['tasks'][-1]
        self.assertEqual((task['title'], task['acceptance_criteria']), ('Report', ['It prints']))
        self.assertIn('src/', json.dumps(task))
        self.assertIn('docs/', json.dumps(task))
        [entry] = history.read_entries(self.instance)[0]
        self.assertEqual((entry['kind'], entry['data']['title']), ('task_added', 'Report'))

    def test_missing_or_wrong_options_save_nothing(self):
        before = self.plan.read_bytes()
        for args, text in ((self.ARGS[:4], '--description, --criteria'),
                           ((*self.WHOLE, '--priority', 'P9'), '--priority'),
                           ((*self.ARGS, '--paths', '../x'), '--paths'),
                           ((*self.WHOLE, '--branch', 'nowhere'), '--branch')):
            with self.subTest(args=args):
                self.assertNotEqual(self.ork(*args, stdin=Keys()), 0)
                self.assertIn(text, self.text)
                self.assertEqual(self.plan.read_bytes(), before)

    def test_approvals_that_would_be_lost_need_a_yes(self):
        plan = self.example_plan()
        plan['tasks'][0]['approval_required'] = [{'id': 'OK-START', 'role': 'operator', 'stage': 'start'}]
        self.install_plan(plan)
        given = json.dumps([3, 'A1', 'OK-START', 'start'], separators=(',', ':'))
        self.write_state('approvals.json', {given: {'by': 'human'}})
        self.assertEqual(self.ork(*self.WHOLE, stdin=Keys()), 1)
        self.assertIn('--yes', self.text)
        self.assertFalse((self.instance / 'control' / 'inbox').exists())
        self.assertEqual(self.ork(*self.WHOLE, '--yes', stdin=Keys()), 0, self.text)
        self.assertEqual([r['cmd'] for r in self.inbox()], ['plan-apply'])


class Approvals(MenuCase):
    def setUp(self):
        super().setUp()
        plan = self.example_plan()
        plan['tasks'][0]['approval_required'] = [{'id': 'OK-START', 'role': 'operator', 'stage': 'start'},
                                                 {'id': 'OK-MERGE', 'role': 'operator', 'stage': 'integrate'}]
        self.install_plan(plan)
        self.write_state('tasks/A1.json', {'status': 'READY', 'step': 'integrate'})

    def test_each_command_shown_gives_its_approval(self):
        self.assertEqual(self.ork('approvals'), 0)
        shown = [x.partition('ork approve ')[2].split() for x in self.text.splitlines() if 'ork approve ' in x]
        self.assertEqual(len(shown), 2)
        for words in shown:
            self.assertEqual(self.ork('approve', *words, '--yes', stdin=Keys()), 0, self.text)
        self.assertEqual({(r['args']['id'], r['args']['stage']) for r in self.inbox()},
                         {('OK-START', 'start'), ('OK-MERGE', 'integrate')})
        self.assertEqual(self.ork('approvals'), 0)
        self.assertIn('No approvals are waiting', self.text)
        self.assertEqual(self.ork('approve', 'OK-START'), 0)
        self.assertIn('already sent', self.text)
        self.assertEqual(len(self.inbox()), 2)
        self.assertEqual([e['kind'] for e in history.read_entries(self.instance)[0]], ['approval'] * 2)

    def test_more_than_one_or_none(self):
        self.assertEqual(self.ork('approve', 'A1'), 1)
        self.assertIn('ork approve A1 --stage start', self.text)
        self.assertEqual(self.ork('approve'), 2)
        self.assertIn('ork approvals', self.text)
        self.assertEqual(self.ork('approve', 'T99'), 1)
        self.assertIn('ork approvals', self.text)
        self.assertFalse((self.instance / 'control' / 'inbox').exists())

    def test_note(self):
        self.assertEqual(self.ork('approve', 'ok-start', '--note', 'seen'), 0, self.text)
        self.assertEqual(self.inbox()[0]['args']['note'], 'seen')


class Help(MenuCase):
    def test_every_command_has_one_example_that_is_accepted(self):
        self.assertEqual(set(commands.EXAMPLES), set(commands.COMMANDS))
        import shlex
        for name, example in commands.EXAMPLES.items():
            with self.subTest(command=name):
                self.assertEqual(self.ork(name, '--help'), 0)
                self.assertEqual(' '.join(self.text.split()).count(f'Example: {example}'), 1)
                words = shlex.split(example)
                self.assertEqual(words[0], 'ork')
                self.assertEqual(commands.parser().parse_args(words[1:]).cmd, name)

    def test_the_help_names_the_new_commands(self):
        self.assertEqual(self.ork('help'), 0)
        for text in ('ork --resume', 'ork history', 'ork approvals', 'ork approve', 'ork task add --title',
                     'ork settings', 'ork start --autonomy'):
            self.assertIn(text, self.text)


if __name__ == '__main__':
    unittest.main()
