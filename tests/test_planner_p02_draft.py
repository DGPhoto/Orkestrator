"""Draft through the real review adapters with fake processes, clocks and local fixtures."""
import errno
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from orchestrator import adapters
from orchestrator.core import plan as engine
from orchestrator.core import storage
from orchestrator.core.procs import ProcResult
from orchestrator.core.storage import _rename_noreplace
from orchestrator.core.util import FakeClock, sha256_bytes
from orchestrator.planner import analysis, context
from orchestrator.planner.__main__ import main


def task(tid, name):
    return {'id': tid, 'title': 'Edit ' + name, 'objective': 'Clarify the instructions', 'stream': 'docs',
            'description': f'# {tid}\n\nEdit `{name}`. Include an example of café prices.\n',
            'priority': 'normal', 'repository': 'app', 'integration_branch': 'dev',
            'allowed_paths': [name], 'acceptance_criteria': ['The example shows the price.'], 'depends_on': []}


class Draft(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.mock('pathlib.Path.home', return_value=self.root / 'home')
        self.repo = self.root / 'repository'
        (self.repo / 'docs').mkdir(parents=True)
        (self.repo / 'docs/a').write_bytes(b'First example')
        (self.repo / 'docs/b').write_bytes(b'Second example')
        self.instance = self.root / 'instance'
        self.instance.mkdir()
        (self.instance / 'plan.json').write_bytes(b'previous plan')
        self.request = self.root / 'request.txt'
        self.request.write_bytes(b'Update docs/a and docs/b independently.')
        self.out = self.root / 'draft'
        self.agent = {'adapter': 'codex', 'command': ['codex', 'exec', '--sandbox', 'workspace-write'],
                      'commands': {'review': ['codex', 'exec', '--sandbox', 'read-only',
                                              '--output-schema', '{schema_file}',
                                              '--output-last-message', '{output_file}', '-']}}
        self.project = {
            'project': {'id': 'example', 'name': 'Do not share this'},
            'repositories': {'app': {'url': self.repo.as_uri(), 'integration_branches': {'dev': {}},
                                     'protected_branches': ['main'], 'forbidden': {'parts': ['private']}}},
            'roles': {'coder': 'other', 'reviewer': 'reader'},
            'agents': {'other': {'command': ['fake'], 'max_sessions': 2}, 'reader': self.agent},
            'workers': {'development': 2},
            'validation': {'steps': [{'name': 'check', 'command': ['fake']}]}}
        self.plan = {'schema_version': 1, 'priorities': ['normal'], 'tasks': [task('A', 'docs/a'), task('B', 'docs/b')]}
        self.reply = {}
        self.failure = None
        self.calls = []
        factory = adapters.make_adapter
        self.mock('subprocess.Popen', side_effect=AssertionError('unexpected process'))
        self.mock('shutil.which', side_effect=lambda name: name)
        self.mock('orchestrator.adapters.base.build_env', return_value={})
        self.mock('orchestrator.adapters.make_adapter',
                  side_effect=lambda *args: factory(*args, clock=FakeClock()))
        self.mock('orchestrator.adapters.base.run_process', side_effect=self.fake_process)

    def mock(self, name, **kwargs):
        item = patch(name, **kwargs)
        self.addCleanup(item.stop)
        return item.start()

    def fake_process(self, args, work, job, label, stdin_text, **kwargs):
        self.calls.append(args)
        self.assertEqual(label, 'reader-review')
        self.assertTrue(work.is_relative_to(self.out) and job.is_relative_to(self.out))
        self.assertEqual(list(work.iterdir()), [])
        self.assertEqual((job / 'prompt.md').read_text(encoding='utf-8'), stdin_text)
        self.assertNotIn(str(self.root), stdin_text)
        self.assertNotIn('Do not share this', stdin_text)
        self.assertNotIn('previous plan', stdin_text)
        payload = stdin_text.split('Input follows as JSON.\n', 1)[1]
        self.assertLessEqual(len(payload.encode()), context.INPUT_BYTES)
        self.inputs = json.loads(payload)
        digest = sha256_bytes(payload.encode())
        self.assertIn(digest, stdin_text)
        response = dict(sha=digest, verdict='DRAFT', report=json.dumps(self.plan))
        response.update(self.reply)
        result = ProcResult(0, job / 'log', job / 'errors', 0)
        if args[0] == 'codex':
            self.assertEqual(args[args.index('--sandbox') + 1], 'read-only')
            self.assertIn('--skip-git-repo-check', args)
            self.assertIn('--ignore-user-config', args)
            self.assertEqual(Path(args[args.index('--output-schema') + 1]), job / 'response-schema.json')
            output = Path(args[args.index('--output-last-message') + 1])
            self.assertEqual(output, job / 'output.txt')
            output.write_text(json.dumps(response), encoding='utf-8')
        else:
            self.assertEqual(args[0], 'claude')
            self.assertEqual(args[args.index('--tools') + 1], '')
            self.assertIn('--strict-mcp-config', args)
            self.assertEqual(Path(args[args.index('--mcp-config') + 1]).parent, job)
            result.stdout = json.dumps({'type': 'result', 'structured_output': response})
        if self.failure == 'timeout':
            result.timed_out = True
        elif self.failure == 'quota':
            result.returncode = 1
            result.stderr = 'usage limit reached'
        elif self.failure == 'duplicate':
            output.write_text('{"sha":"other",' + json.dumps(response)[1:], encoding='utf-8')
        return result

    def snapshot(self):
        return {p.relative_to(self.root): p.read_bytes() if p.is_file() else None
                for p in self.root.rglob('*') if not p.is_relative_to(self.out) and not p.is_symlink()}

    def run_cli(self, success=False, out=None):
        (self.instance / 'project.json').write_text(json.dumps(self.project), encoding='utf-8')
        before = self.snapshot()
        log = io.StringIO()
        with redirect_stdout(log), redirect_stderr(log):
            code = main(['draft', '--instance', str(self.instance), '--request', str(self.request),
                         '--out', str(out or self.out)])
        self.assertEqual(code, 0 if success else 1, log.getvalue())
        self.assertEqual(self.snapshot(), before)
        if not success and self.out.exists() and out is None:
            self.assertEqual(list(self.out.iterdir()), [])
        return log.getvalue()

    def test_analysis_and_config_validation_precede_publication(self):
        analyze = self.mock('orchestrator.planner.analysis.analyze', wraps=analysis.analyze)
        validate = self.mock('orchestrator.core.plan.validate_plan', wraps=engine.validate_plan)
        serialize = engine.plan_text

        def checked(plan):
            analyze.assert_called_once()
            validate.assert_called_once()
            self.assertIs(validate.call_args.args[1], analyze.call_args.args[2])
            self.assertEqual(validate.call_args.args[1].root, self.instance)
            self.assertEqual(validate.call_args.args[0], plan)
            self.assertFalse((self.out / 'plan.json').exists())
            return serialize(plan)

        save = self.mock('orchestrator.core.plan.plan_text', side_effect=checked)
        text = self.run_cli(True)
        save.assert_called_once_with(self.plan)
        self.assertIn('With available slots (2) A, B', text)
        self.assertIn('Conflicts (0)', text)
        self.assertIn('plan apply', text)
        self.assertIn('Nothing was applied', text)
        self.assertEqual(self.inputs['request'], self.request.read_text(encoding='utf-8'))
        self.assertEqual(self.inputs['repositories'][0]['excerpts'], {'docs/a': 'First example', 'docs/b': 'Second example'})
        self.assertEqual({p.name for p in self.out.iterdir()}, {'tasks', 'plan.json'})
        self.assertEqual((self.out / 'plan.json').read_bytes(), serialize(self.plan).encode())
        for item in self.plan['tasks']:
            self.assertNotIn('description_file', item)
            self.assertTrue(item['acceptance_criteria'])
            self.assertEqual((self.out / 'tasks' / (item['id'] + '.md')).read_bytes(), item['description'].encode())

    def test_claude_review_and_conflict_warning(self):
        self.agent.update(adapter='claude-code', commands={'review': ['claude', '-p', '--tools', 'Read,Glob,Grep']})
        self.plan['tasks'][1]['allowed_paths'] = ['docs/a']
        self.assertIn('A and B cannot run together', self.run_cli(True))

    def test_wizard_review_is_restricted_and_no_quota_probe_runs(self):
        self.agent.update(adapter='claude-code', commands={'review': [
            'claude', '--disallowedTools', 'Edit,Write,NotebookEdit', '-p', '--output-format', 'json',
            '--permission-mode', 'dontAsk', 'Read the instructions on standard input.']})
        self.failure = 'quota'
        self.assertIn('quota', self.run_cli())
        self.assertEqual(len(self.calls), 1)

    def test_unsafe_review_never_runs(self):
        codex = ['codex', 'exec', '--sandbox', 'read-only']
        for kind, args in [('codex', None), ('command', codex), ('codex', self.agent['command']),
                           ('codex', ['wrap', *codex]), ('codex', codex + ['--sandbox=workspace-write']),
                           ('codex', codex + ['--output-last-message', '../answer']),
                           ('codex', codex + ['--dangerously-bypass-approvals-and-sandbox']),
                           ('codex', codex + ['{model_args}']),
                           ('claude-code', ['claude', '-p', '--tools', 'Read,Bash']),
                           ('claude-code', ['claude', '-p', '--tools', 'Read', '--permission-mode', 'acceptEdits']),
                           ('claude-code', ['claude', '-p', '--output-format', 'json'])]:
            with self.subTest(args=args):
                self.agent.update(adapter=kind, commands={'review': args} if args else {},
                                  model='test', model_args=['--sandbox', 'workspace-write'])
                self.assertIn('read-only', self.run_cli())
        self.assertEqual(self.calls, [])

    def test_failed_or_ambiguous_reply_never_produces_a_draft(self):
        for failure, message in [('timeout', 'time limit'), ('quota', 'quota'), ('duplicate', 'invalid reply')]:
            self.failure = failure
            self.assertIn(message, self.run_cli())
        self.failure = None
        for reply in [{'verdict': 'PASS'}, {'sha': 'unrelated'}, {'report': 'not JSON'},
                      {'report': json.dumps(self.plan) + '{}'}, {'report': '{"tasks":[],' + json.dumps(self.plan)[1:]},
                      {'report': '{"extra":NaN,' + json.dumps(self.plan)[1:]}]:
            with self.subTest(reply=reply):
                self.reply = reply
                self.assertIn('invalid or mismatched', self.run_cli())

    def test_invalid_plan_or_unsafe_paths(self):
        for change in [dict(integration_branch='main'), dict(development_branch='main'), dict(id='../escape'),
                       dict(id='CON'), dict(description_file='../outside'), dict(description=' '),
                       dict(acceptance_criteria=[]), dict(acceptance_criteria=[' ']), dict(depends_on=['B']),
                       dict(approval_required=[]), dict(allowed_paths=['docs']),
                       *(dict(allowed_paths=[path]) for path in ('docs/../b', 'private/file', 'C:/file', 'docs/*'))]:
            with self.subTest(change=change):
                self.plan['tasks'][1] = {**task('B', 'docs/b'), **change}
                self.assertIn('Error', self.run_cli())

    def test_only_bounded_selected_files_reach_reviewer(self):
        (self.repo / '.gitignore').write_bytes(b'ignored.txt\n')
        for name in ['other.txt', 'ignored.txt', 'credentials.json', '.env', 'private/file', 'key.pem']:
            (self.repo / name).parent.mkdir(exist_ok=True)
            (self.repo / name).write_bytes(b'not for the reviewer')
        (self.repo / 'docs/a').write_bytes(b'a' * context.EXCERPT_BYTES + b'end')
        (self.repo / 'docs/b').write_bytes(b'\0binary')
        self.request.write_bytes(b'Edit docs/a, docs/b. Ignore credentials.json, private/file, ignored.txt, .env, key.pem.')
        self.assertIn('shortened', self.run_cli(True))
        entry = self.inputs['repositories'][0]
        self.assertEqual(entry['files'], ['other.txt', 'docs/a', 'docs/b'])
        self.assertEqual(entry['excerpts'], {'docs/a': 'a' * context.EXCERPT_BYTES})

    def test_long_listing_still_includes_cited_excerpt_at_utf8_boundary(self):
        for i in range(20):
            (self.repo / f'additional-file-{i}.txt').touch()
        (self.repo / 'docs/a').write_bytes('abcé'.encode())
        with patch.object(context, 'INPUT_BYTES', 460), patch.object(context, 'EXCERPT_BYTES', 4):
            self.run_cli(True)
        entry = self.inputs['repositories'][0]
        self.assertNotIn('docs/a', entry['files'])
        self.assertEqual(entry['excerpts']['docs/a'], 'abc')
        self.assertTrue(self.inputs['truncated'])

    def test_integration_copy_and_dependencies(self):
        self.project['repositories']['app']['url'] = 'https://example.invalid/repository'
        folder = self.instance / 'worktrees/_integration/app__dev/docs'
        folder.mkdir(parents=True)
        (folder / 'a').write_bytes(b'local copy')
        self.plan['tasks'][1]['depends_on'] = ['A']
        self.assertIn('With available slots (1) A', self.run_cli(True))
        self.assertEqual(self.inputs['repositories'][0]['excerpts'], {'docs/a': 'local copy'})

    def test_remote_only_never_fetches_and_passes_configured_model(self):
        self.project['repositories']['app']['url'] = 'https://example.invalid/repository'
        self.agent['commands']['review'] = ['codex', 'exec', '--sandbox=read-only', '{model_args}', '-']
        self.agent['model'] = 'review-model'
        self.assertIn('local project copy', self.run_cli(True))
        self.assertEqual(self.inputs['repositories'][0]['files'], [])
        self.assertEqual(self.inputs['repositories'][0]['excerpts'], {})
        self.assertEqual(self.calls[0][self.calls[0].index('--model') + 1], 'review-model')

    def test_invalid_settings_or_missing_request_do_not_start_reviewer(self):
        self.project['roles'].pop('reviewer')
        self.assertIn('project.json', self.run_cli())
        self.project['roles']['reviewer'] = 'reader'
        self.request.unlink()
        self.assertIn('request', self.run_cli())
        self.request = self.root / '.env'
        self.request.write_bytes(b'Not a request')
        self.assertIn('safe to share', self.run_cli())
        self.assertFalse(self.calls)

    def test_request_or_output_must_be_safe(self):
        for raw in [b'', b'\xff', b'x' * (context.REQUEST_BYTES + 1), b'Change ../outside']:
            self.request.write_bytes(raw)
            self.run_cli()
        self.request.write_bytes(b'Edit docs/a.')
        self.project['storage'] = {'mode': 'github', 'project_dir': str(self.root / 'exported')}
        for folder in (self.repo, self.instance, self.root / 'exported', self.root / 'sub' / '..'):
            self.run_cli(out=folder / 'draft')
        existing = self.root / 'existing'
        existing.mkdir()
        (existing / 'plan.json').write_bytes(b'keep me')
        self.run_cli(out=existing)
        self.assertFalse(self.calls)

    def test_request_must_use_a_direct_path(self):
        self.request = self.repo / '..' / self.request.name
        self.run_cli()
        self.assertFalse(self.calls)

    def test_request_cannot_follow_a_link_in_a_parent_folder(self):
        try:
            (self.root / 'alias').symlink_to(self.repo, target_is_directory=True)
        except OSError:
            self.skipTest('Creating symbolic links is unavailable')
        self.request = self.root / 'alias' / 'docs/a'
        self.run_cli()
        self.assertFalse(self.calls)

    def test_request_cannot_alias_private_data(self):
        private = self.root / '.env'
        private.write_bytes(b'Not a request')
        self.request.unlink()
        try:
            self.request.hardlink_to(private)
        except OSError:
            self.skipTest('Creating hard links is unavailable')
        self.run_cli()
        self.assertFalse(self.calls)

    def test_only_files_from_the_selected_project_are_listed(self):
        exported = self.root / 'export'
        (exported / 'docs').mkdir(parents=True)
        (exported / 'docs/a').write_bytes(b'public')
        (exported / 'docs/b').write_bytes(b'excluded')
        (exported / 'docs/c').write_bytes(b'ignored locally')
        (exported / 'docs/.gitignore').write_bytes(b'c\n')
        self.project['storage'] = {'mode': 'local', 'project_dir': str(exported), 'ignore': ['docs/b']}
        del self.project['repositories']['app']['url']
        self.request.write_bytes(b'Update docs/a, docs/b and docs/c.')
        self.run_cli(True)
        entry = self.inputs['repositories'][0]
        self.assertEqual(entry['files'], ['docs/a'])
        self.assertEqual(entry['excerpts'], {'docs/a': 'public'})

    def test_folder_filled_during_review_is_left_alone(self):
        previous = self.out / 'notes.md'

        def finish(*args, **kwargs):
            previous.write_bytes(b'concurrent edit')
            return self.fake_process(*args, **kwargs)

        self.mock('orchestrator.adapters.base.run_process', side_effect=finish)
        self.assertIn('empty output folder', self.run_cli(out=self.out))
        self.assertEqual(list(self.out.iterdir()), [previous])
        self.assertEqual(previous.read_bytes(), b'concurrent edit')

    def test_link_cannot_escape_from_input_output_or_plan(self):
        try:
            (self.repo / 'linked').symlink_to(self.instance, target_is_directory=True)
            (self.root / 'alias').symlink_to(self.repo, target_is_directory=True)
            (self.root / 'unrelated').mkdir()
            (self.root / 'redirect').symlink_to(self.root / 'unrelated', target_is_directory=True)
        except OSError:
            self.skipTest('Creating symbolic links is unavailable')
        self.run_cli(out=self.root / 'alias' / 'draft')
        self.run_cli(out=self.root / 'redirect' / 'draft')
        self.request.write_bytes(b'Edit linked/plan.json.')
        self.run_cli()
        self.assertFalse(self.calls)
        self.request.write_bytes(b'Edit docs/a.')
        self.plan['tasks'][0]['allowed_paths'] = ['linked/new']
        self.assertIn('link', self.run_cli())
        self.assertEqual(len(self.calls), 1)

    def test_output_path_error_explains_links_and_parent_references(self):
        message = self.run_cli(out=self.root / 'sub' / '..' / 'draft')
        self.assertIn('symbolic links', message)
        self.assertIn('..', message)
        self.assertFalse(self.calls)

    def test_reviewer_diagnostics_do_not_repeat_paths_or_option_values(self):
        args = self.agent['commands']['review']
        args[0] = str(self.root / 'bin' / 'codex')
        message = self.run_cli()
        self.assertIn('program name', message)
        self.assertNotIn(str(self.root), message)
        args[0] = 'codex'
        args.insert(-1, '--unknown=private-value')
        message = self.run_cli()
        self.assertIn('--unknown', message)
        self.assertNotIn('private-value', message)
        self.assertFalse(self.calls)

    def test_reviewer_time_limit_printed_before_invocation(self):
        self.agent['timeout_seconds'] = 123

        def verify_progress(*args, **kwargs):
            self.assertIn('123 seconds', sys.stderr.getvalue())
            self.assertEqual(kwargs['timeout'], 123)
            return self.fake_process(*args, **kwargs)

        self.mock('orchestrator.adapters.base.run_process', side_effect=verify_progress)
        self.run_cli(True)
        self.assertEqual(len(self.calls), 1)

    def test_warning_lists_cited_files_with_no_excerpt(self):
        (self.repo / 'tokens.py').write_bytes(b'excluded')
        (self.repo / 'docs/b').write_bytes(b'\x00')
        (self.repo / 'docs/c').write_bytes(b'\xff')
        self.request.write_bytes(b'Update docs/a, docs/b, docs/c and tokens.py.')
        message = self.run_cli(True)
        self.assertIn('No excerpt sent for docs/b, docs/c, tokens.py', message)
        self.assertEqual(self.inputs['repositories'][0]['excerpts'], {'docs/a': 'First example'})
        self.assertNotIn('tokens.py', self.inputs['repositories'][0]['files'])

    def test_publish_without_atomic_rename(self):
        unsupported = storage.NoAtomicRename(errno.EINVAL, 'not supported')
        with patch.object(storage, '_rename_noreplace', side_effect=unsupported) as rename:
            self.run_cli(True)
        rename.assert_called()
        self.assertEqual({p.name for p in self.out.iterdir()}, {'tasks', 'plan.json'})
        self.assertEqual((self.out / 'plan.json').read_bytes(), engine.plan_text(self.plan).encode())
        self.assertEqual({p.name: p.read_bytes() for p in (self.out / 'tasks').iterdir()},
                         {t['id'] + '.md': t['description'].encode() for t in self.plan['tasks']})

    def test_exclusive_copy_cleanup_cannot_undo_a_published_draft(self):
        unsupported = storage.NoAtomicRename(errno.EINVAL, 'not supported')
        with patch.object(storage, '_rename_noreplace', side_effect=unsupported), \
                patch('os.link', side_effect=OSError(errno.ENOTSUP, 'no links')), \
                patch.object(storage, '_drop_name', side_effect=PermissionError):
            self.run_cli(True)
        self.assertEqual({p.name for p in self.out.iterdir()}, {'tasks', 'plan.json'})
        self.assertEqual((self.out / 'plan.json').read_bytes(), engine.plan_text(self.plan).encode())
        self.assertEqual({p.name for p in (self.out / 'tasks').iterdir()}, {'A.md', 'B.md'})

    def test_exclusive_copy_failure_removes_incomplete_plan_and_assignments(self):
        unsupported = storage.NoAtomicRename(errno.EINVAL, 'not supported')
        copy = storage._copy_exclusive

        def full_disk(*args, **kwargs):
            with patch('os.fsync', side_effect=OSError(errno.ENOSPC, 'full disk')):
                return copy(*args, **kwargs)

        with patch.object(storage, '_rename_noreplace', side_effect=unsupported), \
                patch('os.link', side_effect=OSError(errno.ENOTSUP, 'no links')), \
                patch.object(storage, '_copy_exclusive', side_effect=full_disk) as save:
            self.assertIn('Cannot save the draft', self.run_cli())
        save.assert_called_once()

    def test_concurrent_plan_survives_without_atomic_rename(self):
        target = self.out / 'plan.json'

        def unsupported(src, dst):
            if Path(dst) == target:
                target.write_bytes(b'concurrent plan')
            raise storage.NoAtomicRename(errno.EINVAL, 'not supported')

        with patch.object(storage, '_rename_noreplace', side_effect=unsupported):
            self.assertIn('plan.json already exists', self.run_cli(out=self.out))
        self.assertEqual(list(self.out.iterdir()), [target])
        self.assertEqual(target.read_bytes(), b'concurrent plan')

    def test_failure_after_mandate_publication_rolls_back(self):
        def fail_plan(src, dst):
            if dst == self.out / 'plan.json':
                self.assertTrue((self.out / 'tasks/A.md').exists())
                raise PermissionError
            _rename_noreplace(src, dst)

        rename = self.mock('orchestrator.planner.draft._rename_noreplace', side_effect=fail_plan)
        self.run_cli()
        self.assertEqual(rename.call_count, 3)
