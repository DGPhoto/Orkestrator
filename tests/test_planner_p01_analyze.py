"""Plan analysis with local fixtures and a simulated history, without external commands."""
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from orchestrator.planner.__main__ import main


def task(tid, path, **changes):
    return {'id': tid, 'title': tid, 'description': 'Update the project.', 'objective': 'Ready',
            'priority': 'normal', 'stream': 'work', 'repository': 'app', 'integration_branch': 'dev',
            'allowed_paths': [path], 'acceptance_criteria': ['Checks pass'], **changes}


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding='utf-8')


class Analyze(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.instance = self.root / 'instance'
        self.repo = self.root / 'repository'
        self.repo.mkdir()
        self.out = self.root / 'reports' / 'result.json'
        self.plan = self.instance / 'plan.json'
        self.settings = self.instance / 'project.json'
        self.project = {
            'project': {'id': 'example'},
            'repositories': {'app': {'url': str(self.repo), 'integration_branches': {'dev': {}},
                                     'forbidden': {'prefixes': ['src/private/']}}},
            'roles': {'coder': 'one', 'reviewer': 'two'},
            'agents': {'one': {'command': ['fake'], 'max_sessions': 2}, 'two': {'command': ['fake']}},
            'workers': {'development': 2},
            'validation': {'steps': [{'name': 'check', 'command': ['fake']}]}}
        save(self.settings, self.project)
        self.tasks = [task('A', 'src/*'), task('B', 'src/b'), task('C', 'src/c'),
                      task('D', 'doc/d', depends_on=['A'])]
        guard = patch('subprocess.Popen', side_effect=AssertionError('unexpected command'))
        guard.start()
        self.addCleanup(guard.stop)

    def write_plan(self, path=None):
        save(path or self.plan, {'schema_version': 1, 'priorities': ['urgent', 'normal'], 'tasks': self.tasks})

    def run_cli(self, *args, output=True):
        stdout, stderr = io.StringIO(), io.StringIO()
        argv = ['analyze', '--instance', str(self.instance), *args]
        if output:
            argv += ['--json', str(self.out)]
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(argv)
        return code, stdout.getvalue() + stderr.getvalue()

    def report(self, *args, expected=0):
        code, text = self.run_cli(*args)
        self.assertEqual(code, expected, text)
        return text, json.loads(self.out.read_bytes())

    def snapshot(self):
        return {p.relative_to(self.root): p.read_bytes() if p.is_file() else None
                for folder in (self.instance, self.repo) for p in folder.rglob('*')}

    def test_conflicts_first_start_and_repeatable_json(self):
        self.write_plan()
        before = self.snapshot()
        text, data = self.report()
        self.assertEqual([(c['tasks'], c['reason']) for c in data['conflicts']],
                         [(['A', 'B'], 'both change src/b'), (['A', 'C'], 'both change src/c')])
        self.assertIn('A and B', text)
        self.assertIn('both change src/b', text)
        self.assertIn('A and C', text)
        self.assertIn('both change src/c', text)
        self.assertNotIn('B and C', text)
        self.assertIn('Warning', text)
        self.assertEqual(data['first_start']['theoretical'], ['A'])
        self.assertEqual(data['first_start']['limited'], ['A'])
        self.assertEqual(data['first_start']['limited_count'], 1)
        self.assertIn('With available slots (1) A', text)
        self.assertEqual(data['tasks'][3]['depends_on'], ['A'])
        original = self.out.read_bytes()
        self.assertEqual(self.report()[0], text)
        self.assertEqual(self.out.read_bytes(), original)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(list(self.out.parent.iterdir()), [self.out])

    def test_transitive_order_and_suspension(self):
        self.tasks[1]['depends_on'] = ['D']
        self.tasks[2]['status'] = 'suspended'
        self.write_plan()
        text, data = self.report()
        self.assertEqual(data['tasks'][1]['ancestors'], ['A', 'D'])
        self.assertEqual(data['conflicts'], [])
        self.assertNotIn('both change', text)
        self.assertEqual(data['first_start']['theoretical'], ['A'])

    def test_resources_are_local_to_repository(self):
        self.tasks = [task(t, t, shared_resources=['catalog']) for t in 'AB']
        self.write_plan()
        text, data = self.report()
        self.assertIn('both use catalog', text)
        self.assertEqual(data['conflicts'][0]['reasons'], ['shared resources: catalog'])
        self.project['repositories']['other'] = dict(self.project['repositories']['app'])
        save(self.settings, self.project)
        self.tasks[1]['repository'] = 'other'
        self.write_plan()
        self.assertEqual(self.report()[1]['conflicts'], [])

    def test_priority_then_id_and_both_limits(self):
        self.tasks = [task(t, t) for t in 'CBA'] + [task('Z', 'Z', priority='urgent')]
        self.write_plan()
        for workers, sessions in [(1, 3), (3, 1), (2, 3)]:
            self.project['workers']['development'] = workers
            self.project['agents']['one']['max_sessions'] = sessions
            save(self.settings, self.project)
            start = self.report()[1]['first_start']
            self.assertEqual(start['theoretical'], list('ZABC'))
            self.assertEqual(start['theoretical_count'], 4)
            self.assertEqual(start['limited'], list('ZABC')[:min(workers, sessions)])

    def test_cycle_and_bad_plans_stop_before_analysis(self):
        self.tasks[0]['depends_on'] = ['D']
        self.write_plan()
        before = self.snapshot()
        with patch('orchestrator.core.plan.ancestors', side_effect=AssertionError):
            text, data = self.report(expected=1)
        self.assertIn('circular dependencies', text)
        self.assertTrue(data['errors'])
        self.assertIsNone(data['first_start'])
        self.assertEqual(before, self.snapshot())
        self.tasks = [task('A', 'a', integration_branch='blocked')]
        self.write_plan()
        self.assertIn('integration branch not allowed', self.report(expected=1)[0])
        for raw in ('{', '{"schema_version":1,"tasks":[null]}', '[]'):
            self.plan.write_text(raw, encoding='utf-8')
            self.assertTrue(self.report(expected=1)[1]['errors'])
        self.plan.unlink()
        self.assertTrue(self.report(expected=1)[1]['errors'])

    def test_explicit_plan_no_config_and_missing_mandate(self):
        self.settings.unlink()
        other = self.root / 'candidate.json'
        self.tasks = [task('A', 'src/*', description_file='tasks/absent.md')]
        self.write_plan(other)
        text, data = self.report('--plan', str(other))
        self.assertIn('project.json', text)
        self.assertIn('tasks/absent.md', text)
        self.assertIsNone(data['first_start']['limited'])
        row = data['tasks'][0]
        self.assertIsNone(row['cited_count'])
        self.assertIsNone(row['allowed_count'])
        self.assertNotIn('history', row)
        self.assertEqual(data['first_start']['theoretical'], ['A'])
        self.assertNotIn('wide', text.lower())

    def test_mandate_sources_deduplication_and_repository_rules(self):
        self.tasks = [task('A', 'src/*', description='Change `src/a`, src/b and doc/readme.txt.',
                           description_file='tasks/a.md')]
        self.write_plan()
        folder = self.instance / 'tasks'
        folder.mkdir()
        (folder / 'a.md').write_text('Edit src/a, `src/private/x`, and `src/two words`. '
                                      'See https://example.invalid/info.txt', encoding='utf-8')
        text, data = self.report()
        row = data['tasks'][0]
        self.assertEqual(row['cited_files'], ['doc/readme.txt', 'src/a', 'src/b', 'src/private/x', 'src/two words'])
        self.assertEqual(row['outside_scope'], ['doc/readme.txt', 'src/private/x'])
        self.assertIn('outside', text)

    def test_size_boundary_and_override_without_json(self):
        for count in (10, 11):
            files = [f'f{i}.ext' for i in range(count)]
            self.tasks = [task('A', '*', description=', '.join(files))]
            self.write_plan()
            text, data = self.report('--max-cited', '10')
            self.assertEqual(data['tasks'][0]['cited_count'], count)
            self.assertEqual('large task' in text.lower(), count > 10)
        self.out.unlink()
        code, text = self.run_cli('--max-cited', '11', output=False)
        self.assertEqual(code, 0)
        self.assertNotIn('large task', text.lower())
        self.assertFalse(self.out.exists())

    def test_history_uses_revisions_and_distinct_files_per_task(self):
        self.tasks = [task('A', 'src/*', description='Edit src/a and src/b.')]
        self.write_plan()
        revisions = self.instance / 'state' / 'plan' / 'revisions'
        old = task('OLD', 'src/*', commit_prefix='old-work')
        unrelated = task('OTHER', '*', repository='elsewhere', commit_prefix='other')
        for n in ('0001', '0002'):
            save(revisions / f'{n}.json', {'plan': {'tasks': [old, unrelated]}})
        (self.repo / '.git').mkdir()
        (self.repo / 'src').mkdir()
        files = [f'src/{chr(97+i)}' for i in range(20)]
        for path in files:
            (self.repo / path).touch()
        before = self.snapshot()
        def fake_git(argv, **kwargs):
            self.assertEqual(kwargs['cwd'], self.repo)
            self.assertEqual(kwargs['env']['GIT_OPTIONAL_LOCKS'], '0')
            if 'ls-tree' in argv:
                self.assertIn('refs/heads/dev', argv)
                result = '\0'.join(files + ['src/private/hidden'])
            elif 'log' in argv:
                self.assertIn('refs/heads/dev', argv)
                result = ('c3\tc2\tother: OTHER ignore\nc2\tc1\told-work: OLD second\n'
                          'c1\tc0\told-work: OLD first\nc0\tbase\told-work-extra: ignore')
            else:
                self.assertIn('diff', argv)
                result = {('c1', 'c2'): 'src/b\0src/c\0', ('c0', 'c1'): 'src/a\0src/b\0'}[tuple(argv[-3:-1])]
            return subprocess.CompletedProcess(argv, 0, stdout=result.encode())

        with patch('subprocess.run', side_effect=fake_git):
            text, data = self.report()
        row = data['tasks'][0]
        self.assertEqual((row['allowed_count'], row['cited_count']), (20, 2))
        self.assertEqual(row['history']['sample'], [{'id': 'OLD', 'changed_count': 3}])
        self.assertIn('20 allowed', text)
        self.assertIn('2 cited', text)
        self.assertIn('3 changed', text)
        self.assertIn('Wide scope', text)
        with patch('subprocess.run', side_effect=FileNotFoundError):
            text, data = self.report('--scope-ratio', '11')
        row = data['tasks'][0]
        self.assertEqual((row['allowed_count'], row['cited_count']), (20, 2))
        self.assertNotIn('history', row)
        self.assertNotIn('Wide scope', text)
        self.assertEqual(self.snapshot(), before)

    def test_literal_counts_and_incomplete_mandate(self):
        files = [f'src/{i}' for i in range(20)]
        self.tasks = [task('A', '*', allowed_paths=files, description='Edit src/1 and src/2.')]
        self.write_plan()
        text, data = self.report()
        self.assertIn('Wide scope', text)
        self.assertEqual(data['tasks'][0]['allowed_count'], 20)
        self.tasks[0]['description_file'] = '../other.md'
        (self.root / 'other.md').write_text('src/3', encoding='utf-8')
        self.write_plan()
        text, data = self.report()
        self.assertEqual(data['tasks'][0]['cited_files'], ['src/1', 'src/2'])
        self.assertNotIn('Wide scope', text)

    def test_integration_copy_shared_prefix_and_calibrated_limit(self):
        self.project['repositories']['app']['url'] = 'https://example.invalid/repo'
        save(self.settings, self.project)
        self.tasks = [task('NEW', 'src/*', description=' '.join(f'src/{i}' for i in range(11))),
                      task('OLD', 'lib/*')]
        self.write_plan()
        folder = self.instance / 'worktrees' / '_integration' / 'app__dev'
        (folder / '.git').mkdir(parents=True)
        revisions = self.instance / 'state' / 'plan' / 'revisions'
        save(revisions / '0001.json', {'plan': {'tasks': [task('OTHER', '*', integration_branch='elsewhere')]}})
        (revisions / '0002.json').write_text('{', encoding='utf-8')

        def fake_git(argv, **kwargs):
            self.assertEqual(kwargs['cwd'], folder)
            self.assertEqual(kwargs['env']['GIT_ALLOW_PROTOCOL'], '')
            if 'ls-tree' in argv:
                result = 'src/1\0'
            elif 'log' in argv:
                result = ('d\tc\tfeat: OTHER skip\nc\tb\tfeat: OLD2 skip\n'
                          'b\ta\tfeat: OLD previous task\na\t\tfeat: NEW root')
            else:
                self.assertIn('diff', argv)
                self.assertEqual(argv[-3:], ['a', 'b', '--'])
                result = '\0'.join(f'lib/{i}' for i in range(6))
            return subprocess.CompletedProcess(argv, 0, stdout=result.encode())

        with patch('subprocess.run', side_effect=fake_git) as run:
            text, data = self.report()
            self.assertEqual(run.call_count, 3)
            self.assertEqual(data['tasks'][0]['thresholds']['max_cited'], 12)
            self.assertNotIn('Large task', text)
            self.assertNotIn('history', data['tasks'][1])
            self.assertIn('Large task', self.report('--max-cited', '10')[0])

    def test_invalid_field_types_are_plan_errors(self):
        for field, value in [('description', []), ('depends_on', ''), ('id', 25), ('shared_resources', [1])]:
            with self.subTest(field=field):
                self.tasks = [task('A', 'src/a', **{field: value})]
                self.write_plan()
                text, data = self.report(expected=1)
                self.assertIn(field, text)
                self.assertIsNone(data['first_start'])

    def test_text_recognition_and_unreadable_history(self):
        self.tasks = [task('A', '*', description='Edit README and ./src/one, e.g. `src/one`. '
                           'Ignore src/*, v1.2 and https://example.invalid/foo.txt.')]
        self.write_plan()
        (self.repo / '.git').mkdir()
        (self.repo / 'README').touch()
        with patch('subprocess.run', side_effect=subprocess.TimeoutExpired('git', 1)):
            _, data = self.report()
        self.assertEqual(data['tasks'][0]['cited_files'], ['README', 'src/one'])
        self.assertNotIn('history', data['tasks'][0])

    def test_output_must_be_external_even_on_error(self):
        self.write_plan()
        for target in [self.instance / 'extra' / 'result.json', self.repo / 'result.json', self.plan]:
            self.out = target
            before = self.snapshot()
            _, text = self.run_cli()
            self.assertIn('outside', text)
            self.assertEqual(self.snapshot(), before)
        self.tasks[0]['depends_on'] = ['D']
        self.write_plan()
        before = self.snapshot()
        self.assertNotEqual(self.run_cli()[0], 0)
        self.assertEqual(self.snapshot(), before)

    def test_external_plan_and_exported_project_are_protected(self):
        source = self.root / 'draft.json'
        self.write_plan(source)
        original = source.read_bytes()
        self.project['repositories']['app']['url'] = self.repo.as_uri()
        exported = self.root / 'project'
        self.project['storage'] = {'mode': 'github', 'project_dir': str(exported)}
        save(self.settings, self.project)
        for target in [source, self.repo / 'out.json', exported / 'out.json']:
            self.out = target
            code, text = self.run_cli('--plan', str(source))
            self.assertEqual(code, 0)
            self.assertIn('JSON was not saved', text)
            self.assertEqual(source.read_bytes(), original)
            self.assertFalse(exported.exists())
            self.assertEqual(list(self.repo.iterdir()), [])

    def test_failed_output_keeps_previous_report_and_cleans_up(self):
        self.write_plan()
        self.out.parent.mkdir()
        self.out.write_bytes(b'previous report')
        before = self.snapshot()
        with patch('orchestrator.planner.__main__.os.replace', side_effect=PermissionError):
            code, text = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn('JSON was not saved', text)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.out.read_bytes(), b'previous report')
        self.assertEqual(list(self.out.parent.iterdir()), [self.out])

    def test_symlinks_cannot_redirect_output_or_mandate(self):
        self.tasks = [task('A', 'a', description_file='link.md')]
        self.write_plan()
        external = self.root / 'external.md'
        external.write_text('elsewhere/file', encoding='utf-8')
        try:
            (self.instance / 'link.md').symlink_to(external)
            self.out.parent.symlink_to(self.repo, target_is_directory=True)
        except OSError:
            self.skipTest('Creating symbolic links is unavailable')
        code, text = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn('outside', text)
        self.assertIn('link.md', text)
        self.assertNotIn('elsewhere/file', text)
        self.assertFalse((self.repo / self.out.name).exists())
