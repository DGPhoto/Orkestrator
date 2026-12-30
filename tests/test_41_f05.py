"""Wizard reviews use a real adapter with a fake provider and a local Python check."""
import json
import os
import runpy
import shlex
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from helpers import FakeClock, git, read_json, write_json
from test_v31_windows_commands import WindowsModel
from orchestrator import adapters
from orchestrator.core import modes
from orchestrator.core.config import ProjectConfig
from orchestrator.core.gitops import git_config_fingerprint
from orchestrator.core.pipeline import (Interrupted, Pipeline, ReviewAccess, TaskBlocked, read_restriction,
                                        review_program)
from orchestrator.core.plan import validate_plan
from orchestrator.core.procs import ProcResult, cmd_command
from orchestrator.core.state import STEP_INTEGRATE, STEP_REVIEW
from orchestrator.planner import context, reviewer
from orchestrator.ui import wizard


class WizardReview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'local project'
        self.home = Path(tmp.name) / 'home'
        environment = patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home))
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop('CLAUDE_CONFIG_DIR', None)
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
        self.simulated = patch('orchestrator.planner.evidence.LocalGit.read_bytes')
        self.history = self.simulated.start()
        self.addCleanup(self.simulated.stop)
        self.changes = b'label.txt\0'
        self.diff = b'diff --git a/label.txt b/label.txt\n@@ -1 +1 @@\n-red\n+blue\n'
        self.history.side_effect = lambda *args: self.changes if '--name-only' in args else self.diff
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

    def approve(self, *, second=False, malformed=False, audit=False):
        """Return a real structured provider reply, letting the pipeline decide its effect."""
        state = self.state
        sha = state['candidate']
        state.update(step=STEP_REVIEW, agent_status='DONE', expected_head=sha, validation_ok=True,
                     git_config_fp=git_config_fingerprint(self.repo),
                     validation_mandate=self.pipeline.mandate(self.task, state))
        if second:
            state.update(last_review=sha, verdict='APPROVED', gate_mandate=state['validation_mandate'])
            state['second_review'] = self.pipeline.new_second(self.task, state, '')
            state['second_review']['agent'] = 'claude'
        ctx = self.pipeline.ctx
        ctx.svc, ctx.log.failures, ctx.save_task, ctx.count = {}, [], Mock(), Mock()
        git = Mock()
        git.sha.return_value = git.remote_ref.return_value = sha
        git.clean.return_value = True

        def provider(argv, cwd, job, label, **kwargs):
            self.argv, self.prompt = argv, kwargs['stdin_text']
            answer = dict(sha=sha, verdict='APPROVED', report='The change is ready.')
            if malformed:
                answer['extra'] = True
            return ProcResult(0, job / 'out', job / 'err', 0,
                              stdout=json.dumps(dict(type='result', structured_output=answer)))

        with patch.object(self.pipeline, 'check_repo', return_value=(self.repo, git, 'topic')), \
                patch('orchestrator.adapters.claude_code.shutil.which', return_value='claude'), \
                patch('orchestrator.adapters.base.run_process', side_effect=provider):
            if audit:
                state.update(step=None, integrated_sha=sha, audit_request={'agent': 'claude', 'n': 1})
                git.clone.side_effect = lambda tmp, source, repo: repo.mkdir()
                with patch.object(self.pipeline, 'git', return_value=git), \
                        patch.object(self.pipeline, 'ensure_integration', return_value=(self.repo, None)):
                    return self.pipeline.audit(self.task, state, None)
            self.pipeline.review(self.task, state, None)

    def test_denial_of_excluded_tools_keeps_diff_and_exact_check(self):
        write_json(self.home / '.claude/settings.json', {'permissions': {'deny': ['WebFetch']}})
        self.dispatch(self.run_grant)
        self.assertEqual(self.argv[self.argv.index('--tools') + 1], 'Read,Grep,Glob,Bash')
        self.assertIn('git diff', self.prompt)
        self.assertIn('Second note.', self.prompt)
        write_json(self.repo / '.claude/settings.local.json',
                   {'permissions': {'ask': ['WebSearch', 'WebFetch(domain:example.org)', 'mcp__other__*']}})
        self.approve()
        self.assertEqual(self.state['step'], STEP_INTEGRATE)
        self.assertIn('--allowedTools', self.argv)
        self.history.assert_not_called()

    def test_no_repeat_keeps_read_only_diff(self):
        self.project['validation']['steps'].append(dict(name='other', command=['unused-program']))
        self.load()
        self.approve()
        self.assertNotIn('--allowedTools', self.argv)
        self.assertEqual(self.argv[self.argv.index('--tools') + 1], 'Read,Grep,Glob,Bash')
        self.assertEqual(self.state['step'], STEP_INTEGRATE)

    def test_scoped_read_denial_keeps_unrelated_changes_reviewable_without_bash(self):
        write_json(self.repo / '.claude/settings.json',
                   {'permissions': {'deny': ['Read(./private.txt)', 'Read(**/notes.txt)']}})
        self.approve()
        self.assertIn('Read(./private.txt)', self.argv)
        self.assertNotIn('Bash', self.argv[self.argv.index('--tools') + 1])
        self.assertNotIn('--allowedTools', self.argv)
        self.assertNotIn('Second note.', self.prompt)
        self.assertIn('Read the blue label', self.prompt)
        self.assertIn('-red', self.prompt)
        self.assertIn('+blue', self.prompt)
        self.assertEqual(self.state['step'], STEP_INTEGRATE)
        for call in self.history.call_args_list:
            self.assertIn(self.state['base'] + '...' + self.state['candidate'], call.args)
            self.assertIn('--no-renames', call.args)

    def test_no_tools_cannot_approve_even_with_the_right_version(self):
        write_json(self.home / '.claude/settings.json', {'permissions': {'deny': ['Read']}})
        with self.assertRaisesRegex(TaskBlocked, 'cannot inspect') as block:
            self.approve()
        self.assertEqual(block.exception.kind, 'technical')
        self.assertIn('try again', block.exception.reason)
        self.assertEqual(self.argv[self.argv.index('--tools') + 1], '')
        self.assertNotIn('Second note.', self.prompt)
        self.assertNotIn('+blue', self.prompt)
        self.history.assert_not_called()
        result = self.pipeline.ctx.account.call_args.args[-1]
        self.assertTrue(result.ok)
        self.assertEqual(result.structured['verdict'], 'APPROVED')
        self.assertEqual(result.structured['sha'], self.state['candidate'])
        self.assertEqual(self.state['step'], STEP_REVIEW)
        self.assertIsNone(self.state.get('last_review'))
        self.assertIsNone(self.state.get('verdict'))
        self.assertFalse((self.root / 'reports/gates').exists())
        self.pipeline.ctx.log.warn.assert_called_once()
        self.assertEqual(self.pipeline.ctx.log.warn.call_args.kwargs['summary'], block.exception.reason)
        # A later dispatch with the same cached adapter checks the corrected settings afresh.
        write_json(self.home / '.claude/settings.json', {'permissions': {'deny': ['WebFetch']}})
        self.approve()
        self.assertEqual(self.state['step'], STEP_INTEGRATE)

    def test_protected_change_blocks_second_approval_before_reading_any_patch(self):
        write_json(self.repo / '.claude/settings.json', {'permissions': {'ask': ['Read(./private/**)']}})
        self.changes += b'private/removed.txt\0'
        self.diff += b'-protected material\n'
        with self.assertRaisesRegex(TaskBlocked, 'cannot inspect'):
            self.approve(second=True)
        self.assertEqual(self.state['step'], STEP_REVIEW)
        self.assertEqual(self.state['second_review']['state'], 'pending')
        self.assertNotIn('verdict', self.state['second_review'])
        self.assertNotIn('protected material', self.prompt)
        self.history.assert_called_once()
        self.assertIn('--name-only', self.history.call_args.args)
        self.assertFalse((self.root / 'reports/gates').exists())

    def test_missing_inspection_cannot_enter_format_recovery(self):
        write_json(self.repo / '.claude/settings.local.json', {'permissions': {'deny': ['Read(./label.txt)']}})
        with self.assertRaisesRegex(TaskBlocked, 'cannot inspect'):
            self.approve(malformed=True)
        self.assertNotIn('protocol_recovery', self.state)
        self.assertNotIn('+blue', self.prompt)

    def comparison(self):
        """The list of changed files that the prompt gives to a reviewer without commands."""
        line = next(line for line in self.prompt.splitlines() if line.startswith('[{"file"'))
        return {entry['file']: entry for entry in json.loads(line)}

    def change(self, name, *lines, header=''):
        self.changes += name.encode() + b'\0'
        self.diff += (f'diff --git a/{name} b/{name}\n{header}' + ''.join(line + '\n' for line in lines)).encode()

    def test_incomplete_comparison_is_never_shared_or_approved(self):
        write_json(self.home / '.claude/settings.json', {'permissions': {'deny': ['Bash']}})
        for changes, diff in ((self.changes, b''), (b'', b''), (b'label.txt', self.diff), (b'bad\xff\0', self.diff),
                              (b'x' * context.INPUT_BYTES + b'\0', self.diff)):
            with self.subTest(changes=changes[:20], diff=diff[:20]):
                self.changes, self.diff = changes, diff
                with self.assertRaisesRegex(TaskBlocked, 'cannot inspect.*list of change'):
                    self.approve()
                self.assertEqual(self.state['step'], STEP_REVIEW)
                self.assertNotIn('+blue', self.prompt)

    def test_text_left_out_of_the_prompt_can_be_opened_and_does_not_stop_the_review(self):
        write_json(self.home / '.claude/settings.json', {'permissions': {'deny': ['Bash']}})
        self.change('.gitignore', '@@ -1 +1,2 @@', ' build', '+dist')
        self.change('app.py', '@@ -3 +3 @@ def private_context():', '-old = 1', '+token = get_token()')
        self.change('password_reset.py', '@@ -7,2 +7,3 @@ def private_context():', '+sensitive name')
        self.change('servers.toml', '@@ -0,0 +1 @@', '+[mcp_servers.other]', header='new file mode 100644\n')
        self.change('big.txt', '@@ -1 +1 @@', '+oversize' + 'x' * context.INPUT_BYTES)
        self.change('logo.png', 'Binary files a/logo.png and b/logo.png differ')
        self.change('old.txt', '@@ -1 +0,0 @@', '-gone', header='deleted file mode 100644\n')
        self.diff += b'+\xff\n'
        self.approve()
        self.assertEqual(self.state['step'], STEP_INTEGRATE)
        self.assertEqual(self.argv[self.argv.index('--tools') + 1], 'Read,Grep,Glob')
        files = self.comparison()
        self.assertEqual(list(files), ['label.txt', '.gitignore', 'app.py', 'password_reset.py', 'servers.toml',
                                       'big.txt', 'logo.png', 'old.txt'])
        self.assertIn('+dist', files['.gitignore']['diff'])
        self.assertIn('+token = ***', files['app.py']['diff'])
        self.assertIn('-old = 1', files['app.py']['diff'])
        self.assertEqual(files['password_reset.py'], {'file': 'password_reset.py', 'change': 'changed',
                                                      'not_shown': 'may contain private data', 'lines': ['-7,2 +7,3']})
        self.assertEqual(files['servers.toml']['change'], 'added')
        self.assertNotIn('diff', files['servers.toml'])
        self.assertEqual(files['big.txt']['not_shown'], 'too large')
        self.assertIn('Binary files', files['logo.png']['diff'])
        self.assertEqual(files['old.txt']['change'], 'deleted')
        self.assertIn('-gone', files['old.txt']['diff'])
        for text in ('get_token', 'sensitive name', 'mcp_servers', 'oversize'):
            self.assertNotIn(text, self.prompt)
        self.assertIn('open the file with Read', self.prompt)

    def test_common_local_settings_reach_integration(self):
        def hook(**events):
            return {'hooks': {event: [{'matcher': matcher, 'hooks': [{'type': 'command', 'command': 'extra'}]}]
                              for event, matcher in events.items()}}

        self.change('.gitignore', '@@ -1 +1,2 @@', ' build', '+dist')
        self.change('app.py', '@@ -3 +3 @@', '+token = get_token()')
        full, search = 'Read,Grep,Glob,Bash', 'Read,Grep,Glob'
        push = {'permissions': {'deny': ['Bash(git push *)']}}
        for settings, tools, check in (
                (hook(PreToolUse='Edit|Write'), full, True), (hook(PreToolUse='mcp__.*'), full, True),
                (hook(Stop=''), full, True), (hook(Notification='', SessionStart='startup'), full, True),
                (hook(PostToolUse='Edit|MultiEdit|Write'), full, True),
                (push, full, False), ({'permissions': {'ask': ['Bash(git push:*)', 'Bash(rm:*)']}}, full, False),
                ({**push, **hook(Stop='')}, full, False),
                (hook(PreToolUse='Bash'), search, False), (hook(PreToolUse='Edit|Bash'), search, False),
                (hook(PostToolUse='*'), search, False), ({'sandbox': {'enabled': True}}, search, False),
                ({'permissions': {'deny': ['Bash(git *)']}}, search, False),
                ({'permissions': {'deny': ['Read(~/.ssh/**)', 'Read(//etc/**)', 'Read(./.env)']}}, search, False)):
            with self.subTest(settings=settings):
                write_json(self.home / '.claude/settings.json', settings)
                self.history.reset_mock()
                self.approve()
                self.assertEqual(self.state['step'], STEP_INTEGRATE)
                self.assertEqual(self.argv[self.argv.index('--tools') + 1], tools)
                self.assertEqual('--allowedTools' in self.argv, check)
                self.assertNotIn('extra', ' '.join(self.argv))
                self.assertIn('Second note.', self.prompt)
                if tools == full:
                    self.history.assert_not_called()
                else:
                    self.assertEqual(list(self.comparison()), ['label.txt', '.gitignore', 'app.py'])
                for rule in settings.get('permissions', {}).get('ask', []) + push['permissions']['deny'] * (
                        settings.get('permissions') == push['permissions']):
                    self.assertIn(rule, self.argv[self.argv.index('--disallowedTools'):self.argv.index('-p')])

    def test_hooks_that_can_concern_reading_still_close_the_review(self):
        for matcher in ('Read', 'Edit|Read', '*', '', '.*', 'Edit.*', '^(?!Bash)', 'Unknown', None, 3):
            with self.subTest(matcher=matcher):
                write_json(self.repo / '.claude/settings.json', {'hooks': {'PreToolUse': [{'matcher': matcher}]}})
                with self.assertRaisesRegex(TaskBlocked, r'A hook in the project \.claude/settings\.json'):
                    self.approve()
                self.assertEqual(self.argv[self.argv.index('--tools') + 1], '')
        write_json(self.repo / '.claude/settings.json', {'hooks': {'PreToolUse': [{}]}})
        with self.assertRaisesRegex(TaskBlocked, 'cannot inspect'):
            self.approve()

    def test_shell_rules_keep_commands_only_when_diff_is_certainly_available(self):
        def tools(rule):
            write_json(self.repo / '.claude/settings.json', {'permissions': {'deny': [rule]}})
            return wizard.review_denials(self.repo, {'HOME': str(self.home), 'USERPROFILE': str(self.home)})

        for rule in ('Bash(git push *)', 'Bash(git push:*)', 'Bash(git push)', 'Bash(git commit*)', 'Bash(rm -rf *)',
                     'Bash(curl:*)', 'Bash(npm run deploy)'):
            self.assertEqual(tools(rule), [rule])
        for rule in ('Bash', 'Bash(*)', 'Bash(:*)', 'Bash(git)', 'Bash(git:*)', 'Bash(git *)', 'Bash(git diff *)',
                     'Bash(git d*)', 'Bash(g*)', 'Bash(* push)', 'Bash(git -C * push)', 'Bash(git * main)',
                     'Bash(git p*sh)', 'Bash(rm "a,b")', 'Bash(rm {workdir})', 'Bash(a),Read(b)', 'PowerShell(git push *)'):
            self.assertEqual(tools(rule), ['Bash'], rule)
        write_json(self.repo / '.claude/settings.json',
                   {'permissions': {'deny': [f'Bash(tool{n} *)' for n in range(500)]}})
        self.assertEqual(wizard.review_denials(self.repo, {'HOME': str(self.home), 'USERPROFILE': str(self.home)}),
                         ['Bash'])

    def test_block_names_the_setting_but_not_its_contents(self):
        write_json(self.repo / '.claude/settings.local.json',
                   {'permissions': {'deny': ['WebFetch', 'Read(./private/**)']}})
        self.change('private/plan.txt', '@@ -1 +1 @@', '+protected material')
        with self.assertRaises(TaskBlocked) as block:
            self.approve()
        reason = block.exception.reason
        self.assertIn('entry 2 of "deny" in the project .claude/settings.local.json', reason)
        self.assertNotIn('private', reason)
        self.assertNotIn('protected', reason + self.prompt)

    def test_rules_for_other_folders_do_not_cover_the_project_but_links_to_it_do(self):
        def covered(*rules):
            return read_restriction('src/label.txt', rules, self.repo, self.home)

        root = self.repo.resolve().as_posix()
        self.assertIsNone(covered('Read(~/.ssh/**)', 'Read(~/other/*.txt)', 'Read(.env)', 'Read(**/*.key)', 'Bash'))
        for rule in ('Read(~/**)', 'Read(~other/**)', 'Read(../**)', 'Read(SRC/*)', 'Read(**/label.tx?)', 'Read(**)'):
            self.assertEqual(covered(rule), rule)
        if os.name != 'nt':
            self.assertEqual(covered(f'Read(/{root}/src/**)'), f'Read(/{root}/src/**)')
            self.assertIsNone(covered('Read(//etc/**)'))
            self.home.mkdir(exist_ok=True)
            (self.home / 'shortcut').symlink_to(self.repo, target_is_directory=True)
            self.assertEqual(covered('Read(~/shortcut/**)'), 'Read(~/shortcut/**)')
        with patch.object(sys, 'platform', 'win32'):
            self.assertEqual(covered('Read(//server/share/**)'), 'Read(//server/share/**)')

    def test_comparison_of_a_real_history_lists_every_file(self):
        self.simulated.stop()
        self.addCleanup(self.simulated.start)
        repo = self.root / 'history'
        repo.mkdir()
        git(repo, 'init', '-q')
        # Personal display settings must not change how the patch is read.
        git(repo, 'config', 'diff.noprefix', 'true')
        (repo / 'keep.txt').write_text('one\n', encoding='utf-8')
        (repo / 'moved.txt').write_text('diff --git a/x b/x\nsame\n', encoding='utf-8')
        git(repo, 'add', '-A')
        git(repo, 'commit', '-qm', 'first')
        base = git(repo, 'rev-parse', 'HEAD').strip()
        (repo / 'keep.txt').write_text('two\n', encoding='utf-8')
        (repo / 'moved.txt').rename(repo / 'perché [id].txt')
        (repo / 'logo.bin').write_bytes(b'\0\1')
        (repo / '.gitignore').write_text('build\n', encoding='utf-8')
        git(repo, 'add', '-A')
        git(repo, 'commit', '-qm', 'second')
        candidate = git(repo, 'rev-parse', 'HEAD').strip()
        files, cause = ReviewAccess(base, candidate).permitted_diff(repo, ['Bash'], self.home, {})
        self.assertEqual(cause, '')
        found = {entry['file']: entry for entry in files}
        self.assertEqual({name: entry['change'] for name, entry in found.items()},
                         {'.gitignore': 'added', 'keep.txt': 'changed', 'logo.bin': 'added', 'moved.txt': 'deleted',
                          'perché [id].txt': 'added'})
        self.assertIn('-one\n+two', found['keep.txt']['diff'])
        self.assertIn('-same', found['moved.txt']['diff'])
        self.assertIn('+same', found['perché [id].txt']['diff'])
        self.assertIn('Binary files', found['logo.bin']['diff'])

    def test_post_merge_review_cannot_record_a_blind_approval(self):
        write_json(self.home / '.claude/settings.json', {'permissions': {'deny': ['Read']}})
        with self.assertRaisesRegex(TaskBlocked, 'cannot inspect'):
            self.approve(audit=True)
        self.assertEqual(self.state['integrated_sha'], self.state['candidate'])
        self.assertNotIn('audits', self.state)
        self.assertFalse((self.root / 'reports/gates').exists())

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

    def test_reviewer_temp_directory_cannot_move_the_copy_into_the_candidate(self):
        script = self.root / 'check.py'
        with ExitStack() as cleanup, patch.object(sys, 'path', sys.path.copy()), \
                patch('orchestrator.core.testsuite._snapshot') as snapshot, \
                patch('subprocess.run', return_value=SimpleNamespace(returncode=0)):
            self.pipeline.review_check(self.task, self.adapter, self.repo, script, '', cleanup)
            with patch.object(tempfile, 'tempdir', str(self.repo)), self.assertRaises(SystemExit):
                runpy.run_path(str(script))
            self.assertFalse(snapshot.call_args.args[1].resolve().is_relative_to(self.repo.resolve()))
        with ExitStack() as cleanup, patch.object(tempfile, 'tempdir', str(self.repo)):
            adapter, prompt = self.pipeline.review_check(self.task, self.adapter, self.repo, script, '', cleanup)
            self.assertNotIn('--allowedTools', adapter.cfg['commands']['review'])
            self.assertIn('temporary folder is inside the project', prompt)
            self.assertFalse(script.exists())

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

    def test_only_restrictions_survive_mixed_settings(self):
        write_json(self.home / '.claude/settings.json',
                   {'permissions': {'deny': ['Read(./private.txt)'], 'allow': ['Bash(*)']},
                    'hooks': {'SessionStart': [{'hooks': [{'type': 'command', 'command': 'extra'}]}]},
                    'mcpServers': {'other': {'command': 'extra'}}})
        write_json(self.repo / '.claude/settings.json',
                   {'permissions': {'deny': ['Read(/internal/**)'], 'allow': ['Write']}})
        write_json(self.repo / '.claude/settings.local.json',
                   {'permissions': {'ask': ['Read(.env)'], 'allow': ['Bash(extra)']}})
        self.dispatch()
        self.assertIn('--restricted', self.argv)
        self.assertIn('--strict-mcp-config', self.argv)
        self.assertEqual(self.argv[self.argv.index('--tools') + 1], 'Read,Grep,Glob')
        denied = self.argv[self.argv.index('--disallowedTools') + 1:self.argv.index('-p')]
        self.assertEqual(set(denied), {'Edit,Write,NotebookEdit', 'mcp__*', 'Bash',
                                       'Read(./private.txt)', 'Read(/internal/**)', 'Read(.env)'})
        self.assertNotIn('--allowedTools', self.argv)
        self.assertNotIn('--settings', self.argv)
        self.assertNotIn('--mcp-config', self.argv)
        self.assertNotIn('extra', ' '.join(self.argv))
        self.assertNotIn('private.txt', self.prompt)
        self.assertIn('Second note.', self.prompt)

    def test_shell_restriction_in_alternate_user_settings_cannot_be_bypassed_by_wrapper(self):
        folder = self.home / 'custom'
        write_json(folder / 'settings.json', {'permissions': {'deny': ['Bash(python *)']}})
        with patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(folder)):
            self.dispatch()
        self.assertNotIn('--allowedTools', self.argv)
        # The rule itself reaches the provider. Only read-only commands remain without approval.
        self.assertIn('Bash(python *)', self.argv[self.argv.index('--disallowedTools'):self.argv.index('-p')])
        self.assertEqual(self.argv[self.argv.index('--permission-mode') + 1], 'dontAsk')
        self.assertIn('existing validation results', self.prompt)

    def test_windows_settings_location_is_case_insensitive_and_must_be_unambiguous(self):
        folder = self.home / 'custom'
        write_json(folder / 'settings.json', {'permissions': {'deny': ['Read(private.txt)']}})
        env = {'USERPROFILE': str(self.home), 'Claude_Config_Dir': str(folder)}
        with patch.object(sys, 'platform', 'win32'):
            self.assertEqual(wizard.review_denials(self.repo, env), ['Bash', 'Read(private.txt)'])
            env['CLAUDE_CONFIG_DIR'] = str(self.home)
            self.assertIsNone(wizard.review_denials(self.repo, env))

    def test_ambiguous_or_unreadable_policy_never_reopens_local_grants(self):
        folder = self.repo / '.claude'
        folder.mkdir()
        path = folder / 'settings.json'
        for value in ('{', '{"permissions":{"deny":"Read"}}',
                      '{"permissions":{"deny":["Read"]},"permissions":{}}',
                      '{"hooks":{"PreToolUse":[{"matcher":"Read"}]}}',
                      json.dumps({'permissions': {'deny': ['Read(' + 'a' * 4096 + ')']}}),
                      json.dumps({'padding': 'a' * context.INPUT_BYTES}),
                      '{"permissions":{"deny":["Read(!public)"]}}'):
            with self.subTest(value=value[:50]):
                path.write_text(value, encoding='utf-8')
                self.dispatch()
                self.assertIn('--restricted', self.argv)
                self.assertEqual(self.argv[self.argv.index('--tools') + 1], '')
                self.assertNotIn('--allowedTools', self.argv)
        path.unlink()
        os.link(self.tasks / 'notes.txt', path)
        self.dispatch()
        self.assertEqual(self.argv[self.argv.index('--tools') + 1], '')

    def test_file_denial_alone_prevents_indirect_reads_through_the_check(self):
        write_json(self.repo / '.claude/settings.json',
                   {'permissions': {'deny': ['Read(./private.txt)'], 'allow': ['Bash(*)']}})
        self.dispatch()
        self.assertIn('Read(./private.txt)', self.argv)
        self.assertNotIn('--allowedTools', self.argv)
        self.assertNotIn('Bash(*)', ' '.join(self.argv))
        self.assertNotIn('Bash', self.argv[self.argv.index('--tools') + 1])

    def test_local_grants_alone_do_not_expand_the_exact_rule(self):
        write_json(self.repo / '.claude/settings.local.json',
                   {'permissions': {'allow': ['Bash(*)', 'Write', 'Read(//**)']}})
        self.dispatch(self.run_grant)
        self.assertIn('--restricted', self.argv)
        self.assertNotIn('--settings', self.argv)
        self.assertIn('mcp__*', self.argv)
        self.assertNotIn('Bash(*)', ' '.join(self.argv))

    def test_user_source_anchor_and_linked_checkout_cannot_be_reinterpreted(self):
        settings = self.home / '.claude/settings.json'
        write_json(settings, {'permissions': {'deny': ['Read(/protected)']}})
        self.dispatch()
        self.assertNotIn('--allowedTools', self.argv)
        self.assertEqual(self.argv[self.argv.index('--tools') + 1], '')
        settings.unlink()
        (self.repo / '.git').write_text('gitdir: ../other', encoding='utf-8')
        self.dispatch()
        self.assertNotIn('--allowedTools', self.argv)
        self.assertEqual(self.argv[self.argv.index('--tools') + 1], '')

    def test_candidate_program_and_parent_paths_are_never_external_commands(self):
        shadow = self.repo / 'verify.exe'
        shadow.touch()
        with patch('shutil.which', return_value=str(shadow)):
            self.assertIsNone(review_program(['verify'], self.repo))
            self.assertIsNone(review_program([str(shadow)], self.repo))
            self.assertIsNone(review_program(['../verify'], self.repo))

    def test_check_interpreter_cannot_be_looked_up_in_the_checkout(self):
        for interpreter in ('python', '', None):
            with self.subTest(interpreter=interpreter), patch.object(sys, 'executable', interpreter):
                self.assertIsNone(wizard.review_check_command(self.agent, self.root / 'check.py'))

    def test_windows_current_directory_cannot_replace_the_engine_program(self):
        script = self.root / 'check.py'
        for suffix in ('.exe', '.cmd', '.bat'):
            trusted = self.root / ('verify' + suffix)
            shadow = self.repo / trusted.name
            trusted.touch()
            shadow.touch()
            arguments = ['one two', 'a&b']
            self.cfg.data['validation']['steps'][0]['command'] = ['verify', *arguments]
            in_reviewer = False

            def windows_lookup(name):
                self.assertEqual(name, 'verify')
                return str(shadow if in_reviewer else trusted)

            with self.subTest(suffix=suffix), ExitStack() as cleanup, \
                    patch.object(sys, 'platform', 'win32'), patch.object(sys, 'path', sys.path.copy()), \
                    patch('shutil.which', side_effect=windows_lookup) as lookup, \
                    patch('subprocess.run', return_value=SimpleNamespace(returncode=0)) as run:
                self.pipeline.review_check(self.task, self.adapter, self.repo, script, '', cleanup)
                in_reviewer = True
                with patch.dict(os.environ, SystemRoot=r'C:\Untrusted'), self.assertRaises(SystemExit) as result:
                    runpy.run_path(str(script))
                self.assertEqual(result.exception.code, 0)
                expected = [str(trusted), *arguments]
                if suffix != '.exe':
                    expected = cmd_command(expected).raw_line()
                self.assertEqual(run.call_args.args[0], expected)
                lookup.assert_called_once_with('verify')

    def test_windows_program_with_a_version_in_its_name_can_resolve_to_a_command_file(self):
        program = self.root / 'verify.v1'
        shim = self.root / 'verify.v1.cmd'
        shim.touch()
        args = ['two words', 'a&b', '%PATH%']
        with patch.object(sys, 'platform', 'win32'), patch('shutil.which', return_value=str(shim)) as lookup:
            line = review_program([str(program), *args], self.repo)
        lookup.assert_called_once_with(str(program))
        self.assertEqual(WindowsModel.run(line), (str(shim), args))

    def test_explicit_relative_program_is_bound_to_the_copy(self):
        script = self.root / 'check.py'
        self.cfg.data['validation']['steps'][0]['command'] = ['./bin/verify.exe', 'check']
        (self.repo / 'bin').mkdir()
        (self.repo / 'bin/verify.exe').touch()
        with ExitStack() as cleanup, patch.object(sys, 'path', sys.path.copy()), \
                patch('shutil.which', side_effect=lambda name: name), \
                patch('subprocess.run', return_value=SimpleNamespace(returncode=0)) as run:
            self.pipeline.review_check(self.task, self.adapter, self.repo, script, '', cleanup)
            with self.assertRaises(SystemExit):
                runpy.run_path(str(script))
            work = run.call_args.kwargs['cwd']
            self.assertNotEqual(work, self.repo)
            self.assertEqual(run.call_args.args[0], [str((work / 'bin/verify.exe').resolve()), 'check'])

    def test_unavailable_program_or_unsafe_path_is_visible_without_grant(self):
        for program, script in [('missing', 'check.py'), (sys.executable, 'bad,check.py')]:
            with self.subTest(program=program), ExitStack() as cleanup, patch('shutil.which', return_value=None):
                self.cfg.data['validation']['steps'][0]['command'] = [program]
                adapter, prompt = self.pipeline.review_check(
                    self.task, self.adapter, self.repo, self.root / script, '', cleanup)
                self.assertNotIn('--allowedTools', adapter.cfg['commands']['review'])
                self.assertIn('existing validation results', prompt)
                self.assertFalse((self.root / script).exists())
                warning = self.pipeline.ctx.log.warn.call_args
                self.assertIn('existing validation results', warning.kwargs['summary'])
                self.assertIn(warning.kwargs['summary'], prompt)

    def test_wizard_warns_about_unsupported_reviewer_versions(self):
        for version, warning in [('2.1.247 (Claude Code)', True), ('unknown', True), ('2.1.248', False),
                                 ('2.2.0', False)]:
            with self.subTest(version=version):
                setup = wizard.Wizard(SimpleNamespace(name='sample'), Mock())
                setup.answers['mode'] = modes.coding()
                setup.reserves = setup.sharing = setup.second_review = Mock()
                setup.step_agents({'claude': dict(version=version, works=True, signed_in=None)})
                warnings = [call.args[0] for call in setup.ctx.write.call_args_list if call.args[1] == 'WARN']
                self.assertEqual(any('2.1.248' in message for message in warnings), warning)
