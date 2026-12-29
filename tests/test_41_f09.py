"""F09. An answer to a branch question applies only to the version shown."""
import os
from unittest.mock import patch

from helpers import Env, git
from orchestrator.core.gitops import Git
from orchestrator.core.questions import ANSWERED, OPEN, WITHDRAWN
from orchestrator.core.util import iso


class BranchEnv(Env):
    def setUp(self):
        dates = patch.dict(os.environ, GIT_AUTHOR_DATE='2026-01-01T00:00:00Z',
                           GIT_COMMITTER_DATE='2026-01-01T00:00:00Z', GIT_CONFIG_NOSYSTEM='1')
        dates.start()
        self.addCleanup(dates.stop)
        super().setUp()
        self.svc = self.service()
        self.assertEqual(self.svc.pipeline.integration_head('app', 'dev'), self.base)
        self.clone = self.svc.pipeline.integration_dir('app', 'dev')
        self.version = self.advance('outside change')
        self.svc.tick()
        self.svc.tick()
        [self.q] = self.svc.questions.items(OPEN)
        self.assertEqual(self.q['quarantine'], 'app:dev')

    def advance(self, message):
        git(self.seed, 'commit', '-qm', message, '--allow-empty')
        git(self.seed, 'push', '-q', 'origin', 'HEAD:refs/heads/dev')
        return self.remote_sha('dev')

    def answer(self, text, lift=False, who='op'):
        return self.control(self.svc, 'answer', who=who, question=self.q['id'], text=text, lift_quarantine=lift)

    def restart(self):
        self.svc.release()
        self.svc = self.service(approve=False)
        self.q = self.svc.questions.get(self.q['id'])

    def assert_protected(self):
        self.assertEqual(self.q['status'], OPEN)
        self.assertTrue(self.svc.quarantined('app', 'dev'))
        self.assertEqual(self.svc.store.integration('app', 'dev')['head'], self.base)


class BranchAnswers(BranchEnv):
    def test_rc2_number_with_explanation_and_lift_records_the_version(self):
        result = self.answer('1. I checked the changes.', lift=True)
        self.assertTrue(result['ok'], result)
        record = self.svc.store.integration('app', 'dev')
        self.assertEqual(record['head'], self.version)
        self.assertEqual((record['accepted_by'], record['accepted_at']), ('op', iso(self.clock.now())))
        self.assertEqual(git(self.clone, 'rev-parse', 'HEAD'), self.version)
        self.restart()
        self.assertEqual((self.q['status'], self.q['answered_by']), (ANSWERED, 'op'))
        self.assertIn(self.version[:12], self.q['answer'])
        self.assertIn(self.version[:12], self.q['problem'])
        self.assertFalse(self.svc.quarantined('app', 'dev'))
        self.assertEqual(self.svc.pipeline.integration_head('app', 'dev'), self.version)

    def test_explanation_without_lift(self):
        result = self.answer('1. Checked the latest version.')
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.svc.store.integration('app', 'dev')['head'], self.version)

    def test_only_an_operator_can_accept_even_with_the_flag(self):
        self.svc.config.data['governance']['humans']['po']['roles'].append('technical_lead')
        self.assertFalse(self.answer('1. Checked.', lift=True, who='po')['ok'])
        self.assert_protected()

    def test_stale_after_restart_and_retry(self):
        later = self.advance('another change')
        self.restart()
        for text in ('1', self.q['alternatives'][0], '1. Checked.'):
            self.assertFalse(self.answer(text, lift=True)['ok'])
            self.assert_protected()
            self.assertEqual(git(self.clone, 'rev-parse', 'HEAD'), self.base)
            self.assertEqual(self.remote_sha('dev'), later)

    def test_different_version_in_the_hold_cannot_be_accepted(self):
        self.svc.quarantined('app', 'dev')['head'] = self.base
        self.assertFalse(self.answer('1')['ok'])
        self.assert_protected()

    def test_queued_answer_rechecks_the_version_when_the_clone_is_free(self):
        with patch.object(self.svc.pipeline, 'clone_lock') as lock:
            lock.return_value.acquire.return_value = False
            self.assertTrue(self.answer('1. Checked.').get('deferred'))
        self.advance('changed while busy')
        self.restart()
        self.svc.process_control()
        self.assertFalse(list((self.instance / 'control' / 'inbox').glob('*.json')))
        self.assert_protected()

    def test_change_during_resolution(self):
        original = Git.ancestor

        def move_after_check(git_ops, cwd, old, new):
            allowed = original(git_ops, cwd, old, new)
            self.advance('changed during acceptance')
            return allowed

        with patch.object(Git, 'ancestor', move_after_check):
            self.assertFalse(self.answer('1')['ok'])
        self.assert_protected()

    def test_invalid_choices_do_not_clear_the_hold(self):
        for text in ('', 'yes', '0', '3. Unknown', '10. Wrong', '1.2', '1abc'):
            for lift in (False, True):
                with self.subTest(text=text, lift=lift):
                    self.assertFalse(self.answer(text, lift)['ok'])
                    self.assert_protected()

    def test_check_again_does_not_accept_a_new_version(self):
        self.advance('later')
        self.assertTrue(self.answer('2. Please check again.')['ok'])
        self.assertEqual(self.svc.store.integration('app', 'dev')['head'], self.base)
        self.svc.tick()
        self.svc.tick()
        [new] = self.svc.questions.items(OPEN)
        self.assertNotEqual(new['id'], self.q['id'])
        self.assertFalse(self.answer('1')['ok'])
        self.assertTrue(self.svc.quarantined('app', 'dev'))

    def test_repeated_reports_cannot_retarget_an_open_question(self):
        def report(version):
            return self.svc.questions.ask(task=None, recipient='technical_lead', kind='quarantine',
                                          problem=f'Branch dev (app) in quarantine: moved to {version}',
                                          branch='dev', sha=version, quarantine='app:dev', blocked=['T2'])

        same, new = report(self.version)
        self.assertFalse(new)
        self.assertEqual(same['id'], self.q['id'])
        replacement, new = report(self.advance('new revision'))
        self.assertTrue(new)
        self.assertEqual(replacement['blocked_tasks'], ['T1', 'T2'])
        self.assertEqual(self.q['status'], WITHDRAWN)
        self.assertFalse(self.answer('1')['ok'])
        self.assertEqual(self.svc.questions.items(OPEN), [replacement])

    def use_rc2_state(self):
        self.q.update(sha=None, branch=None)
        self.svc.questions.save()
        hold = self.svc.quarantined('app', 'dev')
        hold.pop('head', None)
        hold.pop('question', None)
        self.svc.save_svc()
        self.restart()

    def test_saved_rc2_question_accepts_the_observed_version(self):
        self.use_rc2_state()
        self.assertTrue(self.answer('1. Checked.', lift=True)['ok'])
        self.assertEqual(self.svc.store.integration('app', 'dev')['head'], self.version)
        self.assertFalse(self.svc.quarantined('app', 'dev'))

    def test_saved_rc2_question_cannot_follow_a_fetch(self):
        self.use_rc2_state()
        self.advance('changed before upgrade')
        git(self.clone, 'fetch', '-q', 'origin')
        self.assertFalse(self.answer('1')['ok'])
        self.assert_protected()

    def test_inbox_recovery_after_saving_the_version_before_the_answer(self):
        with patch.object(self.svc, '_record_answer', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.answer('1. Checked.')
        accepted = self.svc.store.integration('app', 'dev')
        self.assertEqual(accepted['head'], self.version)
        self.clock.advance(60)
        self.advance('changed while stopped')
        self.restart()
        self.svc.process_control()
        self.assertEqual(self.q['status'], ANSWERED)
        self.assertEqual(self.svc.store.integration('app', 'dev'), accepted)
        self.assertFalse(self.svc.quarantined('app', 'dev'))
        self.svc.tick()
        self.svc.tick()
        [new] = self.svc.questions.items(OPEN)
        self.assertNotEqual(new['id'], self.q['id'])
        self.assertEqual(new['sha'], self.remote_sha('dev'))

    def test_replay_after_interruption_only_finishes_the_recorded_answer(self):
        with patch.object(self.svc.questions, 'answer', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.answer('1. Checked.', lift=True)
        self.advance('changed before recovery')
        self.restart()
        self.svc.process_control()
        self.assertEqual(self.q['status'], ANSWERED)
        self.assertFalse(self.svc.quarantined('app', 'dev'))
        self.assertEqual(self.svc.store.integration('app', 'dev')['head'], self.version)
        self.assertTrue(self.answer('1')['ok'])
        self.assertEqual([d['id'] for d in self.tstate(self.svc, 'T1')['decisions']], [self.q['id']])


class LocalAnswers(BranchEnv):
    def project(self):
        project = super().project()
        project['repositories']['app']['push'] = False
        return project

    def advance(self, message):
        git(self.clone, 'commit', '-qm', message, '--allow-empty')
        return git(self.clone, 'rev-parse', 'HEAD')

    def test_local_project_uses_the_local_version(self):
        with patch.object(Git, 'fetch', side_effect=AssertionError('unexpected fetch')):
            result = self.answer(self.q['alternatives'][0])
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.svc.store.integration('app', 'dev')['head'], self.version)
        self.assertFalse(self.svc.quarantined('app', 'dev'))

    def test_stale_local_version(self):
        self.advance('later local change')
        self.assertFalse(self.answer('1. Checked.')['ok'])
        self.assert_protected()
