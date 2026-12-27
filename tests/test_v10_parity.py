"""V10: every menu entry and every step of the project wizard has a command that does the same without questions.

Each check does the thing twice, in two equal computers: with the menu and with the command. Then it compares what
is left: settings, plan, requests to the engine, programs started, history."""
import json
import re
import unittest

import test_v53_commands as emails  # noqa: I001  (a module: its tests must not run again here)
import test_v04_menu as menus
from test_v06_wizard import GITHUB, WizardCase
from test_v11_commands import Installed
from orchestrator.core import history
from orchestrator.ui import commands, menu, wizard


class Computer(Installed, WizardCase, menus.MenuCase):
    """One fake computer. No tests here."""

    def runTest(self):
        pass

    def plain(self, text):
        for folder in (str(self.root), json.dumps(str(self.root))[1:-1]):
            text = text.replace(folder, 'ROOT')
        return re.sub(r'S-\d{8}-\d{6}-[0-9a-f]{4}', 'SESSION', text)

    def file(self, path):
        return json.loads(self.plain(path.read_text(encoding='utf-8'))) if path.is_file() else None

    def left(self, instance=None):
        """What a choice leaves behind."""
        instance = instance or self.instance
        inbox = instance / 'control' / 'inbox'
        requests = [json.loads(p.read_text(encoding='utf-8')) for p in sorted(inbox.glob('*.json'))]
        actions = [[e['kind'], {k: v for k, v in e['data'].items() if k not in ('argv', 'pid')}]
                   for e in history.read_entries(instance)[0]]
        return {'settings': self.file(instance / 'project.json'), 'plan': self.file(instance / 'plan.json'),
                'requests': [(r['cmd'], r['by'], r['args']) for r in requests],
                'programs': [self.plain(' '.join(argv)) for argv, _ in self.popen_calls],
                'windows': len(self.window_calls), 'history': json.loads(self.plain(json.dumps(actions)))}


class ParityCase(unittest.TestCase):
    maxDiff = None

    def computer(self, prepare=None):
        case = Computer()
        self.addCleanup(case.doCleanups)
        case.setUp()
        if prepare:
            prepare(case)
        return case

    def same(self, keys, words, prepare=None, different=True):
        """The menu with ``keys`` and the command ``words`` leave the same. Returns the two computers."""
        by_menu, by_command = self.computer(prepare), self.computer(prepare)
        before = by_menu.left()
        self.assertEqual(before, by_command.left())
        self.assertEqual(by_menu.session(*keys, '0'), 0, by_menu.text)
        self.assertEqual(by_command.ork(*words, stdin=menus.Keys()), 0, by_command.text)
        self.assertEqual(by_menu.left(), by_command.left())
        (self.assertNotEqual if different else self.assertEqual)(by_command.left(), before)
        return by_menu, by_command


# --- what to have on the computer first -----------------------------------------------------------

def stopping(case):
    lock = menus.ProcessLock(case.instance / 'instance.lock')
    case.assertTrue(lock.try_acquire())
    case.addCleanup(lock.release)
    case.clock.hooks.append(lock.release)


def question(case):
    case.write_questions({'id': 'Q-007', 'status': 'open', 'problem': 'Which colour?', 'recipient': 'human',
                          'alternatives': ['Blue', 'Green']})


def approval(case):
    plan = case.example_plan()
    plan['tasks'][0]['approval_required'] = [{'id': 'OK-START', 'role': 'operator', 'stage': 'start'}]
    case.install_plan(plan)


def tasks(case):
    (case.instance / 'plan.json').write_text(json.dumps(case.example_plan()), encoding='utf-8')


def activity(case):
    case.write_activity('2026-12-21 15:04:05 +01:00  OK        Task T03 "Login page" finished and merged.')
    case.clock.hooks.append(menus.interrupt)        # Ctrl+C while the log waits for new lines


def past(case):
    sid = history.open_session(case.instance, {}, case.clock, home=case.home, boot=1.0)
    history.close_session(case.instance, sid, clock=case.clock)


# For each menu entry: (keys typed, command, preparation, text that both show or None, whether something changes).
MENU = {
    '1': [(('1',), ('start',), None, None, True)],
    '2': [(('2', 'y'), ('stop',), stopping, 'Orkestrator stopped.', True)],
    '3': [(('3',), ('status',), None, 'Orkestrator: stopped', False)],
    '4': [(('4', ''), ('questions',), question, 'Which colour?', False),
          (('4', '1', '2', 'y', ''), ('answer', 'Q-007', '2'), question, None, True),
          (('4', ''), ('approvals',), approval, 'Approval OK-START for task A1', False),
          (('4', '1', 'y', ''), ('approve', 'A1'), approval, None, True)],
    '5': [(('5',), ('log', '--no-follow'), activity, 'Login page', False)],
    '6': [(('6', 'Report', 'Print it', 'It prints', 'On paper', '', 'src/', '1', 'y'),
           ('task', 'add', '--title', 'Report', '--description', 'Print it', '--criteria', 'It prints',
            '--criteria', 'On paper', '--paths', 'src/', '--priority', 'P1'), tasks, None, True)],
    '7': [(('7', ''), ('settings',), None, "Orkestrator's files for this project:", False),
          (('7', '1', '3', 'y'), ('settings', '--autonomy', 'supervised'), None, 'Saved: "supervised"', True)],
    '8': 'WizardSteps',
    '9': [(('9',), ('doctor',), None, 'Python 3.12.1', False)],
    'H': [(('h',), ('history',), past, 'ended normally', False)],
    '0': [],            # leaves the menu: nothing to do from a command
}


class MenuEntries(ParityCase):
    def test_every_entry_is_here(self):
        self.assertEqual(set(MENU), {item[0] for item in menu.ITEMS})

    def test_same_effect(self):
        for key, checks in MENU.items():
            for keys, words, prepare, text, changes in checks if isinstance(checks, list) else ():
                with self.subTest(entry=key, command=' '.join(words)):
                    both = self.same(keys, words, prepare, changes)
                    for case in both if text else ():
                        self.assertIn(text, case.text)

    def test_choices_inside_the_settings_are_all_here(self):
        # 1: see MENU; 2 and 3: the two tests below. A new choice must be added here with its command.
        case = self.computer(lambda c: c.set_up_engine())
        self.assertEqual(case.session('7', '', '0'), 0)
        [prompt] = [x for x in case.text.splitlines() if 'Type 1 to change' in x]
        self.assertEqual(re.findall(r'(\d) to ', prompt), ['1', '2', '3'])

    def test_automatic_updates(self):
        one, two = self.same(('7', '2', '3'), ('settings', '--auto-update', 'off', '--update-channel', 'stable'),
                             lambda c: c.set_up_engine())
        self.assertEqual(one.plain(json.dumps(one.settings())), two.plain(json.dumps(two.settings())))

    def test_notification_emails(self):
        def prepare(case):
            emails.keep_keys_apart(case)
            case.smtp = emails.fake_smtp(case)
        one, two = self.computer(prepare), self.computer(prepare)
        answers = (emails.YOU, emails.ME, '127.0.0.1', '', str(one.smtp.port), '', emails.PASSWORD, '')
        self.assertEqual(one.session('7', '3', *answers, 'n', '0'), 0, one.text)
        self.assertEqual(two.ork('email', 'setup', '--to', emails.YOU, '--from', emails.ME, '--server', '127.0.0.1',
                                 '--port', str(one.smtp.port), '--password-stdin',
                                 stdin=menus.Keys(emails.PASSWORD)), 0, two.text)
        self.assertEqual(one.left(), two.left())
        self.assertTrue(one.left()['settings']['notifications']['email']['enabled'])
        for name in ('history.jsonl', 'history.log'):
            text = (one.instance / name).read_text(encoding='utf-8')
            for private in (emails.PASSWORD, emails.YOU, emails.ME):
                self.assertNotIn(private, text)


# For each step of the wizard: the options of "ork new-project" that give the same answers.
STEPS = {
    'mode': {'--mode'}, 'name': {'--name'}, 'storage': {'--storage'}, 'folder': {'--project-dir'},
    'github': {'--github-url', '--create-github-repo', '--public'}, 'agents': {'--coder', '--reviewer'},
    'authors': {'--coders'}, 'autonomy': {'--autonomy'}, 'check': {'--validation'},
    'updates': {'--auto-update', '--update-channel'},
}


class WizardSteps(ParityCase):
    def options(self, command):
        [sub] = [a for a in commands.parser()._actions if getattr(a, 'choices', None) and command in a.choices]
        return {s for action in sub.choices[command]._actions for s in action.option_strings}

    def test_every_step_is_here(self):
        self.assertEqual(set(STEPS), {n.removeprefix('step_') for n in dir(wizard.Wizard) if n.startswith('step_')})
        self.assertLessEqual(set().union(*STEPS.values()), self.options('new-project'))

    def created(self, *args, keys=None):
        case = self.computer()
        case.set_up_engine()
        self.assertEqual(case.orch_default('new-project', *args, stdin=menus.Keys(*(keys or ()))), 0, case.text)
        return case, case.left(case.engine_instances / 'my-app')

    def test_same_project(self):
        options = ('--name', 'My app', '--coder', 'claude', '--reviewer', 'codex', '--coders', '2',
                   '--autonomy', 'supervised', '--validation', 'make test', '--yes')
        # coder Claude, reviewer Codex, two authors, supervised, own check, updates as proposed, create
        rest = ('2', '', '2', '3', '2', 'make test', '', '')
        for storage, keys in ((('--storage', 'local'), ('2', '', 'y')),
                              (('--storage', 'github', '--github-url', GITHUB), ('1', '1', GITHUB))):
            with self.subTest(storage=storage[1]):
                asked, one = self.created(keys=('My app', *keys, *rest))
                _, two = self.created(*options, *storage)
                self.assertIn('How much', asked.text)
                self.assertEqual(one, two)
                self.assertEqual((one['settings']['autonomy'], one['settings']['workers']['development']),
                                 ('supervised', 2))
                self.assertEqual(one['settings']['roles'], {'author': 'claude', 'reviewer': 'codex'})
                self.assertEqual(one['settings']['validation']['steps'][0]['command'], ['make', 'test'])

    def test_the_same_answers_can_be_changed_later(self):
        _, wanted = self.created('--name', 'My app', '--storage', 'local', '--coders', '2', '--autonomy',
                                 'supervised', '--validation', 'make test', '--yes')
        case, _ = self.created('--name', 'My app', '--storage', 'local', '--yes')
        self.assertEqual(case.orch_default('settings', '--coders', '2', '--autonomy', 'supervised', '--validation',
                                           'make test', '--yes'), 0, case.text)
        self.assertEqual(case.left(case.engine_instances / 'my-app')['settings'], wanted['settings'])


if __name__ == '__main__':
    unittest.main()
