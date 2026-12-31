"""M15: project checkpoints with a preview of the restore. Real temporary repositories, fake agents, fake clock."""
import copy
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import Env, git
from orchestrator.core import project_checkpoint as pc
from orchestrator.core.config import IdentityError
from orchestrator.core.gitops import Git, GitError
from orchestrator.core.plan import plan_hash
from orchestrator.core.state import Store
from orchestrator.core.util import OrchestratorError, ProcessLock, read_json, write_json

SECRET = 'zx81-spectrum-q7'
STEPS = (('_publish', 'publish'), ('_move_branch', 'apply'), ('_put_task', 'apply'), ('_put_settings', 'apply'),
         ('_put_plan', 'apply'))


class Case(Env):
    push = True

    def setUp(self):
        super().setUp()
        self.set_scenario({'code': [{'write': {'src/a.txt': 'one\n'}, 'status': 'DONE'},
                                    {'write': {'lib/b.txt': 'two\n', 'src/keep.txt': 'changed\n'}, 'status': 'DONE'},
                                    {'write': {'lib/b.txt': 'again\n'}, 'status': 'DONE'}],
                           'review': [{'verdict': 'APPROVED'}]})

    def project(self, **over):
        data = super().project(**over)
        data['repositories']['app']['push'] = self.push
        return data

    def plan(self):
        return {'schema_version': 1, 'priorities': ['P0', 'P1'], 'tasks': [self.task('T1', ['src/*'], prio='P0')]}

    def second_plan(self):
        plan = self.plan()
        plan['tasks'].append(self.task('T2', ['lib/*', 'src/keep.txt'], deps=['T1']))
        return plan

    # --- project
    def work(self, plan=None, approve=False):
        """The engine runs until every task is merged, then stops as after ``ork stop``."""
        svc = self.service(approve=approve)
        if plan:
            result = self.control(svc, 'plan-apply', plan=plan, reason='more work')
            self.assertTrue(result['ok'], result)
        for _ in range(40):
            if all((svc.store.task(t['id']) or {}).get('status') == 'DONE' for t in svc.plan['tasks']):
                break
            svc.tick()
        else:
            self.fail(svc.store.tasks())
        self.stop(svc)

    def stop(self, svc):
        self.control(svc, 'stop')
        svc.run_forever()
        svc.release()

    def edit_settings(self, change):
        path = self.instance / 'project.json'
        data = read_json(path)
        change(data)
        write_json(path, data)

    built = {}      # {push: (folder, copy of the folder, checkpoint, time)}

    def two_versions(self):
        """Checkpoint after T1; then T2 with a second plan revision and another setting.

        The engine builds this project once. Each test gets a copy in the same folder, because the clones hold
        absolute paths."""
        if self.push in self.built:
            return self.copy_built(*self.built[self.push])
        self.work(approve=True)
        first = pc.create(self.instance, label='After T1', clock=self.clock)
        self.edit_settings(lambda d: d['validation'].update(timeout_seconds=77))
        self.work(self.second_plan())
        self.clock.advance(60)
        folder = tempfile.TemporaryDirectory()
        unittest.addModuleCleanup(folder.cleanup)
        saved = Path(folder.name) / 'project'
        shutil.copytree(self.root, saved, symlinks=True)
        self.built[self.push] = (self.root, saved, first, self.clock.now())
        return first

    def copy_built(self, root, saved, first, now):
        shutil.copytree(saved, root, symlinks=True)
        self.addCleanup(self.remove, root)
        self.root, self.remote, self.seed = root, root / 'remote.git', root / 'seed'
        self.instance, self.scenario = root / 'instance', root / 'scenario.json'
        self.base = git(self.seed, 'rev-parse', 'main')
        os.environ.update(FAKE_SCENARIO=str(self.scenario), ORCH_KEY_DIR=str(root / 'keys'))
        self.clock.advance(now - self.clock.now())
        return first

    @staticmethod
    def remove(root):
        with tempfile.TemporaryDirectory() as folder:   # it can also remove the read-only files of Git on Windows
            os.rename(root, Path(folder) / 'project')

    def restore(self, checkpoint):
        token = pc.preview(self.instance, checkpoint.id, clock=self.clock).token
        return pc.restore(self.instance, checkpoint.id, confirm=token, who='op', clock=self.clock)

    # --- what is there
    @property
    def clone(self):
        return self.instance / 'worktrees' / '_integration' / 'app__dev'

    def head(self):
        return git(self.clone, 'rev-parse', 'dev')

    def files(self, commit='dev'):
        return git(self.clone, 'ls-tree', '-r', commit)

    def service_state(self):
        return read_json(self.instance / 'state' / 'service.json')

    def state(self):
        """Code, plan content, settings and finished tasks."""
        tasks = {tid: t.get('integrated_sha') for tid, t in Store(self.instance).tasks().items()}
        return (self.files(), plan_hash(read_json(self.instance / 'state' / 'plan' / 'current.json')),
                read_json(self.instance / 'project.json'), tasks)

    def disk(self):
        out = {}
        for root in (self.instance, self.remote):
            for path in sorted(root.rglob('*')):
                st = path.lstat()
                out[str(path)] = (st.st_mtime_ns, st.st_size, path.read_bytes() if path.is_file() else None)
        return out

    def refused(self, reason, call):
        with self.assertRaises(pc.ProjectCheckpointError) as caught:
            call()
        self.assertEqual(caught.exception.reason, reason, caught.exception)
        return caught.exception


class CreateAndList(Case):
    def test_listed_with_code_plan_and_settings(self):
        first = self.two_versions()
        merged = Store(self.instance).task('T1')['integrated_sha']
        second = pc.create(self.instance, clock=self.clock)
        self.assertEqual(pc.list_checkpoints(self.instance), [second, first])
        self.assertEqual(first.code, ({'repository': 'app', 'branch': 'dev', 'commit': merged},))
        self.assertEqual((first.plan['rev'], first.plan['tasks'], first.plan['sha']), (1, 1, plan_hash(self.plan())))
        self.assertEqual(first.settings, self.project())
        self.assertEqual((first.label, first.automatic, first.problem), ('After T1', False, ''))
        self.assertEqual((second.code[0]['commit'], second.plan['rev']), (self.head(), 2))
        self.assertEqual(second.settings['validation']['timeout_seconds'], 77)

    def test_same_moment_gives_different_checkpoints_in_order(self):
        self.stop(self.service())
        made = [pc.create(self.instance, clock=self.clock) for _ in range(11)]
        self.assertEqual([s.id for s in pc.list_checkpoints(self.instance)], [s.id for s in reversed(made)])

    def test_branch_never_used_is_saved_with_its_start(self):
        self.stop(self.service())
        self.assertEqual(pc.create(self.instance, clock=self.clock).code[0]['commit'], self.base)

    def test_not_possible_without_a_plan_or_with_a_running_engine(self):
        self.refused(pc.NOT_READY, lambda: pc.create(self.instance, clock=self.clock))
        svc = self.service()
        self.refused(pc.BUSY, lambda: pc.create(self.instance, clock=self.clock))
        self.stop(svc)
        self.assertEqual(pc.list_checkpoints(self.instance), [])

    def test_damaged_or_incomplete_is_listed_and_never_restored(self):
        self.stop(self.service())
        made = [pc.create(self.instance, clock=self.clock) for _ in range(3)]
        folder = self.instance / 'checkpoints'
        (folder / made[0].id / 'checkpoint.json').unlink()
        doc = read_json(folder / made[1].id / 'checkpoint.json')
        doc['code'][0]['commit'] = '0' * 40
        write_json(folder / made[1].id / 'checkpoint.json', doc)
        (folder / made[2].id / 'engine.json').write_text('{}', encoding='utf-8')
        self.assertEqual({s.id for s in pc.list_checkpoints(self.instance) if s.problem}, {s.id for s in made})
        for s in made:
            self.refused(pc.DAMAGED, lambda: pc.preview(self.instance, s.id, clock=self.clock))
        for name in ('../state', 'cp-unknown', '', None):
            self.refused(pc.NOT_FOUND, lambda: pc.preview(self.instance, name, clock=self.clock))


class PreviewTests(Case):
    def test_changes_nothing_and_matches_the_restore(self):
        first = self.two_versions()
        before, old_head = self.disk(), self.head()
        shown = pc.preview(self.instance, first.id, clock=self.clock)
        self.assertEqual(self.disk(), before)
        self.assertEqual(shown.obstacles, ())
        settings = read_json(self.instance / 'project.json')

        done = pc.restore(self.instance, first.id, confirm=shown.token, who='op', clock=self.clock)
        self.assertEqual(done['preview'], shown)
        [code] = shown.code
        self.assertEqual((code['now'], code['then']), (old_head, first.code[0]['commit']))
        self.assertEqual(code['files'], ['lib/b.txt', 'src/keep.txt'])
        self.assertEqual(code['files'], git(self.clone, 'diff', '--name-only', old_head, 'dev').splitlines())
        self.assertEqual(self.files(), self.files(first.code[0]['commit']))
        self.assertEqual((shown.plan['now'], shown.plan['from'], shown.plan['new']), (2, 1, 3))
        self.assertEqual(shown.plan['removed'], ('T2',))
        self.assertEqual(self.service_state()['plan']['rev'], 3)
        self.assertEqual(read_json(self.instance / 'state' / 'plan' / 'current.json'), self.plan())
        self.assertEqual(shown.settings, ('validation.timeout_seconds',))
        settings['validation'].pop('timeout_seconds')
        self.assertEqual(read_json(self.instance / 'project.json'), settings)
        self.assertEqual((shown.tasks_removed, shown.tasks_again, shown.tasks_done), (('T2',), (), ()))
        self.assertEqual(list(Store(self.instance).tasks()), ['T1'])

    def test_limits_are_shown(self):
        first = self.two_versions()
        shown = pc.preview(self.instance, first.id, clock=self.clock)
        text = '\n'.join(shown.lines())
        self.assertIn('External databases', text)
        self.assertIn('Releases, packages and deployments already published', text)
        for part in (*pc.LIMITS, 'lib/b.txt', 'validation.timeout_seconds', 'T2', 'as new revision 3'):
            self.assertIn(part, text)
        json.dumps(shown.as_dict())

    def test_a_change_after_the_preview_must_be_confirmed_again(self):
        first = self.two_versions()
        token = pc.preview(self.instance, first.id, clock=self.clock).token
        self.edit_settings(lambda d: d['validation'].update(timeout_seconds=78))
        before = self.state()
        for confirm in (token, None, '', True):
            self.refused(pc.NOT_CONFIRMED, lambda: pc.restore(self.instance, first.id, confirm=confirm, who='op',
                                                              clock=self.clock))
        self.assertEqual(self.state(), before)
        self.assertEqual(len(pc.list_checkpoints(self.instance)), 1)

    def test_nothing_to_restore(self):
        self.stop(self.service())
        same = pc.create(self.instance, clock=self.clock)
        self.assertFalse(pc.preview(self.instance, same.id, clock=self.clock).changes)
        self.refused(pc.NOTHING, lambda: self.restore(same))


class Refusals(Case):
    def refused_unchanged(self, first, reason, text):
        before = self.state()
        shown = pc.preview(self.instance, first.id, clock=self.clock)
        self.assertIn(text, '\n'.join(shown.obstacles))
        error = self.refused(reason, lambda: pc.restore(self.instance, first.id, confirm=shown.token, who='op',
                                                        clock=self.clock))
        self.assertIn(text, str(error))
        self.assertEqual(self.state(), before)
        self.assertEqual(len(pc.list_checkpoints(self.instance)), 1)
        self.assertIsNone(pc.pending_restore(self.instance))

    def test_running_engine_or_supervisor(self):
        first = self.two_versions()
        svc = self.service(approve=False)
        self.refused_unchanged(first, pc.BUSY, 'The engine must be stopped first')
        self.stop(svc)
        lock = ProcessLock(self.instance / 'supervisor.lock')
        self.assertTrue(lock.try_acquire())
        self.addCleanup(lock.release)
        self.refused_unchanged(first, pc.BUSY, 'The engine must be stopped first')

    def test_engine_cannot_start_during_the_restore(self):
        first = self.two_versions()
        seen, real = [], pc._carry_out

        def start_now(*args, **kw):
            seen.append(ProcessLock(self.instance / 'instance.lock').try_acquire())
            return real(*args, **kw)
        with patch.object(pc, '_carry_out', start_now):
            self.restore(first)
        self.assertEqual(seen, [False])

    def test_worker_process_still_registered(self):
        first = self.two_versions()
        write_json(self.instance / 'state' / 'processes' / 'x.json', {'owner': 'T1'})
        self.refused_unchanged(first, pc.BUSY, 'Work may still be in progress')

    def test_unsaved_files(self):
        first = self.two_versions()
        for path in (self.clone / 'base.txt', self.clone / 'new.txt',
                     self.instance / 'worktrees' / 'T2' / 'repo' / 'new.txt'):
            with self.subTest(path=path.name):
                old = path.read_bytes() if path.exists() else None
                path.write_text('mine\n', encoding='utf-8')
                self.refused_unchanged(first, pc.REFUSED, 'changes that are not saved')
                self.assertEqual(path.read_text(encoding='utf-8'), 'mine\n')
                if old is None:
                    path.unlink()
                else:
                    path.write_bytes(old)

    def test_task_not_merged_yet(self):
        first = self.two_versions()
        store = Store(self.instance)
        store.save_task({**store.task('T2'), 'status': 'READY', 'step': 'review'})
        self.refused_unchanged(first, pc.REFUSED, 'T2 has started and is not merged yet')

    def test_records_still_open(self):
        first = self.two_versions()
        path = self.instance / 'state' / 'answer-journal.json'
        write_json(path, {'who': 'op', 'args': {}})
        self.refused_unchanged(first, pc.REFUSED, 'still being recorded')
        path.unlink()
        path = self.instance / 'questions' / 'questions.json'
        write_json(path, {'items': [{'id': 'Q-9', 'status': 'open', 'task': 'T2'}]})
        self.refused_unchanged(first, pc.REFUSED, 'Answer the question Q-9 first')
        path.unlink()
        write_json(self.instance / 'state' / 'storage' / 'app.json', {'changes': {'question': 'Q-1'}})
        self.refused_unchanged(first, pc.REFUSED, 'project folder are not all saved')

    def test_online_branch_changed_by_somebody_else(self):
        first = self.two_versions()
        git(self.seed, 'fetch', '-q', 'origin')
        git(self.seed, 'switch', '-q', '-c', 'dev', 'origin/dev')
        git(self.seed, 'commit', '-q', '--allow-empty', '-m', 'outside')
        git(self.seed, 'push', '-q', 'origin', 'dev')
        self.refused_unchanged(first, pc.REFUSED, 'the online copy changed outside Orkestrator')

    def test_other_repository_address(self):
        first = self.two_versions()
        self.edit_settings(lambda d: d['repositories']['app'].update(push=False))
        self.refused_unchanged(first, pc.REFUSED, 'project.json first')

    def test_person_without_the_role(self):
        first = self.two_versions()
        token = pc.preview(self.instance, first.id, clock=self.clock).token
        before = self.state()
        for who in ('guest', 'po', 'nobody'):
            with self.assertRaises(IdentityError):
                pc.restore(self.instance, first.id, confirm=token, who=who, clock=self.clock)
        self.assertEqual(self.state(), before)


class RestoreTests(Case):
    def test_history_grows_and_the_state_before_can_be_recovered(self):
        first = self.two_versions()
        before, old_head, remote_refs = self.state(), self.head(), git(self.remote, 'for-each-ref')
        result = self.restore(first)
        self.assertNotEqual(self.state(), before)
        self.assertEqual(git(self.clone, 'rev-parse', 'dev^'), old_head)
        if self.push:
            self.assertEqual(self.remote_sha('dev'), self.head())
        else:
            self.assertEqual(git(self.remote, 'for-each-ref'), remote_refs)
        safety = pc.list_checkpoints(self.instance)[0]
        self.assertEqual((safety.id, safety.automatic, safety.code[0]['commit']), (result['safety'], True, old_head))
        self.restore(safety)
        self.assertEqual(self.state(), before)
        self.assertEqual(git(self.clone, 'merge-base', old_head, 'dev'), old_head)
        self.assertEqual(self.service_state()['plan']['rev'], 4)
        self.work()     # the engine accepts the result and has nothing to do

    def test_engine_works_on_after_the_restore(self):
        first = self.two_versions()
        self.restore(first)
        plan = self.second_plan()
        plan['tasks'][1].update(development_branch='work/t2-again')     # the old one is still online
        self.work(plan)
        self.assertEqual(git(self.clone, 'show', 'dev:lib/b.txt'), 'again')
        self.assertEqual(git(self.clone, 'show', 'dev:src/keep.txt'), 'keep')

    def test_task_of_the_same_plan_starts_again_with_a_new_revision(self):
        self.stop(self.service())
        start = pc.create(self.instance, clock=self.clock)
        self.work()
        shown = pc.preview(self.instance, start.id, clock=self.clock)
        self.assertEqual((shown.tasks_again, shown.plan['new'], shown.plan['changed']), (('T1',), 2, ()))
        self.restore(start)
        self.assertIsNone(Store(self.instance).task('T1'))
        self.assertFalse((self.instance / 'worktrees' / 'T1').exists())
        self.assertEqual(self.service_state()['plan']['rev'], 2)
        self.assertEqual(self.files(), self.files(self.base))


class LocalOnly(RestoreTests):
    push = False


class NewBranch(Case):
    def test_branch_unknown_to_the_checkpoint_keeps_code_and_finished_tasks(self):
        self.edit_settings(lambda d: d['repositories']['app']['integration_branches']['dev'].pop('start'))
        self.stop(self.service())
        first = pc.create(self.instance, clock=self.clock)
        self.assertIsNone(first.code[0]['commit'])
        git(self.seed, 'push', '-q', 'origin', 'main:dev')
        self.work()
        self.edit_settings(lambda d: d['validation'].update(timeout_seconds=5))
        shown = pc.preview(self.instance, first.id, clock=self.clock)
        self.assertEqual((shown.code, shown.tasks_again), ((), ()))
        self.assertEqual(shown.kept_branches[0]['branch'], 'dev')
        before = self.files()
        self.restore(first)
        self.assertEqual((self.files(), list(Store(self.instance).tasks())), (before, ['T1']))


class Interrupted(Case):
    def interrupted(self, step, after):
        """The program ends just before or just after ``step``, without any cleanup."""
        real = getattr(pc, step)

        def crash(*args):
            if after:
                real(*args)
            raise KeyboardInterrupt
        return patch.object(pc, step, crash)

    def check(self, step, phase, after):
        first = self.two_versions()
        before = self.state()
        with self.interrupted(step, after), self.assertRaises(KeyboardInterrupt):
            self.restore(first)
        pending = pc.pending_restore(self.instance)
        self.assertEqual((pending['checkpoint'], pending['phase']), (first.id, phase))
        with self.assertRaises(OrchestratorError):
            self.service(approve=False)
        # The process that failed to start is the one of this test, which is still alive.
        write_json(self.instance / 'state' / 'service.json', {**self.service_state(), 'status': 'STOPPED'})
        for call in (lambda: pc.preview(self.instance, first.id, clock=self.clock),
                     lambda: pc.create(self.instance, clock=self.clock)):
            self.refused(pc.INTERRUPTED, call)
        result = pc.resume_restore(self.instance, clock=self.clock)
        self.assertIsNone(pc.pending_restore(self.instance))
        self.assertEqual(self.files(), self.files(first.code[0]['commit']))
        self.assertEqual(self.state()[1:3], (first.plan['sha'], first.settings))
        self.assertEqual(self.remote_sha('dev'), self.head())
        safety = next(s for s in pc.list_checkpoints(self.instance) if s.id == result['safety'])
        self.restore(safety)
        self.assertEqual(self.state(), before)
        self.work()

    def test_merge_stopped_half_way(self):
        first = self.two_versions()
        with self.interrupted('_move_branch', False), self.assertRaises(KeyboardInterrupt):
            self.restore(first)
        (self.clone / 'src' / 'keep.txt').write_text('half', encoding='utf-8')
        (self.clone / '.git' / 'index.lock').write_text('', encoding='utf-8')
        pc.resume_restore(self.instance, clock=self.clock)
        self.assertEqual(self.files(), self.files(first.code[0]['commit']))
        self.assertEqual(git(self.clone, 'status', '--porcelain'), '')

    def test_settings_edited_after_the_interruption_win(self):
        first = self.two_versions()
        with self.interrupted('_put_settings', False), self.assertRaises(KeyboardInterrupt):
            self.restore(first)
        self.edit_settings(lambda d: d['validation'].update(timeout_seconds=5))
        self.assertTrue(pc.resume_restore(self.instance, clock=self.clock)['settings_kept'])
        self.assertEqual(read_json(self.instance / 'project.json')['validation']['timeout_seconds'], 5)

    def test_refused_push_can_be_abandoned(self):
        first = self.two_versions()
        before, real = self.state(), Git.run

        def no_push(this, cwd, *args, **kw):
            if args[0] == 'push':
                raise GitError('refused by the server')
            return real(this, cwd, *args, **kw)
        with patch.object(Git, 'run', no_push):
            error = self.refused(pc.INTERRUPTED, lambda: self.restore(first))
        self.assertIn('refused by the server', str(error))
        self.assertEqual(pc.abandon_restore(self.instance, clock=self.clock), [])
        self.assertEqual(self.state(), before)
        self.work()
        for call in (pc.abandon_restore, pc.resume_restore):
            self.refused(pc.NO_RESTORE, lambda: call(self.instance, clock=self.clock))

    def test_abandon_tells_what_is_already_online(self):
        first = self.two_versions()
        with self.interrupted('_publish', True), self.assertRaises(KeyboardInterrupt):
            self.restore(first)
        self.assertEqual(pc.abandon_restore(self.instance, clock=self.clock), ['app:dev'])

    def test_abandon_is_refused_when_the_project_has_changed(self):
        first = self.two_versions()
        with self.interrupted('_put_plan', False), self.assertRaises(KeyboardInterrupt):
            self.restore(first)
        self.refused(pc.INTERRUPTED, lambda: pc.abandon_restore(self.instance, clock=self.clock))
        self.assertIsNotNone(pc.pending_restore(self.instance))


def _interruption(step, phase, after):
    return lambda self: self.check(step, phase, after)


for _step, _phase in STEPS:
    for _after in (False, True):
        setattr(Interrupted, 'test_recovered_' + ('after' if _after else 'before') + _step,
                _interruption(_step, _phase, _after))


class Secrets(Case):
    def project(self, **over):
        data = super().project(**over)
        alpha = data['agents']['alpha']
        alpha['command'] = [*alpha['command'], '--api-key', SECRET]
        alpha['apiKey'] = SECRET
        data['env'] = {'agent_private': {'SOME_API_KEY': ['alpha']}, 'set': {'PLACE': '$OTHER_PLACE'}}
        return data

    def saved_bytes(self):
        return b''.join(p.read_bytes() for p in (self.instance / 'checkpoints').rglob('*') if p.is_file())

    def test_never_saved_and_named(self):
        with patch.dict(os.environ, {'DEMO_TOKEN': 'value-of-the-computer'}):
            self.stop(self.service())
            Store(self.instance).save_task({'id': 'T1', 'status': 'READY',
                                            'report': 'found value-of-the-computer, password: abcdefgh'})
            made = pc.create(self.instance, label='password: abcdefgh', clock=self.clock)
        last = len(self.project()['agents']['alpha']['command']) - 1
        self.assertEqual(set(made.enter_again), {f'agents.alpha.command[{last}]', 'agents.alpha.apiKey'})
        self.assertEqual(made.settings['env'], self.project()['env'])       # names and references are not secrets
        for text in (SECRET, 'value-of-the-computer', 'abcdefgh'):
            self.assertNotIn(text.encode(), self.saved_bytes())

    def test_present_values_stay_and_missing_ones_are_named(self):
        self.stop(self.service())
        first = pc.create(self.instance, clock=self.clock)

        def change(d):
            d['agents']['alpha'].pop('apiKey')
            d['agents']['beta'].update(token='beta-' + SECRET)
            d['validation'].update(timeout_seconds=5)
        self.edit_settings(change)
        shown = pc.preview(self.instance, first.id, clock=self.clock)
        self.assertEqual(shown.enter_again, ('agents.alpha.apiKey',))
        self.assertEqual(shown.removed_secrets, ('agents.beta.token',))
        self.assertEqual(len(shown.kept_secrets), 1)
        self.assertNotIn(SECRET, json.dumps(shown.as_dict()) + '\n'.join(shown.lines()))
        records, real = [], pc._put_record

        def put(store, record):
            records.append(json.dumps(record))
            real(store, record)
        with patch.object(pc, '_put_record', put):
            result = self.restore(first)
        self.assertEqual(result['enter_again'], ('agents.alpha.apiKey',))
        self.assertTrue(records)
        self.assertNotIn(SECRET, ''.join(records))
        self.assertNotIn(SECRET.encode(), self.saved_bytes())
        found = read_json(self.instance / 'project.json')
        self.assertEqual(found['agents']['alpha']['command'][-1], SECRET)
        self.assertEqual(found['agents']['alpha']['apiKey'], pc.WITHHELD)
        self.assertNotIn('token', found['agents']['beta'])

    def test_forms_of_secrets(self):
        hidden = ['https://me:pw@example.invalid/x', 'https://abcdef123@example.invalid/x', '--token=abc',
                  'Authorization: Basic YWJj', 'API_KEY=abc']
        shown = ['https://example.invalid/x', '--token=$TOKEN', '--verbose=yes', 'PATH=x', 'git@example.invalid:a/b']
        found, names = pc._hide_settings({'a': hidden + shown, 'max_tokens': 5, 'db_password': 1234, 'key': '$NAME'})
        self.assertEqual(found, {'a': [pc.WITHHELD] * len(hidden) + shown, 'max_tokens': 5,
                                 'db_password': pc.WITHHELD, 'key': '$NAME'})
        self.assertEqual(names, [f'a[{n}]' for n in range(len(hidden))] + ['db_password'])

    def test_plan_that_looks_like_a_credential_comes_back_exactly(self):
        plan = self.plan()
        plan['tasks'][0]['description'] = 'Read token: refresh_value from the page'
        write_json(self.instance / 'plan.json', plan)
        self.stop(self.service())
        first = pc.create(self.instance, clock=self.clock)
        self.assertNotIn(b'refresh_value', self.saved_bytes())
        new = copy.deepcopy(plan)
        new['tasks'][0]['description'] = 'Something else'
        svc = self.service(approve=False)
        self.assertTrue(self.control(svc, 'plan-apply', plan=new, reason='other text')['ok'])
        self.stop(svc)
        self.restore(first)
        self.assertEqual(read_json(self.instance / 'state' / 'plan' / 'current.json'), plan)


if __name__ == '__main__':
    unittest.main()
