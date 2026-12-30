"""F05: the reviewer made by the wizard can read the plan files and run targeted tests, and still changes nothing.

The review runs through the real pipeline and the real adapter; only the start of the program is replaced.
``permitted`` is a small model of the documented rules of Claude Code: a deny rule wins, then an allow rule, then
what needs no permission (reading in the working folders, git diff); with dontAsk everything else is refused.
A rule that is only the name of a reading tool allows every folder, not just the working ones.
"""
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from helpers import FakeClock, read_json, write_json
from test_v31_windows_commands import SHIM, WindowsModel, windows_command
from orchestrator import adapters
from orchestrator.core import modes
from orchestrator.core.config import ProjectConfig
from orchestrator.core.gitops import git_config_fingerprint
from orchestrator.core.pipeline import Interrupted, Pipeline, review_access, review_test_commands
from orchestrator.core.plan import validate_plan
from orchestrator.core.procs import ProcResult
from orchestrator.core.state import STEP_INTEGRATE, STEP_REVIEW
from orchestrator.planner import reviewer
from orchestrator.ui import wizard

# The review command of a project made with 4.0 rc2, as it is in its project.json.
RC2 = ['claude', '--disallowedTools', 'Edit,Write,NotebookEdit', '-p', '--output-format', 'json',
       '--permission-mode', 'dontAsk', 'Read the instructions on standard input.']
READING = ['Read', 'Grep', 'Glob', 'Bash(git diff:*)']
PYTHON_TOOLS = [*READING, 'Bash(python3 -m unittest:*)', 'Bash(python3 -B -m unittest:*)']
UNITTEST = ['python3', '-m', 'unittest', 'discover', '-s', 'tests']


def values(argv, option):
    return argv[argv.index(option) + 1] if option in argv else ''


def allowed(argv):
    """The words after --allowedTools, up to the next option."""
    rest = argv[argv.index('--allowedTools') + 1:] if '--allowedTools' in argv else []
    return rest[:next((n for n, word in enumerate(rest) if word.startswith('-')), len(rest))]


def permitted(argv, tool, what, cwd, denied=()):
    """True if the session started with ``argv`` may use ``tool`` on ``what``. ``denied``: rules of the person."""
    def match(rule):
        name, _, inside = rule.rstrip(')').partition('(')
        if name != tool or not inside:
            return name == tool
        if tool == 'Read':      # only the form used here: a folder of the home, Read(~/folder/**)
            folder = Path.home() / inside.removeprefix('~/').removesuffix('/**')
            return Path(what).resolve().is_relative_to(folder.resolve())
        prefix = inside.removesuffix(':*')
        return what == prefix or inside.endswith(':*') and what.startswith(prefix + ' ')

    if any(map(match, [*values(argv, '--disallowedTools').split(','), *denied])):
        return False
    if any(map(match, allowed(argv))):
        return True
    if tool in ('Read', 'Grep', 'Glob'):
        folders = [Path(cwd), *([Path(values(argv, '--add-dir'))] if '--add-dir' in argv else [])]
        return any(Path(what).resolve().is_relative_to(f.resolve()) for f in folders)
    return tool == 'Bash' and what.startswith('git diff ')


class WizardReview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = (Path(tmp.name) / 'local project').resolve()
        self.home = Path(tmp.name) / 'home'
        environment = patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home))
        environment.start()
        self.addCleanup(environment.stop)
        self.repo = self.root / 'worktrees/T1/repo'
        (self.repo / 'tests').mkdir(parents=True)
        (self.repo / 'label.txt').write_text('blue', encoding='utf-8')
        (self.repo / 'tests/test_label.py').write_text(
            'import unittest\nfrom pathlib import Path\n\n\nclass Label(unittest.TestCase):\n'
            '    def test_blue(self):\n        self.assertEqual(Path("label.txt").read_text(), "blue")\n',
            encoding='utf-8')
        self.brief = self.root / 'tasks/BRIEF.md'
        self.brief.parent.mkdir()
        self.brief.write_text('The label is blue.', encoding='utf-8')
        self.project = self.wizard_project(Path(tmp.name) / 'files')
        for role, name in wizard.TEMPLATES.items():
            (self.root / name).parent.mkdir(exist_ok=True)
            (self.root / name).write_text(modes.coding().texts[role], encoding='utf-8')
        self.task = dict(id='T1', title='Label', objective='Check', description='Inspect', stream='main',
                         priority='high', repository='app', integration_branch='main', allowed_paths=['label.txt'],
                         acceptance_criteria=['Blue'], references=['tasks/BRIEF.md'])
        self.state = dict(id='T1', base='b' * 40, candidate='c' * 40, counters={'interrupted': 0})
        self.load()

    @staticmethod
    def wizard_project(files, check=UNITTEST, **answers):
        return wizard.build_project({**dict(
            id='example', name='Example', authors=1, author='codex', reviewer='claude', autonomy='balanced',
            check_name='tests', check=list(check), storage='local', project_dir=files), **answers})

    def load(self):
        write_json(self.root / 'project.json', self.project)
        self.cfg = ProjectConfig(read_json(self.root / 'project.json'), self.root)
        plan = dict(schema_version=1, priorities=['high'], tasks=[self.task])
        self.assertEqual(validate_plan(plan, self.cfg)[0], [])
        clock = FakeClock()
        self.adapter = adapters.make_adapter('claude', self.cfg.agents['claude'], self.cfg.data['env'], clock)
        self.pipeline = Pipeline(SimpleNamespace(
            config=self.cfg, instance=self.root, mode=self.cfg.mode, role_agent=self.cfg.role_agent, svc={},
            adapter=lambda aid: self.adapter, clock=clock, log=Mock(failures=[]), account=Mock(), save_task=Mock(),
            count=Mock()))

    def as_rc2(self):
        for agent in self.project['agents'].values():
            agent.pop('review_args', None)
        self.load()

    def run_review(self, step='review', answer=None):
        """Run the step and keep the command and the prompt; without ``answer`` it stops there."""
        def provider(argv, cwd, job, label, **kwargs):
            self.argv, self.prompt = argv, kwargs['stdin_text']
            reply = json.dumps({'type': 'result', 'structured_output': answer})
            return ProcResult(0, job / 'out', job / 'err', 0, cancelled=answer is None, stdout=reply)

        g = Mock()
        g.sha.return_value = g.remote_ref.return_value = self.state['candidate']
        g.clean.return_value = True
        g.run.return_value = ''
        g.changed.return_value = g.working_changes.return_value = ([], [])
        g.clone.side_effect = lambda tmp, source, repo: repo.mkdir()
        self.state.update(step=STEP_REVIEW, agent_status='DONE', expected_head=self.state['candidate'],
                          validation_ok=True, validation_mandate=self.pipeline.mandate(self.task, self.state),
                          git_config_fp=git_config_fingerprint(self.repo))
        with patch.object(self.pipeline, 'check_repo', return_value=(self.repo, g, 'topic')), \
                patch.object(self.pipeline, 'git', return_value=g), \
                patch.object(self.pipeline, 'ensure_integration', return_value=(self.repo, None)), \
                patch('orchestrator.adapters.claude_code.shutil.which', return_value='claude'), \
                patch('orchestrator.adapters.base.run_process', side_effect=provider):
            if answer is not None:
                getattr(self.pipeline, step)(self.task, self.state, None)
                return
            with self.assertRaises(Interrupted):
                getattr(self.pipeline, step)(self.task, self.state, None)

    def plain(self):
        """The command without the reply schema, which the adapter adds at the end."""
        at = self.argv.index('--json-schema') if '--json-schema' in self.argv else len(self.argv)
        return self.argv[:at]

    def test_exact_additions(self):
        self.run_review()
        self.assertEqual(self.plain(), ['claude', '--allowedTools', *PYTHON_TOOLS,
                                        '--add-dir', str(self.root / 'tasks'), *RC2[1:]])
        self.assertNotIn('--restricted', self.argv)

    def test_original_failure_and_correction(self):
        targeted = 'python3 -B -m unittest tests.test_label'
        self.as_rc2()
        self.run_review()
        self.assertEqual(self.plain(), RC2)
        self.assertFalse(permitted(self.argv, 'Read', self.brief, self.repo))
        self.assertFalse(permitted(self.argv, 'Bash', targeted, self.repo))
        self.project = self.wizard_project(self.root / 'files')     # the person runs the wizard again
        self.load()
        self.run_review()
        self.assertTrue(permitted(self.argv, 'Read', self.brief, self.repo))
        self.assertTrue(permitted(self.argv, 'Read', self.repo / 'label.txt', self.repo))
        self.assertTrue(permitted(self.argv, 'Bash', targeted, self.repo))
        # The same words really run a harmless check, with the Python of these tests.
        done = subprocess.run([sys.executable, *shlex.split(targeted)[1:]], cwd=self.repo, capture_output=True,
                              text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('Ran 1 test', done.stderr)

    def test_changes_and_other_commands_stay_denied(self):
        self.run_review()
        for tool in ('Edit', 'Write', 'NotebookEdit'):
            for path in (self.repo / 'label.txt', self.brief):
                self.assertFalse(permitted(self.argv, tool, path, self.repo))
        for command in ('git commit -m x', 'git push', 'git checkout main', 'python3 -c pass', 'python3 script.py',
                        'python3 -m unittestx', 'python3 -m pip install x', 'rm label.txt', 'curl example.org'):
            with self.subTest(command):
                self.assertFalse(permitted(self.argv, 'Bash', command, self.repo))
        self.assertEqual(values(self.argv, '--permission-mode'), 'dontAsk')

    def test_reading_is_not_limited_to_the_project_unless_the_person_denies_it(self):
        key, deny = self.home / '.ssh/id_example', ['Read(~/.ssh/**)']
        outside = (self.root / 'project.json', self.root / 'state/service.json', self.home / 'notes.txt', key)
        self.run_review()
        for path in outside:
            for tool in ('Read', 'Grep', 'Glob'):
                self.assertTrue(permitted(self.argv, tool, path, self.repo))
        self.assertFalse(permitted(self.argv, 'Read', key, self.repo, denied=deny))
        self.assertTrue(permitted(self.argv, 'Read', self.brief, self.repo, denied=deny))
        self.as_rc2()
        self.run_review()
        for path in outside:
            self.assertFalse(permitted(self.argv, 'Read', path, self.repo))

    def test_a_rule_of_the_person_wins(self):
        self.run_review()
        self.assertFalse(permitted(self.argv, 'Bash', 'python3 -m unittest tests.test_label', self.repo,
                                   denied=['Bash(python3:*)']))

    def test_settings_of_the_person_are_not_read_and_never_stop_the_review(self):
        self.run_review()
        before = self.argv
        for folder in (self.home / '.claude', self.repo / '.claude'):
            folder.mkdir(parents=True)
            (folder / 'settings.json').write_text('{"permissions": {"deny": ["Bash"]}, "hooks": not valid',
                                                  encoding='utf-8')
        self.run_review(answer=dict(sha=self.state['candidate'], verdict='APPROVED', report='Tests were denied.'))
        self.assertEqual(self.argv, before)
        self.assertEqual((self.state['verdict'], self.state['step']), ('APPROVED', STEP_INTEGRATE))

    def test_prompt_rules(self):
        self.run_review()
        for text in ('already ran the full validation', 'targeted tests only', 'Never run the whole test suite',
                     'If a tool or a command is denied', 'say in your report what you could not check',
                     'Never answer APPROVED if you could not see the changes', 'tasks/BRIEF.md', str(self.root)):
            self.assertIn(text, self.prompt)
        self.task.pop('references')
        self.run_review()
        self.assertNotIn('Plan references', self.prompt)

    def test_the_diagnosis_and_the_review_after_the_merge_have_the_same_access(self):
        self.run_review()
        expected = self.plain()
        self.state.update(integrated_sha=self.state['candidate'], audit_request={'agent': 'claude', 'n': 1})
        self.run_review('audit')
        self.assertEqual(self.plain(), expected)
        self.assertIn('targeted tests only', self.prompt)
        self.state['validation_progress'] = {
            'context': [self.pipeline.mandate(self.task, self.state), self.state['base']], 'recent_logs': [],
            'diagnosis_pending': True}
        self.run_review()
        self.assertIn('Diagnosi della stagnazione', self.prompt)
        self.assertEqual(self.plain(), expected)
        self.assertIn('targeted tests only', self.prompt)

    def test_only_a_review_gets_the_additions(self):
        self.run_review()
        self.assertEqual(self.adapter.cfg['commands']['review'], RC2)       # the shared adapter is unchanged
        used = []
        with patch.object(type(self.adapter), 'run', lambda adapter, *args, **kwargs: used.append(adapter)):
            for mode in ('code', 'recover_review', 'review'):
                self.pipeline.run_agent('claude', mode, '', self.repo, self.root, 'T1', None)
        self.assertIs(used[0], self.adapter)
        self.assertIs(used[1], self.adapter)
        self.assertIn('--add-dir', used[2].cfg['commands']['review'])

    def test_a_project_made_with_rc2_keeps_its_command_and_its_finished_work(self):
        mandate = self.pipeline.mandate(self.task, self.state)
        self.as_rc2()
        self.run_review()
        self.assertEqual(self.plain(), RC2)
        self.assertEqual(self.pipeline.mandate(self.task, self.state), mandate)
        self.assertEqual(read_json(self.root / 'project.json')['agents']['claude']['commands']['review'], RC2)

    def test_the_planner_still_accepts_the_reviewer_of_the_wizard(self):
        agent = self.cfg.agents['claude']
        self.assertEqual(agent['commands']['review'], RC2)
        draft = reviewer._command(agent, self.root)
        self.assertEqual(values(draft, '--tools'), '')
        self.assertNotIn('--allowedTools', draft)
        self.assertNotIn('--add-dir', draft)

    def test_a_command_changed_by_the_person(self):
        agent, checks = self.cfg.agents['claude'], self.cfg.data['validation']
        for command in (['claude', '-p', '--allowedTools', 'Read'], ['claude', '-p', '--add-dir=/other'],
                        ['claude', '-p', '--allowed-tools', 'Read'],
                        ['wrapper', 'claude', '-p'], ['claude', 'prompt'], ['claude']):
            with self.subTest(command):
                own = {**agent, 'commands': {'review': command}}
                self.assertIs(review_access(own, self.root, checks), own)
        own = {**agent, 'commands': {'review': ['claude', '--model', 'x', '-p']}}
        self.assertEqual(review_access(own, self.root, checks)['commands']['review'][-3:], ['--model', 'x', '-p'])
        for words in ('Read', [], [1], None):
            own = {**agent, 'review_args': words}
            self.assertIs(review_access(own, self.root, checks), own)

    def test_without_the_folder_of_the_plan_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            command = review_access(self.cfg.agents['claude'], tmp,
                                    self.cfg.data['validation'])['commands']['review']
        self.assertEqual(command, ['claude', '--allowedTools', *PYTHON_TOOLS, *RC2[1:]])

    def test_the_test_command_follows_the_check(self):
        for check, rules in (
                (['/usr/bin/python3.12', '-c', 'pass'], ['python3 -m unittest', 'python3 -B -m unittest']),
                (['C:\\Program Files\\Python\\python.exe', '-m', 'unittest'],
                 ['python -m unittest', 'python -B -m unittest']),
                (['py', '-3', '-m', 'pytest', '-q'], ['py -m pytest', 'py -B -m pytest']),
                (['npm.cmd', 'test'], ['npm test']), (['cargo', 'test', '--all'], ['cargo test']),
                (['pytest', '-q'], ['pytest']), (['npm', 'run', 'deploy'], []), (['npm'], []),
                (['make', 'check'], [])):
            with self.subTest(check):
                self.project['validation'] = {'steps': [{'name': 'tests', 'command': check}]}
                self.load()
                self.run_review()
                self.assertEqual(allowed(self.argv), [*READING, *(f'Bash({rule}:*)' for rule in rules)])
        suite = {'steps': [{'name': 'compile', 'command': ['python3', '-m', 'compileall', '.']},
                           {'name': 'suite', 'type': 'test_suite', 'tests': [
                               {'name': 'a', 'command': ['python3', '-m', 'unittest', 'a']},
                               {'name': 'b', 'command': ['npm', 'test']}]}]}
        self.assertEqual(review_test_commands(suite), ['python3 -m unittest', 'python3 -B -m unittest', 'npm test'])
        self.assertEqual(review_test_commands({'steps': []}), [])

    def test_a_check_changed_later_changes_the_test_command(self):
        """The settings of the assistant keep no copy of the check: "ork settings --validation" is enough."""
        self.assertNotIn('unittest', json.dumps(self.project['agents']))
        self.project['validation']['steps'][0]['command'] = ['cargo', 'test']
        self.load()
        self.run_review()
        self.assertEqual(allowed(self.argv), [*READING, 'Bash(cargo test:*)'])

    def test_every_claude_assistant_of_the_wizard_and_no_other(self):
        project = self.wizard_project(self.root, author='claude', reviewer='codex', pools={'reviewer': ['claude']},
                                      second={'second_reviewer': 'claude'})
        self.assertEqual({aid for aid, a in project['agents'].items() if 'review_args' in a},
                         {'claude', 'claude-reviewer', 'claude-second-reviewer'})
        project = self.wizard_project(self.root, fallbacks={'author': 'claude'})
        self.assertEqual({aid for aid, a in project['agents'].items() if 'review_args' in a}, {'claude', 'claude-author'})
        # "ork agents" and "ork settings" add an assistant with the same function.
        self.assertEqual(wizard.agent_config('claude', 'reviewer', 1, False)['review_args'],
                         self.project['agents']['claude']['review_args'])

    def test_windows_command_line(self):
        """The rules and a folder with spaces and symbols reach the program behind claude.cmd unchanged."""
        argv = ['claude', '--allowedTools', *PYTHON_TOOLS, '--add-dir', 'C:\\My projects (1)\\100% & more\\tasks',
                *RC2[1:]]
        self.assertEqual(WindowsModel.run(windows_command(argv).raw_line()), (SHIM, argv[1:]))


if __name__ == '__main__':
    unittest.main()
