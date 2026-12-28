"""V36: a second review by another AI, in the engine. Injected clock and quota readings, simulated agents."""
import copy
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import ROOT, git
from test_v15_engine import HOUR, QuotaEnv
from orchestrator.core.config import ConfigError, ProjectConfig
from orchestrator.core.pipeline import SAME_AI
from orchestrator.core.service import Service
from orchestrator.core.services import WAITING_QUOTA, REQUIRES_HUMAN
from orchestrator.core.state import DONE, STEP_DEVELOP, STEP_INTEGRATE, STEP_REVIEW
from orchestrator.core.util import read_json, write_json

OK = {'verdict': 'APPROVED', 'report': 'All good.'}
FIX = {'verdict': 'CHANGES_REQUIRED', 'report': 'First says fix the title.'}
FIX2 = {'verdict': 'CHANGES_REQUIRED', 'report': 'Second says fix the footer.'}
STOP = {'verdict': 'STOP', 'report': 'Second says stop.'}


class SecondEnv(QuotaEnv):
    """alpha writes, beta reviews, gamma reviews a second time. One task."""
    limits = None
    second = {'second_mode': 'always', 'second_reviewer': 'gamma'}

    def project(self, **over):
        d = super().project(**over)
        d['review'] = {'publish_reports': True, **self.second}
        return d

    def plan(self):
        return {**super().plan(), 'tasks': [self.task('T1', ['src/a.txt'])]}

    def work(self, *review, versions=4):
        self.set_scenario({'code': [{'write': {'src/a.txt': f'v{n}'}, 'status': 'DONE'} for n in range(versions)],
                           'review': list(review)})

    def settings(self, **review):
        self.second = {**self.second, **review}
        write_json(self.instance / 'project.json', self.project())

    def who(self, event):
        return [r['agent'] for r in self.events(event)]

    def until(self, svc, reached, turns=20):
        for _ in range(turns):
            svc.reap()      # the end of the step that ran in the last turn
            if reached(self.tstate(svc, 'T1') or {}):
                return self.tstate(svc, 'T1')
            svc.tick()
        self.fail(f'not reached: {self.tstate(svc, "T1")}')

    def done(self, svc):
        return self.until(svc, lambda t: t.get('status') == DONE)

    def first_done(self, svc):
        """Stop between the two reviews."""
        return self.until(svc, lambda t: (t.get('second_review') or {}).get('state') == 'pending')

    def merged(self):
        return git(self.root, '--git-dir', str(self.remote), 'show', 'dev:src/a.txt')


class Always(SecondEnv):
    def test_both_must_approve(self):
        self.work(OK, OK)
        svc = self.service()
        t = self.first_done(svc)
        self.assertEqual((t['step'], t['verdict'], t['integrated_sha']), (STEP_REVIEW, 'APPROVED', None))
        t = self.done(svc)
        self.assertEqual(self.who('review_start'), ['beta', 'gamma'])
        self.assertEqual((t['second_review']['state'], t['second_review']['verdict']), ('done', 'APPROVED'))

    def test_off_and_on_demand_and_no_setting_keep_one_review(self):
        for mode in (None, 'off', 'on_demand'):
            with self.subTest(mode):
                other = type(self)('test_both_must_approve')
                other.second = {} if mode is None else {'second_mode': mode, 'second_reviewer': 'gamma'}
                other.setUp()
                self.addCleanup(other.doCleanups)
                other.work(OK)
                t = other.done(other.service())
                self.assertEqual(other.who('review_start'), ['beta'])
                self.assertNotIn('second_review', t)

    def test_changes_from_the_second_bring_both_reports_to_the_author(self):
        self.work(OK, FIX2, OK, OK)
        svc = self.service()
        t = self.until(svc, lambda t: t.get('step') == STEP_DEVELOP and t.get('verdict'))
        self.assertEqual((t['verdict'], t['counters']['fix_rounds']), ('CHANGES_REQUIRED', 1))
        self.done(svc)
        prompt = self.prompts('code')[1]
        self.assertIn('All good.', prompt)
        self.assertIn('Second says fix the footer.', prompt)
        self.assertEqual(self.who('review_start'), ['beta', 'gamma'] * 2)
        self.assertEqual(self.merged(), 'v1')

    def test_changes_from_the_first_do_not_hide_the_second_opinion(self):
        self.work(FIX, OK, OK, OK)
        svc = self.service()
        t = self.until(svc, lambda t: t.get('step') == STEP_DEVELOP and t.get('verdict'))
        self.assertEqual((t['verdict'], t['counters']['fix_rounds']), ('CHANGES_REQUIRED', 1), 'one round for the pair')
        self.done(svc)
        self.assertIn('First says fix the title.', self.prompts('code')[1])
        self.assertIn('All good.', self.prompts('code')[1])

    def test_the_second_reviewer_does_not_see_the_first_verdict(self):
        self.work(FIX, FIX2, OK, OK)
        svc = self.service()
        self.done(svc)
        first, second, third, fourth = self.prompts('review')
        self.assertNotIn('First says fix the title.', second)
        for later in (third, fourth):       # both about the version before
            self.assertIn('First says fix the title.', later)
            self.assertIn('Second says fix the footer.', later)
        self.assertNotIn('All good.', fourth)

    def test_the_window_of_the_mandate_has_room_for_both(self):
        svc = self.service()
        svc.config.data['develop']['report_window_chars'] = 400
        t = {'report': 'a' * 5000 + 'END1', 'second_review': {
            'state': 'done', 'report': 'b' * 5000 + 'END2', 'verdict': 'CHANGES_REQUIRED', 'first': {'verdict': 'APPROVED'}}}
        text = svc.pipeline.gate_window(t)
        self.assertLessEqual(len(text), 400)
        self.assertGreater(text.count('a'), 100)
        self.assertGreater(text.count('b'), 100)
        self.assertIn('END1', text)
        self.assertTrue(text.endswith('END2'))
        t['second_review']['report'] = 'short'
        self.assertGreater(svc.pipeline.gate_window(t).count('a'), 250, 'the room that one does not need goes to the other')
        t['second_review']['state'] = 'skipped'
        self.assertEqual(svc.pipeline.gate_window(t), t['report'][-400:])

    def test_stop_of_the_first_asks_the_person_at_once(self):
        self.work(STOP)
        svc = self.service()
        self.until(svc, lambda t: t.get('blocked'))
        self.assertEqual(self.who('review_start'), ['beta'])

    def test_stop_of_the_second_asks_the_person(self):
        self.work(OK, STOP)
        svc = self.service()
        t = self.until(svc, lambda t: t.get('blocked'))
        self.assertEqual(t['verdict'], 'STOP')
        self.assertIn('Second says stop.', json.dumps(svc.questions.items('open')))

    def test_partial_work_gets_the_second_review_only_when_it_is_complete(self):
        self.set_scenario({'code': [{'write': {'src/a.txt': 'half'}, 'status': 'CANDIDATE'},
                                    {'write': {'src/a.txt': 'all'}, 'status': 'DONE'}], 'review': [OK]})
        self.done(self.service())
        self.assertEqual(self.who('review_start'), ['beta', 'beta', 'gamma'])

    def test_both_reports_are_published_and_kept(self):
        self.work(OK, {**OK, 'report': 'Also good.'})
        t = self.done(self.service())
        names = git(self.root, '--git-dir', str(self.remote), 'ls-tree', '-r', '--name-only', 'review/dev').splitlines()
        found = [n for n in names if 'AUTO-' in n]
        self.assertEqual(len(found), 2, found)
        for n, words in zip(sorted(found, key=len), ('All good.', 'Also good.')):
            self.assertIn(words, git(self.root, '--git-dir', str(self.remote), 'show', f'review/dev:{n}'))
        self.assertNotEqual(t['gate_file'], t['second_review']['file'])
        self.assertIn('Also good.', Path(t['second_review']['file']).read_text(encoding='utf-8'))

    def test_a_restart_between_the_two_loses_neither(self):
        self.work(OK, OK)
        svc = self.service()
        self.first_done(svc)
        svc.release()
        self.done(self.service())
        self.assertEqual(self.who('review_start'), ['beta', 'gamma'])

    def test_a_crash_right_after_the_first_verdict(self):
        """The file on the disk already says that a second review is needed."""
        self.work(OK, OK)
        svc = self.service()
        saved, real = [], svc.save_task

        def save(t):
            real(t)
            if t.get('verdict'):
                saved.append(copy.deepcopy(read_json(svc.store.task_path('T1'))))
        with patch.object(svc, 'save_task', save):
            self.first_done(svc)
        self.assertEqual(saved[0]['second_review']['state'], 'pending')

    def test_a_reply_that_is_not_valid_is_asked_again_to_the_same_agent(self):
        self.work(OK, {'raw': '{"sha": "__SHA__", "verdict": "APPROVED", "report": "Fine.", "extra": 1'}, OK)
        svc = self.service()
        self.first_done(svc)
        self.run_ticks(svc, 1)
        t = self.tstate(svc, 'T1')
        self.assertTrue(t.get('protocol_recovery'))
        self.assertEqual(t['second_review']['state'], 'pending')
        with svc._as_team(svc.quota.roles()):
            self.assertEqual(svc.pipeline.agent_for(STEP_REVIEW, t), 'gamma')
        self.run_ticks(svc, 1)
        self.assertEqual(self.who('protocol_recovery'), ['gamma'])

    def test_an_error_of_the_second_reviewer_repeats_only_its_review(self):
        self.work(OK, {'exit': 1, 'stderr': 'boom'}, OK)
        svc = self.service()
        self.done(svc)
        self.assertEqual(self.who('review_start'), ['beta', 'gamma', 'gamma'])

    def test_sent_back_to_the_author_between_the_two(self):
        self.work(OK, OK, OK)
        svc = self.service()
        self.first_done(svc)
        self.assertTrue(self.control(svc, 'task-redevelop', task='T1', reason='Shorter')['ok'])
        self.assertNotIn('second_review', self.tstate(svc, 'T1'))
        self.done(svc)
        self.assertEqual(self.who('review_start'), ['beta', 'beta', 'gamma'])

    def test_the_mandate_of_the_task_does_not_change(self):
        """Work already checked under the earlier version stays valid."""
        svc = self.service()
        plain = copy.deepcopy(svc.config)
        plain.data['review'] = {k: v for k, v in plain.data['review'].items() if not k.startswith('second_')}
        task, now = svc.task('T1'), svc.pipeline.mandate(svc.task('T1'))
        svc.pipeline.cfg = plain
        self.assertEqual(svc.pipeline.mandate(task), now)


class Modes(SecondEnv):
    def test_when_same_llm(self):
        for same, expected in ((True, ['beta', 'gamma']), (False, ['beta'])):
            with self.subTest(same=same):
                other = type(self)('test_when_same_llm')
                other.second = {'second_mode': 'when_same_llm', 'second_reviewer': 'gamma'}
                other.setUp()
                self.addCleanup(other.doCleanups)
                other.work(OK)
                with patch.object(ProjectConfig, 'provider', lambda cfg, aid: 'One' if same and aid in ('alpha', 'beta') else aid):
                    other.done(other.service())
                self.assertEqual(other.who('review_start'), expected)

    def test_sampled_is_the_same_after_a_restart_and_follows_the_percentage(self):
        self.settings(second_mode='sampled', second_percent=30)
        svc = self.service()
        p, t = svc.pipeline, {'developed_by': 'alpha', 'reviewed_by': 'beta'}
        tasks = [{'id': f'T{n}', 'source': None} for n in range(2000)]
        drawn = [x['id'] for x in tasks if p.second_agent(x, t)]
        self.assertTrue(500 < len(drawn) < 700, len(drawn))
        svc.release()
        again = self.service().pipeline
        self.assertEqual(drawn, [x['id'] for x in tasks if again.second_agent(x, t)])
        self.settings(second_percent=100)
        svc = again.ctx
        svc.tick()
        self.assertTrue(all(svc.pipeline.second_agent(x, t) for x in tasks))

    def test_turned_on_while_a_task_waits_for_the_merge(self):
        """Also for the state written by the earlier version, that knows nothing of a second review."""
        self.settings(second_mode='off')
        self.work(OK, OK)
        svc = self.service()
        t = self.until(svc, lambda t: t.get('step') == STEP_INTEGRATE)
        for key in ('reviewed_by', 'second_review'):
            t.pop(key, None)
        svc.store.save_task(t)
        self.settings(second_mode='always')
        self.done(svc)
        self.assertEqual(self.who('review_start'), ['beta', 'gamma'])

    def test_turned_off_while_the_second_review_waits(self):
        self.work(OK)
        svc = self.service()
        self.first_done(svc)
        self.settings(second_mode='off')
        t = self.done(svc)
        self.assertEqual(self.who('review_start'), ['beta'])
        self.assertEqual(t['second_review']['state'], 'skipped')
        self.assertIn('turned off', t['second_review']['reason'])

    def test_the_author_is_the_same_ai_as_the_second_reviewer(self):
        """After a change of the settings the new author, another AI, takes the work over."""
        self.work(OK, OK, OK, OK)
        svc = self.service()
        t = self.first_done(svc)
        t['second_review']['authors'], t['developed_by'] = ['gamma'], 'gamma'
        svc.store.save_task(t)
        t = self.done(svc)
        self.assertEqual(self.who('develop_start'), ['alpha', 'alpha'])
        self.assertEqual((t['second_review']['state'], t['second_review']['authors']), ('done', ['alpha']))

    def test_no_author_of_another_ai_is_a_visible_skip(self):
        self.work(OK)
        svc = self.service()
        t = self.first_done(svc)
        t['second_review']['authors'] = ['gamma']
        svc.store.save_task(t)
        with patch.object(svc.pipeline, 'other_author', return_value=False):
            t = self.done(svc)
        self.assertEqual(t['second_review']['reason'], SAME_AI)
        self.assertEqual(len(self.events('second_review_skipped')), 1)


class Quota(SecondEnv):
    limits = {'warn_at_percent': [50, 75], 'stop_at_percent': 90}

    def setUp(self):
        super().setUp()
        self.usage['gamma'] = 95

    def test_wait_until_the_quota_resets(self):
        self.work(OK, OK)
        svc = self.service()
        self.first_done(svc)
        self.run_ticks(svc, 5)
        t = self.tstate(svc, 'T1')
        self.assertEqual((t['status'], self.who('review_start')), ('WAITING_SERVICE', ['beta']))
        self.assertIn('gamma has reached the usage limit set for this project', svc.waiting_tasks()['T1'])
        self.assertEqual(svc.svc['status'], 'WAITING_QUOTA')
        self.assertIsNone(self.question(svc), 'the second reviewer has no role: nothing to choose')
        self.clock.advance(51 * HOUR)
        self.usage['gamma'] = 1
        self.reset += 7 * 24 * HOUR
        self.done(svc)
        self.assertEqual(self.who('review_start'), ['beta', 'gamma'])

    def test_wait_survives_a_restart(self):
        self.work(OK, OK)
        svc = self.service()
        self.first_done(svc)
        self.run_ticks(svc, 2)
        svc.release()
        svc = self.service()
        self.run_ticks(svc, 3)
        self.assertEqual(self.who('review_start'), ['beta'])

    def test_skip_is_visible(self):
        self.settings(second_on_quota='skip')
        self.work(OK)
        svc = self.service()
        t = self.done(svc)
        self.assertEqual((self.who('review_start'), t['second_review']['state']), (['beta'], 'skipped'))
        self.assertIn('"gamma" is at its usage limit', t['second_review']['reason'])
        self.assertIn('second review skipped', self.texts('second_review_skipped')[0])

    def test_skip_keeps_the_verdict_of_the_first(self):
        self.settings(second_on_quota='skip')
        self.work(FIX, OK)
        svc = self.service()
        t = self.until(svc, lambda t: t.get('step') == STEP_DEVELOP and t.get('verdict'))
        self.assertEqual((t['verdict'], t['counters']['fix_rounds']), ('CHANGES_REQUIRED', 1))

    def test_the_service_itself_says_that_the_quota_is_over(self):
        self.usage.clear()
        self.settings(second_on_quota='skip')
        self.work(OK, {'exit': 1, 'stderr': 'usage limit'})
        svc = self.service()
        t = self.done(svc)
        self.assertEqual(self.who('review_start'), ['beta', 'gamma'], 'tried once, then skipped')
        self.assertEqual(svc.services.data['gamma']['status'], WAITING_QUOTA)
        self.assertEqual(t['second_review']['state'], 'skipped')

    def test_other_problems_are_never_a_reason_to_skip(self):
        self.usage.clear()
        self.settings(second_on_quota='skip')
        self.work(OK, {'exit': 1, 'stderr': 'not logged in'})
        svc = self.service()
        self.first_done(svc)
        self.run_ticks(svc, 5)
        self.assertEqual(svc.services.data['gamma']['status'], REQUIRES_HUMAN)
        self.assertNotEqual(self.tstate(svc, 'T1')['status'], DONE)
        self.assertTrue(svc.questions.items('open'), 'the person is asked to sign in')

    def test_warnings_of_the_second_reviewer(self):
        self.usage['gamma'] = 60
        svc = self.service()
        self.look(svc)
        self.look(svc)
        self.assertEqual(len(self.events('quota_warning')), 1)
        self.assertIn('gamma', self.texts('quota_warning')[0])
        self.assertIn('gamma', json.dumps(svc.svc['quota']['pools']))
        self.assertFalse(svc.svc['second_quota'])

    def test_the_second_reviewer_is_never_offered_as_a_reserve(self):
        self.usage['alpha'], self.usage['gamma'] = 95, 1
        svc = self.service()
        self.look(svc)
        self.assertNotIn('gamma', json.dumps(self.question(svc)))

    def test_a_reading_that_fails_keeps_the_limit(self):
        svc = self.service()
        self.look(svc)
        self.assertEqual(svc.quota.over('gamma'), True)
        self.usage['gamma'] = None
        self.look(svc)
        self.assertEqual(svc.quota.over('gamma'), True)

    def test_nothing_is_recorded_without_a_second_review(self):
        self.settings(second_mode='off')
        svc = self.service()
        self.look(svc)
        self.assertNotIn('second_quota', svc.svc)


class Balanced(SecondEnv):
    """With the work shared between two authors (V35)."""
    limits = {'balancing': 'on', 'warn_at_percent': [], 'stop_at_percent': 90}

    def project(self, **over):
        d = super().project(**over)
        d['agents']['delta'] = copy.deepcopy(d['agents']['alpha'])
        d['roles'] = {'coder': ['alpha', 'delta'], 'reviewer': 'beta'}
        return d

    def test_second_review_and_its_limit(self):
        self.work(OK, OK)
        svc = self.service()
        self.usage['gamma'] = 95
        self.first_done(svc)
        self.run_ticks(svc, 3)
        self.assertEqual(self.who('review_start'), ['beta'])
        self.usage['gamma'] = 10
        self.clock.advance(51 * HOUR)
        self.reset += 7 * 24 * HOUR
        self.done(svc)
        self.assertEqual(self.who('review_start'), ['beta', 'gamma'])


class OnDemand(SecondEnv):
    second = {'second_mode': 'on_demand', 'second_reviewer': 'gamma'}

    def ask(self, svc, agent=None, task='T1', who='op'):
        return self.control(svc, 'review-again', who, task=task, agent=agent)

    def test_before_the_merge(self):
        self.work(OK, FIX2, OK, OK)
        svc = self.service()
        self.until(svc, lambda t: t.get('step') == STEP_REVIEW)
        result = self.ask(svc)
        self.assertTrue(result['ok'], result)
        self.done(svc)
        self.assertEqual(self.who('review_start'), ['beta', 'gamma'] * 2, 'until the merge')

    def test_while_the_reviewed_task_waits_for_the_merge(self):
        self.work(OK, FIX2)
        svc = self.service()
        self.until(svc, lambda t: t.get('step') == STEP_INTEGRATE)
        self.assertTrue(self.ask(svc, 'gamma')['ok'])
        self.assertEqual(self.tstate(svc, 'T1')['step'], STEP_REVIEW)
        svc.tick()
        self.assertEqual(self.tstate(svc, 'T1')['verdict'], 'CHANGES_REQUIRED')

    def test_asked_again_after_a_second_review(self):
        self.settings(second_mode='always')
        self.work(OK, OK, OK)
        svc = self.service()
        self.until(svc, lambda t: t.get('step') == STEP_INTEGRATE)
        self.assertTrue(self.ask(svc)['ok'])
        self.done(svc)
        self.assertEqual(self.who('review_start'), ['beta', 'gamma', 'gamma'])

    def test_during_a_step_the_request_waits_in_its_folder(self):
        self.work(OK, OK)
        svc = self.service()
        self.until(svc, lambda t: t.get('step') == STEP_REVIEW)
        with patch.dict(svc.jobs, {'T1': object()}):
            self.assertEqual(self.ask(svc), {'deferred': True})
            self.assertNotIn('second_asked', self.tstate(svc, 'T1'))
        svc.release()       # the request is not lost
        svc = self.service()
        self.done(svc)
        self.assertEqual(self.who('review_start'), ['beta', 'gamma'])

    def test_refusals(self):
        self.work(OK)
        svc = self.service()
        self.assertIn('no work', self.ask(svc)['error'])
        self.assertIn('does not exist', self.ask(svc, task='T9')['error'])
        self.until(svc, lambda t: t.get('step') == STEP_INTEGRATE)
        for agent, words in (('nobody', 'not in the settings'), ('alpha', 'same AI'), ('beta', 'already the reviewer')):
            self.assertIn(words, self.ask(svc, agent)['error'])
        self.assertFalse(self.ask(svc, who='guest')['ok'])
        svc.config.data['review']['second_reviewer'] = None
        self.assertIn('--with', self.ask(svc)['error'])
        self.assertNotIn('second_asked', self.tstate(svc, 'T1'))

    def merge(self, *review):
        self.work(OK, *review)
        svc = self.service()
        self.done(svc)
        return svc, self.remote_sha('dev')

    def test_after_the_merge_it_changes_nothing(self):
        svc, head = self.merge(FIX2)
        before = self.tstate(svc, 'T1')
        self.assertTrue(self.ask(svc)['ok'])
        self.run_ticks(svc, 4)
        t = self.tstate(svc, 'T1')
        self.assertEqual(self.remote_sha('dev'), head)
        for key in ('status', 'step', 'verdict', 'integrated_sha', 'report', 'blocked', 'last_review'):
            self.assertEqual(t.get(key), before.get(key), key)
        self.assertNotIn('audit_request', t)
        self.assertEqual([(a['agent'], a['verdict'], a['by']) for a in t['audits']], [('gamma', 'CHANGES_REQUIRED', 'op')])
        self.assertIn('Second says fix the footer.', Path(t['audits'][0]['file']).read_text(encoding='utf-8'))
        self.assertIn(head, self.prompts('review')[-1])
        self.assertNotIn('All good.', self.prompts('review')[-1])
        self.assertFalse(svc.questions.items('open'))
        self.assertEqual([p.name for p in svc.pipeline.task_dir('T1').glob('audit-*')], [])
        names = git(self.root, '--git-dir', str(self.remote), 'ls-tree', '-r', '--name-only', 'review/dev')
        self.assertIn('__gate-later1.md', names)
        self.assertTrue(self.ask(svc, 'beta')['ok'], 'also by the first reviewer, as often as wanted')
        self.run_ticks(svc, 3)
        self.assertEqual([a['n'] for a in self.tstate(svc, 'T1')['audits']], [1, 2])

    def test_later_review_waits_for_the_quota_and_survives_a_restart(self):
        svc, _ = self.merge(OK)
        svc.services.temporary('gamma', WAITING_QUOTA, 'usage limit', self.clock.now() + HOUR, [600])
        self.assertTrue(self.ask(svc)['ok'])
        self.run_ticks(svc, 2)
        self.assertIn('usage limit', self.tstate(svc, 'T1')['audit_request']['waiting'])
        self.assertIn('already waits', self.ask(svc)['error'])
        svc.release()
        svc = self.service()
        self.clock.advance(2 * HOUR)
        self.run_ticks(svc, 3)
        self.assertEqual(len(self.tstate(svc, 'T1')['audits']), 1)

    def test_later_review_ended_by_a_crash_starts_again(self):
        svc, _ = self.merge(OK)
        self.ask(svc)
        with patch.object(Service, '_run_job', lambda *a: None):    # it started, and the engine ended
            svc.tick()
        t = self.tstate(svc, 'T1')
        self.assertEqual((t['status'], t['job']['step']), (DONE, 'audit'))
        svc.release()
        svc = self.service()
        self.run_ticks(svc, 3)
        t = self.tstate(svc, 'T1')
        self.assertEqual((t['status'], t['job'], len(t['audits'])), (DONE, None, 1))

    def test_later_review_interrupted_by_a_service_problem_keeps_the_task_completed(self):
        svc, _ = self.merge({'exit': 1, 'stderr': 'usage limit'}, OK)
        self.ask(svc)
        self.run_ticks(svc, 2)
        t = self.tstate(svc, 'T1')
        self.assertEqual((t['status'], t['step']), (DONE, None))
        self.assertIn('audit_request', t)
        self.clock.advance(HOUR)
        self.run_ticks(svc, 2)
        self.assertEqual(len(self.tstate(svc, 'T1')['audits']), 1)

    def test_later_review_that_cannot_be_done_ends_without_a_question(self):
        svc, head = self.merge({'exit': 1, 'stderr': 'boom'})
        self.ask(svc)
        self.run_ticks(svc, 6)
        t = self.tstate(svc, 'T1')
        self.assertEqual((t['status'], self.remote_sha('dev')), (DONE, head))
        self.assertNotIn('audit_request', t)
        self.assertIn('error', t['audits'][0])
        self.assertEqual(len(self.events('audit_failed')), 1)
        self.assertFalse(svc.questions.items('open'))

    def test_later_review_with_replies_that_are_not_valid_ends(self):
        svc, _ = self.merge({'raw': 'no json'})
        self.ask(svc)
        self.run_ticks(svc, 8)
        self.assertIn('no valid reply', self.tstate(svc, 'T1')['audits'][0]['error'])
        self.assertEqual(self.who('audit_start'), ['gamma'] * 3)

    def test_later_review_respects_the_limit_of_reviews(self):
        svc, _ = self.merge(OK)
        svc.svc['budget_overrides'] = {'reviews': 1}
        self.ask(svc)
        self.run_ticks(svc, 2)
        self.assertIn('limit of 1 reviews', self.tstate(svc, 'T1')['audit_request']['waiting'])


class Settings(unittest.TestCase):
    def config(self, review=None):
        base = {'timeout_seconds': 60, 'max_sessions': 1, 'capabilities': ['code', 'review']}
        d = {'schema_version': 1, 'project': {'id': 'demo', 'name': 'Demo'},
             'repositories': {'app': {'url': '/x', 'integration_branches': {'dev': {'start': 'a' * 40}}}},
             'agents': {'one': {**base, 'adapter': 'claude-code', 'command': ['x']}, 'two': {**base, 'adapter': 'claude-code', 'command': ['x']},
                        'three': {**base, 'adapter': 'codex', 'command': ['y']}},
             'roles': {'author': 'one', 'reviewer': 'two'},
             'validation': {'steps': [{'name': 'check', 'command': ['true']}]},
             'governance': {'humans': {'op': {'roles': ['operator', 'technical_lead']}},
                            'question_routing': {'default': 'technical_lead'}, 'plan_approvers': ['technical_lead'],
                            'operator_roles': ['operator']}}
        if review is not None:
            d['review'] = review
        return ProjectConfig(d, Path('project.json'))

    def problems(self, review):
        try:
            self.config(review).validate()
        except ConfigError as ex:
            return str(ex)
        return ''

    def test_providers(self):
        cfg = self.config()
        self.assertEqual(cfg.provider('one'), cfg.provider('two'))
        self.assertNotEqual(cfg.provider('one'), cfg.provider('three'))

    def test_defaults(self):
        self.assertEqual(self.config().second_review, ('off', None, 25, 'wait'))

    def test_valid(self):
        for review in (None, {}, {'second_mode': 'off'}, {'second_mode': 'on_demand'},
                       *({'second_mode': m, 'second_reviewer': 'three'} for m in ('always', 'when_same_llm', 'sampled'))):
            self.assertNotIn('second_', self.problems(review), review)

    def test_not_valid(self):
        for review, words in (({'second_mode': 'often'}, 'second_mode'), ({'second_mode': ['x']}, 'second_mode'),
                              ({'second_percent': 0}, 'second_percent'), ({'second_percent': True}, 'second_percent'),
                              ({'second_on_quota': 'stop'}, 'second_on_quota'), ({'second_reviewer': 3}, 'second_reviewer'),
                              ({'second_mode': 'always'}, 'required by'),
                              ({'second_mode': 'always', 'second_reviewer': 'nobody'}, 'not configured'),
                              ({'second_mode': 'always', 'second_reviewer': 'two'}, 'already has another job')):
            self.assertIn(words, self.problems(review), review)
        self.assertIn('is the same AI as one', self.problems({'second_mode': 'always', 'second_reviewer': 'two'}))

    def test_schema(self):
        schema = json.loads((ROOT / 'schemas' / 'project.schema.json').read_text(encoding='utf-8'))
        found = schema['properties']['review']['properties']
        self.assertEqual(found['second_mode']['enum'], ['off', 'always', 'when_same_llm', 'sampled', 'on_demand'])
        self.assertEqual(found['second_on_quota']['enum'], ['wait', 'skip'])


del QuotaEnv        # only its classes with tests of their own run here

if __name__ == '__main__':
    unittest.main()
