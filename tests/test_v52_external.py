"""V52: checks, review and merge of work done outside Orkestrator, also with no author at all."""
import io
import json
import re
import sys
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from helpers import Env, git, read_json, write_json  # noqa: I001  (sets up the test environment first)
from test_v03_support import V03Case
from orchestrator import cli
from orchestrator.core import external
from orchestrator.core.config import ConfigError, load_config
from orchestrator.core.eventlog import read_events
from orchestrator.core.gitops import Git
from orchestrator.core.pipeline import Pipeline
from orchestrator.core.plan import validate_plan
from orchestrator.core.service import Job, Service
from orchestrator.ui import commands

SOURCE = 'people/feature'
# The check fails when a file says so, and leaves the list of the versions it looked at outside the project.
CHECK = ('import pathlib, subprocess, sys; '
         'open(sys.argv[1], "a").write(subprocess.check_output(["git", "rev-parse", "HEAD"], text=True)); '
         'sys.exit(any("BROKEN" in p.read_text() for p in pathlib.Path("src").rglob("*.txt")))')


class ExternalCase(Env):
    workers = 0

    def setUp(self):
        super().setUp()
        self.deliver(**{'src/a.txt': 'one'})

    def project(self, **over):
        data = super().project(**over)
        data['workers']['development'] = self.workers
        data['validation']['steps'] = [{'name': 'check', 'command': [sys.executable, '-c', CHECK, str(self.root / 'checked')]}]
        return data

    def outside(self, tid='T1', paths=('src/*',), branch=SOURCE, **kw):
        return self.task(tid, paths, source={'branch': branch}, **kw)

    def plan(self):
        return {**super().plan(), 'tasks': [self.outside()]}

    def deliver(self, branch=SOURCE, start=None, force=False, **files):
        """Somebody works outside and publishes the branch."""
        known = git(self.seed, 'branch', '--list', branch)
        if known and start is None:
            git(self.seed, 'switch', '-q', branch)
        else:
            git(self.seed, 'switch', '-q', '-C', branch, start or 'main')
        for name, text in files.items():
            path = self.seed / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding='utf-8')
        git(self.seed, 'add', '-A')
        git(self.seed, 'commit', '-qm', 'outside work')
        git(self.seed, 'push', '-q', *(['--force'] if force else []), 'origin', branch)
        return git(self.seed, 'rev-parse', 'HEAD')

    def checked(self):
        path = self.root / 'checked'
        return path.read_text().split() if path.exists() else []

    def question(self, svc, tid='T1'):
        found = svc.questions.open_for(tid)
        self.assertEqual(len(found), 1, found)
        return found[0]

    def content(self, name, branch='dev'):
        return git(self.root, '--git-dir', str(self.remote), 'show', f'{branch}:{name}')

    def until(self, svc, step):
        """Go on until the task is at this step. Unless an approval holds it, the step has just run and its
        result is not collected yet, as at any moment in which the engine can end."""
        for _ in range(6):
            svc.tick()
            if self.tstate(svc, 'T1')['step'] == step:
                return
        self.fail(self.tstate(svc, 'T1'))

    def until_running(self, svc, step):
        """Go on until this step has run and its result is not collected yet."""
        for _ in range(6):
            svc.tick()
            if 'T1' in svc.jobs and svc.jobs['T1'].step == step:
                return
        self.fail(self.tstate(svc, 'T1'))

    def approval_before_merge(self):
        plan = self.plan()
        plan['tasks'][0]['approval_required'] = [{'id': 'OK', 'role': 'operator', 'stage': 'integrate'}]
        write_json(self.instance / 'plan.json', plan)
        return plan

    def crash(self, svc, name, after=False):
        """The engine ends suddenly inside a method of Git: no handler of the step runs."""
        real = getattr(Git, name)

        def broken(*a, **kw):
            if after:
                real(*a, **kw)
            raise KeyboardInterrupt
        with patch.object(Git, name, broken), self.assertRaises(KeyboardInterrupt):
            svc.tick()
        svc.release()
        return self.service(approve=False)


class Delivery(ExternalCase):
    def test_from_the_branch_to_the_project_without_an_author(self):
        sha = self.remote_sha(SOURCE)
        svc = self.service()
        self.run_ticks(svc)
        t = self.tstate(svc, 'T1')
        self.assertEqual((t['status'], t['integrated_sha'], self.remote_sha('dev')), ('DONE', sha, sha))
        self.assertEqual({k: t['delivery'][k] for k in ('sha', 'branch', 'by', 'result')},
                         {'sha': sha, 'branch': SOURCE, 'by': 'plan', 'result': 'merged'})
        self.assertRegex(t['delivery']['at'], r'^\d{4}-\d\d-\d\dT')
        self.assertIsNone(t['agent_status'])
        self.assertEqual(self.checked(), [sha])
        self.assertEqual(self.prompts('code'), [])
        self.assertEqual(self.remote_sha(SOURCE), sha)
        self.assertIn(f'delivered from outside: branch {SOURCE}, commit {sha}', self.prompts('review')[0])
        self.assertEqual(svc.svc['counters'].get('development_seconds'), None)

    def test_the_branch_moves_on_after_the_version_was_taken(self):
        first = self.remote_sha(SOURCE)
        svc = self.service()
        svc.tick()
        later = self.deliver(**{'src/a.txt': 'two', 'other/x.txt': 'not allowed'})
        self.run_ticks(svc)
        self.assertEqual(self.remote_sha('dev'), first)
        self.assertEqual(self.checked(), [first])
        self.assertEqual(self.remote_sha(SOURCE), later)

    def test_a_version_rewritten_outside_is_still_available(self):
        first = self.remote_sha(SOURCE)
        svc = self.service()
        svc.tick()
        self.deliver(start='main', force=True, **{'src/b.txt': 'rewritten'})
        self.run_ticks(svc)
        self.assertEqual(self.remote_sha('dev'), first)

    def test_nothing_is_ever_pushed_on_the_source_branch(self):
        self.deliver(**{'src/a.txt': 'BROKEN'})
        pushed, real = [], Git.push

        def push(g, cwd, branch, *a):
            pushed.append(branch)
            return real(g, cwd, branch, *a)
        with patch.object(Git, 'push', push):
            svc = self.service()
            self.run_ticks(svc, 4)
            sha = self.deliver(**{'src/a.txt': 'good'})
            self.control(svc, 'task-deliver', task='T1')
            self.run_ticks(svc)
        self.assertEqual(self.tstate(svc, 'T1')['status'], 'DONE')
        self.assertIn('dev', pushed)
        self.assertNotIn(SOURCE, pushed)
        self.assertEqual(self.remote_sha(SOURCE), sha)

    def test_old_start_of_the_branch(self):
        """The project moved on before the first delivery: the checks and the review are repeated on the merge."""
        git(self.seed, 'switch', '-q', '-C', 'dev', 'main')
        (self.seed / 'news.txt').write_text('news')
        git(self.seed, 'add', '.')
        git(self.seed, 'commit', '-qm', 'news')
        git(self.seed, 'push', '-q', 'origin', 'dev')
        svc = self.service()
        self.run_ticks(svc)
        self.assertEqual(self.tstate(svc, 'T1')['status'], 'DONE')
        self.assertEqual((self.content('news.txt'), self.content('src/a.txt')), ('news', 'one'))
        self.assertEqual(self.checked(), [self.remote_sha(SOURCE), self.remote_sha('dev')])
        self.assertEqual(len(self.prompts('review')), 2)

    def test_files_left_by_the_checks_are_never_added(self):
        sha = self.remote_sha(SOURCE)
        svc = self.service()
        svc.tick()
        (svc.pipeline.repo_dir('T1') / 'src' / 'left.txt').write_text('left by an interrupted check')
        self.run_ticks(svc)
        self.assertEqual(self.remote_sha('dev'), sha)

    def test_no_branch_yet(self):
        git(self.seed, 'push', '-q', 'origin', '--delete', SOURCE)
        svc = self.service()
        self.run_ticks(svc, 3)
        q = self.question(svc)
        self.assertEqual(q['kind'], 'delivery_missing')
        self.assertIn(SOURCE, q['problem'])
        git(self.seed, 'push', '-q', 'origin', SOURCE)
        self.assertTrue(self.control(svc, 'answer', question=q['id'], text='1')['ok'])
        self.run_ticks(svc)
        self.assertEqual(self.tstate(svc, 'T1')['status'], 'DONE')

    def test_a_branch_without_changes_or_without_common_history(self):
        git(self.seed, 'push', '-q', '--force', 'origin', f'main:{SOURCE}')
        svc = self.service()
        self.run_ticks(svc, 2)
        self.assertIn('no change', self.question(svc)['problem'])
        git(self.seed, 'switch', '-q', '--orphan', 'alone')
        (self.seed / 'src').mkdir(exist_ok=True)
        (self.seed / 'src' / 'a.txt').write_text('alone')
        git(self.seed, 'add', '.')
        git(self.seed, 'commit', '-qm', 'alone')
        git(self.seed, 'push', '-q', '--force', 'origin', f'alone:{SOURCE}')
        self.control(svc, 'task-deliver', task='T1')
        self.run_ticks(svc, 2)
        self.assertIn('no common history', self.question(svc)['problem'])
        self.assertEqual(self.checked(), [])


class Scope(ExternalCase):
    def test_files_outside_the_task_stop_before_any_command_runs(self):
        sha = self.deliver(**{'other/x.txt': 'x'})
        svc = self.service()
        self.run_ticks(svc, 4)
        q = self.question(svc)
        self.assertEqual(q['kind'], 'delivery_scope')
        self.assertIn('other/x.txt', q['context'])
        self.assertEqual((self.checked(), self.prompts('review')), ([], []))
        # The plan allows them: the same version goes on, although the branch has a newer one.
        self.assertTrue(self.control(svc, 'scope-add', task='T1', paths=['other/*'], reason='needed')['ok'])
        self.deliver(**{'src/a.txt': 'later'})
        self.assertTrue(self.control(svc, 'answer', question=q['id'], text='2')['ok'])
        self.run_ticks(svc)
        self.assertEqual(self.tstate(svc, 'T1')['status'], 'DONE')
        self.assertEqual(self.remote_sha('dev'), sha)

    def test_forbidden_files_and_links(self):
        for mode, name, text in (('100644', '.github/x.txt', 'x'), ('120000', 'src/link', '../base.txt')):
            with self.subTest(name):
                self.setUp()
                blob = self.root / 'blob'
                blob.write_text(text)
                sha = git(self.seed, 'hash-object', '-w', str(blob))
                git(self.seed, 'update-index', '--add', '--cacheinfo', f'{mode},{sha},{name}')
                git(self.seed, 'commit', '-qm', 'link')
                git(self.seed, 'push', '-q', 'origin', SOURCE)
                svc = self.service()
                self.run_ticks(svc, 3)
                self.assertEqual(self.question(svc)['kind'], 'delivery_scope')
                self.assertEqual(self.checked(), [])
                svc.release()


class NewDelivery(ExternalCase):
    def setUp(self):
        super().setUp()
        self.set_scenario({'review': [{'verdict': 'CHANGES REQUIRED', 'report': 'Please rename the title.'},
                                      {'verdict': 'APPROVED'}]})

    def refused(self):
        svc = self.service()
        self.run_ticks(svc, 5)
        return svc

    def test_changes_required_then_a_new_version(self):
        first = self.remote_sha(SOURCE)
        svc = self.refused()
        q = self.question(svc)
        self.assertEqual((q['kind'], self.tstate(svc, 'T1')['status']), ('delivery_review', 'BLOCKED_HUMAN'))
        report = self.tstate(svc, 'T1')['delivery']['report']
        self.assertIn(report, q['problem'])
        text = Path(report).read_text(encoding='utf-8')
        self.assertIn('Please rename the title.', text)
        self.assertIn(f'branch {SOURCE}, commit {first}', text)
        # A new commit alone changes nothing: a person must ask for it.
        second = self.deliver(**{'src/a.txt': 'two'})
        self.run_ticks(svc, 3)
        self.assertEqual(self.tstate(svc, 'T1')['delivery']['sha'], first)
        self.assertTrue(self.control(svc, 'task-deliver', task='T1')['ok'])
        self.assertEqual(svc.questions.open_for('T1'), [])
        self.run_ticks(svc)
        t = self.tstate(svc, 'T1')
        self.assertEqual((t['status'], self.remote_sha('dev'), t['delivery']['by']), ('DONE', second, 'op'))
        self.assertEqual([(d['sha'], d['result']) for d in t['deliveries']], [(first, 'review: CHANGES REQUIRED')])
        self.assertEqual(self.checked(), [first, second])
        self.assertIn('Please rename the title.', self.prompts('review')[1])

    def test_rewritten_branch_keeps_the_earlier_version(self):
        svc = self.refused()
        old = self.tstate(svc, 'T1')
        second = self.deliver(start='main', force=True, **{'src/b.txt': 'again'})
        self.control(svc, 'task-deliver', task='T1')
        self.run_ticks(svc)
        self.assertEqual(self.remote_sha('dev'), second)
        self.assertEqual(self.remote_sha(old['branch']), old['delivery']['sha'])

    def test_no_new_version_on_the_branch(self):
        svc = self.refused()
        self.control(svc, 'task-deliver', task='T1')
        self.run_ticks(svc, 3)
        self.assertIn('already checked', self.question(svc)['problem'])
        self.assertEqual(len(self.prompts('review')), 1)

    def test_only_a_clear_answer_takes_a_version(self):
        svc = self.refused()
        q = self.question(svc)
        self.deliver(**{'src/a.txt': 'half done'})
        result = self.control(svc, 'answer', question=q['id'], text='not yet, tomorrow')
        self.assertFalse(result['ok'])
        self.assertIn('number of one of the choices', commands.refusal(result['error']))
        self.run_ticks(svc, 2)
        self.assertEqual(self.question(svc)['id'], q['id'])
        self.assertTrue(self.control(svc, 'answer', question=q['id'], text='1')['ok'])
        self.run_ticks(svc)
        self.assertEqual(self.content('src/a.txt'), 'half done')

    def test_checks_that_fail_then_the_same_version_again(self):
        self.set_scenario({'review': [{'verdict': 'APPROVED'}]})
        self.deliver(**{'src/a.txt': 'BROKEN'})
        svc = self.refused()
        q = self.question(svc)
        self.assertEqual(q['kind'], 'delivery_checks')
        self.assertIn('Failed check "check"', q['context'])
        self.assertEqual(self.prompts('review'), [])
        self.assertTrue(self.control(svc, 'answer', question=q['id'], text='2')['ok'])
        self.run_ticks(svc, 3)
        self.assertEqual(len(self.checked()), 2)
        self.assertEqual(len(set(self.checked())), 1)
        good = self.deliver(**{'src/a.txt': 'good'})
        self.control(svc, 'task-deliver', task='T1')
        self.run_ticks(svc)
        self.assertEqual(self.remote_sha('dev'), good)

    def test_changed_task_checks_the_same_version_again(self):
        self.set_scenario({'review': [{'verdict': 'APPROVED'}]})
        plan = self.approval_before_merge()
        svc = self.service()
        self.until(svc, 'integrate')
        plan['tasks'][0]['acceptance_criteria'] = ['a new criterion']
        self.assertTrue(self.control(svc, 'plan-apply', plan=plan, reason='more precise')['ok'])
        self.control(svc, 'approve', id='OK')
        self.run_ticks(svc)
        sha = self.remote_sha(SOURCE)
        self.assertEqual((self.remote_sha('dev'), self.checked()), (sha, [sha, sha]))
        self.assertEqual(len(self.prompts('review')), 2)

    def test_requests_that_make_no_sense(self):
        svc = self.refused()
        self.assertIn('done outside', self.control(svc, 'task-redevelop', task='T1', reason='x')['error'])
        self.assertIn('does not exist', self.control(svc, 'task-deliver', task='T9')['error'])
        self.assertIn('not authorized', self.control(svc, 'task-deliver', who='guest', task='T1')['error'])


# Each word in src/a.txt makes the preparation or the check behave in its own way.
PREPARE = ('import pathlib, sys; text = pathlib.Path("src/a.txt").read_text(); '
           '"WRITES" in text and pathlib.Path("src/lock.txt").write_text("new"); '
           'sys.exit("the manifest is not valid" if "INVALID" in text else 0)')
UNTIDY = ('import pathlib, subprocess; text = pathlib.Path("src/a.txt").read_text(); '
          '"LEAVES" in text and pathlib.Path("src/left.txt").write_text("x"); '
          '"ELSEWHERE" in text and pathlib.Path("output.log").write_text("x"); '
          '"CHANGES" in text and pathlib.Path("src/a.txt").write_text("changed"); '
          '"COMMITS" in text and subprocess.check_call(["git", "-c", "user.name=check", "-c", "user.email=check", '
          '"commit", "-q", "--allow-empty", "-m", "by a check"])')


class ChecksThatCannotPass(ExternalCase):
    """Failures caused by the outside work, other than a check that ends with an error."""

    def project(self, **over):
        data = super().project(**over)
        data['validation']['pre_steps'] = [{'name': 'prepare', 'when_changed': ['src/a.txt'],
                                            'command': [sys.executable, '-c', PREPARE]}]
        data['validation']['steps'].append({'name': 'untidy', 'command': [sys.executable, '-c', UNTIDY]})
        return data

    def refused_then_corrected(self, text, *details):
        """The question is about the outside work, --show knows the result, and a new version is enough to go on."""
        bad = self.deliver(**{'src/a.txt': text})
        svc = self.service()
        self.run_ticks(svc, 4)
        q = self.question(svc)
        self.assertEqual(q['kind'], 'delivery_checks')
        for part in details:
            self.assertIn(part, q['context'])
        t = self.tstate(svc, 'T1')
        self.assertIn('check', t['delivery']['result'])
        self.assertFalse(t['validation_ok'])
        good = self.deliver(**{'src/a.txt': 'good'})
        self.assertTrue(self.control(svc, 'task-deliver', task='T1')['ok'])
        self.assertEqual(svc.questions.open_for('T1'), [])
        self.run_ticks(svc)
        t = self.tstate(svc, 'T1')
        self.assertEqual((t['status'], self.remote_sha('dev')), ('DONE', good))
        self.assertEqual([d['sha'] for d in t['deliveries']], [bad])
        self.assertEqual(len(self.prompts('review')), 1)

    def test_preparation_that_fails(self):
        self.refused_then_corrected('INVALID', 'Failed check "prepare"', 'the manifest is not valid')

    def test_preparation_that_changes_files(self):
        self.refused_then_corrected('WRITES', 'src/lock.txt')

    def test_check_that_leaves_a_file(self):
        self.refused_then_corrected('LEAVES', 'src/left.txt')

    def test_check_that_leaves_a_file_outside_the_task(self):
        self.refused_then_corrected('ELSEWHERE', 'output.log')

    def test_check_that_changes_a_file(self):
        self.refused_then_corrected('CHANGES', 'src/a.txt')

    def test_check_that_makes_a_commit(self):
        self.refused_then_corrected('COMMITS', 'only the version history')

    def test_a_request_during_the_step_that_fails_is_not_lost(self):
        for text in ('INVALID', 'LEAVES'):
            with self.subTest(text):
                self.setUp()
                self.deliver(**{'src/a.txt': text})
                svc = self.service()
                self.until_running(svc, 'publish')
                good = self.deliver(**{'src/a.txt': 'good'})
                self.assertEqual(self.control(svc, 'task-deliver', task='T1'), {'deferred': True})
                self.run_ticks(svc)
                self.assertEqual((self.tstate(svc, 'T1')['status'], self.remote_sha('dev')), ('DONE', good))
                svc.release()


class TechnicalQuestion(ExternalCase):
    """A technical problem of the task: the new version replaces the answer."""

    def blocked(self, during=None):
        svc = self.service()
        with patch.object(Pipeline, 'publish', side_effect=RuntimeError('unexpected')):
            self.until_running(svc, 'publish')
        if during:
            during(svc)
        svc.tick()
        return svc

    def test_a_new_version_closes_it(self):
        svc = self.blocked()
        self.assertEqual(self.question(svc)['kind'], 'technical_block')
        good = self.deliver(**{'src/a.txt': 'two'})
        self.assertTrue(self.control(svc, 'task-deliver', task='T1')['ok'])
        self.assertEqual(svc.questions.open_for('T1'), [])
        self.run_ticks(svc)
        self.assertEqual((self.tstate(svc, 'T1')['status'], self.remote_sha('dev')), ('DONE', good))

    def test_a_request_during_the_step_is_not_lost(self):
        good = []

        def during(svc):
            good.append(self.deliver(**{'src/a.txt': 'two'}))
            self.assertEqual(self.control(svc, 'task-deliver', task='T1'), {'deferred': True})
        svc = self.blocked(during)
        self.run_ticks(svc)
        self.assertEqual((self.tstate(svc, 'T1')['status'], self.remote_sha('dev')), ('DONE', good[0]))

    def test_what_a_new_version_does_not_settle(self):
        mine = {'kind': 'technical_block', 'task': 'T1', 'topic': 'step_error'}
        self.assertTrue(external.replaced_by_delivery(mine, 'T1'))
        for other in (None, {**mine, 'task': None}, {**mine, 'topic': 'process_alive'}, {**mine, 'kind': 'approval'},
                      {**mine, 'kind': 'service'}, {**mine, 'kind': 'quarantine'}, {**mine, 'kind': 'process_recovery'}):
            with self.subTest(other):
                self.assertFalse(external.replaced_by_delivery(other, 'T1'))


class RequestAndRunningWork(ExternalCase):
    def test_a_request_during_a_step_waits_and_survives_a_restart(self):
        svc = self.service()
        self.until(svc, 'review')
        self.assertIn('T1', svc.jobs)
        second = self.deliver(**{'src/a.txt': 'two'})
        self.assertEqual(self.control(svc, 'task-deliver', task='T1'), {'deferred': True})
        self.assertIn('T1', svc._held)
        svc.release()
        svc = self.service(approve=False)
        self.run_ticks(svc)
        self.assertEqual(self.remote_sha('dev'), second)

    def test_an_approval_is_not_used_for_the_next_version(self):
        self.approval_before_merge()
        svc = self.service()
        self.until(svc, 'integrate')
        self.assertTrue(self.control(svc, 'approve', id='OK')['ok'])
        second = self.deliver(**{'src/a.txt': 'two'})
        self.assertIn('must be given again', self.control(svc, 'task-deliver', task='T1')['message'])
        self.run_ticks(svc, 6)
        t = self.tstate(svc, 'T1')
        self.assertEqual((t['step'], t['candidate'], t['status']), ('integrate', second, 'READY'))
        self.assertTrue(self.control(svc, 'approve', id='OK')['ok'])
        self.run_ticks(svc, 2)
        self.assertEqual(self.remote_sha('dev'), second)

    def test_a_request_without_a_new_version_loses_nothing(self):
        self.approval_before_merge()
        svc = self.service()
        self.until(svc, 'integrate')
        self.control(svc, 'task-deliver', task='T1')
        self.run_ticks(svc, 3)
        self.assertEqual((self.tstate(svc, 'T1')['step'], len(self.prompts('review'))), ('integrate', 1))
        self.assertEqual(svc.questions.open_for('T1'), [])


class ChangedBase(ExternalCase):
    def setUp(self):
        super().setUp()
        self.set_scenario({'review': [{'verdict': 'APPROVED'}]})
        self.deliver('people/second', start='main', **{'src2/b.txt': 'second'})

    def plan(self):
        return {**super().plan(), 'tasks': [self.outside(), self.outside('T2', ['src2/*', 'src/a.txt'], 'people/second',
                                                                         independent_of=['T1'])]}

    def ready_to_merge(self):
        """T1 waits before its merge while T2 is merged."""
        plan = self.approval_before_merge()
        plan['tasks'][1]['status'] = 'suspended'
        write_json(self.instance / 'plan.json', plan)
        svc = self.service()
        self.until(svc, 'integrate')
        with patch('orchestrator.core.service.task_conflicts', return_value=[]):
            self.assertTrue(self.control(svc, 'task-reactivate', task='T2', reason='go')['ok'])
            self.run_ticks(svc, 8)
        self.assertEqual(self.tstate(svc, 'T2')['status'], 'DONE')
        self.assertTrue(self.control(svc, 'approve', id='OK')['ok'])
        return svc

    def test_checks_and_review_are_repeated_on_the_result(self):
        svc = self.ready_to_merge()
        before = len(self.prompts('review'))
        self.run_ticks(svc)
        result = self.remote_sha('dev')
        t = self.tstate(svc, 'T1')
        self.assertEqual((t['status'], t['last_review'], self.checked()[-1]), ('DONE', result, result))
        self.assertNotEqual(result, t['delivery']['sha'])
        self.assertEqual(len(self.prompts('review')), before + 1)
        self.assertEqual((self.content('src/a.txt'), self.content('src2/b.txt')), ('one', 'second'))
        self.assertEqual(self.remote_sha(SOURCE), t['delivery']['sha'])

    def test_the_same_change_was_merged_in_the_meantime(self):
        self.deliver('people/second', **{'src/a.txt': 'one'})
        svc = self.ready_to_merge()
        self.run_ticks(svc, 4)
        q = self.question(svc)
        self.assertEqual(q['kind'], 'delivery_unusable')
        self.assertIn('no change', q['problem'])
        self.assertIn('no change left', self.tstate(svc, 'T1')['delivery']['result'])

    def test_a_request_after_an_interrupted_update_skips_no_check(self):
        svc = self.ready_to_merge()
        with patch.object(Pipeline, 'adopt_merge', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.run_ticks(svc, 3)
        svc.release()
        svc = self.service(approve=False)
        self.assertIn('refresh_journal', self.tstate(svc, 'T1'))
        before = len(self.prompts('review'))
        self.assertTrue(self.control(svc, 'task-deliver', task='T1')['ok'])
        self.run_ticks(svc, 5)
        self.assertEqual(svc.questions.open_for('T1'), [])
        self.assertEqual(len(self.prompts('review')), before + 1)
        self.assertTrue(self.control(svc, 'approve', id='OK')['ok'])
        self.run_ticks(svc)
        self.assertEqual((self.tstate(svc, 'T1')['status'], self.checked()[-1]), ('DONE', self.remote_sha('dev')))

    def test_a_conflict_is_solved_outside(self):
        self.deliver('people/second', **{'src/a.txt': 'other'})
        svc = self.ready_to_merge()
        dev = self.remote_sha('dev')
        self.run_ticks(svc, 3)
        q = self.question(svc)
        self.assertEqual(q['kind'], 'delivery_conflict')
        self.assertIn('src/a.txt', q['context'])
        self.assertEqual((self.remote_sha('dev'), self.prompts('code')), (dev, []))
        self.assertTrue(svc.pipeline.git('T1').clean(svc.pipeline.repo_dir('T1')))
        solved = self.deliver(start='people/second', force=True, **{'src/a.txt': 'both'})
        self.control(svc, 'task-deliver', task='T1')
        self.run_ticks(svc, 4)
        self.assertTrue(self.control(svc, 'approve', id='OK')['ok'])
        self.run_ticks(svc)
        self.assertEqual((self.remote_sha('dev'), self.content('src/a.txt')), (solved, 'both'))


class Restart(ExternalCase):
    def test_the_version_chosen_before_the_end_is_kept(self):
        for after in (False, True):
            with self.subTest(moved=after):
                self.setUp()
                first = self.remote_sha(SOURCE)
                svc = self.service()
                svc = self.crash(svc, 'restart_branch', after)
                self.assertEqual(self.tstate(svc, 'T1')['delivery_journal']['delivery']['sha'], first)
                self.deliver(**{'src/a.txt': 'two'})
                self.run_ticks(svc)
                self.assertEqual(self.remote_sha('dev'), first)
                self.assertNotIn('delivery_journal', self.tstate(svc, 'T1'))
                svc.release()

    def test_a_request_is_not_lost_before_the_version_is_chosen(self):
        self.set_scenario({'review': [{'verdict': 'CHANGES REQUIRED'}, {'verdict': 'APPROVED'}]})
        svc = self.service()
        self.run_ticks(svc, 5)
        second = self.deliver(**{'src/a.txt': 'two'})
        self.control(svc, 'task-deliver', task='T1')
        svc = self.crash(svc, 'take_branch', after=True)
        self.run_ticks(svc)
        self.assertEqual(self.remote_sha('dev'), second)

    def test_restart_before_each_step(self):
        sha = self.remote_sha(SOURCE)
        svc = self.service()
        for _ in range(6):
            svc.tick()
            svc.shutdown()
            svc = self.service(approve=False)
        self.assertEqual((self.tstate(svc, 'T1')['status'], self.remote_sha('dev')), ('DONE', sha))
        self.assertEqual((self.checked(), len(self.prompts('review'))), ([sha], 1))


class Mixed(ExternalCase):
    workers = 1

    def plan(self):
        return {**super().plan(), 'tasks': [self.outside(), self.task('T2', ['src2/*'])]}

    def test_author_and_outside_tasks_together(self):
        self.set_scenario({'code': [{'write': {'src2/b.txt': 'by the author'}, 'status': 'DONE'}],
                           'review': [{'verdict': 'APPROVED'}]})
        svc = self.service()
        self.run_ticks(svc, 20)
        self.assertEqual([self.tstate(svc, x)['status'] for x in ('T1', 'T2')], ['DONE', 'DONE'])
        self.assertEqual((self.content('src/a.txt'), self.content('src2/b.txt')), ('one', 'by the author'))
        self.assertEqual(len(self.prompts('code')), 1)
        self.assertNotIn('delivery', self.tstate(svc, 'T2'))

    def test_taking_a_version_uses_no_author(self):
        svc = self.service()
        t1, t2 = svc.task('T1'), svc.task('T2')
        workers = svc.config.data['workers']
        svc.jobs['T1'] = Job('T1', 'develop', t1, {}, 0, threading.Event())
        self.assertIsNone(svc._step_lane(t2, 'develop', ['develop'], workers))
        svc.jobs = {'T2': Job('T2', 'develop', t2, {}, 0, threading.Event())}
        self.assertIsNone(svc._step_lane(t1, 'develop', ['develop'], workers))
        svc.jobs = {}

    def test_after_a_swap_of_the_roles_outside_work_has_no_author(self):
        svc = self.service()
        svc.tick()
        svc.jobs.clear()
        data = self.project()
        data['roles'] = {'author': 'beta', 'reviewer': 'alpha'}
        svc.apply_config(load_config(self.instance, json.dumps(data).encode()))
        self.assertNotIn('developed_by', self.tstate(svc, 'T1'))


class PlanAndSettings(ExternalCase):
    def errors(self, *tasks, workers=0, done=()):
        return validate_plan({'schema_version': 1, 'tasks': list(tasks)}, load_config(self.instance), workers, done=done)[0]

    def test_no_author_only_if_no_task_needs_one(self):
        author = self.task('T2', ['src2/*'])
        self.assertEqual(self.errors(self.outside()), [])
        self.assertIn('T2: an AI author is needed', self.errors(self.outside(), author)[0])
        self.assertEqual(self.errors(self.outside(), author, workers=1), [])
        self.assertEqual(self.errors(self.outside(), author, done=['T2']), [])
        self.assertEqual(self.errors(self.outside(), {**author, 'status': 'suspended'}), [])
        for plan in ({'tasks': [self.outside(), author]}, None):
            path = self.instance / 'plan.json'
            path.unlink() if plan is None else write_json(path, plan)
            with self.assertRaises(ConfigError) as caught:
                load_config(self.instance)
            self.assertEqual(caught.exception.fields, ['workers.development'])

    def test_the_installed_plan_counts_and_completed_tasks_need_no_author(self):
        write_json(self.instance / 'state' / 'plan' / 'current.json', {'tasks': [self.task('T2', ['src2/*'])]})
        with self.assertRaises(ConfigError):
            load_config(self.instance)
        write_json(self.instance / 'state' / 'tasks' / 'T2.json', {'id': 'T2', 'status': 'DONE'})
        load_config(self.instance)

    def test_a_task_for_an_author_is_refused_while_there_is_none(self):
        svc = self.service()
        plan = self.plan()
        plan['tasks'].append(self.task('T2', ['src2/*']))
        self.assertIn('author is needed', self.control(svc, 'plan-apply', plan=plan, reason='x')['error'])

    def test_source_that_cannot_be_used(self):
        for source in (None, 'x', {}, {'branch': ''}, {'branch': 'a b'}, {'branch': '-x'}, {'branch': 'refs/heads/x'},
                       {'branch': 'a..b'}, {'branch': 'x', 'sha': '1'}, {'branch': 7}, {'branch': 'x.lock'}, {'branch': 'a/*'}):
            with self.subTest(source):
                self.assertTrue(self.errors({**self.outside(), 'source': source}, workers=1))
        for branch in ('dev', 'review/dev', 'work/t1', 'WORK/T1'):     # branches that Orkestrator writes on
            self.assertIn('writes on', self.errors(self.outside(branch=branch))[0])
        for branch in ('main', 'people/città', 'fix-1.2'):
            self.assertEqual(self.errors(self.outside(branch=branch)), [])

    def test_a_started_task_does_not_change_kind(self):
        svc = self.service()
        svc.tick()
        plan = self.plan()
        del plan['tasks'][0]['source']
        self.assertTrue(any('cannot change between' in e for e in svc.check_plan(plan)[0]))
        plan = self.plan()
        plan['tasks'][0]['source'] = {'branch': 'people/another'}
        self.assertEqual(svc.check_plan(plan)[0], [])

    def test_a_task_without_source_has_the_same_fingerprint_as_before(self):
        """Work under way when Orkestrator is updated keeps its checks and its review."""
        from orchestrator.core.pipeline import DEFAULT_CODER_TEMPLATE, DEFAULT_REVIEWER_TEMPLATE
        from orchestrator.core.plan import plan_hash
        svc = Service(self.instance, clock=self.clock, inline=True, echo=False)
        task = self.task('T2', ['src2/*'])
        self.assertEqual(svc.pipeline.mandate(task), plan_hash({
            'task': {k: v for k, v in task.items() if k not in ('priority', 'status', 'stream')},
            'description': task['description'], 'validation': svc.config.data['validation'],
            'coder': DEFAULT_CODER_TEMPLATE, 'reviewer': DEFAULT_REVIEWER_TEMPLATE}))


class Words(unittest.TestCase):
    def test_questions_name_no_command_that_does_not_exist(self):
        for name, topic in external.QUESTIONS.items():
            with self.subTest(name):
                for command in re.findall(r'\(or type: ork ([^)]*)\)', topic.suggestion):
                    self.assertEqual(commands.parser().parse_args(command.split()).action, 'deliver')


class SimpleCommand(V03Case):
    def setUp(self):
        super().setUp()
        self.write_state('plan/current.json', {'tasks': [{'id': 'T1', 'title': 'Login', 'source': {'branch': 'people/login'}},
                                                         {'id': 'T2', 'title': 'Other'}]})

    def test_the_request_waits_for_the_next_start(self):
        self.assertEqual(self.ork('task', 'deliver', 't1'), 0, self.text)
        self.assertIn('will be taken when it starts', self.text)
        [path] = (self.instance / 'control' / 'inbox').glob('*.json')
        req = read_json(path)
        self.assertEqual((req['cmd'], req['args']), ('task-deliver', {'task': 'T1'}))

    def test_mistakes(self):
        for words, hint in ((('deliver',), 'ork task deliver T1'), (('deliver', 'T9'), 'not in the plan'),
                            (('deliver', 'T2'), 'done by the AI'), (('add', 'T1'), 'ork task add')):
            with self.subTest(words):
                self.assertNotEqual(self.ork('task', *words), 0)
                self.assertIn(hint, self.text)
        self.assertFalse((self.instance / 'control').exists())

    def test_show_the_review_to_who_works_outside(self):
        report = self.root / 'review.md'
        report.write_text('Please rename the title.', encoding='utf-8')
        old = {'n': 1, 'sha': 'a' * 40, 'branch': 'people/login', 'at': '2026-12-27T10:00:00Z',
               'result': 'review: CHANGES REQUIRED', 'report': str(report)}
        self.write_state('tasks/T1.json', {'id': 'T1', 'deliveries': [old], 'delivery': {**old, 'n': 2, 'sha': 'b' * 40,
                                                                                       'result': None, 'report': None}})
        self.assertEqual(self.ork('task', 'deliver', 'T1', '--show'), 0)
        for part in ('a' * 40, 'b' * 40, 'review: CHANGES REQUIRED', 'not finished yet', 'Please rename the title.'):
            self.assertIn(part, self.text)
        self.assertFalse((self.instance / 'control').exists())


class AdvancedCommand(ExternalCase):
    def test_task_deliver(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(['--instance', str(self.instance), 'task', 'deliver', 'T1', '--as', 'op']), 0)
        svc = self.service()
        self.run_ticks(svc)
        self.assertEqual(self.tstate(svc, 'T1')['status'], 'DONE')
        self.assertTrue([r for r in read_events(self.instance / 'logs') if r['event'] == 'develop_done'
                         and 'taken from the branch people/' in str(r)])


if __name__ == '__main__':
    unittest.main()
