"""M22: files that tasks extend together, and extensions approved by a person. Only data: no Git, no clock."""
import copy
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from orchestrator.core import plan as plans
from orchestrator.core import shared_paths as sp
from orchestrator.core.config import ProjectConfig
from orchestrator.planner import draft

ROOT = Path(__file__).resolve().parents[1]
SHARED = 'tests/test_shared.py'
NOW = '2026-01-02T03:04:05Z'


def task(tid, *paths, **extra):
    return dict(id=tid, title=tid, description='Work.', objective='Ready', stream='work', priority='normal',
                repository='app', integration_branch='dev', allowed_paths=list(paths),
                acceptance_criteria=['Checks pass'], **extra)


def shared(tid, *paths, **extra):
    return task(tid, *paths, shared_append_paths=[SHARED], **extra)


def plan(*tasks):
    return {'schema_version': 1, 'tasks': list(tasks)}


class Conflicts(unittest.TestCase):
    def assert_free(self, a, b):
        for t, u in ((a, b), (b, a)):
            self.assertEqual(plans.task_conflicts(t, u), [])
            self.assertEqual(plans.conflict_text(t, u), '')
        self.assertEqual(plans.validate_plan(plan(a, b)), ([], []))

    def assert_conflict(self, a, b, text):
        for t, u in ((a, b), (b, a)):
            self.assertIn(text, ' '.join(plans.task_conflicts(t, u)))
            self.assertIn(text, plans.conflict_text(t, u))
        self.assertEqual(len(plans.concurrent_conflicts(plan(a, b))), 1)

    def test_only_a_shared_file_in_common_is_not_a_conflict(self):
        self.assert_free(shared('A', 'src/a.py', SHARED), shared('B', 'src/b.py', SHARED))

    def test_a_wildcard_that_meets_the_other_task_only_there_is_not_a_conflict(self):
        self.assert_free(shared('A', 'src/a.py', SHARED), shared('B', 'tests/*'))

    def test_every_other_overlap_is_still_a_conflict(self):
        a = shared('A', 'src/a.py', SHARED)
        self.assert_conflict(a, shared('B', 'src/a.py', SHARED), 'src/a.py')
        self.assert_conflict(a, shared('B', 'src/*', SHARED), 'src/a.py')
        self.assert_conflict(shared('A', 'tests/*'), shared('B', 'tests/*'), 'tests/*')
        self.assertNotIn(SHARED, plans.conflict_text(a, shared('B', 'src/a.py', SHARED)))

    def test_shared_resources_are_still_a_conflict(self):
        self.assert_conflict(shared('A', SHARED, shared_resources=['db']),
                             shared('B', SHARED, shared_resources=['db']), 'db')

    def test_both_tasks_must_declare_the_same_file(self):
        self.assert_conflict(shared('A', SHARED), task('B', SHARED), SHARED)
        self.assert_conflict(shared('A', SHARED), task('B', SHARED, shared_append_paths=['tests/other.py']), SHARED)


class Declaration(unittest.TestCase):
    def test_only_exact_files_are_accepted(self):
        for value in (SHARED, None, {}, ['tests/*'], ['tests/a?.py'], ['tests/[a].py'], ['../x'], ['/x'], ['.git/x'],
                      ['a\\b'], [''], [3], [['x']], [SHARED, SHARED]):
            with self.subTest(value=value):
                errors, _ = plans.validate_plan(plan(task('A', 'tests/*', shared_append_paths=value)))
                self.assertEqual(len(errors), 1, errors)
                self.assertIn('A: shared_append_paths', errors[0])

    def test_a_saved_declaration_that_is_not_valid_shares_nothing(self):
        for value in (['tests/*'], 'tests/*', None, [['x']]):
            with self.subTest(value=value):
                a, b = (task(tid, 'tests/*', shared_append_paths=value) for tid in 'AB')
                self.assertTrue(plans.task_conflicts(a, b))

    def test_a_file_the_task_may_not_change_is_reported_once(self):
        got = plan(shared('A', 'src/a.py'))
        errors, warnings = plans.validate_plan(got)
        self.assertEqual((errors, len(warnings)), ([], 1))
        self.assertIn(SHARED, warnings[0])
        self.assertEqual(plans.validate_plan(got, previous=copy.deepcopy(got)), ([], []))

    def test_plans_without_the_setting_are_unchanged(self):
        old = plan(task('A', 'src/*', SHARED), task('B', 'src/b.py', SHARED))
        before = copy.deepcopy(old)
        self.assertEqual(plans.validate_plan(old), (
            [], ['A and B can be active at the same time: the same files are allowed to both: '
                 f'src/b.py~src/*, {SHARED}~{SHARED}']))
        self.assertEqual(old, before)

    def test_the_schema_describes_the_setting_and_does_not_require_it(self):
        schema = json.loads((ROOT / 'schemas/plan.schema.json').read_text(encoding='utf-8'))
        item = schema['properties']['tasks']['items']
        field = item['properties'][sp.FIELD]
        self.assertNotIn(sp.FIELD, item['required'])
        self.assertTrue(field['uniqueItems'])
        self.assertRegex(SHARED, field['items']['pattern'])
        for name in ('tests/*', 'a?', '[a]', 'a\\b', 'c:x'):
            self.assertIsNone(re.search(field['items']['pattern'], name), name)

    def test_a_plan_written_by_an_agent_cannot_declare_a_shared_file(self):
        with patch.object(draft.analysis, 'analyze', return_value={'errors': []}):
            with self.assertRaisesRegex(draft.DraftError, 'only task details'):
                draft._analyze(SimpleNamespace(root=ROOT), plan(shared('A', SHARED)), {})

    def test_both_modules_can_be_imported_first(self):
        for name in ('shared_paths', 'plan'):
            with self.subTest(name):
                done = subprocess.run([sys.executable, '-B', '-c', f'import orchestrator.core.{name}'],
                                      cwd=ROOT, capture_output=True, text=True)
                self.assertEqual(done.returncode, 0, done.stderr)


class Additions(unittest.TestCase):
    OLD = b'one\ntwo\n\nthree\n'

    def test_added_lines_are_accepted_anywhere(self):
        for old, new in ((self.OLD, self.OLD), (self.OLD, self.OLD + b'four\n'), (self.OLD, self.OLD + b'four'),
                         (self.OLD, b'zero\n' + self.OLD), (self.OLD, b'one\nnew\ntwo\n\nthree\n'),
                         (None, b'new\n'), (b'', b'new\n'), (None, None), (b'one', b'one'),
                         (b'one\ntwo', b'one\ntwo\nthree\n'), (b'one\r\ntwo', b'one\r\ntwo\r\nthree\r\n')):
            with self.subTest(old=old, new=new):
                self.assertIsNone(sp.addition_problem(SHARED, old, new))

    def test_changed_moved_or_deleted_lines_are_refused_and_name_the_file(self):
        for old, new in ((self.OLD, b'one\nTWO\n\nthree\nfour\n'), (self.OLD, b'one\n\nthree\nfour\n'),
                         (self.OLD, b'two\none\n\nthree\n'), (self.OLD, b'one\ntwo \n\nthree\n'),
                         (self.OLD, b'one\ntwo\nthree\n'), (self.OLD, self.OLD.replace(b'\n', b'\r\n')),
                         (self.OLD, self.OLD[:-1]), (b'one\ntwo', b'one\ntwo more\n'),
                         (b'same\nsame\n', b'same\nnew\n'), (self.OLD, b''), (self.OLD, None),
                         (self.OLD, self.OLD + b'\0'), (b'\0', b'\0a')):
            with self.subTest(old=old, new=new):
                self.assertIn(SHARED, sp.addition_problem(SHARED, old, new) or '')

    def test_a_candidate_is_checked_on_its_shared_files_only(self):
        t = task('A', 'src/*', 'tests/*', shared_append_paths=['tests/a.py', 'tests/b.py', 'tests/c.py'])
        before = {'tests/a.py': b'a\n', 'tests/b.py': b'b\n', 'src/x.py': b'x\n'}
        after = {'tests/a.py': b'a\nmore\n', 'tests/b.py': b'B\n', 'tests/c.py': b'c\n', 'src/x.py': b'y\n'}
        [problem] = sp.candidate_problems(t, before.get, after.get)
        self.assertIn('tests/b.py', problem)
        self.assertEqual(sp.candidate_problems(task('A', 'tests/*'), before.get, after.get), [])


class Extension(unittest.TestCase):
    def setUp(self):
        config = SimpleNamespace(data={'governance': {
            'humans': {'human': {'roles': ['operator']}, 'guest': {'roles': ['reader']}},
            'plan_approvers': ['operator']}, 'agents': {'agent-1': {}}})
        config.human_has_role = lambda who, role: ProjectConfig.human_has_role(config, who, role)
        config.can_approve_plan = lambda who: ProjectConfig.can_approve_plan(config, who)
        self.config = config
        self.plan = plan(task('A', 'src/a.py'), task('B', 'src/b.py'))
        self.request = sp.request_extension(self.plan, 'A', [SHARED], ' needed ', 'agent-1', NOW)

    def approved(self):
        return sp.approve_extension(self.request, 'human', self.config, NOW)

    def test_an_approved_extension_gives_a_new_plan_and_can_be_applied_again(self):
        original = copy.deepcopy(self.plan)
        record = json.loads(json.dumps(self.approved()))
        self.assertEqual((record['approval']['by'], record['approval']['at']), ('human', NOW))
        new = sp.extended_plan(self.plan, record, self.config)
        self.assertEqual(new['tasks'][0]['allowed_paths'], ['src/a.py', SHARED])
        self.assertEqual(new['tasks'][1], original['tasks'][1])
        self.assertEqual(self.plan, original)
        self.assertEqual(sp.extended_plan(new, record, self.config), new)

    def test_nothing_is_extended_without_a_recorded_approval(self):
        for approval in (None, True, {}, {'by': 'human'}, {'by': 'human', 'at': NOW}):
            with self.subTest(approval=approval), self.assertRaises(sp.SharedPathError):
                sp.extended_plan(self.plan, {**self.request, 'approval': approval}, self.config)

    def test_an_agent_or_a_person_without_the_role_cannot_approve(self):
        good = self.approved()
        for who in ('agent-1', 'guest', 'nobody', None, ['human']):
            with self.subTest(who=who):
                with self.assertRaisesRegex(sp.SharedPathError, 'cannot approve'):
                    sp.approve_extension(self.request, who, self.config, NOW)
                forged = {**good, 'approval': {**good['approval'], 'by': who}}
                with self.assertRaisesRegex(sp.SharedPathError, 'cannot approve'):
                    sp.extended_plan(self.plan, forged, self.config)

    def test_an_approval_is_good_only_for_what_was_approved(self):
        record = self.approved()
        for change in ({'paths': ['*']}, {'task': 'B'}, {'reason': 'other'}, {'allowed_paths': []}):
            with self.subTest(change=change), self.assertRaisesRegex(sp.SharedPathError, 'request changed'):
                sp.extended_plan(self.plan, {**record, **change}, self.config)
        with self.assertRaisesRegex(sp.SharedPathError, 'already been approved'):
            sp.approve_extension(record, 'human', self.config, NOW)

    def test_only_a_change_of_the_task_scope_needs_a_new_approval(self):
        record = self.approved()
        other = copy.deepcopy(self.plan)
        other['tasks'][0]['priority'] = 'high'
        other['tasks'][1]['allowed_paths'] = ['src/z.py']
        self.assertIn(SHARED, sp.extended_plan(other, record, self.config)['tasks'][0]['allowed_paths'])
        for change in ({'allowed_paths': ['src/new.py']}, {'repository': 'web'}):
            moved = copy.deepcopy(self.plan)
            moved['tasks'][0].update(change)
            with self.subTest(change=change), self.assertRaisesRegex(sp.SharedPathError, 'task changed'):
                sp.extended_plan(moved, record, self.config)
        with self.assertRaisesRegex(sp.SharedPathError, 'does not exist'):
            sp.extended_plan(plan(self.plan['tasks'][1]), record, self.config)

    def test_a_request_that_is_not_complete_is_refused(self):
        for tid, paths, reason in (('Z', [SHARED], 'x'), ('A', [], 'x'), ('A', SHARED, 'x'), ('A', ['../x'], 'x'),
                                   ('A', ['src/a.py'], 'x'), ('A', [SHARED, SHARED], 'x'), ('A', [SHARED], ' ')):
            with self.subTest(tid=tid, paths=paths, reason=reason), self.assertRaises(sp.OrchestratorError):
                sp.request_extension(self.plan, tid, paths, reason, 'agent-1', NOW)
        for damaged in (None, {}, {**self.request, 'schema': 2}, {**self.request, 'kind': 'x'}):
            with self.subTest(damaged=damaged), self.assertRaises(sp.SharedPathError):
                sp.approve_extension(damaged, 'human', self.config, NOW)


if __name__ == '__main__':
    unittest.main()
