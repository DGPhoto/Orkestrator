"""Split installed plans with saved states and a simulated read-only reviewer."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from orchestrator.adapters.base import AgentResult, OK, TIMEOUT
from orchestrator.core import plan as engine
from orchestrator.core.util import sha256_bytes
from orchestrator.planner import context
from orchestrator.planner.__main__ import main


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding='utf-8')


def task(tid, path, **fields):
    return {'id': tid, 'title': tid, 'objective': 'Ready', 'description': 'Edit ' + path,
            'stream': 'work', 'priority': 'normal', 'repository': 'app', 'integration_branch': 'dev',
            'allowed_paths': [path], 'acceptance_criteria': ['Checks pass'], **fields}


class AssistedSplit(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        home = patch.object(Path, 'home', return_value=base / 'home')
        home.start()
        self.addCleanup(home.stop)
        self.root, self.repo, self.out = base / 'instance', base / 'repo', base / 'out'
        (self.repo / 'src').mkdir(parents=True)
        self.initial = self.root / 'plan.json'
        self.current = self.root / 'state' / 'plan' / 'current.json'
        self.states = self.root / 'state' / 'tasks'
        self.settings = self.root / 'project.json'
        self.project = {
            'project': {'id': 'example'},
            'repositories': {'app': {'url': str(self.repo), 'integration_branches': {'dev': {}},
                                     'forbidden': {'parts': ['private']}}},
            'workers': {'development': 2},
            'agents': {'writer': {'command': ['fake'], 'max_sessions': 2},
                       'reader': {'adapter': 'codex', 'command': ['fake'],
                                  'commands': {'review': ['codex', 'exec', '--sandbox', 'read-only', '-']}}},
            'roles': {'author': 'writer', 'reviewer': 'reader'},
            'validation': {'steps': [{'name': 'check', 'command': ['fake']}]}}
        save(self.settings, self.project)
        self.criteria = ['Search finds labels', 'Export keeps accents']
        self.parent = task('A', 'src/*', title='Search and export', description='Find and export labels.',
                           depends_on=['P'], validation=['check'], approval_required=[],
                           acceptance_criteria=self.criteria)
        self.tasks = [task('P', 'prior.md'), task('OLD', 'src/a.py', description='Unrelated work'),
                      self.parent, task('D', 'guide.md', depends_on=['A'])]
        self.plan = {'schema_version': 1, 'tasks': self.tasks}
        save(self.initial, {'schema_version': 1, 'tasks': [task('FIRST', 'initial.md')]})
        save(self.current, self.plan)
        save(self.states / 'P.json', {'status': 'DONE'})
        save(self.states / 'OLD.json', {'status': 'INTEGRATING', 'integrated_sha': 'abc'})
        self.parts = [{'title': title, 'description': 'Implement ' + title, 'allowed_paths': [name],
                       'acceptance_criteria': [criterion], 'depends_on': []}
                      for title, name, criterion in zip(('Search', 'Export'), ('src/a.py', 'src/b.py'), self.criteria)]
        self.report = None
        self.during_review = None
        guard = patch('subprocess.Popen', side_effect=AssertionError('unexpected process'))
        guard.start()
        self.addCleanup(guard.stop)
        factory = patch('orchestrator.adapters.make_adapter')
        self.adapter = factory.start()
        self.addCleanup(factory.stop)
        self.adapter.return_value.run.side_effect = self.review

    def review(self, mode, prompt, workdir, job):
        self.assertEqual(mode, 'review')
        self.assertTrue(workdir.is_relative_to(self.out) and job.is_relative_to(self.out))
        self.assertEqual(list(workdir.iterdir()), [])
        (job / 'log').write_bytes(b'private')
        payload = prompt.split('Input follows as JSON.\n')[1]
        self.assertLessEqual(len(payload.encode()), context.INPUT_BYTES)
        self.assertNotIn('Unrelated work', payload)
        self.assertNotIn(str(self.root), prompt)
        self.inputs = json.loads(payload)
        digest = sha256_bytes(payload.encode())
        self.assertIn(digest, prompt)
        if self.during_review:
            self.during_review()
        if self.report == TIMEOUT:
            return AgentResult(TIMEOUT)
        report = self.report or json.dumps({'parts': self.parts})
        return AgentResult(OK, structured={'sha': digest, 'verdict': 'DRAFT', 'report': report})

    def run_split(self, *args, expected=0, saved=False):
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        log = io.StringIO()
        with redirect_stdout(log), redirect_stderr(log):
            code = main(['split', '--instance', str(self.root), '--out', str(self.out), *args])
        self.assertEqual(code, expected, log.getvalue())
        if not self.during_review:
            self.assertEqual({p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}, before)
        files = [p.name for p in self.out.iterdir()] if self.out.exists() else []
        self.assertEqual(files, ['plan.json'] if saved else [], log.getvalue())
        return log.getvalue()

    def proposed(self):
        return engine.tasks_by_id(json.loads((self.out / 'plan.json').read_bytes()))

    def test_prose_uses_installed_plan_and_remaining_work_for_both_estimates(self):
        self.parent['description_file'] = 'assignment.md'
        (self.root / 'assignment.md').write_bytes(b'Keep keyboard shortcuts.')
        save(self.current, self.plan)
        for name in ('a.py', 'b.py', 'token.txt', '.hidden', 'ignored.py'):
            (self.repo / 'src' / name).write_bytes(b'No excerpts')
        (self.repo / '.gitignore').write_bytes(b'ignored.py\n')
        (self.repo / 'other.txt').touch()
        with patch.object(engine, 'validate_plan', wraps=engine.validate_plan) as validate:
            log = self.run_split('--task', 'A', '--assist', saved=True)
        self.assertEqual(validate.call_count, 2)
        self.assertTrue(all(call.args[1].root == self.root for call in validate.call_args_list))
        self.adapter.assert_called_once()
        name, cfg, _ = self.adapter.call_args.args
        self.assertEqual(name, 'reader')
        command = cfg['commands']['review']
        self.assertEqual(command[command.index('--sandbox') + 1], 'read-only')
        self.assertEqual(self.inputs['files'], ['src/a.py', 'src/b.py'])
        self.assertIn('Keep keyboard shortcuts.', self.inputs['description'])
        self.assertNotIn('No excerpts', str(self.inputs))
        before, after = log.split('\nAfter\n')
        self.assertIn(str(self.current), before)
        self.assertIn('With available slots (1) A', before)
        self.assertIn('With available slots (2) A1, A2', after)
        self.assertEqual(log.count('2 completed excluded'), 2)
        self.assertEqual(log.splitlines().count('Conflicts (0)'), 2)
        self.assertIn(engine.plan_hash(self.plan), log)
        self.assertIn('plan apply', log)
        proposed = self.proposed()
        self.assertEqual(proposed['P'], self.tasks[0])
        self.assertEqual(proposed['OLD'], self.tasks[1])
        self.assertEqual(proposed['D']['depends_on'], ['A1', 'A2'])
        for tid, part in zip(('A1', 'A2'), self.parts):
            for field in ('title', 'description', 'allowed_paths', 'acceptance_criteria'):
                self.assertEqual(proposed[tid][field], part[field])
            for field in ('depends_on', 'approval_required', 'validation'):
                self.assertEqual(proposed[tid][field], self.parent[field])
            self.assertNotIn('description_file', proposed[tid])
            self.assertIn(part['allowed_paths'][0], after)
            self.assertIn(part['acceptance_criteria'][0], after)

    def test_external_reference_in_assignment_allows_review_but_never_expands_scope(self):
        self.parent['description'] += ' Settings come from plan.json, which does not change.'
        self.parts[0]['description'] += '. Read settings from plan.json.'
        save(self.current, self.plan)
        self.assertIn('No split for A', self.run_split('--task', 'A'))
        self.adapter.assert_not_called()
        log = self.run_split('--task', 'A', '--assist', saved=True)
        self.assertRegex(log, r'Warning  A1 .*plan\.json')
        self.adapter.return_value.run.assert_called_once()
        self.assertIn('plan.json', self.inputs['description'])
        self.assertEqual(self.inputs['allowed_paths'], ['src/*'])
        self.assertEqual(self.proposed()['A1']['allowed_paths'], ['src/a.py'])

    def test_cited_directory_allows_review_but_parts_still_need_files(self):
        (self.repo / 'src' / 'labels').mkdir()
        self.parent['description'] = 'Find labels under src/labels. Export with src/b.py.'
        save(self.current, self.plan)
        self.assertIn('individual files', self.run_split('--task', 'A'))
        self.adapter.assert_not_called()
        self.parts[0]['allowed_paths'] = ['src/labels']
        self.assertIn('individual files', self.run_split('--task', 'A', '--assist', expected=1))
        self.parts[0]['allowed_paths'] = ['src/labels/a.py']
        self.run_split('--task', 'A', '--assist', saved=True)
        self.assertEqual(self.adapter.return_value.run.call_count, 2)
        self.assertEqual(self.proposed()['A1']['allowed_paths'], ['src/labels/a.py'])

    def test_external_reference_does_not_bypass_required_inputs(self):
        self.parent['description'] += ' Read plan.json.'
        for criteria in ([], [' '], [None]):
            self.parent['acceptance_criteria'] = criteria
            save(self.current, self.plan)
            self.assertIn('clear acceptance criteria', self.run_split('--task', 'A', '--assist'))
        self.parent.update(acceptance_criteria=self.criteria, description_file='missing.md')
        save(self.current, self.plan)
        self.assertIn('missing description file', self.run_split('--task', 'A', '--assist'))
        self.adapter.assert_not_called()

    def test_context_file_in_part_is_reported_and_preserved(self):
        self.parts[0]['description'] = 'Edit src/a.py to follow docs/STYLE.md.'
        after = self.run_split('--task', 'A', '--assist', saved=True).split('\nAfter\n')[1]
        self.assertRegex(after, r'Warning  A1 .*docs/STYLE\.md')
        self.assertIn(self.parts[0]['description'], after)
        self.assertNotIn('A1', after.split('Main warnings')[1].splitlines()[0])
        part = self.proposed()['A1']
        self.assertEqual(part['description'], self.parts[0]['description'])
        self.assertEqual(part['allowed_paths'], ['src/a.py'])
        prompt = self.adapter.return_value.run.call_args.args[1]
        self.assertIn('read-only', prompt.split('Input follows as JSON.')[0])

    def test_reference_to_another_part_is_not_a_write_instruction(self):
        self.parts[1]['description'] += '. Do not touch src/a.py, which belongs to the other part.'
        after = self.run_split('--task', 'A', '--assist', saved=True).split('\nAfter\n')[1]
        self.assertRegex(after, r'Warning  A2 .*src/a\.py')
        self.assertIn('With available slots (2) A1, A2', after)
        self.assertEqual(self.proposed()['A2']['allowed_paths'], ['src/b.py'])

    def test_explicit_edit_outside_part_names_the_part_and_file(self):
        self.parts[1]['description'] += '. Update `src/a.py` as well.'
        log = self.run_split('--task', 'A', '--assist', expected=1)
        self.assertRegex(log, r'Error  .*A2 .*src/a\.py')

    def test_planned_file_of_another_part_is_recognized_without_an_inventory(self):
        self.parent['allowed_paths'] = ['labels/*', 'src/*']
        self.parts[0]['allowed_paths'] = ['labels/index']
        save(self.current, self.plan)
        self.parts[1]['description'] = 'Edit labels/index.'
        self.assertIn('A2 asks to change labels/index', self.run_split('--task', 'A', '--assist', expected=1))
        self.parts[1]['description'] = 'Read labels/index for context. Implement export.'
        log = self.run_split('--task', 'A', '--assist', saved=True)
        self.assertRegex(log, r'Warning  A2 .*labels/index')
        self.assertEqual(self.proposed()['A2']['allowed_paths'], ['src/b.py'])

    def test_required_child_ids_are_checked_before_spending_reviewer_quota(self):
        for existing in ('A1', 'a2'):
            with self.subTest(existing=existing):
                save(self.current, {**self.plan, 'tasks': self.tasks + [task(existing, 'other.md')]})
                log = self.run_split('--task', 'A', '--assist', expected=1)
                self.assertIn(f'{existing} is already in the plan', log)
                self.adapter.assert_not_called()

    def test_changed_description_file_during_review_invalidates_the_split(self):
        self.parent['description_file'] = 'assignment.md'
        assignment = self.root / 'assignment.md'
        assignment.write_bytes(b'Keep keyboard shortcuts.')
        save(self.current, self.plan)
        self.during_review = lambda: assignment.write_bytes(b'Keep keyboard shortcuts and export filters.')
        log = self.run_split('--task', 'A', '--assist', expected=1)
        self.assertIn('description file for A changed', log)
        self.assertNotIn('export filters', self.inputs['description'])

    def test_description_must_match_analysis_before_request_with_either_line_ending(self):
        self.parent['description_file'] = 'assignment.md'
        (self.root / 'assignment.md').write_bytes(b'Keep shortcuts.\r\nKeep filters.\r\n')
        save(self.current, self.plan)
        with patch.object(context, 'read_request', return_value='New instructions.'):
            log = self.run_split('--task', 'A', '--assist', expected=1)
            self.assertIn('description file for A changed', log)
            self.adapter.assert_not_called()
        self.run_split('--task', 'A', '--assist', saved=True)
        self.assertIn('Keep shortcuts.\nKeep filters.\n', self.inputs['description'])

    def test_all_explicit_source_and_fallback_stay_local(self):
        self.parent['description'] = 'Find labels in src/a.py. Export from src/b.py.'
        save(self.initial, self.plan)
        self.current.write_bytes(b'{')
        self.assertIn(str(self.current), self.run_split('--task', 'A', expected=1))
        log = self.run_split('--task', 'A', '--plan', str(self.initial), '--all', saved=True)
        self.assertIn(str(self.initial), log)
        self.assertEqual(log.count('0 completed excluded'), 2)
        self.assertIn('OLD and A cannot run together', log)
        self.assertIn('OLD and A1 cannot run together', log)
        (self.out / 'plan.json').unlink()
        self.current.unlink()
        log = self.run_split('--task', 'A', '--assist', saved=True)
        self.assertIn(str(self.initial), log)
        self.assertEqual(log.count('2 completed excluded'), 2)
        self.adapter.assert_not_called()

    def test_completed_work_does_not_rank_or_trigger_a_review(self):
        self.tasks.append(task('B', 'src/b.py'))
        save(self.current, self.plan)
        self.assertIn('No large task', self.run_split('--assist'))
        for args in ([], ['--all']):
            self.assertIn('already complete', self.run_split('--task', 'OLD', '--assist', *args))
        self.assertIn('No split for A', self.run_split('--task', 'A'))
        self.adapter.assert_not_called()

    def test_started_tasks_and_unverifiable_state_never_split_even_with_all(self):
        for state in ({'started': True, 'status': 'READY'}, {'status': 'REVIEWING'},
                      {'started': False, 'job': {'step': 'develop'}}, {'status': 'FIXING'}):
            save(self.states / 'A.json', state)
            self.assertIn('already started', self.run_split('--task', 'A', '--assist', '--all'))
        save(self.states / 'A.json', {'id': 'B'})
        self.assertIn('Cannot verify', self.run_split('--task', 'A', '--assist'))
        self.adapter.assert_not_called()

    def test_overlap_lost_criterion_and_outside_files_block_publication(self):
        for fields, reason in [
                ({'allowed_paths': ['src/a.py']}, 'overlap'),
                ({'allowed_paths': ['src/A.py']}, 'overlap'),
                ({'acceptance_criteria': ['Different wording']}, 'missing an original'),
                ({'allowed_paths': ['lib/b.py']}, 'outside'),
                ({'allowed_paths': ['src/private/b.py']}, 'outside'),
                ({'allowed_paths': ['src/*']}, 'wildcards'),
                ({'allowed_paths': ['src/../b.py']}, 'parent folders'),
                ({'description': 'Change src/a.py.'}, 'files named'),
                ({'description_file': 'other.md'}, 'Each part'),
                ({'depends_on': ['D']}, 'dependencies'),
                ({'title': ' '}, 'nonempty')]:
            with self.subTest(fields=fields):
                self.report = json.dumps({'parts': [self.parts[0], {**self.parts[1], **fields}]})
                self.assertIn(reason, self.run_split('--task', 'A', '--assist', expected=1))

    def test_declared_order_allows_overlap_when_conflicts_improve(self):
        self.tasks.append(task('B', 'src/b.py'))
        save(self.current, self.plan)
        self.parts[1].update(allowed_paths=['src/a.py'], depends_on=['A1'])
        rejected = self.run_split('--task', 'A', '--assist')
        self.assertIn('The split adds steps', rejected)
        self.assertIn('Conflicts (0)', rejected)
        self.assertFalse((self.out / 'plan.json').exists())
        # Starting B earlier now also releases C.
        self.tasks.append(task('C', 'doc/c', depends_on=['B']))
        save(self.current, self.plan)
        log = self.run_split('--task', 'A', '--assist', saved=True)
        self.assertIn('Conflicts (1)', log)
        self.assertIn('Conflicts (0)', log)
        self.assertIn('Average parallelism increases', log)
        self.assertEqual(self.proposed()['A2']['depends_on'], ['P', 'A1'])
        for tid, part in zip(('A1', 'A2'), self.parts):
            self.assertEqual(self.proposed()[tid]['allowed_paths'], ['src/a.py'])
            self.assertEqual(self.proposed()[tid]['acceptance_criteria'], part['acceptance_criteria'])

    def test_cycle_and_valid_but_unhelpful_split_are_not_saved(self):
        self.parts[1]['depends_on'] = ['A1']
        log = self.run_split('--task', 'A', '--assist')
        self.assertIn('After', log)
        self.assertIn('No improvement', log)
        self.parts[0]['depends_on'] = ['A2']
        self.assertIn('circular dependencies', self.run_split('--task', 'A', '--assist', expected=1))

    def test_broken_reply_or_timeout_leaves_no_private_files(self):
        for report, reason in [('{', 'invalid'), ('{"parts":[],"parts":[]}', 'invalid'),
                               (TIMEOUT, 'time limit'), (json.dumps({'parts': self.parts[:1]}), '2 to 4'),
                               (json.dumps({'parts': self.parts * 3}), '2 to 4')]:
            with self.subTest(report=report):
                self.report = report
                self.assertIn(reason, self.run_split('--task', 'A', '--assist', expected=1))

    def test_over_limit_input_and_write_capable_command_never_launch(self):
        self.parent['description'] = 'x' * context.REQUEST_BYTES
        save(self.current, self.plan)
        self.assertIn('32 KiB', self.run_split('--task', 'A', '--assist', expected=1))
        self.parent['description'] = 'Find and export labels.'
        save(self.current, self.plan)
        self.project['agents']['reader']['commands']['review'][-2] = 'workspace-write'
        save(self.settings, self.project)
        self.assertIn('read-only', self.run_split('--task', 'A', '--assist', expected=1))
        self.adapter.assert_not_called()

    def test_recheck_after_review_detects_start_or_replaced_plan(self):
        self.during_review = lambda: save(self.states / 'A.json', {'started': True})
        self.assertIn('already started', self.run_split('--task', 'A', '--assist', expected=1))
        (self.states / 'A.json').unlink()
        self.during_review = lambda: save(self.current, {**self.plan, 'priorities': ['normal']})
        self.assertIn('source plan changed', self.run_split('--task', 'A', '--assist', expected=1))

    def test_fewer_conflicts_require_a_schedule_improvement(self):
        self.project['workers']['development'] = 1
        save(self.settings, self.project)
        self.tasks.extend([task('B', 'src/other.py'), task('C', 'src/more.py')])
        save(self.current, self.plan)
        log = self.run_split('--assist')
        self.assertIn('Conflicts (2)', log)
        self.assertIn('Conflicts (0)', log)
        self.assertEqual(log.count('Can start now  1 with available slots'), 2)
        self.assertIn('The split adds steps', log)
        self.assertFalse((self.out / 'plan.json').exists())
        self.project['workers']['development'] = 2
        save(self.settings, self.project)
        log = self.run_split('--assist', saved=True)
        self.assertIn('Average parallelism increases', log)
        tasks = self.proposed()
        self.assertIn('A1', tasks)
        self.assertEqual(tasks['D']['depends_on'], ['A1', 'A2'])
        for tid, part in zip(('A1', 'A2'), self.parts):
            self.assertEqual(tasks[tid]['allowed_paths'], part['allowed_paths'])
            self.assertEqual(tasks[tid]['acceptance_criteria'], part['acceptance_criteria'])

    def test_deterministic_split_rechecks_state_in_explicit_plan(self):
        self.parent['description'] = 'Find labels in src/a.py. Export from src/b.py.'
        save(self.initial, self.plan)
        save(self.states / 'A.json', {'status': 'BLOCKED_HUMAN', 'started': True})
        log = self.run_split('--plan', str(self.initial), '--task', 'A')
        self.assertIn('already started', log)
        self.adapter.assert_not_called()

    def test_empty_reply_and_unsafe_assignment_are_not_published(self):
        self.report = '{"parts":[]}'
        self.assertIn('no independent parts', self.run_split('--task', 'A', '--assist'))
        self.adapter.reset_mock()
        self.parent['description'] = 'Refer to ../notes.txt'
        save(self.current, self.plan)
        self.assertIn('without ../', self.run_split('--task', 'A', '--assist', expected=1))
        self.adapter.assert_not_called()

    def test_completed_dependent_cannot_be_rewritten(self):
        save(self.states / 'D.json', {'status': 'DONE'})
        self.assertIn('Cannot update dependencies for D', self.run_split('--task', 'A', '--assist', expected=1))

    def test_completion_during_review_cannot_count_as_an_improvement(self):
        self.tasks.append(task('B', 'src/other.py'))
        save(self.current, self.plan)
        self.during_review = lambda: save(self.states / 'B.json', {'status': 'DONE'})
        self.assertIn('Completed tasks changed', self.run_split('--task', 'A', '--assist', expected=1))
