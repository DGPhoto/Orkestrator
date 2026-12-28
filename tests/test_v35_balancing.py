"""V35: the work of a role shared between agents, according to their quota. Injected clock and readings, simulated agents."""
import datetime as dt
import json
import unittest
from unittest.mock import patch

from helpers import ROOT, agent
from test_v15_engine import HOUR, QuotaEnv
from orchestrator.adapters import base
from orchestrator.core import quota_policy as qp
from orchestrator.core.config import ConfigError, ProjectConfig
from orchestrator.core.state import DONE, SVC_WAITING_QUOTA
from orchestrator.core.util import write_json
from orchestrator.ui.activity import describe

NOW = 1_800_000_000
FIX = {'verdict': 'CHANGES_REQUIRED', 'report': 'Fix it.'}
OK = {'verdict': 'APPROVED'}


def reading(used, hours):
    return {'used': used, 'resets_at': NOW + hours * HOUR, 'limit_until': None, 'avoid_until': None}


class Policy(unittest.TestCase):
    def test_the_quota_left_counts_against_the_time_until_the_reset(self):
        """20% left for two hours is more than 60% left for six days."""
        table = {'a': reading(40, 144), 'b': reading(80, 2)}
        self.assertEqual(qp.pick(['a', 'b'], table, NOW), ('b', True))
        table['b'] = reading(80, 144)
        self.assertEqual(qp.pick(['b', 'a'], table, NOW), ('a', True))

    def test_equal_unknown_busy_and_away(self):
        self.assertEqual(qp.pick(['b', 'a'], {}, NOW), ('b', True), 'nothing known: the order of the settings')
        table = {'a': reading(90, 100), 'b': reading(10, 100)}
        self.assertEqual(qp.pick(['a', 'x', 'b'], table, NOW)[0], 'b')
        self.assertEqual(qp.pick(['a', 'x'], table, NOW)[0], 'x', 'better than one that goes too fast')
        self.assertEqual(qp.pick(['a', 'b'], table, NOW, busy={'b'})[0], 'a')
        self.assertEqual(qp.pick(['a', 'b'], table, NOW, away={'b': NOW + 5})[0], 'a')
        self.assertEqual(qp.pick(['a', 'b'], table, NOW, away={'a': NOW + 9, 'b': NOW + 5}), ('b', False))

    def test_a_reading_older_than_its_reset_is_a_new_quota(self):
        table = {'a': {**reading(99, -1), 'avoid_until': NOW - 1}, 'b': reading(70, 100)}
        self.assertEqual(qp.pick(['b', 'a'], table, NOW), ('a', True))

    def test_standings(self):
        usage = {'p': {'week': {'used_percent': 92, 'resets_at': NOW + 50}},
                 'q': {'week': {'used_percent': 30, 'resets_at': NOW + 70},
                       'session': {'used_percent': 100, 'resets_at': NOW + 20}},
                 'r': {'week': {'used_percent': 85, 'resets_at': NOW + 90}}}
        agents, settings = {'a': 'p', 'b': 'q', 'c': 'r'}, qp.QuotaSettings(stop_at_percent=90, windows=('week',))
        table = qp.standings(qp.empty_state(), usage, agents, settings, NOW, {'c': 20})
        self.assertEqual({aid: (s['limit_until'], s['avoid_until']) for aid, s in table.items()},
                         {'a': (NOW + 50, NOW + 50), 'b': (None, NOW + 20), 'c': (None, NOW + 90)})
        state = {**qp.empty_state(), 'raised': {'p': {'week': {'resets_at': NOW + 50, 'limit': 100}}}}
        self.assertIsNone(qp.standings(state, usage, agents, settings, NOW)['a']['limit_until'], 'limit raised')

    def test_damaged_records_show_nothing(self):
        for damaged in (None, [], {'chosen': 3}, {'chosen': {'author': 'x'}}, {'chosen': {'author': {'text': 1, 'task': 'T'}}}):
            self.assertEqual(qp.balance_lines(damaged), [])


class SharedEnv(QuotaEnv):
    authors, reviewers = ['alpha', 'gamma'], 'beta'
    quota = {'warn_at_percent': [], 'stop_at_percent': 90, 'balancing': 'on'}
    count = 1       # tasks

    def setUp(self):
        super().setUp()
        self.resets = {}

        def read(adapter, cfg, env_cfg, agent_id, now):
            self.reads.append(agent_id)
            used = self.usage.get(agent_id)
            used = used() if callable(used) else used
            return {} if used is None else {'settimana': {'used_percent': used,
                                                          'resets_at': self.resets.get(agent_id, self.reset)}}
        p = patch.object(base, 'read_limits', read)
        p.start()
        self.addCleanup(p.stop)

    def project(self, **over):
        d = super().project(**over)
        d['agents']['delta'] = agent(name='Delta')
        d['roles'] = {'coder': self.authors, 'reviewer': self.reviewers}
        d['quota'] = dict(self.quota)
        return d

    def settings(self, **over):
        write_json(self.instance / 'project.json', self.project(**over))

    def plan(self):
        d = super().plan()
        d['tasks'] = [self.task(f'T{n}', [f'src/{n}.txt']) for n in range(1, self.count + 1)]
        return d

    def work(self, review=(OK,)):
        self.set_scenario({'code': [{'write': {f'src/{n}.txt': f'{n}'}, 'status': 'DONE'}
                                    for n in range(1, self.count + 1)], 'review': list(review)})

    def who(self, event):
        return [(r['task'], r['agent']) for r in self.events(event)]

    def done(self, svc):
        return [t['id'] for t in svc.tasks() if (self.tstate(svc, t['id']) or {}).get('status') == DONE]


class Sharing(SharedEnv):
    count = 6

    def setUp(self):
        super().setUp()
        self.work()
        self.start = {'alpha': 50, 'gamma': 20}
        for aid in self.start:      # each step of an author uses 15% of its quota
            self.usage[aid] = lambda aid=aid: min(100, self.start[aid] + 15 * self.steps(aid))

    def steps(self, aid):
        path = self.instance / 'logs' / 'events.jsonl'
        return [a for _, a in self.who('develop_start')].count(aid) if path.exists() else 0

    def test_nobody_is_used_up_while_another_is_free(self):
        svc = self.service()
        self.run_ticks(svc, 40)
        self.assertEqual(len(self.done(svc)), 6)
        used = dict(self.start)
        for _, aid in self.who('develop_start'):
            other = next(a for a in used if a != aid)
            self.assertLess(used[aid], 90)
            self.assertLessEqual(used[aid], used[other], 'the same reset: the one with more quota left')
            used[aid] += 15
        self.assertEqual(sorted(used.values()), [80, 80])
        self.assertEqual(self.events('quota_wait'), [])
        self.assertIsNone(self.question(svc))

    def test_when_all_are_at_the_limit_one_question_and_the_automatic_resume(self):
        self.start = {'alpha': 80, 'gamma': 80}
        self.resets = {'alpha': self.reset, 'gamma': self.reset - 10 * HOUR}
        svc = self.service()
        self.run_ticks(svc, 20)
        self.assertEqual(sorted(a for _, a in self.who('develop_start')), ['alpha', 'gamma'])
        self.assertEqual(self.done(svc), ['T1', 'T2'], 'the work under way was reviewed and merged')
        self.assertEqual(svc.svc['status'], SVC_WAITING_QUOTA)
        question = self.question(svc)
        self.assertEqual(question['quota']['agent'], 'gamma', 'about the first one that comes back')
        self.assertIn('delta', ' '.join(question['alternatives']), 'only an assistant without a job is proposed')
        self.start['gamma'] = 0         # its new week
        self.clock.advance(self.resets['gamma'] - self.clock.now() + 1)
        self.resets['gamma'] += 7 * 24 * HOUR
        self.run_ticks(svc, 30)
        self.assertEqual(len(self.done(svc)), 6)
        self.assertEqual(self.steps('alpha'), 1)
        self.assertIsNone(self.question(svc))

    def test_raising_the_limit(self):
        self.start = {'alpha': 91, 'gamma': 95}
        svc = self.service()
        self.run_ticks(svc, 3)
        self.assertEqual(self.who('develop_start'), [])
        self.assertEqual(self.choose(svc, 'Raise').get('ok'), True)
        svc.tick()
        self.assertEqual(self.who('develop_start'), [('T1', 'alpha')])

    def test_a_restart_keeps_what_is_known(self):
        self.start = {'alpha': 95, 'gamma': 30}
        svc = self.service()
        self.look(svc)
        svc.save_svc()
        svc.release()
        self.usage.clear()              # no answer from the services any more
        svc = self.service()
        self.assertEqual(svc.role_agent('author'), 'gamma')
        self.assertIsNotNone(svc.quota.hold('alpha'))
        self.run_ticks(svc, 1)
        self.assertEqual(self.who('develop_start'), [('T1', 'gamma')])


class WithoutLimits(SharedEnv):
    quota = {'balancing': 'on'}
    count = 2

    def test_the_choice_works_and_nothing_else_is_added(self):
        self.work()
        self.usage.update(alpha=97, gamma=60)
        svc = self.service()
        self.run_ticks(svc, 12)
        self.assertEqual(self.who('develop_start'), [('T1', 'gamma'), ('T2', 'gamma')])
        self.assertNotIn('quota', svc.svc)
        for name in ('quota_warning', 'quota_wait', 'quota_switch'):
            self.assertEqual(self.events(name), [])
        reads = len(self.reads)
        svc.quota.check()
        self.look(svc)
        self.assertEqual(len(self.reads), reads, 'no work left: nothing is asked')

    def test_readings_are_not_repeated_at_every_turn(self):
        self.usage.update(alpha=10, gamma=60)
        svc = self.service()
        for _ in range(5):
            svc.quota.check()
        self.assertEqual(self.reads, ['alpha', 'gamma', 'beta'])
        self.clock.advance(301)
        svc.quota.check()
        self.assertEqual(len(self.reads), 6)

    def test_all_used_up_still_starts_nothing_new_by_mistake(self):
        """Without a limit the service itself refuses, as in version 3; the first to come back is tried."""
        self.usage.update(alpha=100, gamma=100)
        self.resets = {'gamma': self.reset - HOUR}
        svc = self.service()
        self.look(svc)
        self.assertEqual(svc.role_agent('author'), 'gamma')
        self.assertIsNone(svc.quota.hold('gamma'))


class Corrections(SharedEnv):
    def setUp(self):
        super().setUp()
        self.set_scenario({'code': [{'write': {'src/1.txt': x}, 'status': 'DONE'} for x in 'ABC'], 'review': [FIX, FIX, OK]})
        self.usage.update(alpha=10, gamma=20)

    def rounds(self, svc, after_first):
        for _ in range(12):
            svc.tick()
            if len(self.who('develop_start')) == 1 and after_first:
                after_first = after_first()
        self.assertEqual(self.done(svc), ['T1'])
        return [a for _, a in self.who('develop_start')]

    def test_a_task_keeps_its_author(self):
        svc = self.service()
        self.assertEqual(self.rounds(svc, lambda: self.usage.update(alpha=80, gamma=0)), ['alpha'] * 3)
        [first, second, third] = self.texts('agent_chosen')
        self.assertIn('most weekly quota left', first)
        self.assertIn('still', second)

    def test_also_after_a_restart(self):
        svc = self.service()
        self.run_ticks(svc, 2)      # the first step is over, and saved
        svc.release()
        self.usage.update(alpha=80, gamma=0)
        self.assertEqual(self.rounds(self.service(), None), ['alpha'] * 3)

    def test_only_a_usage_limit_changes_it_and_the_new_one_stays(self):
        svc = self.service()
        # Then the first one is free again, with more quota: the task does not go back.
        steps = self.rounds(svc, lambda: self.usage.update(alpha=95))
        self.assertEqual(steps, ['alpha', 'gamma', 'gamma'])
        self.assertIn('instead of', self.texts('agent_chosen')[1])
        self.assertEqual(self.tstate(svc, 'T1')['balance'], {'author': 'gamma', 'authors': ['alpha', 'gamma']})
        with patch.object(svc.quota, '_quota_over', return_value=False):
            self.assertEqual(svc.quota.team(svc.task('T1'), self.tstate(svc, 'T1'), 'develop')[0]['author'], 'gamma')

    def test_a_refusal_of_the_service_for_its_quota(self):
        """The service says no in the middle of a step: another author goes on with the files already written."""
        self.set_scenario({'code': [{'write': {'src/1.txt': 'half'}, 'exit': 1, 'stderr': 'usage limit'},
                                    {'write': {'src/1.txt': 'whole'}, 'status': 'DONE'}], 'review': [OK]})
        svc = self.service()
        self.run_ticks(svc, 8)
        self.assertEqual([a for _, a in self.who('develop_start')], ['alpha', 'gamma'])
        self.assertEqual(self.done(svc), ['T1'])
        self.assertEqual(self.clock.now(), self.reset - 50 * HOUR, 'without waiting')

    def test_a_short_pause_of_the_service_does_not_change_it(self):
        self.set_scenario({'code': [{'exit': 1, 'stderr': 'HTTP 429'}, {'write': {'src/1.txt': 'A'}, 'status': 'DONE'}],
                           'review': [OK]})
        svc = self.service()
        self.run_ticks(svc, 4)
        self.assertEqual([a for _, a in self.who('develop_start')], ['alpha'])
        self.clock.advance(3 * HOUR)
        self.run_ticks(svc, 6)
        self.assertEqual([a for _, a in self.who('develop_start')], ['alpha', 'alpha'])
        self.assertEqual(self.done(svc), ['T1'])

    def test_a_task_started_before_the_balancing(self):
        self.quota = {'stop_at_percent': 90}
        self.settings()
        svc = self.service()
        self.run_ticks(svc, 1)
        self.quota = type(self).quota
        self.settings()
        self.usage.update(alpha=80, gamma=0)
        self.assertEqual(self.rounds(svc, None), ['alpha'] * 3)
        self.assertIn('config_reloaded', self.texts('config_reloaded')[0])


class Reviewers(SharedEnv):
    """The same two assistants write and check."""
    authors, reviewers = ['alpha', 'gamma'], ['gamma', 'alpha', 'beta']
    count = 4

    def test_nobody_reviews_its_own_work(self):
        self.work()
        self.usage.update(alpha=lambda: 30 + 9 * len(self.reads), gamma=lambda: 30 + 9 * (len(self.reads) % 5), beta=89)
        svc = self.service()
        self.run_ticks(svc, 30)
        wrote, checked = dict(self.who('develop_start')), self.who('review_start')
        self.assertEqual(len(self.done(svc)), 4)
        self.assertEqual({tid for tid, _ in checked}, set(wrote))
        for tid, aid in checked:
            self.assertNotEqual(aid, wrote[tid])

    def test_nor_the_work_of_a_task_it_began(self):
        self.count = 1
        write_json(self.instance / 'plan.json', self.plan())
        self.set_scenario({'code': [{'write': {'src/1.txt': 'A'}, 'status': 'CANDIDATE'},
                                    {'write': {'src/1.txt': 'B'}, 'status': 'DONE'}], 'review': [OK]})
        self.usage.update(alpha=lambda: 95 if self.prompts('code') else 0, gamma=5, beta=80)
        svc = self.service()
        self.run_ticks(svc, 3)
        s = {'balance': {'author': 'gamma', 'authors': ['alpha', 'gamma']}, 'developed_by': 'gamma'}
        self.usage.update(alpha=0)
        self.look(svc)
        self.assertEqual(svc.quota.team(svc.task('T1'), s, 'review')[0]['reviewer'], 'beta')

    def test_the_only_other_reviewer_at_its_limit_is_waited_for(self):
        self.reviewers = ['gamma', 'alpha']
        self.settings()
        self.count = 1
        write_json(self.instance / 'plan.json', self.plan())
        self.work()
        self.usage.update(alpha=5, gamma=lambda: 95 if self.prompts('code') else 50)
        svc = self.service()
        self.run_ticks(svc, 6)
        self.assertEqual(self.who('develop_start'), [('T1', 'alpha')])
        self.assertEqual(self.who('review_start'), [])
        self.assertEqual(svc.svc['status'], SVC_WAITING_QUOTA)
        self.assertIn('waits: gamma has reached the usage limit', ' '.join(svc.waiting_tasks().values()))
        self.clock.advance(self.reset - self.clock.now() + 1)
        self.usage['gamma'] = None
        self.run_ticks(svc, 6)
        self.assertEqual(self.who('review_start'), [('T1', 'gamma')])
        self.assertEqual(self.done(svc), ['T1'])

    def test_a_review_follows_the_quota(self):
        self.reviewers = ['beta', 'delta']
        self.settings()
        self.work()
        self.usage.update(alpha=5, gamma=5, beta=85, delta=10)
        svc = self.service()
        self.run_ticks(svc, 4)
        self.assertEqual(self.who('review_start')[0], ('T1', 'delta'))


class Reserve(SharedEnv):
    autonomy = 'autonomous'

    def project(self, **over):
        d = super().project(**over)
        d['roles']['author_fallback'] = 'delta'
        return d

    def test_the_reserve_only_when_every_author_is_at_the_limit(self):
        self.work()
        self.usage.update(alpha=95, gamma=20)
        svc = self.service()
        self.look(svc)
        self.assertEqual(svc.role_agent('author'), 'gamma')
        self.usage.update(gamma=95)
        self.run_ticks(svc, 1)
        self.assertEqual(svc.role_agent('author'), 'gamma', 'read again after a step or some minutes')
        self.assertEqual(self.who('develop_start'), [('T1', 'gamma')])

    def test_it_takes_over(self):
        self.work()
        self.usage.update(alpha=95, gamma=95)
        svc = self.service()
        self.run_ticks(svc, 6)
        self.assertEqual(self.who('develop_start'), [('T1', 'delta')])
        self.assertIn('the reserve', self.texts('agent_chosen')[0])
        self.assertEqual(self.done(svc), ['T1'])


class Together(SharedEnv):
    count = 2

    def test_two_tasks_at_the_same_time_use_both(self):
        d = self.project(workers={'development': 2, 'validation': 1, 'max_unreviewed_candidates': 3})
        write_json(self.instance / 'project.json', d)
        self.usage.update(alpha=10, gamma=60)
        svc = self.service()
        started = []
        with patch.object(svc, '_run_job', lambda job: started.append((job.tid, job.agent, job.extra['roles']['author']))):
            svc.tick()
        self.assertEqual(started, [('T1', 'alpha', 'alpha'), ('T2', 'gamma', 'gamma')])
        svc.jobs.clear()


class Off(SharedEnv):
    count = 2

    def outcome(self):
        self.work()
        self.usage.update(alpha=80, gamma=0)
        svc = self.service()
        self.run_ticks(svc, 14)
        self.assertEqual(self.done(svc), ['T1', 'T2'])
        self.assertEqual(self.who('develop_start'), [('T1', 'alpha'), ('T2', 'alpha')])
        self.assertNotIn('balancing', svc.svc)
        self.assertEqual(self.events('agent_chosen'), [])
        self.assertNotIn('balance', self.tstate(svc, 'T1'))
        return svc

    def test_off_by_default_the_first_one_works(self):
        self.quota = {'stop_at_percent': 90}
        self.settings()
        self.outcome()

    def test_one_agent_for_each_role_is_as_before(self):
        self.authors = 'alpha'
        self.settings()
        self.outcome()

    def test_turned_off_while_it_runs(self):
        self.usage.update(alpha=80, gamma=0)
        svc = self.service()
        self.look(svc)
        self.assertEqual(svc.role_agent('author'), 'gamma')
        self.quota = {'stop_at_percent': 90, 'balancing': 'off'}
        self.settings()
        svc._reload_config()
        svc.quota.check()
        self.assertEqual(svc.role_agent('author'), 'alpha')
        self.assertNotIn('balancing', svc.svc)


class Told(SharedEnv):
    def test_the_activity_log_and_the_state_say_why(self):
        self.work()
        self.usage.update(alpha=70, gamma=20)
        svc = self.service()
        svc.quota.tz = dt.timezone.utc
        svc.tick()
        when = qp.format_reset(self.reset, self.clock.now(), dt.timezone.utc)
        text = (f'The author is "gamma": it has the most weekly quota left for the time until its reset ("gamma" has 80% '
                f'left, resets {when}; "alpha" has 30% left, resets {when}).')
        self.assertEqual(qp.balance_lines(svc.svc['balancing']), [f'T1: {text}'])
        [event] = self.events('agent_chosen')
        self.assertEqual(describe(event), ('INFO', f'Task T1 — {text}'))
        activity = (self.instance / 'logs' / 'activity.log')
        svc.log.flush()
        self.assertIn('The author is "gamma"', activity.read_text(encoding='utf-8'))

    def test_every_member_is_warned_about(self):
        self.quota = {**self.quota, 'warn_at_percent': [50]}
        self.settings()
        self.usage.update(alpha=70, gamma=60)
        svc = self.service()
        self.look(svc)
        self.look(svc)
        self.assertEqual(len(self.events('quota_warning')), 2)
        self.assertLessEqual({'command:alpha', 'command:gamma', 'command:beta'}, set(svc.svc['quota']['pools']))


class Settings(SharedEnv):
    def config(self, authors, reviewers, quota=None, **roles):
        d = self.project(roles={'coder': authors, 'reviewer': reviewers, **roles})
        d['roles'] = {'coder': authors, 'reviewer': reviewers, **roles}
        d['quota'] = quota or {'balancing': 'on'}
        return ProjectConfig(d, self.instance)

    def test_lists_and_single_names(self):
        cfg = self.config(['alpha', 'gamma'], 'beta')
        self.assertEqual(cfg.data['roles'], {'author': 'alpha', 'reviewer': 'beta'}, 'the rest of the engine sees one agent')
        self.assertEqual(cfg.pools, {'author': ('alpha', 'gamma'), 'reviewer': ('beta',)})
        self.assertTrue(cfg.balancing)
        self.assertIsNone(cfg.quota_settings(), 'sharing the work is not a limit')
        self.assertFalse(self.config(['alpha'], 'beta').balancing)
        self.assertFalse(self.config(['alpha', 'gamma'], 'beta', {'stop_at_percent': 90}).balancing)
        self.config(['alpha', 'gamma'], ['gamma', 'alpha'])

    def test_what_is_refused(self):
        for authors, reviewers, more, text in (
                ([], 'beta', {}, 'a list of different names'), (['alpha', 'alpha'], 'beta', {}, 'different names'),
                (['alpha', 3], 'beta', {}, 'different names'), (['alpha', 'nobody'], 'beta', {}, 'not configured'),
                (['alpha', 'beta'], ['beta'], {}, 'another agent must be able to review'),
                (['alpha', 'gamma'], ['alpha', 'beta'], {}, 'two different agents'),
                (['alpha', 'gamma'], 'beta', {'author_fallback': 'gamma'}, 'already shares the work')):
            with self.subTest(authors=authors, reviewers=reviewers), self.assertRaises(ConfigError) as caught:
                self.config(authors, reviewers, **more)
            self.assertIn(text, str(caught.exception))
        with self.assertRaises(ConfigError) as caught:
            self.config('alpha', 'beta', {'balancing': True})
        self.assertIn('quota.balancing: "on" or "off"', str(caught.exception))

    def test_a_reload_names_what_changed(self):
        one, two = self.config('alpha', 'beta'), self.config(['alpha', 'gamma'], 'beta')
        self.assertEqual(one.reload_changes(two), ['roles.author: alpha -> alpha, gamma'])
        self.assertEqual(two.reload_changes(self.config(['alpha', 'gamma'], 'beta')), [])

    def test_the_schema_has_the_new_settings(self):
        schema = json.loads((ROOT / 'schemas' / 'project.schema.json').read_text(encoding='utf-8'))
        self.assertEqual(schema['properties']['quota']['properties']['balancing']['enum'], ['on', 'off'])
        kinds = [x['type'] for x in schema['$defs']['role_agents']['anyOf']]
        self.assertEqual(kinds, ['string', 'array'])
        for role in ('author', 'coder', 'reviewer'):
            self.assertEqual(schema['properties']['roles']['properties'][role]['$ref'], '#/$defs/role_agents')


if __name__ == '__main__':
    unittest.main()
