"""Read-only analysis of a simulated instance with an installed revision."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from orchestrator.planner.__main__ import main


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding='utf-8')


def task(tid, path, **fields):
    return {'id': tid, 'title': tid, 'description': 'Edit ' + path, 'objective': 'Ready',
            'stream': 'work', 'priority': 'normal', 'repository': 'app', 'integration_branch': 'dev',
            'allowed_paths': [path], 'acceptance_criteria': ['Checks pass'], **fields}


class InstanceAnalysis(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.root = base / 'instance'
        self.repo = base / 'repository'
        self.repo.mkdir()
        self.out = base / 'report.json'
        self.initial = self.root / 'plan.json'
        self.current = self.root / 'state' / 'plan' / 'current.json'
        self.states = self.root / 'state' / 'tasks'
        save(self.root / 'project.json', {
            'project': {'id': 'example'},
            'repositories': {'app': {'url': str(self.repo), 'integration_branches': {'dev': {}}}},
            'workers': {'development': 1},
            'agents': {'one': {'command': ['fake'], 'max_sessions': 2}, 'two': {'command': ['fake']}},
            'roles': {'author': 'one', 'reviewer': 'two'},
            'validation': {'steps': [{'name': 'check', 'command': ['fake']}]}})
        save(self.initial, {'schema_version': 1, 'tasks': [task('FIRST', 'first.md')]})
        self.tasks = [
            task('A', '*', description_file='missing.md'),
            task('B', 'src/*', depends_on=['A']),
            task('C', 'src/c.py', depends_on=['B']),
            task('D', 'src/c.py'),
            task('E', 'guide.md', depends_on=['A']),
            task('F', 'guide.md', depends_on=['E'])]
        save(self.current, {'schema_version': 1, 'tasks': self.tasks})
        save(self.states / 'A.json', {'id': 'A', 'status': 'DONE'})
        save(self.states / 'B.json', {'status': 'INTEGRATING', 'integrated_sha': 'abc123'})
        save(self.states / 'C.json', {'status': 'INTEGRATING', 'integrated_sha': None})
        guard = patch('subprocess.Popen', side_effect=AssertionError('unexpected command'))
        guard.start()
        self.addCleanup(guard.stop)

    def report(self, *args, expected=0):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = main(['analyze', '--instance', str(self.root), '--json', str(self.out), *args])
        self.assertEqual(code, expected, stdout.getvalue())
        return stdout.getvalue(), json.loads(self.out.read_bytes())

    def test_installed_plan_explicit_override_and_older_instance(self):
        text, data = self.report()
        self.assertEqual(data['plan_file'], str(self.current))
        self.assertIn(str(self.current), text)
        self.assertIn('C', [row['id'] for row in data['tasks']])
        text, data = self.report('--plan', str(self.initial))
        self.assertIn(str(self.initial), text)
        self.assertEqual(data['first_start']['theoretical'], ['FIRST'])
        self.current.write_text('{', encoding='utf-8')
        text, data = self.report(expected=1)
        self.assertIn(str(self.current), text)
        self.assertTrue(data['errors'])
        self.current.unlink()
        text, data = self.report()
        self.assertEqual(data['plan_file'], str(self.initial))
        self.assertEqual(data['first_start']['theoretical'], ['FIRST'])

    def test_completed_work_releases_dependencies_and_all_restores_full_plan(self):
        text, data = self.report('--plan', str(self.current))
        self.assertEqual([row['id'] for row in data['tasks']], list('CDEF'))
        self.assertEqual(data['excluded_completed'], 2)
        self.assertNotIn('missing.md', text)
        self.assertEqual(data['tasks'][0]['depends_on'], [])
        self.assertEqual(data['tasks'][-1]['ancestors'], ['E'])
        self.assertEqual(data['first_start']['theoretical'], ['C', 'E'])
        self.assertEqual(data['first_start']['limited'], ['C'])
        self.assertEqual([item['tasks'] for item in data['conflicts']], [['C', 'D']])
        text, data = self.report('--all')
        self.assertEqual(data['excluded_completed'], 0)
        self.assertEqual([row['id'] for row in data['tasks']], list('ABCDEF'))
        self.assertEqual(data['first_start']['theoretical'], ['A'])
        self.assertIn('missing.md', text)
        self.assertIn(['A', 'D'], [item['tasks'] for item in data['conflicts']])

    def test_unreadable_state_keeps_work_visible_and_all_done_is_valid(self):
        (self.states / 'C.json').write_text('{', encoding='utf-8')
        save(self.states / 'D.json', {'id': 'other', 'status': 'DONE'})
        text, data = self.report()
        self.assertEqual([row['id'] for row in data['tasks']], list('CDEF'))
        self.assertIn('C.json', text)
        self.assertIn('D.json', text)
        for tid in 'CDEF':
            save(self.states / f'{tid}.json', {'status': 'DONE'})
        text, data = self.report()
        self.assertEqual(data['excluded_completed'], 6)
        self.assertEqual(data['first_start']['limited'], [])
        self.assertEqual(data['tasks'], [])
        self.assertEqual(data['conflicts'], [])
        self.assertIn('Tasks remaining  0', text)

    def test_citations_require_file_evidence(self):
        (self.repo / 'Makefile').touch()
        (self.repo / 'example.unusual').touch()
        (self.repo / 'custom').mkdir()
        (self.repo / 'custom' / 'old').touch()
        self.tasks[2].update(
            allowed_paths=['src/*', 'generic'],
            description='Ignore 3.x, `4.0.0-rc1`, v1.2, governance.humans, workers.development, '
                        'on/off, `crash/riavvio`, foo/bar, generic and random.word. '
                        'Edit src/new, custom/new, "docs/two words", tests/test_check.py, '
                        'Makefile, example.unusual, project.json, README.md, setup.YAML and main.ts.')
        save(self.current, {'schema_version': 1, 'tasks': self.tasks})
        _, data = self.report('--plan', str(self.current))
        row = next(item for item in data['tasks'] if item['id'] == 'C')
        self.assertEqual(row['cited_files'], sorted([
            'src/new', 'custom/new', 'docs/two words', 'tests/test_check.py', 'Makefile',
            'example.unusual', 'project.json', 'README.md', 'setup.YAML', 'main.ts']))
        self.assertEqual(row['cited_count'], 10)
        self.assertFalse(any('Large task' in w for w in row['warnings']))

    def test_extension_words_are_not_file_names_without_a_dot(self):
        prose = 'Add the feature: read the config as JSON, keep the lock, then go on. Check `env` and C.'
        files = ['config.json', 'main.go', 'plan.lock']
        self.tasks[2].update(description=prose + ' Edit config.json, main.go and plan.lock.',
                             allowed_paths=files)
        self.tasks[3]['description'] = prose
        save(self.current, {'schema_version': 1, 'tasks': self.tasks})
        _, data = self.report()
        rows = {row['id']: row for row in data['tasks']}
        self.assertEqual(rows['C']['cited_files'], files)
        self.assertEqual(rows['C']['cited_count'], 3)
        self.assertEqual(rows['C']['outside_scope'], [])
        self.assertEqual(rows['D']['cited_files'], [])
        self.assertTrue(any('No file names found' in w for w in rows['D']['warnings']))

        (self.repo / 'config').touch()
        _, data = self.report()
        self.assertEqual(next(row['cited_files'] for row in data['tasks'] if row['id'] == 'D'), ['config'])

    def test_summary_history_and_thresholds_appear_once_before_tasks(self):
        self.tasks[3]['description'] = 'Edit other.py.'
        save(self.current, {'schema_version': 1, 'tasks': self.tasks})
        (self.repo / '.git').mkdir()
        with patch('orchestrator.planner.evidence.LocalGit.run',
                   side_effect=['src/c.py', 'c\tb\tfeat: A first\nb\ta\tfeat: B next']) as commands, \
                patch('orchestrator.planner.evidence.LocalGit.diff_paths',
                      side_effect=[['one', 'two'], ['one', 'two', 'three', 'four']]):
            text, data = self.report('--scope-ratio', '4', '--max-cited', '8')
        self.assertEqual(commands.call_count, 2)
        summary = '\n'.join(text.splitlines()[:6])
        for fragment in ('Tasks remaining  4', '2 completed excluded', 'Can start now  1',
                         'Conflicting pairs  1', 'Files outside the allowed paths (1)'):
            self.assertIn(fragment, summary)
        for fragment in ('3.0 changed', 'sample size 2', 'Size limit 8', 'Scope ratio 4x'):
            self.assertEqual(text.count(fragment), 1)
            self.assertLess(text.index(fragment), text.index('C  approved'))
        self.assertNotIn('A (2)', text)
        self.assertNotIn('B (4)', text)
        self.assertEqual(data['tasks'][0]['history']['median_changed'], 3)

    def test_branch_summaries_and_individual_change_counts(self):
        project = json.loads((self.root / 'project.json').read_bytes())
        project['repositories']['app']['integration_branches']['next'] = {}
        save(self.root / 'project.json', project)
        self.tasks[4]['integration_branch'] = 'next'
        save(self.current, {'schema_version': 1, 'tasks': self.tasks})
        sources = {('app', 'dev'): (set(), {'A': 2, 'B': 4}), ('app', 'next'): (set(), {'E': 7})}
        with patch('orchestrator.planner.analysis.evidence', return_value=sources):
            text, data = self.report('--all')
        self.assertEqual(text.count('History and limits'), 2)
        self.assertEqual([b['max_cited'] for b in data['baselines']], [10, 14])
        self.assertEqual(text.count('Files changed by this task'), 3)
        self.assertIn('Files changed by this task  7', text.split('E  approved')[1].split('F  approved')[0])
        self.assertNotIn('history', data['tasks'][4])

    def test_fifty_six_tasks_only_twelve_remaining(self):
        done = [task(f'OLD{i}', '*', description_file='missing.md') for i in range(44)]
        for item in done:
            save(self.states / (item['id'] + '.json'), {'id': item['id'], 'status': 'DONE'})
        todo = [task(f'NEW{i}', f'src/file{i}.py', depends_on=['OLD0']) for i in range(12)]
        save(self.current, {'schema_version': 1, 'tasks': done + todo})
        text, data = self.report()
        self.assertEqual(data['excluded_completed'], 44)
        self.assertEqual(len(data['tasks']), 12)
        self.assertEqual(data['first_start']['theoretical_count'], 12)
        self.assertEqual(data['conflicts'], [])
        self.assertNotIn('missing.md', text)
        self.assertIn('Main warnings  none', text)
