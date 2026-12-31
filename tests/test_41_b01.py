"""B01: approved tasks enter the branch in groups, with one full validation of the combined result.

Real temporary repositories, fake agents, a fake clock. Every task waits for a permission before the merge, so that all of
them are approved, on the same base, before the first one can enter."""
import contextlib
import datetime as dt
import io
import json
import sys
import threading
from pathlib import Path
from unittest.mock import patch

from helpers import Env, git, read_json, unittest, write_json
from orchestrator.core import integration_batch, progress_report as pr
from orchestrator.core.config import ConfigError, ProjectConfig
from orchestrator.core.eventlog import read_events
from orchestrator.core.gitops import Git, StopRequested
from orchestrator.core.pipeline import Pipeline
from orchestrator.core.service import Job
from orchestrator.core.state import new_task_state
from orchestrator.ui.activity import describe

GO = [{'id': 'GO', 'role': 'operator', 'stage': 'integrate'}]
# One line in a file outside the repository for each run, with the content of src/. ``FAIL``: a text that must not be there.
CHECK = '''import pathlib, sys
seen = " ".join(f"{p.name}={p.read_text().strip()!r}" for p in sorted(pathlib.Path("src").iterdir()))
with open(sys.argv[1], "a") as out: out.write(seen + "\\n")
sys.exit(any(all(word in seen for word in pair.split("+")) for pair in sys.argv[2:]))
'''


def write(**files):
    return {'write': {f'src/{name}.txt': text for name, text in files.items()}, 'status': 'DONE'}


class Groups(Env):
    settings = {'batch': 'on'}
    push = True
    fail = ()           # contents that make the checks fail together, for example "A+C"
    count = 3
    before = 0          # checks and reviews that ``approved`` stands for

    def setUp(self):
        super().setUp()
        # Tasks that change the same files can be under way together only when the plan is changed later: not needed here.
        p = patch('orchestrator.core.service.task_conflicts', return_value=[])
        p.start()
        self.addCleanup(p.stop)

    def project(self, **over):
        self.runs = self.root / 'runs.txt'
        data = super().project(integration=self.settings, **over)
        data['repositories']['app']['push'] = self.push
        data['validation'] = {'steps': [{'name': 'check', 'command': [sys.executable, '-c', CHECK, str(self.runs), *self.fail]}]}
        data['workers']['max_unreviewed_candidates'] = 9
        return data

    def plan(self):
        return {'schema_version': 1, 'priorities': ['P0', 'P1', 'P2', 'P3'], 'tasks': [
            self.task(f'T{n}', ['src/*'], prio='P1', approval_required=GO) for n in range(1, self.count + 1)]}

    # --- steps
    def approved(self, *code, then=()):
        """Service with every task approved and nothing merged: the state that ``worked`` reaches, without its steps."""
        self.set_scenario({'code': list(then), 'review': [{'verdict': 'APPROVED'}]})
        svc = self.service()
        p, self.before = svc.pipeline, self.count
        for tid, action in zip(self.ids, code):
            task, t = svc.task(tid), new_task_state(tid)
            p.initialize(task, t)
            repo = p.repo_dir(tid)
            for name, text in action['write'].items():
                (repo / name).write_text(text, encoding='utf-8')
            git(repo, 'add', '.')
            git(repo, 'commit', '-qm', tid)
            if self.push:
                git(repo, 'push', '-q', 'origin', t['branch'])
            sha, mandate = git(repo, 'rev-parse', 'HEAD'), p.mandate(task, t)
            t.update(candidate=sha, expected_head=sha, last_review=sha, verdict='APPROVED', validation_ok=True, step='integrate',
                     agent_status='DONE', validation_mandate=mandate, gate_mandate=mandate, developed_by='alpha',
                     reviewed_by='beta', autonomy=None)
            svc.store.save_task(t)
        return self.permitted(svc)

    def worked(self, *code):
        """The same, with the real steps: development, checks and review of each task."""
        self.set_scenario({'code': list(code), 'review': [{'verdict': 'APPROVED'}]})
        svc = self.service()
        for _ in range(12 * self.count):
            if all((self.tstate(svc, tid) or {}).get('step') == 'integrate' for tid in self.ids):
                break
            self.step(svc)
        else:
            self.fail('not all approved')
        self.assertEqual((self.checks(), self.reviews()), (self.count, self.count))
        return self.permitted(svc)

    def permitted(self, svc):
        for tid in self.ids:
            self.assertTrue(self.control(svc, 'approve', id='GO', task=tid)['ok'])
        self.candidates = {tid: self.tstate(svc, tid)['candidate'] for tid in self.ids}
        return svc

    def step(self, svc):
        svc.dispatch()
        svc.reap()

    def finish(self, svc, limit=40):
        for _ in range(limit):
            if all(self.tstate(svc, tid)['status'] == 'DONE' for tid in self.ids):
                return
            self.step(svc)
        self.fail({tid: (self.tstate(svc, tid)['status'], self.tstate(svc, tid)['step']) for tid in self.ids})

    @property
    def ids(self):
        return [f'T{n}' for n in range(1, self.count + 1)]

    def done(self, svc):
        return [tid for tid in self.ids if self.tstate(svc, tid)['status'] == 'DONE']

    def checks(self):
        return self.before + (len(self.runs.read_text().splitlines()) if self.runs.exists() else 0)

    def reviews(self):
        return self.before + len(self.prompts('review'))

    def events(self, name):
        return [e for e in read_events(self.instance / 'logs') if e.get('event') == name]

    def notes(self):
        return [e['message'] for e in self.events('mode_note')]

    def history(self, svc):
        return [(r['tasks'], r['outcome'], r['checked']) for r in svc.svc['batches']['app:dev']['history']]

    def head(self, svc):
        clone = svc.pipeline.integration_dir('app', 'dev')
        sha = git(clone, 'rev-parse', 'dev')
        self.assertEqual(svc.store.integration('app', 'dev')['head'], sha)
        self.assertEqual(git(clone, 'status', '--porcelain'), '')
        if self.push:
            self.assertEqual(self.remote_sha('dev'), sha)
        return sha

    def content(self, svc, name):
        return git(svc.pipeline.integration_dir('app', 'dev'), 'show', f'dev:src/{name}.txt')

    def foreign(self, name='foreign'):
        """Somebody else pushes on the branch."""
        clone = self.root / name
        git(self.root, 'clone', '-q', '-b', 'dev', str(self.remote), str(clone))
        (clone / f'{name}.txt').write_text(name)
        git(clone, 'add', '.')
        git(clone, 'commit', '-qm', name)
        git(clone, 'push', '-q', 'origin', 'dev')
        return git(clone, 'rev-parse', 'HEAD')

    def during_checks(self, action):
        """``action`` happens while the combined version is being checked."""
        real = integration_batch.run_validation

        def run(*args, **kw):
            action()
            return real(*args, **kw)
        return patch.object(integration_batch, 'run_validation', run)


class Together(Groups):
    def test_three_tasks_enter_with_one_validation(self):
        svc = self.worked(write(a='A'), write(b='B'), write(c='C'))
        self.step(svc)
        svc.reap()
        self.assertEqual(self.done(svc), self.ids)
        self.assertEqual((self.checks(), self.reviews()), (4, 3))       # one for all of them, and no review again
        self.assertEqual(self.history(svc), [(self.ids, 'entered', True)])
        head, clone = self.head(svc), svc.pipeline.integration_dir('app', 'dev')
        self.assertEqual([self.content(svc, x) for x in 'abc'], ['A', 'B', 'C'])
        for tid, candidate in self.candidates.items():
            t = self.tstate(svc, tid)
            self.assertEqual((t['integrated_sha'], t['last_review'], t['verdict']), (candidate, candidate, 'APPROVED'))
            self.assertIn(candidate, Path(t['gate_file']).read_text(encoding='utf-8'))
            self.assertEqual(t['batch'], {'n': 1, 'tasks': self.ids, 'result': head, 'phase': None})
            self.assertNotIn('integration_journal', t)
            git(clone, 'merge-base', '--is-ancestor', candidate, head)
        self.assertEqual(self.events('refresh'), [])
        self.assertEqual(sorted(e['task'] for e in self.events('integrated')), self.ids)
        self.assertIn('Group 1 entered dev: T1, T2, T3, with one full check of the combined version.', self.notes())
        self.assertIn(('INFO', 'Group 1 for dev: T1, T2, T3.'), [describe(e) for e in self.events('mode_note')])
        self.assertEqual(list((self.instance / 'worktrees' / '_batch').rglob('repo')), [])     # the temporary copy is gone

    def test_exactly_the_checked_version_enters(self):
        svc = self.approved(write(a='A'), write(b='B'), write(c='C'))
        seen = []
        real = integration_batch.run_validation

        def run(cfg, cwd, *args, **kw):
            seen.append(git(cwd, 'rev-parse', 'HEAD'))
            return real(cfg, cwd, *args, **kw)
        with patch.object(integration_batch, 'run_validation', run):
            self.finish(svc)
        self.assertEqual(seen, [self.head(svc)])

    def test_the_real_engine_threads(self):
        svc = self.approved(write(a='A'), write(b='B'), write(c='C'))
        svc.inline = False
        svc.dispatch()
        self.assertEqual(sorted(svc.jobs), self.ids)
        svc.jobs['T1'].thread.join(60)
        svc.reap()
        self.assertEqual((svc.jobs, self.done(svc), self.checks()), ({}, self.ids, 4))

    def test_off_is_the_path_of_one_task_at_a_time(self):
        self.settings, self.count = {'batch': 'off'}, 2
        write_json(self.instance / 'project.json', self.project())
        write_json(self.instance / 'plan.json', self.plan())
        svc = self.approved(write(a='A'), write(b='B'), then=[{'status': 'DONE'}])
        self.finish(svc)
        self.assertEqual((self.checks(), self.reviews()), (3, 3))       # the second one repeats both
        self.assertNotIn('batches', svc.svc)
        self.assertTrue(self.events('refresh'))

    def test_the_size_of_a_group(self):
        self.settings = {'batch': 'on', 'batch_size': 2}
        write_json(self.instance / 'project.json', self.project())
        svc = self.approved(write(a='A'), write(b='B'), write(c='C'))
        self.finish(svc)
        # The third one is alone and the branch moved: one check of the combination, no new review.
        self.assertEqual(self.history(svc), [(['T1', 'T2'], 'entered', True), (['T3'], 'entered', True)])
        self.assertEqual((self.checks(), self.reviews()), (5, 3))

    def test_a_single_task_already_checked_on_the_present_version(self):
        self.count = 1
        write_json(self.instance / 'plan.json', self.plan())
        svc = self.approved(write(a='A'))
        self.finish(svc)
        self.assertEqual((self.checks(), self.head(svc)), (1, self.candidates['T1']))

    def test_a_task_without_the_permission_stays_out(self):
        svc = self.approved(write(a='A'), write(b='B'), write(c='C'))
        svc.drop_merge_approvals('T2')
        for _ in range(3):
            self.step(svc)
        self.assertEqual(self.done(svc), ['T1', 'T3'])
        self.assertEqual(self.tstate(svc, 'T2')['step'], 'integrate')


class LocalOnly(Groups):
    push = False

    def test_project_without_an_online_copy(self):
        svc = self.approved(write(a='A'), write(b='B'), write(c='C'))
        self.finish(svc)
        self.assertEqual((self.checks(), self.reviews()), (4, 3))
        self.head(svc)

    def test_the_local_branch_changed_during_the_checks(self):
        svc = self.approved(write(a='A'), write(b='B'), write(c='C'))
        clone = svc.pipeline.integration_dir('app', 'dev')
        with self.during_checks(lambda: git(clone, 'commit', '-q', '--allow-empty', '-m', 'by hand')):
            self.step(svc)
        svc.reap()
        self.assertEqual((git(clone, 'log', '-1', '--format=%s', 'dev'), self.done(svc)), ('by hand', []))


class Leaves(Groups):
    def test_a_conflict_follows_the_old_path(self):
        svc = self.approved(write(keep='one\n'), write(keep='two\n'), write(c='C'), then=[write(keep='one\ntwo\n')])
        self.step(svc)
        svc.reap()
        self.assertEqual(self.done(svc), ['T1', 'T3'])
        self.assertEqual((self.checks(), self.reviews()), (4, 3))
        self.finish(svc)
        self.assertEqual([e['task'] for e in self.events('conflict_resolving')], ['T2'])
        self.assertEqual(self.content(svc, 'keep'), 'one\ntwo')
        self.assertEqual(self.reviews(), 4)         # only the one whose change is different
        self.assertNotIn('batch_left', self.tstate(svc, 'T2'))
        self.head(svc)

    def test_a_different_change_needs_a_new_review_also_without_a_conflict(self):
        lines = [f'{n}\n' for n in range(1, 10)]
        one, two = lines[:], lines[:]
        one[3], two[5] = 'four\n', 'six\n'           # near: the merge is clean, the lines around the change are not the same
        seed = self.seed / 'src' / 'near.txt'
        seed.write_text(''.join(lines))
        git(self.seed, 'add', '.')
        git(self.seed, 'commit', '-qm', 'near')
        git(self.seed, 'push', '-q', 'origin', 'main')
        self.base = git(self.seed, 'rev-parse', 'HEAD')
        write_json(self.instance / 'project.json', self.project())
        svc = self.approved(write(near=''.join(one)), write(near=''.join(two)), write(c='C'), then=[{'status': 'DONE'}])
        self.step(svc)
        svc.reap()
        self.assertEqual((self.done(svc), self.reviews()), (['T1', 'T3'], 3))
        self.finish(svc)
        self.assertEqual([e['task'] for e in self.events('refresh')], ['T2'])
        self.assertEqual((self.events('conflict_resolving'), self.reviews()), ([], 4))
        self.assertIn('four\n5\nsix', self.content(svc, 'near'))

    def test_far_changes_of_the_same_file_keep_their_review(self):
        lines = [f'{n}\n' for n in range(60)]
        one, two = ['new\n'] * 5 + lines, lines + ['end\n']
        (self.seed / 'src' / 'far.txt').write_text(''.join(lines))
        git(self.seed, 'add', '.')
        git(self.seed, 'commit', '-qm', 'far')
        git(self.seed, 'push', '-q', 'origin', 'main')
        self.base = git(self.seed, 'rev-parse', 'HEAD')
        write_json(self.instance / 'project.json', self.project())
        svc = self.approved(write(far=''.join(one)), write(far=''.join(two)), write(c='C'))
        self.finish(svc)
        self.assertEqual((self.checks(), self.reviews()), (4, 3))

    def test_a_working_copy_changed_by_hand_stops_only_its_task(self):
        svc = self.approved(write(a='A'), write(b='B'), write(c='C'))
        git(svc.pipeline.repo_dir('T1'), 'commit', '-q', '--allow-empty', '-m', 'by hand')
        self.step(svc)
        svc.reap()
        self.assertEqual((self.done(svc), self.tstate(svc, 'T1')['status']), (['T2', 'T3'], 'BLOCKED_TECHNICAL'))
        self.assertEqual([q['task'] for q in svc.questions.items('open')], ['T1'])


class Red(Groups):
    count = 4
    fail = ("a.txt='A'+c.txt='C'",)

    def test_the_culprit_is_found_and_the_others_enter(self):
        svc = self.approved(write(a='A'), write(b='B'), write(c='C'), write(d='D'))
        while 'T4' not in self.done(svc):
            self.step(svc)
        self.assertEqual(self.done(svc), ['T1', 'T2', 'T4'])
        self.assertEqual(self.history(svc), [
            (['T1', 'T2', 'T3', 'T4'], 'failed', True), (['T1', 'T2'], 'entered', True),
            (['T3', 'T4'], 'failed', False),        # the same result as the first time: known without a new check
            (['T3'], 'failed', True), (['T4'], 'entered', True)])
        first = svc.svc['batches']['app:dev']['history'][0]
        self.assertEqual(first['check'], 'check')
        self.assertTrue(Path(first['log']).is_file())        # the evidence is kept
        self.assertEqual(svc.svc['batches']['app:dev']['split'], [])
        self.assertEqual(self.reviews(), 4)
        self.assertTrue(any('split in two: T1, T2, then T3, T4.' in x for x in self.notes()), self.notes())
        self.assertTrue(any(x.startswith('T3 did not enter dev with group 4') for x in self.notes()), self.notes())
        self.assertEqual(self.tstate(svc, 'T3')['batch_left']['candidate'], self.candidates['T3'])
        self.step(svc)
        t = self.tstate(svc, 'T3')                  # the path of a single task: the new base, then its checks
        self.assertEqual((t['step'], t['base'], t['verdict']), ('publish', self.head(svc), None))

    def test_a_restart_keeps_the_split(self):
        svc = self.approved(write(a='A'), write(b='B'), write(c='C'), write(d='D'))
        self.step(svc)
        svc.reap()
        svc.release()
        svc = self.service(approve=False)
        self.assertEqual([[tid for tid, _ in part] for part in svc.svc['batches']['app:dev']['split']], [['T1', 'T2'], ['T3', 'T4']])
        svc.update_status()
        self.assertIn('Looking for the task that makes the checks fail in dev: T1, T2 | T3, T4', svc.svc['status_reason'])
        self.step(svc)
        svc.reap()
        self.assertEqual(self.history(svc)[1], (['T1', 'T2'], 'entered', True))


class LeftFiles(Groups):
    count = 2

    def test_checks_that_change_the_files_are_not_a_success(self):
        svc = self.approved(write(a='A'), write(b='B'))
        real = integration_batch.run_validation

        def run(cfg, cwd, *args, **kw):
            result = real(cfg, cwd, *args, **kw)
            (cwd / 'src' / 'a.txt').write_text('changed')
            return result
        with patch.object(integration_batch, 'run_validation', run):
            self.step(svc)
            svc.reap()
        self.assertEqual((self.done(svc), self.history(svc)), ([], [(['T1', 'T2'], 'failed', True)]))


class Moved(Groups):
    def check_kept(self, svc, foreign):
        svc.reap()
        self.assertEqual((self.remote_sha('dev'), self.done(svc)), (foreign, []))
        self.assertIn('app:dev', svc.svc['quarantined'])        # as for any change made by somebody else
        for tid in self.ids:
            self.assertNotIn('integration_journal', self.tstate(svc, tid))
        self.assertTrue(self.control(svc, 'integration-accept', repo='app', branch='dev')['ok'])
        self.finish(svc)
        git(svc.pipeline.integration_dir('app', 'dev'), 'merge-base', '--is-ancestor', foreign, self.head(svc))
        self.assertEqual((self.checks(), self.reviews()), (5, 3))       # the new combination is checked, not reviewed

    def test_moved_during_the_checks(self):
        svc = self.approved(write(a='A'), write(b='B'), write(c='C'))
        moved = []
        with self.during_checks(lambda: moved.append(self.foreign())):
            self.step(svc)
        self.check_kept(svc, moved[0])

    def test_moved_just_before_the_push(self):
        svc = self.approved(write(a='A'), write(b='B'), write(c='C'))
        moved, real = [], Git.push_commit

        def push(*args):
            moved.append(self.foreign())
            return real(*args)
        with patch.object(Git, 'push_commit', push):
            self.step(svc)
        self.check_kept(svc, moved[0])

    def test_a_push_goes_only_from_the_expected_version(self):
        svc = self.approved(write(a='A'), write(b='B'), write(c='C'))
        clone, g = svc.pipeline.integration_dir('app', 'dev'), svc.pipeline.git('_integration')
        before = self.remote_sha('dev')
        self.foreign()
        moved = self.remote_sha('dev')
        git(clone, 'fetch', '-q', str(svc.pipeline.repo_dir('T1')), self.tstate(svc, 'T1')['branch'])
        from orchestrator.core.gitops import GitError
        with self.assertRaises(GitError):
            g.push_commit(clone, self.candidates['T1'], 'dev', before, ['dev'], [])
        self.assertEqual(self.remote_sha('dev'), moved)


class Interrupted(Groups):
    def restarted(self, svc):
        svc.release()
        return self.service(approve=False)

    def test_after_the_branch_moved(self):
        svc = self.approved(write(a='A'), write(b='B'), write(c='C'))
        with patch.object(Pipeline, 'record_head', side_effect=StopRequested('end')):
            self.step(svc)
        svc.reap()
        self.assertEqual(self.done(svc), [])
        self.assertTrue(all(self.tstate(svc, tid)['integration_journal']['group'] for tid in self.ids))
        self.assertFalse(self.control(svc, 'task-redevelop', task='T2', reason='again')['ok'])
        svc = self.restarted(svc)
        self.finish(svc)
        self.assertEqual((self.checks(), self.reviews(), self.events('quarantine')), (4, 3, []))
        self.head(svc)

    def test_the_answer_of_the_push_was_lost(self):
        svc = self.approved(write(a='A'), write(b='B'), write(c='C'))
        real = Git.push_commit

        def push(*args):
            real(*args)
            raise StopRequested('end')
        with patch.object(Git, 'push_commit', push):
            self.step(svc)
        svc = self.restarted(svc)
        self.finish(svc)
        self.assertEqual((self.checks(), self.reviews(), self.events('quarantine')), (4, 3, []))
        self.head(svc)

    def test_before_the_branch_moved(self):
        svc = self.approved(write(a='A'), write(b='B'), write(c='C'))
        head = self.head(svc)
        with patch.object(Git, 'push_commit', side_effect=StopRequested('end')):
            self.step(svc)
        svc = self.restarted(svc)
        self.assertEqual(self.head(svc), head)
        self.finish(svc)
        self.assertEqual((self.checks(), self.reviews(), self.events('quarantine')), (5, 3, []))
        self.head(svc)

    def test_a_stop_during_the_checks(self):
        svc = self.approved(write(a='A'), write(b='B'), write(c='C'))
        with self.during_checks(lambda: svc.jobs['T1'].cancel.set()):
            self.step(svc)
        svc.reap()
        self.assertEqual({(t['status'], t['step'], t['job']) for t in map(lambda x: self.tstate(svc, x), self.ids)},
                         {('READY', 'integrate', None)})
        self.finish(svc)
        self.assertEqual(self.reviews(), 3)

    def test_what_the_operator_asks_during_the_checks_waits(self):
        svc = self.approved(write(a='A'), write(b='B'), write(c='C'))
        answers = []
        with self.during_checks(lambda: answers.append(self.control(svc, 'task-suspend', task='T2', reason='x'))):
            self.step(svc)
        svc.reap()
        self.assertEqual((answers, self.done(svc)), ([{'deferred': True}], self.ids))


class Shown(Groups):
    def test_status_and_progress_name_the_group(self):
        svc = self.approved(write(a='A'), write(b='B'), write(c='C'))
        seen = {}

        def look():
            svc.update_status()
            svc.save_svc()
            svc.heartbeat()
            model = pr.collect(self.instance, svc.clock, dt.timezone.utc, home=self.root, changed_files=None,
                               engine_state=lambda i: 'running')
            seen.update({t['id']: t['state'] for t in model['tasks']}, display=svc.display()[1])
            from orchestrator.cli import cmd_status
            out = io.StringIO()
            with contextlib.redirect_stdout(out), patch('orchestrator.adapters.provider_limits.read_limits', return_value={}):
                cmd_status(self.instance)
            seen['status'] = out.getvalue()
        with self.during_checks(look):
            self.step(svc)
        self.assertEqual(seen['T2'], 'merging in group 1 with T1, T3 (testing the combined version)')
        self.assertIn('Group 1 for dev: T1, T2, T3 (full checks of the combined version)', seen['status'])
        self.assertEqual(seen['display']['T3'], ('INTEGRATING', 'running in group 1 with T1, T2'))

    def test_the_test_slots_count_the_groups(self):
        svc = self.approved(write(a='A'), write(b='B'), write(c='C'))
        rec = svc.store.integration('app', 'dev')
        svc.store.save_integration('app', 'dev', {**rec, 'head': 'f' * 40})     # the branch has moved: checks are needed
        svc.jobs['X'] = Job('X', 'publish', self.task('X', ['x']), {}, 0.0, threading.Event())
        self.assertEqual(set(svc.waiting_tasks().values()), {'waits for a free test slot (limit: 1)'})
        svc.jobs.clear()
        svc.store.save_integration('app', 'dev', rec)
        svc.jobs['X'] = Job('X', 'integrate', self.task('X', ['x']), {}, 0.0, threading.Event(), extra={
            'group': integration_batch.GroupRun(7, 'app', 'dev', [(self.task('X', ['x']), {})])})
        self.assertEqual(svc.waiting_tasks()['T1'], 'waits for group 7: X are being merged into dev')
        self.assertEqual(svc._step_lane({}, 'publish', ['integrate'], {'validation': 1}).text, 'checks busy')
        svc.jobs.clear()

    def test_a_part_of_a_failed_group_waits_for_a_test_slot(self):
        svc = self.approved(write(a='A'), write(b='B'), write(c='C'))
        part = [[tid, self.candidates[tid]] for tid in self.ids[:2]]
        svc.svc['batches'] = {'app:dev': {'n': 1, 'split': [part], 'red': ['x']}}
        svc.jobs['X'] = Job('X', 'publish', self.task('X', ['x']), {}, 0.0, threading.Event())
        # The branch did not move, but the part is a combination: its checks need a slot.
        self.assertEqual(svc.waiting_tasks()['T1'], 'waits for a free test slot (limit: 1)')
        svc.dispatch()
        self.assertEqual((list(svc.jobs), self.checks()), (['X'], 3))
        svc.jobs.clear()
        self.finish(svc)


class Settings(Env):
    def config(self, **integration):
        return ProjectConfig(self.project(**({'integration': integration} if integration else {})), self.instance)

    def test_values(self):
        self.assertEqual(self.config().data['integration']['batch_size'], 4)
        self.assertEqual([self.config().batching(), self.config().batching(True)], [False, True])
        self.assertEqual([self.config(batch=x).batching(x == 'off') for x in ('on', 'off')], [True, False])
        for wrong in ({'batch': 'yes'}, {'batch': True}, {'batch_size': 0}, {'batch_size': '4'}, {'batch_size': True}):
            with self.subTest(wrong), self.assertRaises(ConfigError) as caught:
                self.config(**wrong)
            self.assertEqual(caught.exception.fields, ['integration.' + next(iter(wrong))])

    def test_reload_while_running(self):
        svc = self.service()
        self.assertFalse(svc.batches.on)
        write_json(self.instance / 'project.json', self.project(integration={'batch': 'on', 'batch_size': 2}))
        self.assertTrue(svc._reload_config())
        self.assertTrue(svc.batches.on)

    def test_on_for_a_new_project_of_the_wizard_and_off_for_the_others(self):
        self.assertFalse(self.service().batches.on)             # written by hand: until it is turned on

    def test_new_project(self):
        write_json(self.instance / 'project.json', self.project(mode={'name': 'coding', 'version': '1.0'}))
        svc = self.service()
        self.assertTrue(svc.batches.on)
        svc.release()
        self.assertTrue(self.service(approve=False).batches.on)     # kept

    def test_project_started_with_an_earlier_version(self):
        write_json(self.instance / 'project.json', self.project(mode={'name': 'coding', 'version': '1.0'}))
        svc = self.service()
        svc.release()
        saved = read_json(self.instance / 'state' / 'service.json')
        saved.pop('batch_default')                                  # as 4.0 left it
        write_json(self.instance / 'state' / 'service.json', saved)
        self.assertFalse(self.service(approve=False).batches.on)

    def test_schema(self):
        from helpers import ROOT
        schema = json.loads((ROOT / 'schemas' / 'project.schema.json').read_text(encoding='utf-8'))
        self.assertEqual(schema['properties']['integration']['properties'].keys(), {'batch', 'batch_size'})


if __name__ == '__main__':
    unittest.main()
