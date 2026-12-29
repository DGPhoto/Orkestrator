"""Wizard reviews use a real adapter with a fake provider and a local Python check."""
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
from orchestrator import adapters
from orchestrator.core import modes
from orchestrator.core.config import ProjectConfig
from orchestrator.core.pipeline import Interrupted, Pipeline
from orchestrator.core.plan import validate_plan
from orchestrator.core.procs import ProcResult
from orchestrator.planner import context, reviewer
from orchestrator.ui import wizard


class WizardReview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'local project'
        self.repo = self.root / 'worktrees/T1/repo'
        self.repo.mkdir(parents=True)
        self.tasks = self.root / 'tasks'
        self.tasks.mkdir()
        (self.tasks / 'Brief one.md').write_text('Read the blue label {{project}}.', encoding='utf-8')
        (self.tasks / 'notes.txt').write_text('Second note.', encoding='utf-8')
        (self.tasks / 'other.md').write_text('Unrelated material', encoding='utf-8')
        (self.repo / 'label.txt').write_text('blue', encoding='utf-8')
        (self.repo / 'check label.py').write_text(
            'import os, sys\nfrom pathlib import Path\n'
            'assert Path("label.txt").read_text() == "blue"\n'
            'assert sys.argv[1:] == ["one two", "*,Bash(*)"]\n'
            'assert "PRIVATE_DATA" not in os.environ\n'
            'print("checked")\n', encoding='utf-8')
        check = [sys.executable, '-I', '-B', 'check label.py', 'one two', '*,Bash(*)']
        self.project = wizard.build_project(dict(
            id='example', name='Example', authors=1, author='codex', reviewer='claude', autonomy='balanced',
            check_name='test', check=check, storage='local', project_dir=Path(tmp.name) / 'files'))
        self.project['env'] = {'agent_private': {'PRIVATE_DATA': ['claude']}}
        for role, name in wizard.TEMPLATES.items():
            (self.root / name).parent.mkdir(exist_ok=True)
            (self.root / name).write_text(modes.coding().texts[role], encoding='utf-8')
        task = dict(id='T1', title='Label', objective='Check', description='Inspect', stream='main',
                    priority='high', repository='app', integration_branch='main', allowed_paths=['label.txt'],
                    acceptance_criteria=['Blue'], references=['tasks/Brief one.md', 'tasks/notes.txt'])
        write_json(self.root / 'plan.json', dict(schema_version=1, priorities=['high'], tasks=[task]))
        self.plan = read_json(self.root / 'plan.json')
        self.task = self.plan['tasks'][0]
        self.state = dict(id='T1', base='b' * 40, candidate='c' * 40, counters={'interrupted': 0})
        self.load()

    def load(self):
        write_json(self.root / 'project.json', self.project)
        self.cfg = ProjectConfig(read_json(self.root / 'project.json'), self.root)
        self.assertEqual(validate_plan(self.plan, self.cfg)[0], [])
        clock = FakeClock()
        self.agent = self.cfg.agents['claude']
        self.adapter = adapters.make_adapter('claude', self.agent, self.cfg.data['env'], clock)
        self.pipeline = Pipeline(SimpleNamespace(
            config=self.cfg, instance=self.root, mode=self.cfg.mode, role_agent=self.cfg.role_agent,
            adapter=lambda aid: self.adapter, clock=clock, log=Mock(), account=Mock()))

    def dispatch(self, exercise=None):
        # Stop after the real review command and prompt reach the process boundary.
        def provider(argv, cwd, job, label, **kwargs):
            self.argv, self.prompt = argv, kwargs['stdin_text']
            if exercise:
                exercise(argv, cwd)
            return ProcResult(0, job / 'out', job / 'err', 0, cancelled=True)

        git = Mock()
        git.sha.return_value = git.remote_ref.return_value = self.state['candidate']
        git.clean.return_value = True
        self.state['validation_mandate'] = self.pipeline.mandate(self.task, self.state)
        with patch.object(self.pipeline, 'check_repo', return_value=(self.repo, git, 'topic')), \
                patch('orchestrator.adapters.claude_code.shutil.which', return_value='claude'), \
                patch('orchestrator.adapters.base.run_process', side_effect=provider), self.assertRaises(Interrupted):
            self.pipeline.review(self.task, self.state, None)

    def test_only_named_plan_material_reaches_the_default_review(self):
        self.dispatch()
        self.assertIn('Read the blue label {{project}}.', self.prompt)
        self.assertIn('Second note.', self.prompt)
        self.assertNotIn('Unrelated material', self.prompt)
        self.assertNotIn('--add-dir', self.argv)

    def test_denied_references_are_never_opened(self):
        private = ['tasks/.env', 'tasks/private.key', 'tasks/credentials.txt', 'tasks/project.json',
                   'tasks/secret/info.md', 'outside.md']
        for name in private:
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.write_text('Unrelated material', encoding='utf-8')
        self.task['references'] += private + ['tasks/../outside.md', 'tasks/..\\outside.md', 'tasks/*',
                                              'tasks/missing.md', str(self.root / 'outside.md')]
        with patch.object(modes, '_read_regular', wraps=modes._read_regular) as reads:
            self.dispatch()
        self.assertIn('Second note.', self.prompt)
        self.assertNotIn('Unrelated material', self.prompt)
        shared = [call.args[0] for call in reads.call_args_list if call.args[0].parent != self.root / 'templates']
        self.assertEqual(shared, [self.tasks / 'Brief one.md', self.tasks / 'notes.txt'])

    def test_links_and_non_text_or_oversize_material_are_not_shared(self):
        (self.tasks / 'big.md').write_bytes(b'z' * (context.INPUT_BYTES + 1))
        (self.tasks / 'binary').write_bytes(b'Unrelated material\x00')
        (self.tasks / 'bad.txt').write_bytes(b'Unrelated material\xff')
        os.link(self.tasks / 'other.md', self.tasks / 'alias.md')
        self.task['references'] += ['tasks/' + name for name in ('big.md', 'binary', 'bad.txt', 'alias.md')]
        self.dispatch()
        self.assertIn('Second note.', self.prompt)
        self.assertNotIn('Unrelated material', self.prompt)
        self.assertNotIn('zzzz', self.prompt)

    def test_reference_directory_cannot_redirect_reads(self):
        elsewhere = self.root / 'elsewhere'
        elsewhere.mkdir()
        (elsewhere / 'note.md').write_text('Unrelated material', encoding='utf-8')
        folder = self.tasks / 'linked'
        self.task['references'].append('tasks/linked/note.md')
        if os.name == 'nt':
            # Emulate a junction without requesting privileges on the host.
            folder.mkdir()
            (folder / 'note.md').write_text('Unrelated material', encoding='utf-8')
            original = Path.lstat

            def junction(path):
                import stat
                if path == folder:
                    return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                return original(path)

            with patch.object(Path, 'lstat', junction):
                self.dispatch()
        else:
            folder.symlink_to(elsewhere, target_is_directory=True)
            self.dispatch()
        self.assertIn('Second note.', self.prompt)
        self.assertNotIn('Unrelated material', self.prompt)

    def run_grant(self, argv, cwd):
        self.assertIn('--allowedTools', argv)
        start = argv.index('--allowedTools') + 1
        rule = argv[start]
        self.assertTrue(argv[start + 1].startswith('-'))
        self.assertRegex(rule, r'^Bash\([^()*\n,]+\)$')
        command = rule[5:-1]
        self.assertIn(command, self.prompt)
        self.assertEqual(argv.count('--allowedTools'), 1)
        args = shlex.split(command)
        self.assertEqual(args[:3], [Path(sys.executable).as_posix(), '-I', '-B'])
        self.assertEqual(len(args), 4)
        self.assertTrue(Path(args[-1]).is_relative_to(self.root / 'logs/agents/T1'))
        env = {k: os.environ[k] for k in ('SYSTEMROOT', 'PATH', 'HOME', 'USERPROFILE') if k in os.environ}
        result = subprocess.run(args, cwd=cwd, env={**env, 'PRIVATE_DATA': 'fixture'}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'checked')

    def test_only_the_configured_check_can_run(self):
        original = json.dumps(self.agent)

        def exercise(argv, cwd):
            self.assertEqual(json.dumps(self.adapter.cfg), original)
            self.assertEqual(argv[argv.index('--permission-mode') + 1], 'dontAsk')
            self.assertEqual(argv[argv.index('--disallowedTools') + 1], 'Edit,Write,NotebookEdit')
            self.assertNotIn('--dangerously-skip-permissions', argv)
            self.assertIn('--restricted', argv)
            self.assertIn('--strict-mcp-config', argv)
            self.assertEqual(argv[argv.index('--tools') + 1], 'Read,Grep,Glob,Bash')
            self.run_grant(argv, cwd)

        self.dispatch(exercise)
        self.assertEqual(json.dumps(self.adapter.cfg), original)
        self.assertFalse(list(self.root.rglob('check.py')))
        self.assertEqual((self.repo / 'label.txt').read_text(), 'blue')
        self.assertEqual(sorted(p.name for p in self.repo.iterdir()), ['check label.py', 'label.txt'])

    def test_check_runs_without_git_and_cannot_change_the_candidate_by_relative_writes(self):
        (self.repo / '.git').mkdir()
        self.project['validation']['steps'][0]['command'] = [
            sys.executable, '-I', '-B', '-c', 'from pathlib import Path\nassert not Path(".git").exists()\n'
            'Path("label.txt").write_text("only in copy")\nprint("checked")']
        self.load()
        self.dispatch(self.run_grant)
        self.assertEqual((self.repo / 'label.txt').read_text(), 'blue')

    def test_only_one_selected_command_and_no_pre_steps(self):
        other = dict(name='other', command=['unused-program'])
        self.project['validation'].update(pre_steps=[other])
        self.project['validation']['steps'].append(other)
        self.load()
        self.dispatch()
        self.assertNotIn('--allowedTools', self.argv)
        self.task['validation'] = ['test']
        self.dispatch(self.run_grant)

    def test_custom_commands_and_unsafe_rule_paths_receive_no_grant(self):
        for path in ('bad*name', 'extra),Bash(', 'new\nline', '{workdir}'):
            self.assertIsNone(wizard.review_check_command(self.agent, self.root / path / 'check.py'))
        self.agent['commands']['review'].insert(1, '--custom')
        self.dispatch()
        self.assertNotIn('--allowedTools', self.argv)
        self.assertIn('--custom', self.argv)

    def test_rc2_and_planning_sessions_have_no_validation_grant(self):
        draft = reviewer._command(self.agent, self.root)
        self.assertEqual(draft[draft.index('--tools') + 1], '')
        self.assertNotIn('--allowedTools', draft)
        before = self.pipeline.mandate(self.task, self.state)
        self.dispatch()
        self.assertIn('--allowedTools', self.argv)
        self.assertIn('Second note.', self.prompt)
        for agent in self.project['agents'].values():
            agent.pop('review_access', None)
        self.load()
        self.assertEqual(self.pipeline.mandate(self.task, self.state), before)
        self.dispatch()
        self.assertNotIn('--allowedTools', self.argv)
        self.assertNotIn('Second note.', self.prompt)

    def test_other_read_only_reviewer_receives_the_material_without_shell_permissions(self):
        agent = self.cfg.agents['codex']
        self.assertIn('read-only', agent['commands']['review'])
        self.assertIn('workspace-write', agent['command'])
        self.assertIsNone(wizard.review_check_command(agent, self.root / 'check.py'))
        prompt = self.pipeline.review_prompt(self.task, self.state, self.agent, 'codex')
        self.assertIn('Second note.', prompt)
