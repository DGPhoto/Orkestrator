"""Local plan simulations. No services, agent commands or repository commands."""
import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from orchestrator.core import plan as engine
from orchestrator.planner import analysis
from orchestrator.planner.__main__ import main


def task(tid, path, **changes):
    return {'id': tid, 'title': tid, 'objective': 'Ready for review', 'description': 'Edit ' + path,
            'stream': 'work', 'priority': 'normal', 'repository': 'app', 'integration_branch': 'dev',
            'allowed_paths': [path], 'acceptance_criteria': ['Checks pass'], **changes}


class Split(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.instance = self.base / 'instance'
        self.repo = self.base / 'repository'
        self.out = self.base / 'suggestion'
        self.instance.mkdir()
        self.repo.mkdir()
        self.source = self.instance / 'plan.json'
        self.settings = self.instance / 'project.json'
        self.settings.write_text(json.dumps({
            'project': {'id': 'example'},
            'repositories': {'app': {'url': str(self.repo), 'integration_branches': {'dev': {}},
                                     'forbidden': {'prefixes': ['private/']}}},
            'roles': {'author': 'one', 'reviewer': 'two'},
            'agents': {'one': {'command': ['fake'], 'max_sessions': 2}, 'two': {'command': ['fake']}},
            'workers': {'development': 2},
            'validation': {'steps': [{'name': 'check', 'command': ['fake']}]}
        }), encoding='utf-8')
        self.parent = task('A', 'src/*',
                           description='Add search to src/a. Add export to src/x. Keep existing shortcuts.',
                           acceptance_criteria=['src/a finds labels', 'src/x exports tables', 'Checks pass'])
        self.tasks = [self.parent, task('B', 'src/b'), task('C', 'src/c'), task('D', 'doc/d', depends_on=['A'])]
        guard = patch('subprocess.Popen', side_effect=AssertionError('unexpected command'))
        guard.start()
        self.addCleanup(guard.stop)

    def write(self):
        self.source.write_text(engine.plan_text({'schema_version': 1, 'tasks': self.tasks}), encoding='utf-8')

    def snapshot(self):
        return {p.relative_to(self.base): p.read_bytes() if p.is_file() else None
                for folder in (self.instance, self.repo) for p in folder.rglob('*')}

    def run_split(self, *args, out=None, expected=0):
        before = self.snapshot()
        log = io.StringIO()
        with redirect_stdout(log), redirect_stderr(log):
            result = main(['split', '--instance', str(self.instance), '--out', str(out or self.out), *args])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(result, expected, log.getvalue())
        return log.getvalue()

    def proposed(self):
        plan = json.loads((self.out / 'plan.json').read_bytes())
        self.assertEqual(engine.validate_plan(plan)[0], [])
        return engine.tasks_by_id(plan)

    def test_published_example_and_independent_analysis(self):
        guide = Path(__file__).resolve().parents[1] / 'docs' / 'PLANNER.md'
        section = guide.read_text(encoding='utf-8').split('### Reproduce the two-slot example')[1].split('###')[0]
        settings, plan = re.findall(r'```json\n(.*?)\n```', section, flags=re.DOTALL)
        self.settings.write_text(settings, encoding='utf-8')
        self.source.write_text(plan, encoding='utf-8')
        before, after = self.run_split('--task', 'A').split('\nAfter\n')
        self.assertIn('Conflicts (2)', before)
        self.assertIn('With available slots (1) A', before)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(['analyze', '--instance', str(self.instance),
                                   '--plan', str(self.out / 'plan.json')]), 0)
        self.assertIn(output.getvalue(), after)
        self.assertIn('Conflicts (0)', after)
        self.assertIn('With available slots (2) A1, A2', after)
        self.assertEqual(self.proposed()['D']['depends_on'], ['A1', 'A2'])

    def test_example_rechecks_copy_with_settings_and_shows_both_estimates(self):
        self.write()
        with patch.object(analysis, 'analyze', wraps=analysis.analyze) as analyze, \
                patch.object(engine, 'validate_plan', wraps=engine.validate_plan) as validate:
            log = self.run_split()
        self.assertEqual(analyze.call_count, 2)
        original, candidate = [call.args[0] for call in analyze.call_args_list]
        self.assertEqual(original['tasks'], self.tasks)
        self.assertIsNot(original, candidate)
        self.assertEqual(validate.call_count, 2)
        self.assertEqual([call.args[0] for call in validate.call_args_list], [original, candidate])
        self.assertTrue(all(call.args[1].root == self.instance for call in validate.call_args_list))
        before, after = log.split('\nAfter\n')
        for fragment in ('Before', 'Conflicts (2)', 'With available slots (1) A', 'Allowed paths  src/*',
                         'Depends on A ', 'src/a finds labels', 'src/x exports tables'):
            self.assertIn(fragment, before)
        for fragment in ('Conflicts (0)', 'Theoretical (4) A1, A2, B, C', 'With available slots (2) A1, A2',
                         'Depends on A1, A2', 'Allowed paths  src/a', 'Allowed paths  src/x',
                         'src/a finds labels', 'src/x exports tables', 'Nothing was applied'):
            self.assertIn(fragment, after)
        tasks = self.proposed()
        self.assertEqual(list(tasks), ['A1', 'A2', 'B', 'C', 'D'])
        self.assertEqual(tasks['D']['depends_on'], ['A1', 'A2'])
        for index, name in enumerate(('src/a', 'src/x')):
            child = tasks[f'A{index+1}']
            self.assertEqual(child['allowed_paths'], [name])
            self.assertEqual(child['acceptance_criteria'], [self.parent['acceptance_criteria'][index], 'Checks pass'])
            self.assertIn('Keep existing shortcuts.', child['description'])
            self.assertIn(self.parent['objective'], child['objective'])
            self.assertIn(name, child['description'])
        self.assertEqual((self.out / 'plan.json').read_bytes(), engine.plan_text(candidate).encode())
        other = self.base / 'another'
        self.run_split('--task', 'A', out=other)
        self.assertEqual((other / 'plan.json').read_bytes(), (self.out / 'plan.json').read_bytes())

    def test_no_invented_goals_or_unassigned_checks(self):
        for description, criteria in [
                ('Synchronize src/a and src/x.', ['The two files match']),
                ('src/a\nsrc/x', ['The two files match']),
                ('File 1 src/a\nFile 2 src/x', ['The two files match']),
                (self.parent['description'], ['src/a and src/x agree']),
                (self.parent['description'], ['src/a finds labels']),
                (self.parent['description'], ['Review src/other']),
                (self.parent['description'], []),
                ('Edit src/a. Update private/key.', ['Checks pass'])]:
            with self.subTest(description=description, criteria=criteria):
                self.parent.update(description=description, acceptance_criteria=criteria)
                self.write()
                log = self.run_split()
                self.assertIn('No split for A', log)
                self.assertIn('A and B cannot run together', log)
                self.assertIn('No proposal saved', log)
                self.assertFalse(self.out.exists())

    def test_separate_criteria_can_explain_repeated_labels(self):
        self.parent.update(description='File 1 src/a\nFile 2 src/x')
        self.write()
        self.run_split()
        tasks = self.proposed()
        self.assertIn('src/a finds labels', tasks['A1']['objective'])
        self.assertIn('src/x exports tables', tasks['A2']['objective'])

    def test_one_objective_can_bind_otherwise_separate_instructions(self):
        self.parent['objective'] = 'Keep src/a and src/x in sync.'
        self.write()
        self.assertIn('No split for A', self.run_split('--task', 'A'))
        self.assertFalse(self.out.exists())

    def test_objectives_can_explain_file_list_without_cross_assigning_work(self):
        self.parent.update(description='src/a\nsrc/x', acceptance_criteria=['Checks pass'],
                           objective='Search in src/a. Export from src/x. Keep existing labels.')
        self.write()
        log = self.run_split()
        self.assertIn('Original plan identifier  ' + engine.plan_hash(json.loads(self.source.read_bytes())), log)
        tasks = self.proposed()
        for tid, goal, other in [('A1', 'Search in src/a.', 'src/x'), ('A2', 'Export from src/x.', 'src/a')]:
            self.assertIn(goal, tasks[tid]['objective'])
            self.assertIn('Keep existing labels.', tasks[tid]['objective'])
            self.assertNotIn(other, tasks[tid]['objective'])

    def test_directory_is_not_an_individual_file(self):
        (self.repo / 'src' / 'a').mkdir(parents=True)
        self.write()
        self.assertIn('individual files', self.run_split())
        self.assertFalse(self.out.exists())

    def test_file_mandate_preserves_constraints_and_transitive_order(self):
        self.parent.update(description='Keep labels short.', description_file='goals.md',
                           development_branch='work/custom', depends_on=['P'], shared_resources=['catalog'],
                           approval_required=[{'role': 'operator', 'id': 'OK', 'stage': 'integrate'}],
                           validation=['check'], required_roles=['author'], commit_prefix='edit')
        self.tasks += [task('P', 'prior'), task('E', 'src/a', depends_on=['D'])]
        self.tasks[1]['independent_of'] = ['A']
        self.write()
        self.assertIn('missing description file', self.run_split('--task', 'A'))
        self.assertFalse(self.out.exists())
        (self.instance / 'goals.md').write_text('Add search to src/a and src/index.\nAdd export to src/x.',
                                                encoding='utf-8')
        rejected = self.run_split('--task', 'A')
        self.assertIn('The split adds steps', rejected)
        self.assertFalse(self.out.exists())
        # B and C can use the second slot while the children share the catalog.
        self.tasks[1]['depends_on'] = self.tasks[2]['depends_on'] = ['P']
        self.tasks.append(task('F', 'doc/f', depends_on=['C']))
        self.write()
        log = self.run_split('--task', 'A')
        self.assertIn('Average parallelism increases', log)
        tasks = self.proposed()
        for tid in ('A1', 'A2'):
            for field in ('depends_on', 'shared_resources', 'validation', 'required_roles',
                          'approval_required', 'commit_prefix'):
                self.assertEqual(tasks[tid][field], self.parent[field])
            self.assertNotIn('description_file', tasks[tid])
            self.assertIn('Keep labels short.', tasks[tid]['description'])
        self.assertEqual(tasks['A1']['allowed_paths'], ['src/a', 'src/index'])
        self.assertEqual(tasks['A2']['development_branch'], 'work/custom-2')
        self.assertEqual(tasks['B']['independent_of'], ['A1', 'A2'])
        self.assertEqual(tasks['E']['depends_on'], ['D'])
        self.assertIn('All predecessors A1, A2, D, P', log)
        self.assertIn('A1 and A2 cannot run together because both use catalog', log)
        self.assertIn('Conflicts remain', log)
        self.assertIn('does not increase', log)

    def test_explicit_task_keeps_suspension_and_empty_override(self):
        self.parent.update(status='suspended', approval_required=[])
        self.write()
        self.assertIn('Use --task ID', self.run_split())
        self.assertFalse(self.out.exists())
        # A suspended task cannot improve the schedule. Inspect the checked copy.
        with patch.object(analysis, 'analyze', wraps=analysis.analyze) as analyze:
            log = self.run_split('--task', 'A')
        self.assertIn('No improvement', log)
        self.assertFalse(self.out.exists())
        tasks = engine.tasks_by_id(analyze.call_args.args[0])
        for tid in ('A1', 'A2'):
            self.assertEqual(tasks[tid]['status'], 'suspended')
            self.assertEqual(tasks[tid]['approval_required'], [])
        self.tasks = [self.parent, task('D', 'doc/d', depends_on=['A'])]
        self.parent.update(status='approved', shared_resources=['catalog'])
        self.write()
        self.assertIn('The split adds steps', self.run_split('--task', 'A'))
        self.assertFalse(self.out.exists())
        del self.parent['shared_resources']
        self.write()
        self.assertIn('Average parallelism increases', self.run_split('--task', 'A'))
        tasks = self.proposed()
        for tid in ('A1', 'A2'):
            self.assertEqual(tasks[tid]['status'], 'approved')
            self.assertEqual(tasks[tid]['approval_required'], [])

    def test_rank_by_conflicts_then_citations_and_skip_indivisible(self):
        self.tasks += [task('X', 'lib/*', description='Change lib/a and lib/b together.'),
                       task('Y', 'lib/y'), task('Z', 'lib/z'), task('W', 'lib/w'),
                       task('F', 'text/*', description='Edit text/a and text/b. Review text/c.'),
                       task('G', 'text/g'), task('H', 'text/h')]
        self.write()
        rejected = self.run_split('--task', 'F')
        self.assertIn('The split adds steps', rejected)
        self.assertFalse(self.out.exists())
        self.tasks.append(task('U', 'doc/u'))
        self.write()
        # A occupies one slot. F1 and F2 run in sequence, adding only fixed cost.
        rejected = self.run_split()
        comparison = rejected.split('Split F into F1, F2.')[1].split('Split A into')[0]
        self.assertIn('The estimated critical path takes the same time', comparison)
        self.assertIn('No improvement. The parts do not overlap', comparison)
        self.assertIn('fixed cost', comparison)
        self.assertNotIn('Average parallelism increases', comparison)
        self.assertIn('No proposal saved', rejected)
        self.assertFalse(self.out.exists())

        # Give both parts first access to the slots without changing the conflict ranking.
        plan = json.loads(self.source.read_bytes())
        plan['priorities'] = ['high', 'normal']
        engine.tasks_by_id(plan)['F']['priority'] = 'high'
        self.source.write_text(engine.plan_text(plan), encoding='utf-8')
        log = self.run_split().split('Tasks to check in order')[1]
        self.assertLess(log.index('X  Conflicts'), log.index('F  Conflicts'))
        self.assertLess(log.index('F  Conflicts'), log.index('A  Conflicts'))
        self.assertIn('No split for X', log)
        self.assertIn('Split F into F1, F2', log)
        self.assertIn('Average parallelism increases', log)
        self.assertIn('A', self.proposed())
        self.assertEqual(self.proposed()['F1']['allowed_paths'], ['text/a', 'text/b'])
        self.assertEqual(self.proposed()['F2']['allowed_paths'], ['text/c'])

    def test_large_task_uses_analysis_threshold_and_keeps_file_groups(self):
        self.tasks = [self.parent]
        paths = [f'src/f{i}' for i in range(10)]
        self.parent.update(description='Add labels to ' + ', '.join(paths[:5]) + '.\nTranslate ' + ', '.join(paths[5:]),
                           acceptance_criteria=['Checks pass'])
        self.write()
        self.assertIn('No large task', self.run_split())
        self.parent['description'] += ', src/f10'
        self.write()
        self.assertIn('Split A into A1, A2', self.run_split())
        self.assertEqual(self.proposed()['A1']['allowed_paths'], paths[:5])

    def test_invalid_inputs_and_invalid_simulation_never_publish(self):
        self.write()
        self.assertIn('Unknown task', self.run_split('--task', 'other', expected=1))
        self.tasks[1]['independent_of'] = 'A'
        self.write()
        self.assertIn('list of task IDs', self.run_split(expected=1))
        del self.tasks[1]['independent_of']
        self.tasks.append(task('a1', 'elsewhere'))
        self.write()
        self.assertIn('capital letters', self.run_split(expected=1))
        self.parent['depends_on'] = ['D']
        self.write()
        self.assertIn('circular dependencies', self.run_split(expected=1))
        self.source.write_text('{"tasks":[],"tasks":[]}', encoding='utf-8')
        self.assertIn('unique fields', self.run_split(expected=1))
        self.settings.unlink()
        self.assertIn('project.json', self.run_split(expected=1))
        self.assertFalse(self.out.exists())

    def test_destination_must_be_external_empty_and_direct(self):
        self.write()
        self.out.mkdir()
        occupied = self.out / 'plan.json'
        occupied.write_bytes(b'keep')
        for target in (self.instance / 'new', self.repo / 'new', self.out, self.base / 'dir' / '..' / 'new'):
            self.assertIn('Error', self.run_split(out=target, expected=1))
        self.assertEqual(occupied.read_bytes(), b'keep')
        link = self.base / 'link'
        try:
            link.symlink_to(self.repo, target_is_directory=True)
        except OSError:
            return  # Windows accounts may lack permission to create directory links.
        self.assertIn('symbolic links', self.run_split(out=link / 'new', expected=1))


if __name__ == '__main__':
    unittest.main()
