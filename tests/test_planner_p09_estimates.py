"""Weighted plans from disposable instances, recorded events and simulated local history."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from orchestrator.planner.__main__ import main


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding='utf-8')


def task(tid, **extra):
    path = f'src/{tid}.py'
    return dict({'id': tid, 'title': tid, 'objective': 'Deliver changes', 'description': 'Edit ' + path,
                 'stream': 'work', 'priority': 'normal', 'repository': 'app', 'integration_branch': 'dev',
                 'allowed_paths': [path], 'acceptance_criteria': ['Checks pass']}, **extra)


def events(tid, durations, lines=None):
    records = []
    start = 0
    for (phase, end), seconds in zip([('develop', 'develop_done'), ('publish', 'validation_ok'),
                                      ('review', 'gate'), ('integrate', 'integrated')], durations):
        records.append(dict(task=tid, event='step_start', ts=start, data={'step': phase}))
        records.append(dict(task=tid, event=end, ts=start + seconds))
        start += seconds + 10000  # Idle time between jobs must not count.
    if lines is not None:
        records[-1]['data'] = {'changed_lines': lines}
    return records


def write_events(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(r) + '\n' for r in records) + '{"torn"', encoding='utf-8')


class WeightedPlanner(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / 'instance'
        self.repo = self.base / 'repo'
        (self.repo / 'src').mkdir(parents=True)
        self.out = self.base / 'proposal'
        self.report = self.base / 'report.json'
        self.plan = self.root / 'plan.json'
        save(self.root / 'project.json', {
            'project': {'id': 'example'},
            'repositories': {'app': {'url': str(self.repo), 'integration_branches': {'dev': {}}}},
            'workers': {'development': 2},
            'roles': {'author': 'writer', 'reviewer': 'reader'},
            'agents': {'writer': {'command': ['fake'], 'max_sessions': 3}, 'reader': {'command': ['fake']}},
            'validation': {'steps': [{'name': 'check', 'command': ['fake']}]}})
        for guard in (patch.object(Path, 'home', return_value=self.base / 'home'),
                      patch('subprocess.Popen', side_effect=AssertionError('unexpected command')),
                      patch('orchestrator.planner.reviewer.propose')):
            mock = guard.start()
            self.addCleanup(guard.stop)
        self.review = mock

    def cli(self, command, *args):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            result = main([command, '--instance', str(self.root), *map(str, args)])
        self.assertEqual(result, 0, output.getvalue())
        return output.getvalue()

    def analyze(self, *tasks):
        if tasks:
            save(self.plan, {'schema_version': 1, 'tasks': list(tasks)})
        self.text = self.cli('analyze', '--json', self.report)
        return json.loads(self.report.read_bytes())

    def three_parts(self, points):
        parent = task('A', allowed_paths=['src/*'], description='Build two features and connect them.',
                      estimate=points)
        save(self.plan, dict(schema_version=1, tasks=[parent]))
        original = self.plan.read_bytes()
        self.review.return_value = {'parts': [
            dict(title=name, description='Implement ' + name, allowed_paths=[f'src/{name}.py'],
                 acceptance_criteria=['Checks pass'], depends_on=['A1', 'A2'] if name == 'join' else [])
            for name in ('first', 'second', 'join')]}
        log = self.cli('split', '--assist', '--task', 'A', '--out', self.out)
        self.assertEqual(self.plan.read_bytes(), original)
        self.review.assert_called_once()
        return log

    def test_large_parallel_parts_and_final_step_save_time_and_reproduce_on_map(self):
        before, after = self.three_parts(9).split('\nAfter\n')
        self.assertIn('9.500 estimated hours', before)
        self.assertIn('7.000 estimated hours', after)
        self.assertIn('estimates, not promises', after)
        proposal = self.out / 'plan.json'
        self.assertEqual([t['estimate'] for t in json.loads(proposal.read_bytes())['tasks']], [3, 3, 3])
        self.assertIn(self.cli('analyze', '--plan', proposal, '--json', self.report), after)
        sim = json.loads(self.report.read_bytes())['simulation']
        self.assertEqual(sim['schedule'], [['A1', 'A2'], ['A3']])
        self.assertEqual(sim['critical_path'], ['A1', 'A3'])
        self.assertEqual(sim['total_hours'], 7)
        self.assertEqual(sim['work_hours'], 10.5)
        self.assertEqual(sim['weighted_average_parallelism'], 1.5)
        page = self.base / 'plan.html'
        self.cli('map', '--plan', proposal, '--out', page)
        html = page.read_text(encoding='utf-8')
        for fragment in ('Critical path · 7.000 estimated hours', 'A1 → A3', '3.000 points · 3.500 h',
                         'Weighted average parallelism · 1.50', 'Timing from defaults'):
            self.assertIn(fragment, html)

    def test_small_task_rejected_even_with_more_parallelism(self):
        log = self.three_parts(0.75)
        self.assertIn('1.250 estimated hours', log)
        self.assertIn('1.500 estimated hours', log)
        self.assertIn('No improvement', log)
        self.assertIn('fixed cost', log)
        self.assertIn('outweighs the development time saved', log)
        self.assertFalse((self.out / 'plan.json').exists())

    def test_tie_on_hours_uses_weighted_parallelism_even_with_an_extra_start_group(self):
        log = self.three_parts(1.5)
        self.assertIn('same time', log)
        self.assertIn('Average parallelism increases', log)
        self.assertTrue((self.out / 'plan.json').is_file())

    def use_three_slots(self):
        settings = self.root / 'project.json'
        config = json.loads(settings.read_bytes())
        config['workers']['development'] = 3
        save(settings, config)

    def split_beside_long_task(self, points, dependencies):
        self.use_three_slots()
        parent = task('A', allowed_paths=['feature/*'], description='Build a feature.', estimate=points)
        save(self.plan, dict(schema_version=1, tasks=[parent, task('B', estimate=10)]))
        self.review.return_value = {'parts': [
            dict(title=name, description='Implement ' + name, allowed_paths=[f'feature/{name}.py'],
                 acceptance_criteria=['Checks pass'], depends_on=deps)
            for name, deps in zip(('first', 'second', 'join'), dependencies)]}
        log = self.cli('split', '--assist', '--task', 'A', '--out', self.out)
        self.assertEqual(log.count('Critical path  B  |  10.500 estimated hours'), 2)
        return log

    def test_tie_rejects_parallel_parts_that_finish_later_due_to_fixed_cost(self):
        log = self.split_beside_long_task(0.75, [[], [], ['A1', 'A2']])
        self.assertIn('No improvement', log)
        self.assertIn('fixed cost', log)
        self.assertIn('1.000 hours of work', log)
        self.assertIn('1.500 h instead of 1.250 h', log)
        self.assertNotIn('Average parallelism increases', log)
        self.assertFalse((self.out / 'plan.json').exists())

    def test_tie_rejects_serial_parts_despite_higher_weighted_average(self):
        log = self.split_beside_long_task(0.75, [[], ['A1']])
        self.assertIn('Weighted average parallelism  1.12', log)
        self.assertIn('Weighted average parallelism  1.17', log)
        self.assertIn('No improvement', log)
        self.assertIn('do not overlap', log)
        self.assertIn('fixed cost', log)
        self.assertIn('0.500 hours of work', log)
        self.assertNotIn('Average parallelism increases', log)
        self.assertFalse((self.out / 'plan.json').exists())

    def test_tie_accepts_parallel_parts_that_finish_before_original_task(self):
        log = self.split_beside_long_task(9, [[], [], ['A1', 'A2']])
        self.assertIn('same time', log)
        self.assertIn('7.000 h instead of 9.500 h', log)
        proposal = json.loads((self.out / 'plan.json').read_bytes())
        sim = self.analyze(*proposal['tasks'])['simulation']
        self.assertEqual(sim['schedule'], [['A1', 'A2', 'B'], ['A3']])
        self.assertEqual(sim['timeline']['A3']['finish_hours'], 7)

    def test_automatic_split_skips_serial_parts_even_when_narrower_paths_let_them_start_early(self):
        self.use_three_slots()
        # C and E block F but not its parts. A shared resource still serializes F1 and F2.
        tasks = [task('B', estimate=15, allowed_paths=['doc/b.md'], description='Edit doc/b.md'),
                 task('C'), task('E', depends_on=['C']),
                 task('F', estimate=1, allowed_paths=['src/*'], shared_resources=['catalog'],
                      description='Index src/a.py. Export src/b.py.'),
                 task('G', estimate=3, allowed_paths=['lib/*'], depends_on=['F'],
                      description='Parse lib/a.py. Display lib/b.py.')]
        for tid in ('H', 'J'):
            tasks.append(task(tid, allowed_paths=[f'lib/{tid}.py'], description=f'Edit lib/{tid}.py',
                              depends_on=['F']))
        save(self.plan, dict(schema_version=1, tasks=tasks))
        log = self.cli('split', '--out', self.out)
        first, second = log.split('Split G into G1, G2.')
        self.assertIn('Split F into F1, F2.', first)
        self.assertIn('2.000 h instead of 5.000 h', first)
        self.assertIn('do not overlap', first)
        self.assertIn('same time', second)
        saved = json.loads((self.out / 'plan.json').read_bytes())
        self.assertEqual([t['id'] for t in saved['tasks']], ['B', 'C', 'E', 'F', 'G1', 'G2', 'H', 'J'])
        self.review.assert_not_called()

    def test_local_split_persists_proportional_shares_of_inferred_weight(self):
        parent = task('A', allowed_paths=['src/*'],
                      description='Index src/a.py and src/b.py. Export src/c.py.')
        weight = self.analyze(parent)['tasks'][0]['weight']
        self.cli('split', '--task', 'A', '--out', self.out)
        self.review.assert_not_called()
        children = json.loads((self.out / 'plan.json').read_bytes())['tasks']
        self.assertAlmostEqual(sum(t['estimate'] for t in children), weight)
        self.assertEqual(children[0]['estimate'], 2 * children[1]['estimate'])

    def test_scope_size_text_criteria_and_plan_override(self):
        item = task('A')
        initial = self.analyze(item)
        self.assertEqual(initial['tasks'][0]['weight'], 1.25)
        self.assertEqual(initial['calibration']['source'], 'defaults')
        self.assertEqual(initial['calibration']['sample_size'], 0)
        self.assertEqual(initial['tasks'][0]['estimated_hours'], 1.75)
        (self.repo / 'src/A.py').write_bytes(b'x' * 16384)
        item.update(allowed_paths=['src/*'], description_file='more.md',
                    acceptance_criteria=['Checks pass', 'Documentation complete'])
        (self.root / 'more.md').write_text('x' * 500, encoding='utf-8')
        self.assertEqual(self.analyze(item)['tasks'][0]['weight'], 3.5)
        for invalid in (False, 'large', -1, 0, 10 ** 400):
            item['estimate'] = invalid
            row = self.analyze(item)['tasks'][0]
            self.assertEqual(row['weight'], 3.5)
            self.assertIn('positive number', str(row['warnings']))
        item['estimate'] = 2.75
        row = self.analyze(item)['tasks'][0]
        self.assertEqual((row['weight'], row['weight_source'], row['estimated_hours']), (2.75, 'plan', 3.25))

    def test_refill_on_completion_respects_occupied_paths_and_traces_real_blockers(self):
        save(self.root / 'state/tasks/P.json', {'integrated_sha': 'merged'})
        result = self.analyze(task('P'), task('A', estimate=5), task('B', estimate=1, depends_on=['P']),
                              task('C', estimate=1, allowed_paths=['src/A.py']),
                              task('D', estimate=2, depends_on=['B']), task('E', estimate=1))
        sim = result['simulation']
        self.assertEqual(sim['schedule'], [['A', 'B'], ['D'], ['E'], ['C']])
        self.assertEqual(sim['timeline']['D'], {'start_hours': 1.5, 'finish_hours': 4})
        self.assertEqual(sim['timeline']['C']['start_hours'], 5.5)
        self.assertEqual(sim['critical_path'], ['A', 'C'])
        self.assertEqual(sim['critical_path_hours'], 7)
        self.assertEqual(sim['weighted_average_parallelism'], 12.5 / 7)
        self.assertEqual(sim['max_parallelism'], 2)
        original = self.report.read_bytes()
        self.analyze()
        self.assertEqual(self.report.read_bytes(), original)

    def test_history_medians_per_task_and_changed_lines_ignore_incomplete_jobs(self):
        records = events('OLD', [3600, 360, 720, 180], 50)
        records += events('NEXT', [10800, 1080, 1440, 540], 100)
        records += events('OPEN', [99999, 500, 300, 100], 1)[:-1]
        records += [dict(event='step_start', task='LOST', ts=1, data={'step': 'develop'}),
                    dict(event='start', ts=5), dict(event='develop_done', task='LOST', ts=5000),
                    dict(event='integrated', task='LOST', ts=6000)]
        write_events(self.root / 'state/events.jsonl', records)
        result = self.analyze(task('A', estimate=2))
        c = result['calibration']
        self.assertEqual((c['source'], c['sample_size'], c['line_sample_size']), ('state/events.jsonl', 2, 2))
        self.assertIn('2 completed tasks', self.text)
        self.assertEqual(c['median_hours']['develop'], 2)
        self.assertAlmostEqual(c['fixed_hours'], 0.6)
        self.assertEqual(c['hours_per_point'], 2.5)
        self.assertEqual(result['simulation']['critical_path_hours'], 5.6)
        first = self.report.read_bytes()
        self.analyze()
        self.assertEqual(self.report.read_bytes(), first)

    def test_partial_history_adds_retries_and_uses_defaults_only_for_missing_phases(self):
        records = [
            dict(task='OLD', event='step_start', ts='2026-01-01T10:00:00Z', data={'step': 'develop'}),
            dict(task='OLD', event='develop_done', ts='2026-01-01T10:30:00Z'),
            dict(task='OLD', event='step_start', ts='2026-01-01T11:00:00Z', data={'step': 'develop'}),
            dict(task='OLD', event='develop_done', ts='2026-01-01T12:00:00Z'),
            dict(task='OLD', event='step_start', ts='2026-01-01T12:30:00Z', data={'step': 'review'}),
            dict(task='OLD', event='gate', ts='2026-01-01T13:00:00Z'),
            dict(task='OLD', event='integrated', ts='2026-01-01T14:30:00Z')]
        write_events(self.root / 'logs/events.jsonl', records)
        result = self.analyze(task('A', estimate=2))
        c = result['calibration']
        self.assertEqual((c['sample_size'], c['line_sample_size']), (1, 0))
        self.assertEqual(c['hours_per_point'], 1.5)
        self.assertEqual(c['fixed_hours'], 0.75)
        self.assertIn('defaults for checks, integration', self.text)
        self.assertIn('median development time', self.text)
        self.assertEqual(result['simulation']['total_hours'], 3.75)

    def test_calibrated_fixed_cost_changes_decision_and_stays_frozen_during_review(self):
        path = self.root / 'state/events.jsonl'
        write_events(path, events('OLD', [3600, 1800, 3600, 1800], 100))

        def update_history(*args, **kwargs):
            write_events(path, events('NEW', [3600, 180, 360, 180], 100))
            return self.review.return_value

        self.review.side_effect = update_history
        log = self.three_parts(3)
        self.assertEqual(log.count('Fixed cost 2.000 h'), 2)
        self.assertIn('5.000 estimated hours', log)
        self.assertIn('6.000 estimated hours', log)
        self.assertIn('No improvement', log)
        self.assertFalse((self.out / 'plan.json').exists())

    def test_rotated_engine_log_and_branch_line_counts_without_file_contents(self):
        history = events('OLD', [3600, 180, 180, 360])
        write_events(self.root / 'logs/archive/events-001.jsonl', history[:3])
        write_events(self.root / 'logs/events.jsonl', history[3:])
        (self.repo / '.git').mkdir()
        save(self.root / 'state/tasks/OLD.json', {'status': 'DONE'})

        def read(folder, command, *args):
            self.assertEqual(folder, self.repo)
            if command == 'ls-tree':
                return '100644 blob abcd 16384\tsrc/A.py\x00'
            if command == 'log':
                return 'c\tb\tfeat: OLD change\n'
            self.assertEqual(command, 'diff')
            return '150\t50\tsrc/A.py\x00' if '--numstat' in args else 'src/A.py\x00'

        with patch('orchestrator.planner.evidence.LocalGit.run', side_effect=read):
            result = self.analyze(task('OLD'), task('A'))
        c = result['calibration']
        self.assertEqual((c['source'], c['line_sample_size']), ('logs/events.jsonl', 1))
        self.assertEqual(c['hours_per_point'], 0.5)
        self.assertEqual(result['tasks'][0]['weight'], 2.25)
        self.assertEqual(result['simulation']['total_hours'], 1.325)
