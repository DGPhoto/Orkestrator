"""F06: a dependency added to a task that has already started.

Real temporary repositories, fake agents, fake clock. T1 starts first and needs lib/engine.txt, the work of T2. T2 is
suspended until the operator adds it to the dependencies of T1."""
import copy
import sys
import unittest
from unittest.mock import patch

from helpers import Env, git
from orchestrator.core.eventlog import read_events
from orchestrator.core.gitops import StopRequested
from orchestrator.core.pipeline import Pipeline

ENGINE = 'lib/engine.txt'
SHARED = 'src/keep.txt'
WORK = {'write': {'src/a.txt': 'first\n'}, 'status': 'DONE'}
AGAIN = {'write': {'src/a.txt': 'second\n'}, 'status': 'DONE'}
NEEDS = {'write': {'src/needs.txt': 'engine\n'}, 'status': 'DONE'}  # the checks fail until the work of T2 is there
IDLE = {'status': 'DONE'}
DEPENDENCY = {'write': {ENGINE: 'engine\n'}, 'status': 'DONE'}
REFUSED, APPROVED = {'verdict': 'CHANGES_REQUIRED', 'report': 'Not yet.'}, {'verdict': 'APPROVED'}
CHECK = ('import pathlib,sys; p = pathlib.Path; '
         'sys.exit(1 if p("src/needs.txt").exists() and not p("lib/engine.txt").exists() else 0)')


class Case(Env):
    push = True

    def project(self, **over):
        data = super().project(**over)
        data['repositories']['app']['push'] = self.push
        data['validation'] = {'steps': [{'name': 'check', 'command': [sys.executable, '-c', CHECK]}]}
        return data

    def plan(self):
        return {'schema_version': 1, 'priorities': ['P0', 'P1'],
                'tasks': [self.task('T1', ['src/*'], prio='P0'),
                          self.task('T2', ['lib/*', SHARED], status='suspended')]}

    def begin(self, *code, review=(APPROVED,)):
        """T1 has done one round and is waiting for the next one."""
        self.set_scenario({'code': list(code), 'review': list(review)})
        svc = self.service()
        self.step(svc)
        self.until(svc, lambda: self.t1(svc)['step'] == 'develop')
        self.start_base = self.t1(svc)['base']
        self.assertEqual(self.start_base, self.base)
        return svc

    def new_plan(self, svc):
        new = copy.deepcopy(svc.plan)
        first, second = new['tasks']
        first['depends_on'], second['status'] = ['T2'], 'approved'
        return new

    def add_dependency(self, svc):
        return self.control(svc, 'plan-apply', plan=self.new_plan(svc), reason='T1 needs T2')

    def step(self, svc):
        svc.dispatch()
        svc.reap()

    def until(self, svc, condition, limit=25):
        for _ in range(limit):
            if condition():
                return
            self.step(svc)
        self.assertTrue(condition(), self.t1(svc))

    def t1(self, svc):
        return self.tstate(svc, 'T1')

    def repo(self, svc):
        return svc.pipeline.repo_dir('T1')

    def dependency_done(self, svc):
        self.until(svc, lambda: (self.tstate(svc, 'T2') or {}).get('status') == 'DONE')
        return self.tstate(svc, 'T2')['integrated_sha']

    def finish(self, svc):
        self.until(svc, lambda: self.t1(svc)['status'] == 'DONE')

    def blocked(self, svc):
        self.until(svc, lambda: (self.t1(svc) or {}).get('status', '').startswith('BLOCKED'))
        [q] = svc.questions.items('open')
        return q

    def restarted(self, svc):
        svc.release()
        return self.service(approve=False)

    def dev(self, svc, path):
        return git(svc.pipeline.integration_dir('app', 'dev'), 'show', f'dev:{path}')

    def contains(self, svc, old, new='HEAD'):
        return git(self.repo(svc), 'merge-base', old, new) == old


class Updated(Case):
    def test_committed_work_is_merged_with_the_new_base(self):
        svc = self.begin(WORK, DEPENDENCY, AGAIN, review=[REFUSED, APPROVED])
        old = self.t1(svc)['candidate']
        self.assertTrue(self.add_dependency(svc)['ok'])
        sha = self.dependency_done(svc)
        self.assertEqual((self.t1(svc)['base'], len(self.prompts('code'))), (self.start_base, 2))
        self.step(svc)
        t = self.t1(svc)
        self.assertEqual((t['base'], t['step'], len(self.prompts('code'))), (sha, 'develop', 2))
        self.assertTrue((self.repo(svc) / ENGINE).exists())
        self.assertTrue(self.contains(svc, old))
        self.assertEqual(svc.questions.items(), [])
        [event] = [e for e in read_events(self.instance / 'logs') if e.get('event') == 'refresh']
        self.assertEqual((event['task'], event['data']['sha']), ('T1', sha))
        self.finish(svc)
        self.assertIn('BASE UPDATED', self.prompts('code')[2])
        self.assertEqual((self.dev(svc, 'src/a.txt'), self.dev(svc, ENGINE)), ('second', 'engine'))

    def test_a_task_without_changes_gets_the_new_base(self):
        svc = self.begin(IDLE, DEPENDENCY, NEEDS)
        self.assertTrue(self.add_dependency(svc)['ok'])
        self.finish(svc)
        self.assertEqual((len(self.prompts('code')), svc.questions.items()), (3, []))
        self.assertEqual(self.dev(svc, 'src/needs.txt'), 'engine')

    def test_a_conflict_goes_to_the_author_with_both_changes(self):
        svc = self.begin({'write': {SHARED: 'one\n'}, 'status': 'DONE'},
                         {'write': {SHARED: 'two\n', ENGINE: 'engine\n'}, 'status': 'DONE'},
                         {'write': {SHARED: 'one\ntwo\n'}, 'status': 'DONE'}, review=[REFUSED, APPROVED])
        self.assertTrue(self.add_dependency(svc)['ok'])
        self.finish(svc)
        self.assertIn('CONFLITTO DI INTEGRAZIONE', self.prompts('code')[2])
        self.assertEqual((self.dev(svc, SHARED), self.dev(svc, ENGINE)), ('one\ntwo', 'engine'))

    def test_an_interrupted_update_is_completed_after_a_restart(self):
        real = Pipeline.adopt_merge
        for when in ('before', 'after'):
            with self.subTest(when=when):
                self.setUp()
                svc = self.begin(WORK, DEPENDENCY, AGAIN, review=[REFUSED, APPROVED])
                self.assertTrue(self.add_dependency(svc)['ok'])
                sha = self.dependency_done(svc)
                target = 'fetch_base' if when == 'before' else 'adopt_merge'
                with patch.object(Pipeline, target, side_effect=StopRequested('x')):
                    self.step(svc)
                self.assertEqual(self.t1(svc)['base'], self.start_base)
                svc = self.restarted(svc)
                self.finish(svc)
                self.assertIs(Pipeline.adopt_merge, real)
                self.assertTrue(self.contains(svc, sha, self.t1(svc)['integrated_sha']))
                self.assertEqual(self.dev(svc, 'src/a.txt'), 'second')

    def test_request_during_a_step_is_applied_when_it_ends(self):
        self.set_scenario({'code': [IDLE, DEPENDENCY, NEEDS], 'review': [APPROVED]})
        svc, real, results = self.service(), Pipeline.run_agent, []

        def run_agent(pipeline, *args):
            if not results:
                results.append(self.add_dependency(svc))
            return real(pipeline, *args)
        with patch.object(Pipeline, 'run_agent', run_agent):
            self.step(svc)
        self.assertEqual(results, [{'deferred': True}])
        self.assertEqual(svc.task('T1')['depends_on'], [])
        svc.process_control()
        self.assertEqual(svc.task('T1')['depends_on'], ['T2'])
        self.finish(svc)
        self.assertEqual((self.dev(svc, ENGINE), len(self.prompts('code'))), ('engine', 3))


class LocalOnly(Updated):
    push = False


class Waiting(Case):
    def test_nothing_runs_on_the_old_base_while_the_dependency_is_unfinished(self):
        svc = self.begin(IDLE, {'text': 'QUESTION: Which engine?\nSTATUS: STOP'}, DEPENDENCY, NEEDS)
        self.assertTrue(self.add_dependency(svc)['ok'])
        svc = self.restarted(svc)
        for _ in range(5):
            self.step(svc)
        self.assertEqual((len(self.prompts('code')), self.t1(svc)['base']), (2, self.start_base))
        self.assertIn('T2 not completed', svc.display_status(svc.task('T1'), svc.store.tasks())[1])
        [q] = svc.questions.items('open')
        self.assertEqual(q['task'], 'T2')
        self.assertTrue(self.control(svc, 'answer', question=q['id'], text='The small one')['ok'])
        self.finish(svc)

    def test_a_cycle_through_a_started_task_is_refused(self):
        svc = self.begin(WORK, review=[REFUSED])
        before, installed = self.t1(svc), copy.deepcopy(svc.plan)
        new = self.new_plan(svc)
        new['tasks'][1]['depends_on'] = ['T1']
        result = self.control(svc, 'plan-apply', plan=new, reason='x')
        self.assertFalse(result['ok'])
        self.assertIn('circular dependencies', result['error'])
        self.assertEqual((self.t1(svc), svc.plan), (before, installed))


class Restart(Case):
    """The first round of T1 failed its checks, so its files are not in a commit."""

    def stale(self, *then):
        svc = self.begin(NEEDS, DEPENDENCY, *then)
        self.head = self.t1(svc)['expected_head']
        self.assertTrue(self.add_dependency(svc)['ok'])
        self.sha = self.dependency_done(svc)
        return svc

    def untouched(self, svc):
        self.assertEqual((self.repo(svc) / 'src/needs.txt').read_text(), 'engine\n')
        self.assertEqual(git(self.repo(svc), 'rev-parse', 'HEAD'), self.head)
        self.assertEqual((self.t1(svc)['base'], len(self.prompts('code'))), (self.start_base, 2))

    def test_uncommitted_work_is_kept_and_a_restart_is_offered(self):
        svc = self.stale(AGAIN)
        q = self.blocked(svc)
        self.untouched(svc)
        self.assertEqual((q['task'], q['kind'], q['actions']), ('T1', 'decision', ['restart', 'hold']))
        for text in ('T2', 'src/needs.txt'):
            self.assertIn(text, q['context'])
        svc = self.restarted(svc)
        self.assertTrue(self.control(svc, 'answer', question=q['id'], text='1')['ok'])
        self.finish(svc)
        t = self.t1(svc)
        self.assertEqual((t['base'], t['branch']), (self.sha, 'work/t1-restart1'))
        saved = [p.read_text() for p in (self.instance / 'discarded').rglob('needs.txt')]
        self.assertEqual(saved, ['engine\n'])
        prompt = self.prompts('code')[2]
        self.assertIn(str(self.instance / 'discarded'), prompt)
        self.assertIn('src/needs.txt', prompt)
        self.assertEqual(self.dev(svc, 'src/a.txt'), 'second')

    def test_other_words_do_not_continue_on_the_old_base(self):
        svc = self.stale()
        first = self.blocked(svc)
        self.assertTrue(self.control(svc, 'answer', question=first['id'], text='Just go on')['ok'])
        second = self.blocked(svc)
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(second['actions'], ['restart', 'hold'])
        self.untouched(svc)

    def test_hold_keeps_the_work(self):
        svc = self.stale()
        q = self.blocked(svc)
        self.assertTrue(self.control(svc, 'answer', question=q['id'], text='2')['ok'])
        self.step(svc)
        self.assertEqual(self.t1(svc)['status'], 'SUSPENDED')
        self.assertIn('restart', svc.questions.items('open')[0]['actions'])
        self.untouched(svc)

    def test_state_of_an_earlier_version_already_past_development(self):
        svc = self.stale()
        t = self.t1(svc)
        t.update(step='publish', agent_status='DONE', mandate_changed=False)
        svc.store.save_task(t)
        svc = self.restarted(svc)
        self.assertEqual(self.blocked(svc)['actions'], ['restart', 'hold'])
        self.untouched(svc)


class Outside(Case):
    def plan(self):
        plan = super().plan()
        plan['tasks'][0]['source'] = {'branch': 'people/one'}
        return plan

    def deliver(self, **files):
        git(self.seed, 'switch', '-q', '-c', 'people/one', 'main')
        for name, text in files.items():
            path = self.seed / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(text)
        git(self.seed, 'add', '.')
        git(self.seed, 'commit', '-qm', 'outside')
        git(self.seed, 'push', '-q', 'origin', 'people/one')
        return git(self.seed, 'rev-parse', 'HEAD')

    def test_outside_work_is_checked_on_the_new_base(self):
        delivered = self.deliver(**{'src/needs.txt': 'engine\n'})
        self.set_scenario({'code': [DEPENDENCY], 'review': [APPROVED]})
        svc = self.service()
        self.assertEqual(self.blocked(svc)['kind'], 'delivery_checks')
        self.assertTrue(self.add_dependency(svc)['ok'])
        self.assertTrue(self.control(svc, 'task-deliver', task='T1')['ok'])
        self.finish(svc)
        t = self.t1(svc)
        self.assertTrue(self.contains(svc, delivered, t['integrated_sha']))
        self.assertTrue(self.contains(svc, self.tstate(svc, 'T2')['integrated_sha'], t['integrated_sha']))
        self.assertEqual(self.remote_sha('people/one'), delivered)

    def test_a_conflict_is_left_to_the_person(self):
        self.deliver(**{SHARED: 'one\n', 'src/needs.txt': 'engine\n'})
        self.set_scenario({'code': [{'write': {SHARED: 'two\n', ENGINE: 'engine\n'}, 'status': 'DONE'}],
                           'review': [APPROVED]})
        svc = self.service()
        self.blocked(svc)
        self.assertTrue(self.add_dependency(svc)['ok'])
        self.assertTrue(self.control(svc, 'task-deliver', task='T1')['ok'])
        self.assertEqual(self.blocked(svc)['kind'], 'delivery_conflict')
        self.assertEqual(git(self.repo(svc), 'status', '--porcelain'), '')


if __name__ == '__main__':
    unittest.main()
