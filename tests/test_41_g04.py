"""G04: which approvals survive a new revision of the plan."""
import copy
import json
import unittest

from orchestrator.core.approval_carryover import carry_over
from orchestrator.core.plan import tasks_by_id, validate_plan
from orchestrator.core.roles import AUTHOR, EARLIER_AUTHOR

REV = 3


def task(tid, *depends_on, **fields):
    return {'id': tid, 'title': f'Task {tid}', 'description': 'Do it', 'objective': 'Done', 'stream': 'main',
            'priority': 'P1', 'repository': 'app', 'integration_branch': 'main', 'allowed_paths': [f'{tid}/*'],
            'acceptance_criteria': ['It works'], 'depends_on': list(depends_on), **fields}


def key(tid, stage='start', rev=REV, approval='OK'):
    return json.dumps([rev, tid, approval, stage], separators=(',', ':'))


def given(*tids, **more):
    return {key(t, **more): {'by': 'human', 'at': '2026-01-01T00:00:00Z', 'note': '', 'task': t, 'revision': REV}
            for t in tids}


class CarryOver(unittest.TestCase):
    def setUp(self):
        # A <- B <- C <- D, S is a second prerequisite of C, X is alone.
        self.old = {'schema_version': 1, 'priorities': ['P1', 'P2'],
                    'tasks': [task('A'), task('B', 'A'), task('S'), task('C', 'B', 'S'), task('D', 'C'), task('X')]}
        self.new = copy.deepcopy(self.old)
        self.all = given('A', 'B', 'S', 'C', 'D', 'X')

    def run_it(self, approvals=None, **options):
        for plan in (self.old, self.new):
            self.assertEqual(validate_plan(plan)[0], [])
        approvals = self.all if approvals is None else approvals
        result = carry_over(self.old, self.new, approvals, REV, **options)
        self.assertEqual(set(result.kept) | set(result.ask_again), set(approvals))
        self.assertFalse(set(result.kept) & set(result.ask_again))
        for why in result.ask_again.values():
            self.assertRegex(why, r'^[A-Z].+\.$')
        return result

    def kept(self, **options):
        return {json.loads(k)[1] for k in self.run_it(**options).kept}

    def change(self, tid, **fields):
        tasks_by_id(self.new)[tid].update(fields)

    def test_the_same_plan_keeps_every_approval_as_it_was(self):
        approvals = {**self.all, **given('A', stage='integrate')}
        before = copy.deepcopy((self.old, self.new, approvals))
        result = self.run_it(approvals)
        self.assertEqual(result.kept, approvals)
        self.assertEqual(result.ask_again, {})
        self.assertEqual((self.old, self.new, approvals), before)

    def test_unrelated_tasks_keep_their_approval(self):
        self.change('X', description='Something else')
        result = self.run_it()
        self.assertEqual(set(result.kept), set(self.all) - {key('X')})
        self.assertEqual(result.ask_again, {key('X'): 'Task X changed (description).'})

    def test_every_field_of_the_definition_counts(self):
        for field, value, name in (
                ('description', 'New', 'description'), ('objective', 'New', 'objective'), ('title', 'New', 'title'),
                ('allowed_paths', ['X/*', 'Y/*'], 'allowed files'),
                ('acceptance_criteria', ['It works', 'Fast'], 'acceptance criteria'),
                ('depends_on', ['A'], 'dependencies'), ('priority', 'P2', 'priority'),
                ('status', 'suspended', 'status'), ('required_roles', ['reviewer'], 'required roles'),
                ('shared_resources', ['db'], 'shared resources'), ('any_new_field', 1, 'any new field'),
                ('approval_required', [], 'required approvals')):
            with self.subTest(field):
                self.new = copy.deepcopy(self.old)
                self.change('X', **{field: value})
                self.assertIn(f'Task X changed ({name}).', self.run_it().ask_again[key('X')])

    def test_a_removed_field_is_a_change(self):
        tasks_by_id(self.old)['X']['approval_required'] = []
        self.assertNotIn('X', self.kept())
        # Even with an empty value: the menu and the engine tell the two cases apart.
        tasks_by_id(self.old)['X'].pop('approval_required')
        tasks_by_id(self.old)['X']['note'] = None
        self.assertNotIn('X', self.kept())

    def test_changed_prerequisite_direct_and_indirect(self):
        self.change('A', acceptance_criteria=['Other'])
        result = self.run_it()
        self.assertEqual(set(result.kept), {key('S'), key('X')})
        for tid in 'BCD':
            self.assertEqual(result.ask_again[key(tid)],
                             f'Task {tid} depends on tasks that are not the same: A changed (acceptance criteria).')

    def test_changed_dependent_direct_and_indirect(self):
        self.change('D', allowed_paths=['D/*', 'E/*'])
        result = self.run_it()
        self.assertEqual(set(result.kept), {key('X')})
        for tid in 'ABSC':
            self.assertEqual(result.ask_again[key(tid)],
                             f'Tasks that depend on {tid} are not the same: D changed (allowed files).')

    def test_a_dependency_of_only_one_revision_counts(self):
        self.change('X', depends_on=['S'])
        self.assertEqual(self.kept(), {'A', 'B', 'C', 'D'})
        self.old, self.new = self.new, self.old
        self.assertEqual(self.kept(), {'A', 'B', 'C', 'D'})

    def test_added_and_removed_tasks(self):
        self.new['tasks'].append(task('N', 'X'))
        result = self.run_it()
        self.assertEqual(result.ask_again,
                         {key('X'): 'Tasks that depend on X are not the same: N was added to the plan.'})
        self.old, self.new = self.new, self.old
        result = self.run_it({**self.all, **given('N')})
        self.assertEqual(result.ask_again,
                         {key('X'): 'Tasks that depend on X are not the same: N was removed from the plan.',
                          key('N'): 'Task N was removed from the plan.'})
        self.old['tasks'][-1]['depends_on'] = []
        self.assertEqual(self.kept(), {'A', 'B', 'S', 'C', 'D', 'X'})

    def test_order_of_keys_and_tasks_is_not_a_change(self):
        self.new['tasks'] = [dict(reversed(list(t.items()))) for t in reversed(self.new['tasks'])]
        self.assertEqual(self.run_it().ask_again, {})

    def test_the_new_name_of_the_author_role_is_not_a_change(self):
        tasks_by_id(self.old)['X']['required_roles'] = [EARLIER_AUTHOR]
        self.change('X', required_roles=[AUTHOR])
        self.assertEqual(self.run_it().ask_again, {})

    def test_mode_of_the_plan(self):
        self.new['priorities'] = ['P2', 'P1']
        self.assertEqual(self.run_it().ask_again, {})
        self.new['mode'] = {'name': 'writing', 'version': '1.0'}
        result = self.run_it()
        self.assertEqual(result.kept, {})
        self.assertEqual(set(result.ask_again.values()), {'The mode of the plan changed.'})

    def test_description_file(self):
        for plan in (self.old, self.new):
            tasks_by_id(plan)['A']['description_file'] = 'a.md'
        result = self.run_it()
        self.assertEqual(set(result.kept), {key('S'), key('X')})
        self.assertIn('not checked', result.ask_again[key('A')])
        self.assertEqual(self.run_it(changed_descriptions=()).ask_again, {})
        result = self.run_it(changed_descriptions={'A'})
        self.assertEqual(set(result.kept), {key('S'), key('X')})
        self.assertEqual(result.ask_again[key('A')], 'Task A changed (text of the description file).')

    def test_an_approval_of_another_revision_never_comes_back(self):
        old, wrong = given('X', rev=REV - 1), given('X', rev=REV + 1)
        result = self.run_it({**old, **wrong, **given('X')})
        self.assertEqual(set(result.kept), {key('X')})
        self.assertIn('revision 2 of the plan, not for revision 3', result.ask_again[key('X', rev=2)])

    def test_unreadable_approvals_are_asked_again(self):
        damaged = {'': {}, 'APPROVAL-1': {}, '3': {}, '[3,"X","OK"]': {}, '[3,["X"],"OK","start"]': {},
                   '[3,"X",1,"start"]': {}, '[true,"X","OK","start"]': {}, key('X'): None}
        result = self.run_it(damaged)
        self.assertEqual(result.kept, {})
        self.assertEqual(set(result.ask_again.values()), {'The saved approval cannot be read.'})

    def test_first_plan_and_unknown_task(self):
        result = carry_over(None, self.new, given('X', 'Z'), REV)
        self.assertEqual(result, ({}, {key('X'): 'Task X was added to the plan.', key('Z'): 'Task Z is not in the plan.'}))
        self.assertEqual(carry_over(None, self.new, None, 0), ({}, {}))

    def test_a_reason_names_every_cause_and_stays_short(self):
        self.change('B', title='New')
        self.change('C', title='New')
        self.new['tasks'] += [task(f'N{i}', 'C') for i in range(8)]
        why = self.run_it().ask_again[key('C')]
        self.assertIn('Task C changed (title).', why)
        self.assertIn('B changed (title)', why)
        self.assertIn('N0 was added to the plan', why)
        self.assertIn('and 3 more', why)


if __name__ == '__main__':
    unittest.main()
