"""V15: the usage limits of the project in the engine. Injected readings and clock, simulated agents."""
import datetime as dt
import json
import unittest
from unittest.mock import patch

from helpers import Env, agent
from orchestrator.adapters import base
from orchestrator.core import quota_policy
from orchestrator.core.service import Service
from orchestrator.core.state import DONE, SVC_WAITING_QUOTA
from orchestrator.core.util import write_json
from orchestrator.ui.settings import change_project

HOUR = 3600


class QuotaEnv(Env):
    limits = {'warn_at_percent': [50, 75], 'stop_at_percent': 90}
    autonomy = None
    fallback = False

    def setUp(self):
        super().setUp()
        self.reset = self.clock.now() + 50 * HOUR
        self.usage, self.reads = {}, []

        def read(adapter, cfg, env_cfg, agent_id, now):
            self.reads.append(agent_id)
            used = self.usage.get(agent_id)
            used = used() if callable(used) else used
            return {} if used is None else {'settimana': {'used_percent': used, 'resets_at': self.reset}}
        p = patch.object(base, 'read_limits', read)
        p.start()
        self.addCleanup(p.stop)

    def project(self, **over):
        d = super().project(**over)
        if self.limits is not None:
            d.setdefault('quota', dict(self.limits))
        if self.autonomy:
            d['autonomy'] = self.autonomy
        d['agents']['gamma'] = agent(name='Gamma')
        if self.fallback:
            d['roles']['author_fallback'] = 'gamma'
        return d

    def plan(self):
        d = super().plan()
        d['tasks'] = [self.task('T1', ['src/a.txt'], prio='P0'), self.task('T2', ['src/b.txt'], deps=['T1'])]
        return d

    def set_two(self):
        self.set_scenario({'code': [{'write': {'src/a.txt': 'A'}, 'status': 'DONE'},
                                    {'write': {'src/b.txt': 'B'}, 'status': 'DONE'}],
                           'review': [{'verdict': 'APPROVED'}, {'verdict': 'APPROVED'}]})

    def look(self, svc):
        svc.quota.due = 0.0
        svc.quota.check()

    def events(self, name, instance=None):
        path = (instance or self.instance) / 'logs' / 'events.jsonl'
        found = []
        for line in path.read_text(encoding='utf-8').splitlines():
            r = json.loads(line)
            if (r.get('data') or {}).get('event') == name or r.get('event') == name:
                found.append(r)
        return found

    def texts(self, name, instance=None):
        return [json.dumps(r, ensure_ascii=False) for r in self.events(name, instance)]

    def question(self, svc):
        found = [q for q in svc.questions.items('open') if q.get('quota')]
        self.assertLessEqual(len(found), 1)
        return found[0] if found else None

    def choose(self, svc, words):
        q = self.question(svc)
        n = next(i for i, a in enumerate(q['alternatives'], 1) if words in a)
        return self.control(svc, 'answer', question=q['id'], text=str(n), lift_quarantine=False)


class Warnings(QuotaEnv):
    def test_one_line_for_each_threshold_and_period(self):
        svc = self.service()
        for used, count in ((40, 0), (55, 1), (56, 1), (76, 2), (80, 2)):
            self.usage['alpha'] = used
            for _ in range(3):
                self.look(svc)
            self.assertEqual(len(self.events('quota_warning')), count, used)
        when = quota_policy.format_reset(self.reset, self.clock.now())
        self.assertIn(f'has used 75% of its weekly quota; resets {when}', self.texts('quota_warning')[-1])
        self.clock.advance(51 * HOUR)
        self.reset += 7 * 24 * HOUR
        self.usage['alpha'] = 51
        self.look(svc)
        self.look(svc)
        self.assertEqual(len(self.events('quota_warning')), 3)

    def test_once_also_after_a_restart(self):
        svc = self.service()
        self.usage['alpha'] = 60
        self.look(svc)
        svc.release()
        self.look(self.service())
        self.assertEqual(len(self.events('quota_warning')), 1)

    def test_a_record_that_cannot_be_saved_warns_once_and_still_stops(self):
        svc = self.service()
        self.usage['alpha'] = 95
        with patch.object(quota_policy, 'write_json', side_effect=OSError(28, 'full')):
            for _ in range(4):
                self.look(svc)
            self.assertEqual(len(self.events('quota_warning')), 1)
            self.assertEqual(len(self.events('quota_record')), 1)
            self.assertIsNotNone(svc.quota.hold('alpha'))
            self.assertLessEqual(svc.quota.due - self.clock.now(), 60)
            self.assertEqual(len([q for q in svc.questions.items() if q.get('quota')]), 1)
        self.look(svc)
        self.assertEqual(len(self.events('quota_warning')), 1)
        self.assertIsNone(svc.svc['quota']['problem'])

    def test_an_unreadable_record_is_told_and_keeps_what_was_decided(self):
        svc = self.service()
        self.usage['alpha'] = 95
        self.look(svc)
        self.assertEqual(self.choose(svc, 'Wait until').get('ok'), True)
        self.look(svc)
        self.assertEqual(svc.quota.hold('alpha')['action'], 'wait')
        with patch.object(quota_policy, '_read_state', side_effect=PermissionError(13, 'busy')):
            for _ in range(3):
                self.look(svc)
            self.assertEqual(svc.quota.hold('alpha')['action'], 'wait')
            self.assertIsNone(self.question(svc), 'the answer already given is not asked again')
            [told] = self.texts('quota_record')
            self.assertIn('cannot be read', told)
        self.look(svc)
        self.assertEqual(svc.quota.hold('alpha')['action'], 'wait')

    def test_limits_of_one_agent(self):
        d = self.project()
        d['agents']['alpha']['quota'].update(stop_at_percent=60, warn_at_percent=[30])
        write_json(self.instance / 'project.json', d)
        svc = self.service()
        self.usage.update(alpha=61, beta=61)
        self.look(svc)
        self.assertIsNotNone(svc.quota.hold('alpha'))
        self.assertIsNone(svc.quota.hold('beta'))
        self.assertEqual(len(self.events('quota_warning')), 2)     # 30 for one, 50 for the other
        self.assertEqual(svc.svc['quota']['pools']['command:alpha']['warn_at'], [30])


class Unchanged(QuotaEnv):
    limits = None

    def test_without_limits_nothing_is_read_or_written(self):
        """A project of version 3: as before, also with the quota used up to 99%."""
        self.usage.update(alpha=99, beta=99)
        self.set_two()
        svc = self.service()
        self.run_ticks(svc, 14)
        self.assertEqual([self.tstate(svc, t)['status'] for t in ('T1', 'T2')], [DONE, DONE])
        self.assertEqual(self.reads, [])
        self.assertNotIn('quota', svc.svc)
        self.assertFalse((self.instance / 'state' / 'quota-policy.json').exists())
        for name in ('quota_warning', 'quota_wait', 'quota_switch'):
            self.assertEqual(self.events(name), [])


class LimitDuringAStep(QuotaEnv):
    """The author reaches the limit while its first step is running."""

    def setUp(self):
        super().setUp()
        self.set_two()
        self.usage['alpha'] = lambda: 95 if self.prompts('code') else 80


class Stop(LimitDuringAStep):
    def test_the_running_step_ends_then_a_question_and_the_automatic_resume(self):
        svc = self.service()
        self.run_ticks(svc, 10)
        self.assertEqual(self.tstate(svc, 'T1')['status'], DONE, 'the work under way is kept, reviewed and merged')
        self.assertEqual(len(self.prompts('code')), 1, 'no new step with that agent')
        self.assertNotEqual(self.tstate(svc, 'T2')['status'], DONE)
        self.assertEqual(svc.svc['status'], SVC_WAITING_QUOTA)
        q = self.question(svc)
        when = quota_policy.format_reset(self.reset, self.clock.now())
        self.assertIn('95% of its weekly quota', q['problem'])
        self.assertIn(when, q['problem'])
        self.assertNotIn('{', q['problem'])
        self.assertEqual([a.partition(' ')[0] for a in q['alternatives']], ['Switch', 'Wait', 'Raise'])
        self.assertIn(when, q['alternatives'][1])
        # Nobody answers, and the service gives no reading any more: at the reset the work goes on by itself.
        self.usage['alpha'] = None
        self.clock.advance(self.reset - self.clock.now() - 60)
        self.run_ticks(svc, 2)
        self.assertEqual(len(self.prompts('code')), 1)
        self.clock.advance(61)
        self.run_ticks(svc, 10)
        self.assertEqual(self.tstate(svc, 'T2')['status'], DONE)
        self.assertIsNone(self.question(svc))
        self.assertEqual(len(self.events('quota_resumed')), 1)


class Answers(LimitDuringAStep):
    def test_answer_switch(self):
        svc = self.service()
        self.run_ticks(svc, 10)
        self.assertEqual(self.choose(svc, 'Switch the author to "gamma"').get('ok'), True)
        self.run_ticks(svc, 10)
        self.assertEqual(self.tstate(svc, 'T2')['status'], DONE)
        self.assertEqual(self.tstate(svc, 'T2')['developed_by'], 'gamma')
        self.assertEqual(svc.config.role_agent('author'), 'alpha', 'the settings stay as they are')

    def test_answer_raise(self):
        svc = self.service()
        self.run_ticks(svc, 10)
        self.assertEqual(self.choose(svc, 'Raise').get('ok'), True)
        self.run_ticks(svc, 10)
        self.assertEqual(self.tstate(svc, 'T2')['developed_by'], 'alpha')
        self.assertEqual(self.tstate(svc, 'T2')['status'], DONE)

    def test_answer_wait_survives_a_restart(self):
        svc = self.service()
        self.run_ticks(svc, 10)
        self.assertEqual(self.choose(svc, 'Wait').get('ok'), True)
        svc.release()
        svc = self.service()
        self.run_ticks(svc, 4)
        self.assertEqual(len(self.prompts('code')), 1)
        self.assertIsNone(self.question(svc))
        self.usage['alpha'] = 2
        self.clock.advance(self.reset - self.clock.now() + 1)
        self.reset += 7 * 24 * HOUR
        self.run_ticks(svc, 10)
        self.assertEqual(self.tstate(svc, 'T2')['status'], DONE)


class ManualChange(LimitDuringAStep):
    def test_a_manual_change_of_the_author_closes_the_question(self):
        svc = self.service()
        self.run_ticks(svc, 10)
        self.assertIsNotNone(self.question(svc))
        ctx = type('Ctx', (), {'which': staticmethod(lambda n: None), 'now': self.clock.now, 'tz': dt.timezone.utc,
                               'home': self.root, 'env': {}, 'pid_alive': staticmethod(lambda p: True)})()
        changes = change_project(ctx, self.instance, {'author': 'gamma'})
        self.assertEqual(changes, {'author': ['alpha', 'gamma']})
        self.run_ticks(svc, 10)
        self.assertIsNone(self.question(svc))
        self.assertEqual(self.tstate(svc, 'T2')['developed_by'], 'gamma')
        self.assertEqual(self.tstate(svc, 'T1')['developed_by'], 'alpha')
        self.assertEqual(self.tstate(svc, 'T2')['status'], DONE)


class Autonomous(QuotaEnv):
    autonomy = 'autonomous'
    fallback = True

    def setUp(self):
        super().setUp()
        self.set_two()

    def test_the_fallback_takes_over_with_a_warning(self):
        self.usage['alpha'] = lambda: 95 if self.prompts('code') else 80
        svc = self.service()
        self.run_ticks(svc, 14)
        self.assertEqual([self.tstate(svc, t)['developed_by'] for t in ('T1', 'T2')], ['alpha', 'gamma'])
        self.assertEqual(self.tstate(svc, 'T2')['status'], DONE)
        [told] = self.events('quota_switch')
        self.assertEqual(told['level'], 'WARN')
        self.assertIn('gamma', json.dumps(told))
        self.assertFalse([q for q in svc.questions.items() if q.get('quota')])
        self.assertEqual(json.loads((self.instance / 'project.json').read_text())['roles']['coder'], 'alpha')
        self.clock.advance(self.reset - self.clock.now() + 1)
        self.assertEqual(svc.role_agent('author'), 'alpha', 'after the reset the work goes back to it')

    def test_a_fallback_at_its_limit_too_asks(self):
        self.usage.update(alpha=95, gamma=92)
        svc = self.service()
        self.run_ticks(svc, 3)
        self.assertEqual(self.prompts('code'), [])
        self.assertEqual([a.partition(' ')[0] for a in self.question(svc)['alternatives']], ['Wait', 'Raise'])

    def test_the_reviewer_never_reviews_its_own_work(self):
        d = self.project()
        d['roles'].pop('author_fallback')
        d['roles']['reviewer_fallback'] = 'gamma'
        write_json(self.instance / 'project.json', d)
        self.usage['beta'] = 95
        svc = self.service()
        self.run_ticks(svc, 14)
        self.assertEqual(self.tstate(svc, 'T2')['status'], DONE)
        self.assertEqual(svc.role_agent('reviewer'), 'gamma')
        self.assertEqual(svc.pipeline.agent_for('review', {'developed_by': 'gamma'}), 'alpha')

    def test_a_step_keeps_the_agents_it_started_with(self):
        svc = self.service()
        seen = []
        run = svc.pipeline.run_step

        def step(task, state, name, cancel):
            before = svc.role_agent('author')
            self.usage['alpha'] = 95
            self.look(svc)
            seen.append((before, svc.role_agent('author'), svc.quota.roles()['author']))
            return run(task, state, name, cancel)
        with patch.object(svc.pipeline, 'run_step', step):
            svc.tick()
        self.assertEqual(seen, [('alpha', 'alpha', 'gamma')])


class Fallbacks(QuotaEnv):
    def test_without_a_fallback_the_autonomous_mode_asks(self):
        d = self.project(autonomy='autonomous')
        write_json(self.instance / 'project.json', d)
        self.usage['alpha'] = 95
        svc = self.service()
        svc.tick()
        # An assistant without a job is not proposed: in this mode only the reserve chosen by the person takes over.
        self.assertEqual([a.partition(' ')[0] for a in self.question(svc)['alternatives']], ['Wait', 'Raise'])

    def test_a_question_whose_choices_change_is_replaced(self):
        self.usage['alpha'] = 95
        svc = self.service()
        self.look(svc)
        first = self.question(svc)
        self.usage['alpha'] = 100
        self.look(svc)
        second = self.question(svc)
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual([a.partition(' ')[0] for a in second['alternatives']], ['Switch', 'Wait'])


class SharedQuota(QuotaEnv):
    def test_two_projects_warn_once_each_and_both_stop(self):
        other = self.root / 'other'
        other.mkdir()
        for name in ('project.json', 'plan.json'):
            (other / name).write_bytes((self.instance / name).read_bytes())
        first = self.service()
        second = Service(other, clock=self.clock, inline=True, echo=False)
        second.start('op')
        self.addCleanup(second.release)
        self.usage['alpha'] = 76
        for _ in range(3):
            self.look(first)
            self.look(second)
        self.assertEqual([len(self.events('quota_warning', i)) for i in (self.instance, other)], [1, 1])
        self.usage['alpha'] = 91        # used by either of them: the limit is on the total
        self.look(first)
        self.look(second)
        self.assertTrue(first.quota.hold('alpha') and second.quota.hold('alpha'))
        # The answer given in one project is for that project.
        self.assertEqual(self.choose(first, 'Raise').get('ok'), True)
        self.look(first)
        self.look(second)
        self.assertIsNone(first.quota.hold('alpha'))
        self.assertIsNotNone(second.quota.hold('alpha'))


if __name__ == '__main__':
    unittest.main()
