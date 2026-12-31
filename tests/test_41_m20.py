"""M20 (C66): the project formatters run before the fingerprint of the candidate, and never harm other files."""
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from orchestrator.core import fix_commands as fc
from orchestrator.core.gitops import Git, IntegrityError, Perimeter, fingerprint
from orchestrator.core.procs import process_scope

# The "formatter" of these tests: a few lines of Python, run by the interpreter of the tests.
HELPERS = '''import os, shutil, subprocess, sys, time
from pathlib import Path
def write(name, text):
    Path(name).parent.mkdir(parents=True, exist_ok=True)
    Path(name).write_bytes(text.encode())
def git(*args):
    subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', *args], check=True)
'''


def python(code):
    return [sys.executable, '-I', '-B', '-c', HELPERS + code]


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo, self.logs = self.root / 'repo', self.root / 'logs'
        self.repo.mkdir()
        # Git settings of the person who runs the tests must not count, also in the commands.
        (self.root / 'gitconfig').write_bytes(b'')
        env = mock.patch.dict(os.environ, {'GIT_CONFIG_GLOBAL': str(self.root / 'gitconfig'),
                                           'GIT_CONFIG_NOSYSTEM': '1'})
        env.start()
        self.addCleanup(env.stop)
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'core.autocrlf', 'false')
        for name in ('src/a.py', 'src/b.py', 'other/c.py', 'other/d.py', 'top.txt'):
            self.write(name, f'old {name}\n')
        self.write('.gitignore', '*.secret\ncache/\n')
        self.git('add', '-A')
        self.commit('start')
        # Work of the agent, not committed: inside the allowed paths, and outside.
        self.write('src/a.py', 'agent a\n')
        self.write('src/new.py', 'agent new\n')
        self.write('other/c.py', 'agent c\n')
        self.write('other/new.py', 'agent other\n')
        self.engine = Git(self.root / 'gitlogs', dict(os.environ), hooks_dir=self.root / 'nohooks')
        self.perimeter = Perimeter({}, ['src/*'])

    def git(self, *args):
        return subprocess.run(['git', *args], cwd=self.repo, check=True, capture_output=True).stdout.decode()

    def commit(self, text):
        self.git('-c', 'user.name=t', '-c', 'user.email=t@example.invalid', 'commit', '-q', '-m', text)

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())

    def read(self, name):
        return (self.repo / name).read_bytes().decode()

    def tree(self):
        """Every file of the clone, without .git."""
        return {p.relative_to(self.repo).as_posix(): os.readlink(p) if p.is_symlink() else p.read_bytes()
                for p in self.repo.rglob('*')
                if '.git' not in p.relative_to(self.repo).parts and (p.is_symlink() or p.is_file())}

    def run_fix(self, *commands, **options):
        cfg = {'timeout_seconds': 60, 'fix_commands': [python(x) if isinstance(x, str) else x for x in commands]}
        return fc.run_fix_commands(cfg, self.repo, self.logs, {}, self.engine, self.perimeter, **options)

    def assert_no_copies(self):
        self.assertEqual([p for p in self.logs.iterdir() if p.is_dir()], [])


class Formatting(Case):
    def test_no_command_does_nothing(self):
        before = self.tree()
        for cfg in ({}, {'fix_commands': []}, {'fix_commands': None}):
            got = fc.run_fix_commands(cfg, self.repo, self.logs, {}, None, None)  # Git is not even asked
            self.assertEqual((got.ok, got.changed, got.undone, got.results), (True, [], [], []))
        self.assertEqual(self.tree(), before)
        self.assertFalse(self.logs.exists())

    def test_inside_is_kept_and_part_of_the_fingerprint(self):
        got = self.run_fix("write('src/a.py', 'formatted a\\n'); write('src/b.py', 'formatted b\\n'); print('2 files')")
        self.assertTrue(got.ok)
        self.assertEqual((got.changed, got.undone), (['src/a.py', 'src/b.py'], []))
        self.assertEqual(self.read('src/a.py'), 'formatted a\n')
        self.assertEqual(got.results[0]['exit'], 0)
        self.assertIn('2 files', got.results[0]['tail'])
        self.assertIn('2 files', Path(got.results[0]['log']).read_text())
        paths = self.engine.changed(self.repo, Perimeter({}, None))[0]
        self.assertEqual(sorted(paths), ['other/c.py', 'other/new.py', 'src/a.py', 'src/b.py', 'src/new.py'])
        self.assertTrue(all(fingerprint(self.repo, paths).values()))
        self.assert_no_copies()

    def test_commands_run_in_order_in_the_clone(self):
        second = python("write('src/a.py', Path('src/a.py').read_text() + ' two')")
        got = self.run_fix("write('src/a.py', 'one')", {'name': 'second', 'command': second})
        self.assertEqual(self.read('src/a.py'), 'one two')
        self.assertEqual([r['name'] for r in got.results], ['fix-1', 'second'])

    def test_outside_is_undone_and_reported_with_the_work_of_the_agent_intact(self):
        before = self.tree()
        got = self.run_fix("write('src/a.py', 'formatted')\n"
                           "for x in ('other/c.py', 'other/d.py', 'other/new.py', 'other/made/x.py'): write(x, 'BAD')\n"
                           "os.unlink('top.txt')")
        self.assertTrue(got.ok)
        self.assertEqual(got.changed, ['src/a.py'])
        self.assertEqual(got.undone, ['other/c.py', 'other/d.py', 'other/made/x.py', 'other/new.py', 'top.txt'])
        self.assertEqual(got.results[0]['undone'], got.undone)
        self.assertIn('other/d.py', got.results[0]['tail'])
        self.assertEqual(self.tree(), {**before, 'src/a.py': b'formatted'})
        self.assertFalse((self.repo / 'other/made').exists())

    def test_agent_work_outside_put_back_when_the_command_reverts_or_deletes_it(self):
        before = self.tree()
        got = self.run_fix("git('checkout', '--', 'other/c.py'); os.unlink('other/new.py')")
        self.assertEqual(got.undone, ['other/c.py', 'other/new.py'])
        self.assertEqual(self.tree(), before)

    def test_file_deleted_by_the_agent_stays_deleted(self):
        (self.repo / 'other/d.py').unlink()
        got = self.run_fix("write('other/d.py', 'back')")
        self.assertEqual(got.undone, ['other/d.py'])
        self.assertFalse((self.repo / 'other/d.py').exists())

    def test_a_name_with_pattern_characters_touches_only_that_file(self):
        self.write('other/[cd].py', 'odd\n')
        self.git('add', 'other/[[]cd].py')
        self.commit('odd name')
        before = self.tree()
        got = self.run_fix("write('other/[cd].py', 'BAD')")
        self.assertEqual(got.undone, ['other/[cd].py'])
        self.assertEqual(self.tree(), before)  # the agent's other/c.py too

    def test_a_file_replaced_by_a_folder(self):
        before = self.tree()
        got = self.run_fix("for x in ('top.txt', 'other/c.py'):\n    os.unlink(x); write(x + '/x', 'BAD')")
        self.assertTrue(got.ok)
        self.assertEqual(self.tree(), before)

    def test_a_folder_of_the_agent_in_the_place_of_a_file(self):
        (self.repo / 'top.txt').unlink()
        self.write('top.txt/x', 'agent')
        before = self.tree()
        got = self.run_fix("shutil.rmtree('top.txt'); write('top.txt', 'BAD')")
        self.assertTrue(got.ok)
        self.assertEqual(self.tree(), before)

    def test_a_repository_made_outside_goes_away(self):
        before = self.tree()
        got = self.run_fix("os.mkdir('other/lib'); git('init', '-q', 'other/lib'); write('other/lib/x', 'x')")
        self.assertTrue(got.ok)
        self.assertEqual(got.undone, ['other/lib/.git', 'other/lib/x'])
        self.assertFalse((self.repo / 'other/lib').exists())
        self.assertEqual(self.tree(), before)

    def test_symbolic_links_are_undone_and_never_followed(self):
        away = self.root / 'away'
        away.mkdir()
        (away / 'd.py').write_text('mine')
        try:
            os.symlink(away, self.root / 'probe', target_is_directory=True)
        except OSError:
            self.skipTest('this system does not allow symbolic links')
        before = self.tree()
        got = self.run_fix(f"shutil.rmtree('other'); os.symlink({str(away)!r}, 'other', target_is_directory=True)\n"
                           f"os.symlink({str(away / 'd.py')!r}, 'src/link.py')")
        self.assertTrue(got.ok)
        self.assertIn('src/link.py', got.undone)
        self.assertEqual(self.tree(), before)
        self.assertEqual([p.name for p in away.iterdir()], ['d.py'])
        self.assertEqual((away / 'd.py').read_text(), 'mine')

    def test_extra_files_and_ref_of_a_conflict(self):
        self.git('add', '-A')
        tree = self.git('write-tree').strip()
        got = self.run_fix("write('other/c.py', 'formatted'); write('other/d.py', 'BAD')",
                           ref=tree, extra=['other/c.py'])
        self.assertEqual((got.changed, got.undone), (['other/c.py'], ['other/d.py']))
        self.assertEqual(self.read('other/new.py'), 'agent other\n')


class GitState(Case):
    def test_commit_index_and_settings_are_put_back(self):
        head, index = self.git('rev-parse', 'HEAD'), self.git('ls-files', '-s')
        config = (self.repo / '.git/config').read_bytes()
        got = self.run_fix("write('src/a.py', 'formatted'); git('config', 'core.fsmonitor', 'evil')\n"
                           "git('-c', 'core.fsmonitor=false', 'add', '-A')\n"
                           "git('-c', 'core.fsmonitor=false', 'commit', '-q', '-m', 'x')\n"
                           "write('.git/index.lock', '')")
        self.assertTrue(got.ok)
        self.assertEqual(self.git('rev-parse', 'HEAD'), head)
        self.assertEqual(self.git('ls-files', '-s'), index)
        self.assertEqual((self.repo / '.git/config').read_bytes(), config)
        self.assertEqual(got.changed, ['src/a.py'])
        self.assertEqual(got.undone, ['.git/HEAD', '.git/config'])
        self.assertEqual(self.read('other/c.py'), 'agent c\n')

    def test_refreshing_the_index_is_not_reported(self):
        got = self.run_fix("git('status', '--short')")
        self.assertEqual((got.ok, got.changed, got.undone), (True, [], []))

    def test_ignore_rules_outside_cannot_make_an_ignored_file_disappear(self):
        self.write('my.secret', 'keep')
        before = self.tree()
        got = self.run_fix("write('.gitignore', ''); write('src/a.py', 'formatted')")
        self.assertTrue(got.ok)
        self.assertEqual(got.undone, ['.gitignore'])
        self.assertEqual(self.tree(), {**before, 'src/a.py': b'formatted'})

    def test_ignore_rules_inside_that_show_ignored_files_are_a_failure(self):
        self.write('my.secret', 'keep')
        self.perimeter = Perimeter({}, ['src/*', '.gitignore'])
        before = self.tree()
        got = self.run_fix("write('.gitignore', '')")
        self.assertFalse(got.ok)
        self.assertIn('my.secret', got.results[0]['tail'])
        self.assertEqual(self.tree(), before)

    def test_ignore_rules_outside_cannot_hide_a_new_file(self):
        got = self.run_fix("write('.gitignore', '*'); write('other/hidden.py', 'BAD')")
        self.assertEqual(got.undone, ['.gitignore', 'other/hidden.py'])
        self.assertFalse((self.repo / 'other/hidden.py').exists())


class Failures(Case):
    WRECK = ("write('src/a.py', 'half'); write('src/b.py', 'half'); write('src/made.py', 'x')\n"
             "os.unlink('src/new.py'); write('other/c.py', 'BAD')\n")

    def assert_rolled_back(self, got, before):
        self.assertFalse(got.ok)
        self.assertEqual(got.changed, [])
        self.assertEqual(self.tree(), before)
        self.assert_no_copies()

    def test_a_failed_command_leaves_nothing_and_stops_the_list(self):
        before = self.tree()
        got = self.run_fix("write('src/b.py', 'done by the first')", self.WRECK + "print('bad syntax'); sys.exit(3)",
                           "write('src/never.py', '')")
        self.assert_rolled_back(got, before)
        self.assertEqual([r['exit'] for r in got.results], [0, 3])
        self.assertIn('bad syntax', got.results[1]['tail'])
        self.assertEqual(got.undone, ['other/c.py'])

    def test_time_limit(self):
        before, real = self.tree(), fc.run_process

        def expired(*args, **options):
            # As run_process answers when the time is over, without a real wait.
            result = real(*args, **options)
            result.timed_out = True
            return result
        with mock.patch.object(fc, 'run_process', expired):
            got = self.run_fix(self.WRECK)
        self.assert_rolled_back(got, before)
        self.assertEqual(got.results[0]['exit'], -1)
        self.assertIn('[timeout]', got.results[0]['tail'])

    def test_a_command_that_never_ends_is_stopped(self):
        before = self.tree()
        got = self.run_fix({'command': python('time.sleep(600)'), 'timeout_seconds': 0.5})
        self.assert_rolled_back(got, before)
        self.assertIn('[timeout]', got.results[0]['tail'])

    def test_time_limits_come_from_the_settings(self):
        seen = []

        def fake(command, cwd, log_dir, label, **options):
            seen.append(options['timeout'])
            raise fc.OrchestratorError('no')
        with mock.patch.object(fc, 'run_process', fake):
            self.run_fix({'command': ['x']})
            self.run_fix({'command': ['x'], 'timeout_seconds': 5})
        self.assertEqual(seen, [60, 5])

    def test_program_not_found(self):
        before = self.tree()
        got = self.run_fix("write('src/a.py', 'first')", ['no-such-formatter-m20'])
        self.assert_rolled_back(got, before)
        self.assertIn('no-such-formatter-m20', got.results[1]['tail'])

    def test_a_stop_during_the_command_still_puts_the_files_back(self):
        before, stop, real = self.tree(), threading.Event(), fc.run_process

        def stopped(*args, **options):
            result = real(*args, **options)
            stop.set()
            result.cancelled = True
            return result
        # The stop signal of the task is also the one of its git commands.
        with process_scope(self.root / 'processes', 'T1', stop), mock.patch.object(fc, 'run_process', stopped):
            got = self.run_fix(self.WRECK, cancel=stop)
        self.assertTrue(got.cancelled)
        self.assert_rolled_back(got, before)

    def test_an_unexpected_error_puts_the_files_back_and_is_not_hidden(self):
        before, real = self.tree(), fc.run_process

        def broken(*args, **options):
            real(*args, **options)
            raise fc.ProcessRegistryError('not ended')
        with mock.patch.object(fc, 'run_process', broken):
            with self.assertRaisesRegex(fc.ProcessRegistryError, 'not ended'):
                self.run_fix(self.WRECK)
        self.assertEqual(self.tree(), before)
        self.assert_no_copies()

    def test_copies_stay_if_the_files_cannot_be_put_back(self):
        with mock.patch.object(fc._Snapshot, 'restore', side_effect=PermissionError('in use')):
            with self.assertRaisesRegex(IntegrityError, 'in use'):
                self.run_fix(self.WRECK)
        [folder] = [p for p in self.logs.iterdir() if p.is_dir()]
        self.assertIn(b'agent c\n', [p.read_bytes() for p in folder.iterdir()])


if __name__ == '__main__':
    unittest.main()
