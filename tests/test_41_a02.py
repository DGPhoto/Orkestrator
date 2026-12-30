"""A02 (R18): the folder of a project stays within its limit, and only what finished tasks leave is removed."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import Env, git, read_json, write_json
from orchestrator.core import diskspace
from orchestrator.core.util import FakeClock, iso, stamp
from orchestrator.ui.activity import describe

DAY = 86400
KB = 1024


def tree(root):
    """{path: content} of every file below ``root``; links are listed, not followed."""
    out = {}
    for folder, dirs, files in os.walk(root):
        for name in files + [d for d in dirs if os.path.islink(os.path.join(folder, d))]:
            path = Path(folder) / name
            out[path.relative_to(root).as_posix()] = os.readlink(path) if path.is_symlink() else path.read_bytes()
    return out


class Folder(unittest.TestCase):
    """The cleanup alone, on folders with known sizes and times."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.instance = self.root / 'instance'
        (self.instance / 'state' / 'tasks').mkdir(parents=True)
        self.clock = FakeClock()
        self.limit, self.days = 0, 7
        self.busy, self.unmerged, self.results = set(), set(), []
        self.cleanup = diskspace.Cleanup(self.instance, self.clock, lambda: (self.limit, self.days, None),
                                         lambda: self.busy, lambda tid: tid not in self.unmerged, self.results.append)

    def write(self, rel, size=10 * KB):
        path = self.instance / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'x' * size)
        return path

    def task(self, tid, days_ago=30, size=10 * KB, **state):
        """A task merged ``days_ago`` days ago, with its working copy."""
        write_json(self.instance / 'state' / 'tasks' / f'{tid}.json', {
            'id': tid, 'status': 'DONE', 'integrated_sha': 'a' * 40,
            'done_at': iso(self.clock.now() - days_ago * DAY), **state})
        self.write(f'worktrees/{tid}/repo/file.bin', size)

    def log(self, tid, days_ago, kind='agents', size=10 * KB, n=0):
        name = f'{stamp(self.clock.now() - days_ago * DAY + n)}-0123abcd-code'
        self.write(f'logs/{kind}/{tid}/{name}/output.log', size)
        return name

    def used(self):
        return diskspace.usage(self.instance)[1]

    def run_once(self, over=None):
        """``over``: how many bytes must go to be within the limit."""
        if over is not None:
            self.limit = self.used() - over
        self.cleanup.request()
        self.cleanup.check(inline=True)
        return self.results[-1]

    def copies(self):
        return sorted(p.parent.name for p in (self.instance / 'worktrees').glob('*/repo'))

    def test_below_and_at_the_limit_nothing_changes(self):
        self.task('T1')
        self.log('T1', 30)
        before = tree(self.instance)
        for spare in (1, 0):
            result = self.run_once(over=-spare)
            self.assertEqual(tree(self.instance), before)
            self.assertIsNone(diskspace.cleanup_text(result))

    def test_no_limit(self):
        self.task('T1')
        before = tree(self.instance)
        self.limit = None
        self.run_once()
        self.assertEqual(tree(self.instance), before)

    def test_copies_oldest_first_and_only_as_many_as_needed(self):
        for tid, days in (('T1', 20), ('T2', 40), ('T3', 30), ('T4', 10)):
            self.task(tid, days)
        old = self.log('T2', 41)
        result = self.run_once(over=1)
        self.assertEqual(self.copies(), ['T1', 'T3', 'T4'])
        self.assertEqual((result['copies'], result['freed']), (1, 10 * KB))
        self.run_once(over=10 * KB + 1)                 # one is not enough: two go
        self.assertEqual(self.copies(), ['T4'])
        self.assertTrue((self.instance / 'logs' / 'agents' / 'T2' / old).exists())
        self.assertLessEqual(self.used(), self.limit)

    def test_same_time_is_ordered_by_name(self):
        for tid in ('T3', 'T1', 'T2'):
            self.task(tid)
        self.run_once(over=1)
        self.assertEqual(self.copies(), ['T2', 'T3'])

    def test_logs_follow_the_copies_oldest_first(self):
        self.task('T1', 10)
        self.task('T2', 9)
        names = [self.log('T1', 20), self.log('T2', 30, 'validation'), self.log('T1', 12)]
        self.run_once(over=20 * KB + 1)                 # both copies and one log
        self.assertEqual(self.copies(), [])
        left = sorted(p.name for p in (self.instance / 'logs').glob('*/*/*'))
        self.assertEqual(left, sorted([names[0], names[2]]))

    def test_recent_work_stays_and_the_limit_is_reported(self):
        self.task('T1', 6.9)
        self.log('T1', 8)
        self.task('T2', 8)
        self.log('T2', 6)                               # a review asked after the merge
        before = tree(self.instance)
        self.limit = 1
        result = self.run_once()
        gone = before.keys() - tree(self.instance).keys()
        self.assertEqual(gone, {'worktrees/T2/repo/file.bin'})
        level, text = diskspace.cleanup_text(result)
        self.assertEqual(level, 'WARN')
        self.assertIn('nothing else can be removed safely now', text)
        self.assertIn('monitoring.max_disk_bytes', text)
        self.clock.advance(2 * DAY)
        self.run_once()
        self.assertEqual(self.copies(), [])

    def test_everything_else_survives_repeated_runs(self):
        self.task('T1')
        self.task('active', status='VALIDATING')
        self.task('busy')
        self.task('no-sha', integrated_sha=None)
        self.task('no-date', done_at='soon')
        for key in diskspace._OPEN_WORK:
            self.task(f'open-{key}', **{key: {'x': 1}})
        self.task('unmerged')
        self.unmerged, self.busy = {'unmerged'}, {'busy'}
        for tid in ('active', 'busy', 'no-sha'):
            self.log(tid, 30)
        for rel in ('worktrees/_integration/app__dev/file', 'worktrees/_reports/app__dev/file',
                    'worktrees/unknown/repo/file', 'worktrees/T1/mine.txt', 'worktrees/T1/protocol-recovery/x/file',
                    'worktrees/T1/.removing-notes/file', 'storage/app.git/HEAD', 'discarded/T1/file',
                    'reports/gates/T1/gate.md', 'logs/agents/T1/notes.txt', 'logs/agents/unknown/x.log',
                    'logs/git/T1/20200101T000000000000Z-01234567-git.log', 'logs/orchestrator.jsonl',
                    'state/plan/current.json', 'state/approvals.json', 'manager/state.json', 'mine/file'):
            self.write(rel)
        before = tree(self.instance)
        self.limit = 1
        for _ in range(3):
            result = self.run_once()
            self.assertEqual(before.keys() - tree(self.instance).keys(), {'worktrees/T1/repo/file.bin'})
        self.assertEqual({k: v for k, v in before.items() if k != 'worktrees/T1/repo/file.bin'}, tree(self.instance))
        self.assertEqual((result['copies'], result['kept'], result['used']), (0, 1, self.used()))
        self.assertIn('Working copies kept because they may hold work that is not in the project: 1.',
                      diskspace.cleanup_text(result)[1])

    def test_cited_logs_stay(self):
        self.task('T1')
        by_task, by_question, by_message, free = (self.log('T1', 30, n=n) for n in range(4))
        state = read_json(self.instance / 'state' / 'tasks' / 'T1.json')
        write_json(self.instance / 'state' / 'tasks' / 'T1.json',
                   {**state, 'validation': [{'log': f'C:\\x\\{by_task}\\output.log'}]})
        write_json(self.instance / 'questions' / 'questions.json',
                   {'items': [{'status': 'open', 'problem': f'see {by_question}'}]})
        (self.instance / 'logs' / 'orchestrator.log').write_text(f'log {by_message}/output.log', encoding='utf-8')
        self.limit = 1
        self.run_once()
        left = sorted(p.name for p in (self.instance / 'logs' / 'agents' / 'T1').iterdir())
        self.assertEqual(left, sorted([by_task, by_question, by_message]))
        self.assertNotIn(free, left)

    def test_unreadable_state_removes_nothing(self):
        self.task('T1')
        self.log('T1', 30)
        self.write('state/tasks/T2.json', 5)
        before = tree(self.instance)
        self.limit = 1
        level, text = diskspace.cleanup_text(self.run_once())
        self.assertEqual(tree(self.instance), before)
        self.assertEqual(level, 'WARN')
        self.assertIn('the saved state of a task cannot be read', text)

    def test_unreadable_questions_keep_the_logs(self):
        self.task('T1')
        name = self.log('T1', 30)
        self.write('questions/questions.json', 5)
        self.limit = 1
        self.assertIn('questions', self.run_once()['problem'])
        self.assertEqual(self.copies(), [])
        self.assertTrue((self.instance / 'logs' / 'agents' / 'T1' / name).exists())

    def test_links_are_never_followed(self):
        outside = self.root / 'outside'
        (outside / 'repo').mkdir(parents=True)
        (outside / 'repo' / 'precious').write_bytes(b'x' * 50 * KB)
        self.task('T1')
        self.task('T2')
        try:
            os.symlink(outside / 'repo', self.instance / 'worktrees' / 'T1' / 'repo' / 'link', target_is_directory=True)
        except OSError as ex:
            self.skipTest(f'links are not allowed here: {ex}')
        (self.instance / 'worktrees' / 'T2' / 'repo' / 'file.bin').unlink()
        (self.instance / 'worktrees' / 'T2' / 'repo').rmdir()
        (self.instance / 'worktrees' / 'T2').rmdir()
        os.symlink(outside, self.instance / 'worktrees' / 'T2', target_is_directory=True)
        self.limit = 1
        result = self.run_once()
        self.assertEqual((result['copies'], result['problem']), (1, None))
        self.assertFalse((self.instance / 'worktrees' / 'T1' / 'repo').exists())
        self.assertTrue((outside / 'repo' / 'precious').exists())

    def test_files_shared_by_two_clones_free_space_only_once(self):
        self.task('T1', 40)
        self.task('T2', 30)
        shared = self.write('worktrees/_integration/app__dev/pack', 50 * KB)
        for tid in ('T1', 'T2'):
            try:
                os.link(shared, self.instance / 'worktrees' / tid / 'repo' / 'pack')
            except OSError as ex:
                self.skipTest(f'hard links are not available here: {ex}')
        if os.name == 'nt':
            self.skipTest('Windows does not tell which files are shared while a folder is listed')
        result = self.run_once(over=100 * KB)                   # ``used`` counts the shared file three times
        self.assertEqual((result['used'], result['freed']), (self.limit, 0))    # just within the limit: it counts once
        self.limit = diskspace._Usage(self.instance).total - 10 * KB - 1
        result = self.run_once()
        self.assertEqual((self.copies(), result['freed']), ([], 20 * KB))
        self.assertTrue(shared.exists())

    def test_error_is_reported_and_the_rest_goes_on(self):
        self.task('T1', 40)
        self.task('T2', 30)
        before = tree(self.instance / 'state')
        real = os.rename

        def rename(src, dst):
            if Path(src).parent.name == 'T1':
                raise PermissionError(13, 'in use')
            return real(src, dst)
        self.limit = 1
        with patch.object(diskspace.os, 'rename', rename):
            result = self.run_once()
        self.assertEqual(self.copies(), ['T1'])
        self.assertEqual((result['copies'], result['problem']), (1, 'T1: in use'))
        self.assertEqual(diskspace.cleanup_text(result)[0], 'WARN')
        self.assertEqual(tree(self.instance / 'state'), before)
        self.run_once()                                         # free again: the next cleanup removes it
        self.assertEqual(self.copies(), [])

    def test_interrupted_deletion_is_completed_later(self):
        self.task('T1')
        self.write('worktrees/T1/repo/other.bin')
        real, calls = os.unlink, []

        def unlink(path, *args, **kw):
            calls.append(path)
            if len(calls) > 1:
                raise OSError(5, 'broken')
            return real(path, *args, **kw)
        self.limit = 1
        with patch.object(diskspace.os, 'unlink', unlink):
            result = self.run_once()
        self.assertEqual(result['problem'], 'T1: broken')
        self.assertEqual(self.copies(), [])                     # never half a copy with the name of a whole one
        [left] = (self.instance / 'worktrees' / 'T1').iterdir()
        self.assertTrue(left.name.startswith(diskspace.REMOVING))
        self.unmerged = {'T1'}                                  # it was already checked
        self.run_once()
        self.assertEqual(list((self.instance / 'worktrees' / 'T1').iterdir()), [])

    def test_read_only_files(self):
        self.task('T1')
        folder = self.instance / 'worktrees' / 'T1' / 'repo' / 'objects'
        path = self.write('worktrees/T1/repo/objects/pack')
        path.chmod(0o444)
        folder.chmod(0o555)
        self.limit = 1
        result = self.run_once()
        self.assertEqual((self.copies(), result['problem']), ([], None))

    def test_stop_and_protected_mode(self):
        self.task('T1', 40)
        self.task('T2', 30)
        before = tree(self.instance)
        self.limit, self.busy = 1, None
        self.cleanup.check(inline=True)
        self.assertEqual(self.results, [])
        self.busy = set()

        def merged(tid):
            self.busy = None                                    # protected mode starts during the cleanup
            return True
        self.cleanup.merged = merged
        self.assertTrue(self.run_once()['stopped'])
        self.assertEqual(self.copies(), ['T2'])
        self.assertNotIn('more than its limit', diskspace.cleanup_text(self.results[-1])[1])
        self.assertEqual(len(before), len(tree(self.instance)) + 1)
        self.busy = set()
        self.cleanup.close()
        self.cleanup.check(inline=True)
        self.assertEqual(self.copies(), ['T2'])

    def test_when_it_runs(self):
        self.limit = 10 ** 12

        def check():
            self.cleanup.check(inline=True)
            return len(self.results)
        self.assertEqual([check(), check()], [1, 1])            # at the start, not at every turn
        self.cleanup.request()
        self.assertEqual([check(), check()], [2, 2])            # after a merge
        self.clock.advance(diskspace.CLEANUP_SECONDS)
        self.assertEqual([check(), check()], [3, 3])            # every hour
        self.limit += 1
        self.assertEqual([check(), check()], [4, 4])            # when the settings change

    def test_settings(self):
        def read(**monitoring):
            return diskspace.cleanup_settings({'monitoring': monitoring})
        self.assertEqual(diskspace.cleanup_settings({}), (20 * diskspace.GB, 7, None))
        self.assertEqual(read(max_disk_bytes=5, keep_finished_days=0), (5, 0, None))
        for value in (None, 0):
            self.assertEqual(read(max_disk_bytes=value), (None, 7, None))
        for wrong in ({'max_disk_bytes': '5 GB'}, {'max_disk_bytes': -1}, {'max_disk_bytes': True},
                      {'keep_finished_days': None}, {'keep_finished_days': -1}, {'keep_finished_days': float('nan')}):
            limit, _, problem = read(**wrong)
            self.assertIsNone(limit)                            # never the default: it could delete too much
            self.assertIn(next(iter(wrong)), problem)


class Engine(Env):
    """The whole engine with real clones: when it starts, what it proves before removing, what it says."""

    def limit(self, value, days=7):
        data = self.project()
        data['monitoring'].update(max_disk_bytes=value, keep_finished_days=days)
        write_json(self.instance / 'project.json', data)

    def merged(self, value=None):
        """The engine after the merge of T1, eight days later."""
        self.limit(value)
        svc = self.service()
        self.run_ticks(svc, 8)
        self.assertEqual(self.tstate(svc, 'T1')['status'], 'DONE')
        self.repo = svc.pipeline.repo_dir('T1')
        self.assertTrue(self.repo.is_dir())
        self.clock.advance(8 * DAY)
        return svc

    def notes(self):
        text = (self.instance / 'logs' / 'orchestrator.log').read_text(encoding='utf-8')
        return [line for line in text.splitlines() if 'CLEANUP' in line]

    def test_merge_then_retention_then_removal(self):
        svc = self.merged(1)
        head = self.remote_sha('dev')
        integration = svc.pipeline.integration_dir('app', 'dev')
        svc.tick()
        self.assertFalse(self.repo.exists())
        self.assertTrue(integration.is_dir())
        self.assertEqual(git(integration, 'rev-parse', 'dev'), head)
        self.assertEqual(self.remote_sha('dev'), head)
        self.assertTrue(list((self.instance / 'reports' / 'gates' / 'T1').iterdir()))
        t = self.tstate(svc, 'T1')
        self.assertEqual((t['status'], t['changed_files']), ('DONE', ['src/a.txt']))    # still in the reports
        self.run_ticks(svc, 2)
        self.assertIn('nothing else can be removed safely now', svc.svc['disk_cleanup']['message'])
        self.assertIn('disk_cleanup', read_json(self.instance / 'state' / 'service.json'))
        said = len(self.notes())
        for _ in range(3):                              # not repeated every hour
            self.clock.advance(3601)
            self.run_ticks(svc, 2)
        self.assertEqual(len(self.notes()), said)
        self.limit(10 ** 12)                            # the new limit is read without a restart
        self.run_ticks(svc, 3)
        self.assertNotIn('disk_cleanup', svc.svc)
        self.assertIsNone(svc.svc.get('safe_mode'))

    def test_below_the_limit_the_copy_stays(self):
        svc = self.merged(10 ** 12)
        self.run_ticks(svc, 2)
        self.assertTrue(self.repo.is_dir())
        self.assertEqual(self.notes(), [])

    def test_next_task_works_after_the_removal(self):
        plan = self.plan()
        plan['tasks'].append(self.task('T2', ['docs/*'], deps=['T1'], status='suspended'))
        write_json(self.instance / 'plan.json', plan)
        self.set_scenario({'code': [{'write': {'src/a.txt': 'A'}, 'status': 'DONE'},
                                    {'write': {'docs/b.txt': 'B'}, 'status': 'DONE'}],
                           'review': [{'verdict': 'APPROVED'}, {'verdict': 'APPROVED'}]})
        svc = self.merged(1)
        svc.tick()
        self.assertFalse(self.repo.exists())
        self.assertTrue(self.control(svc, 'review-again', task='T1', agent='beta')['ok'])
        self.assertTrue(self.control(svc, 'task-reactivate', task='T2', reason='go')['ok'])
        self.run_ticks(svc, 10)
        self.assertEqual(self.tstate(svc, 'T2')['status'], 'DONE')
        self.assertTrue(svc.pipeline.repo_dir('T2').is_dir())   # just merged: it stays for a week

    def test_copy_that_may_hold_other_work_is_kept(self):
        svc = self.merged(1)
        integration, head = svc.pipeline.integration_dir('app', 'dev'), git(self.repo, 'rev-parse', 'HEAD')
        file, config = self.repo / 'src' / 'a.txt', self.repo / '.git' / 'config'
        content, settings = file.read_bytes(), config.read_bytes()

        def branch():
            git(self.repo, 'branch', 'other', git(self.repo, 'commit-tree', 'HEAD^{tree}', '-p', 'HEAD', '-m', 'other'))

        def stash():
            file.write_text('changed', encoding='utf-8')
            git(self.repo, 'stash')

        def dev(sha):
            git(integration, 'update-ref', 'refs/heads/dev', sha)
        mine = self.repo / 'mine.txt'
        cases = (
            ('new file', lambda: mine.write_text('mine', encoding='utf-8'), mine.unlink),
            ('changed file', lambda: file.write_text('changed', encoding='utf-8'), lambda: file.write_bytes(content)),
            ('unmerged branch', branch, lambda: git(self.repo, 'branch', '-D', 'other')),
            ('stash', stash, lambda: git(self.repo, 'stash', 'drop')),
            ('git settings', lambda: git(self.repo, 'config', 'user.name', 'Someone'), lambda: config.write_bytes(settings)),
            ('merge missing from the branch', lambda: dev(self.base), lambda: dev(head)),
            ('branch to be checked', lambda: svc.svc.update(quarantined=dict([('app:dev', dict(reason='x'))])),
             lambda: svc.svc.pop('quarantined')),
            ('task no longer in the plan', lambda: svc.plan['tasks'][0].update(id='T9'),
             lambda: svc.plan['tasks'][0].update(id='T1')),
        )
        for name, change, undo in cases:
            with self.subTest(name):
                change()
                svc.cleanup.request()
                svc.cleanup.check(inline=True)
                self.assertTrue(file.exists())
                undo()
        self.assertIn('may hold work that is not in the project: 1.', self.notes()[-1])
        svc.cleanup.request()
        svc.cleanup.check(inline=True)                  # nothing else was in the way
        self.assertFalse(self.repo.exists())

    def test_review_asked_after_the_merge_keeps_the_copy(self):
        svc = self.merged(1)
        t = self.tstate(svc, 'T1')
        t['audit_request'] = {'agent': 'beta', 'n': 1}
        svc.store.save_task(t)
        svc.cleanup.check(inline=True)
        self.assertTrue(self.repo.is_dir())

    def test_state_that_cannot_be_saved(self):
        svc = self.merged(1)
        with patch.object(svc.store, 'save_task', side_effect=PermissionError(13, 'denied')):
            self.assertFalse(svc._copy_is_merged('T1'))
        with patch.object(svc.store, 'save_task', side_effect=OSError(28, 'No space left on device')):
            self.assertTrue(svc._copy_is_merged('T1'))          # the space is what is needed

    def test_wrong_setting_is_reported_and_nothing_is_removed(self):
        svc = self.merged('1 GB')
        self.run_ticks(svc, 2)
        self.assertTrue(self.repo.is_dir())
        [line] = self.notes()
        self.assertIn('Automatic cleanup is off. monitoring.max_disk_bytes: use a whole number', line)

    def test_runs_during_the_pause_for_low_space(self):
        svc = self.merged(1)
        svc.disk_free = lambda path: 0
        svc.tick()
        self.assertIn('disk_low', svc.svc)
        self.assertFalse(self.repo.exists())

    def test_in_a_thread_and_joined_at_the_end(self):
        svc = self.merged(1)
        svc.inline = False
        svc.tick()
        self.assertIsNotNone(svc.cleanup._thread)
        svc.cleanup._thread.join()
        self.assertFalse(self.repo.exists())
        svc.shutdown()
        self.assertFalse(svc.cleanup._thread.is_alive())

    def test_text_for_the_person(self):
        result = {'limit': 100 * KB, 'used': 90 * KB, 'freed': 30 * KB, 'copies': 1, 'logs': 2, 'kept': 0,
                  'problem': None, 'stopped': False}
        level, text = diskspace.cleanup_text(result)
        self.assertEqual(text, 'Automatic cleanup removed 1 working copy and 2 old logs of finished tasks: 30 KB freed.')
        self.assertEqual(describe({'event': 'mode_note', 'level': level, 'data': {'summary': text}}), ('INFO', text))


if __name__ == '__main__':
    unittest.main()
