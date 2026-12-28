"""Assisted dependencies and calibration against disposable integration history."""
import hashlib
import io
import json
import subprocess
import tempfile
import unittest
import zlib
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from orchestrator.planner.__main__ import main
from test_planner_p09_estimates import events, save, task, write_events


def history_copy(folder, branch='dev'):
    """Build fixed loose objects in a temporary directory without any Git write command."""
    metadata = folder / '.git'
    (metadata / 'refs/heads').mkdir(parents=True)
    (metadata / 'HEAD').write_bytes(f'ref: refs/heads/{branch}\n'.encode())

    def object_id(kind, content):
        raw = f'{kind} {len(content)}\0'.encode() + content
        oid = hashlib.sha1(raw, usedforsecurity=False).hexdigest()
        path = metadata / 'objects' / oid[:2] / oid[2:]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(zlib.compress(raw))
        return oid

    def commit(content, title, *parents):
        blob = object_id('blob', content)
        tree = object_id('tree', b'100644 file.txt\0' + bytes.fromhex(blob))
        headers = f'tree {tree}\n' + ''.join(f'parent {p}\n' for p in parents)
        who = 'human <human@example.invalid> 1700000000 +0000'
        return object_id('commit', f'{headers}author {who}\ncommitter {who}\n\n{title}\n'.encode())

    base = commit(b'old\n' * 50, 'Start')
    first = commit(b'new\n' * 150, 'Free form title', base)  # 150 additions + 50 deletions
    other = commit(b'other\n', 'feat: MERGED unrelated change', base)
    merged = commit(b'new\n' * 550, 'Combine work', first, other)  # 400 additions vs first
    (metadata / 'refs/heads' / branch).write_bytes((merged + '\n').encode())
    return first, merged


class PlannerP10(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        home = patch.object(Path, 'home', return_value=base / 'home')
        home.start()
        self.addCleanup(home.stop)
        self.root, self.out = base / 'instance', base / 'out'
        self.copy = self.root / 'worktrees/_integration/app__dev'
        self.plan = self.root / 'plan.json'
        self.report = base / 'report.json'
        save(self.root / 'project.json', {
            'project': {'id': 'example'},
            'repositories': {'app': {'url': 'https://example.invalid/repo', 'integration_branches': {'dev': {}}}},
            'workers': {'development': 2},
            'roles': {'author': 'writer', 'reviewer': 'reader'},
            'agents': {'writer': {'command': ['fake'], 'max_sessions': 2}, 'reader': {'command': ['fake']}},
            'validation': {'steps': [{'name': 'check', 'command': ['fake']}]}})
        save(self.plan, dict(schema_version=1, tasks=[task('NEW', estimate=2)]))

    def cli(self, command, *args, expected=0):
        log = io.StringIO()
        with redirect_stdout(log), redirect_stderr(log):
            code = main([command, '--instance', str(self.root), *map(str, args)])
        self.assertEqual(code, expected, log.getvalue())
        return log.getvalue()

    def split(self, dependencies, expected=0):
        parent = task('A', allowed_paths=['src/*'], description='Build a feature.', estimate=9,
                      depends_on=['P', 'Q'])
        save(self.plan, dict(schema_version=1, tasks=[
            task('P'), task('Q'), parent, task('NEXT', depends_on=['A']), task('OTHER')]))
        save(self.root / 'state/tasks/P.json', {'status': 'DONE'})
        save(self.root / 'state/tasks/OTHER.json', {'status': 'DONE'})
        parts = [dict(title=name, description='Implement ' + name, allowed_paths=[f'src/{name}.py'],
                      acceptance_criteria=['Checks pass'], depends_on=deps)
                 for name, deps in zip(('first', 'second', 'join'), dependencies)]
        original = self.plan.read_bytes()
        with patch('orchestrator.planner.reviewer.propose', return_value={'parts': parts}) as review:
            log = self.cli('split', '--assist', '--task', 'A', '--out', self.out, expected=expected)
        review.assert_called_once()
        self.assertEqual(original, self.plan.read_bytes())
        if expected:
            self.assertFalse((self.out / 'plan.json').exists())
        return log

    def test_inheritance_is_identical_for_repeated_and_omitted_prerequisites(self):
        self.split([['Q', 'P', 'Q'], [], ['A1', 'P', 'A2', 'A1']])
        proposed = (self.out / 'plan.json').read_bytes()
        deps = {t['id']: t.get('depends_on') for t in json.loads(proposed)['tasks']}
        self.assertEqual(deps['A1'], ['P', 'Q'])
        self.assertEqual(deps['A2'], ['P', 'Q'])
        self.assertEqual(deps['A3'], ['P', 'Q', 'A1', 'A2'])
        self.assertEqual(deps['NEXT'], ['A1', 'A2', 'A3'])
        self.out = self.out.with_name('second')
        self.split([[], [], ['A1', 'A2']])
        self.assertEqual((self.out / 'plan.json').read_bytes(), proposed)

    def test_new_and_unknown_dependencies_are_named_and_rejected(self):
        for dependency in ('OTHER', 'MISSING'):
            with self.subTest(dependency=dependency):
                log = self.split([['P', dependency], []], expected=1)
                self.assertIn(dependency, log.split('Error  ')[-1])

    def test_inherited_dependency_does_not_hide_a_cycle(self):
        log = self.split([['P', 'A2'], ['A1']], expected=1)
        self.assertIn('circular dependencies', log)

    def analyze(self):
        self.text = self.cli('analyze', '--json', self.report)
        return json.loads(self.report.read_bytes())

    def test_recorded_commits_use_first_parent_and_keep_event_counts(self):
        first, merged = history_copy(self.copy)
        prior = events('OLD', [3600, 360, 720, 180])
        prior[-1]['data'] = {'sha': first, 'branch': 'dev'}
        combined = events('MERGED', [3600, 360, 720, 180])
        combined[-1]['data'] = {'sha': merged, 'branch': 'dev'}
        measured = events('COUNTED', [3600, 360, 720, 180], 100)
        measured[-1]['data']['sha'] = merged
        write_events(self.root / 'logs/archive/events-001.jsonl', prior)
        write_events(self.root / 'logs/events.jsonl', combined + measured)
        save(self.plan, dict(schema_version=1, tasks=[task('MERGED'), task('NEW', estimate=2)]))
        save(self.root / 'state/tasks/MERGED.json', {'integrated_sha': merged})
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        with patch('subprocess.run', wraps=subprocess.run) as run:
            report = self.analyze()
        for call in run.call_args_list:
            self.assertEqual(call.kwargs['cwd'], self.copy)
            self.assertEqual(call.kwargs['env']['GIT_ALLOW_PROTOCOL'], '')
            self.assertEqual(call.kwargs['env']['GIT_NO_LAZY_FETCH'], '1')
            self.assertTrue({'ls-tree', 'diff', 'log'}.intersection(call.args[0]))
        c = report['calibration']
        self.assertEqual(c['line_sample_size'], 3)
        self.assertEqual(c['line_sources'], {'events': 1, 'git': 2})
        self.assertIn('1 from events', self.text)
        self.assertIn('2 from local Git history', self.text)
        self.assertEqual(c['hours_per_point'], 0.5)  # median of 0.5, 0.25 and 1
        self.assertEqual(report['simulation']['total_hours'], 1.35)
        original = self.report.read_bytes()
        self.analyze()
        self.assertEqual(original, self.report.read_bytes())
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()})

    def test_service_log_can_supply_missing_integration_identifier(self):
        _, merged = history_copy(self.copy)
        write_events(self.root / 'state/events.jsonl', events('OLD', [3600, 180, 180, 360]))
        log = self.root / 'logs/archive/orchestrator-001.log'
        log.parent.mkdir(parents=True)
        log.write_text(f'2026-01-01T10:00:00Z INFO     OLD          OLD: merged {merged[:12]} into dev\n',
                       encoding='utf-8')
        c = self.analyze()['calibration']
        self.assertEqual(c['hours_per_point'], 0.25)
        self.assertEqual(c['line_sources'], {'events': 0, 'git': 1})

    def test_old_branch_and_structured_service_log_without_matching_plan_task(self):
        project = self.root / 'project.json'
        config = json.loads(project.read_bytes())
        config['repositories']['app']['integration_branches']['old'] = {}
        save(project, config)
        first, _ = history_copy(self.copy.with_name('app__old'), 'old')
        write_events(self.root / 'state/events.jsonl', events('OLD', [3600, 180, 180, 360]))
        write_events(self.root / 'logs/events.jsonl', [
            dict(event='integrated', task='OLD', data={'sha': first, 'branch': 'old'})])
        report = self.analyze()
        self.assertEqual(report['calibration']['hours_per_point'], 0.5)
        self.assertEqual(report['calibration']['source'], 'state/events.jsonl')
        self.assertEqual([item['integration_branch'] for item in report['baselines']], ['dev'])

    def test_missing_commit_cannot_be_replaced_by_a_misleading_title(self):
        first, _ = history_copy(self.copy)
        valid = events('OLD', [3600, 180, 180, 360])
        valid[-1]['data'] = {'sha': first}
        missing = events('MERGED', [7200, 180, 180, 360])
        missing[-1]['data'] = {'sha': 'c' * 40}
        write_events(self.root / 'logs/events.jsonl', missing + valid)
        save(self.plan, dict(schema_version=1, tasks=[task('MERGED'), task('NEW')]))
        c = self.analyze()['calibration']
        self.assertEqual((c['sample_size'], c['line_sample_size']), (2, 1))
        self.assertEqual(c['hours_per_point'], 0.5)

    def test_only_commit_identifiers_from_integration_events_reach_the_diff(self):
        first, _ = history_copy(self.copy)
        prior = events('OLD', [3600, 180, 180, 360])
        prior[-3]['data'] = {'sha': first}  # A review may refer to a different candidate.
        prior[-1]['data'] = {'sha': 'HEAD'}
        write_events(self.root / 'logs/events.jsonl', prior)
        with patch('subprocess.run', wraps=subprocess.run) as run:
            c = self.analyze()['calibration']
        self.assertFalse(any('diff' in call.args[0] for call in run.call_args_list))
        self.assertEqual(c['line_sources'], {'events': 0, 'git': 0})

    def test_missing_repository_warns_and_keeps_median_and_fixed_cost(self):
        prior = events('OLD', [7200, 180, 180, 360])
        prior[-1]['data'] = {'sha': 'a' * 40}
        write_events(self.root / 'logs/events.jsonl', prior)
        with patch('subprocess.Popen', side_effect=AssertionError('unexpected command')):
            report = self.analyze()
        self.assertIn('No local repository', self.text)
        self.assertIn('median development time', self.text)
        self.assertEqual(report['calibration']['line_sample_size'], 0)
        self.assertEqual(report['calibration']['hours_per_point'], 2)
        self.assertEqual(report['simulation']['total_hours'], 4.2)
