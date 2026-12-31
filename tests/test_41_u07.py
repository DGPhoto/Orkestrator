"""U07: the helpers for native tests start real processes, keep them in a temporary folder and end them all."""
import json
import os
import socket
import sys
import unittest
from pathlib import Path
from unittest import mock

from helpers import REAL_HOME, ROOT
from native_support import PYTHON, SYSTEM, SYSTEMS, WINDOWS, NativeCase, NativeSandbox, only_on, wait_until
from orchestrator.core.procs import group_live
from supervisor_runtime.local import locked, pid_exists
from supervisor_runtime.manager import Manager

# Starts a program that does not load the guard (-I -S), as any program that is not Python, and goes on.
WITH_FOREIGN_CHILD = '''
import subprocess, sys, time
child = subprocess.Popen([sys.executable, '-I', '-S', '-c', 'import time; time.sleep(600)'])
print(child.pid, flush=True)
time.sleep(600)
'''

# Its child has its own group, starts such a program and ends; nobody collects it.
WITH_UNCOLLECTED_CHILD = '''
import subprocess, sys, time
code = """
import os, subprocess, sys
child = subprocess.Popen([sys.executable, '-I', '-S', '-c', 'import time; time.sleep(600)'])
print(child.pid, os.getpid(), flush=True)
os._exit(0)
"""
child = subprocess.Popen([sys.executable, '-c', code], start_new_session=True)
time.sleep(600)
'''

# A test program that ends without any cleanup.
SUDDEN_END = '''
import os, sys
sys.path[:0] = sys.argv[1:]
from native_support import NativeSandbox
native = NativeSandbox()
native.install_engine('1.0.0')
native.select('1.0.0')
parent = native.start_supervisor()
print(native.wait_engine('1.0.0', parent), parent.pid, flush=True)
os._exit(9)
'''

FOLDERS = '''
import json, os, pathlib, tempfile
names = ('APPDATA', 'LOCALAPPDATA', 'XDG_CONFIG_HOME', 'ORCH_KEY_DIR')
print(json.dumps([str(pathlib.Path.home()), tempfile.gettempdir(), os.getcwd()] + [os.environ[n] for n in names]))
'''

WRITE_OUTSIDE = '''
import json, os, subprocess, sys
target, refused = sys.argv[1], []
open('inside', 'w').close()
for name, do in (('open', lambda: open(target, 'w')), ('mkdir', lambda: os.mkdir(target)),
                 ('rename', lambda: os.rename('inside', target)), ('remove', lambda: os.remove(target))):
    try:
        do()
    except PermissionError as ex:
        refused.append([name, 'outside the temporary folder' in str(ex)])
child = subprocess.run([sys.executable, '-c', 'import sys; open(sys.argv[1], "w")', target], capture_output=True)
refused.append(['child', b'outside the temporary folder' in child.stderr])
print(json.dumps(refused))
'''

# 192.0.2.1 is reserved for documentation: nothing answers there, even without the guard.
CONNECT = '''
import json, socket, sys
socket.create_connection(('127.0.0.1', int(sys.argv[1])), 10).close()
refused = []
for do in (lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).connect(('192.0.2.1', 9)),
           lambda: socket.getaddrinfo('example.invalid', 80)):
    try:
        do()
    except PermissionError as ex:
        refused.append(str(ex))
print(json.dumps(refused))
'''


def ended(pid):
    """True if process ``pid``, which leads its own group (POSIX), and all its group have ended."""
    return not pid_exists(pid) if WINDOWS else group_live(pid) is False


def output(process):
    return process.log.read_text(encoding='utf-8')


def first_number(process):
    return int(wait_until(lambda: output(process).endswith('\n') and output(process), 'a number in the output',
                          process=process).split()[0])


def outcome(body):
    """Run ``body`` as the only test of a NativeCase; (result, sandbox)."""
    seen = []

    class Inner(NativeCase):
        def runTest(self):
            seen.append(self.native)
            body(self.native)
    result = unittest.TestResult()
    Inner().run(result)
    return result, seen[0]


class Cleanup(unittest.TestCase):
    def check_nothing_left(self, native, *pids):
        self.assertTrue(all(p.returncode is not None for p in native.roots))
        for pid in pids:
            if not WINDOWS or pid not in [p.pid for p in native.roots]:     # Popen keeps the number in use there
                wait_until(lambda: ended(pid), f'end of process {pid}')
        self.assertFalse(native.root.exists())

    def test_a_process_that_ends_by_itself(self):
        def body(native):
            process = native.popen([PYTHON, '-c', 'print("done")'])
            self.assertEqual(process.wait(30), 0)
            self.assertEqual(output(process).strip(), 'done')
            self.assertEqual(native.leftovers(), [])
        result, native = outcome(body)
        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
        self.check_nothing_left(native)

    def test_after_a_failure_or_an_error_the_whole_tree_is_ended(self):
        for error, where in ((AssertionError, 'failures'), (RuntimeError, 'errors')):
            with self.subTest(error=error.__name__):
                pids = []

                def body(native):
                    native.install_engine('1.0.0')
                    native.select('1.0.0')
                    parent = native.start_supervisor()
                    pids.extend([parent.pid, native.wait_engine('1.0.0', parent)])
                    self.assertTrue(native.leftovers())
                    raise error('on purpose')
                result, native = outcome(body)
                self.assertEqual((len(result.failures) + len(result.errors), result.skipped), (1, []))
                self.assertIn('on purpose', getattr(result, where)[0][1])
                self.assertEqual(len(set(pids)), 2)
                self.check_nothing_left(native, *pids)

    def test_an_engine_whose_supervisor_was_killed(self):
        with NativeSandbox() as native:
            native.install_engine('1.0.0')
            native.select('1.0.0')
            parent = native.start_supervisor()
            engine = native.wait_engine('1.0.0', parent)
            parent.kill()
            parent.wait(30)
            self.assertFalse(ended(engine))
            self.assertTrue(native.leftovers())
        self.check_nothing_left(native, engine)

    def test_a_program_that_is_not_python_whose_parent_has_ended(self):
        with NativeSandbox() as native:
            process = native.popen([PYTHON, '-c', WITH_FOREIGN_CHILD])
            child = first_number(process)
            process.kill()
            process.wait(30)
            self.assertTrue(pid_exists(child))
            self.assertTrue(native.leftovers())
        self.check_nothing_left(native, child if WINDOWS else process.pid)

    def test_a_group_whose_first_process_was_not_collected(self):
        with NativeSandbox() as native:
            process = native.popen([PYTHON, '-c', WITH_UNCOLLECTED_CHILD])
            first_number(process)
            child, group = map(int, output(process).split())
            self.assertTrue(pid_exists(child))
        self.check_nothing_left(native, child if WINDOWS else group)

    def test_when_the_test_program_itself_ends_suddenly(self):
        with NativeSandbox() as native:
            runner = native.popen([PYTHON, '-B', '-c', SUDDEN_END, ROOT / 'tests', ROOT])
            self.assertEqual(runner.wait(60), 9, output(runner))
            pids = [int(x) for x in output(runner).split()]
            self.assertEqual(len(pids), 2)
            for pid in pids:        # before this sandbox is closed
                wait_until(lambda: ended(pid), f'end of process {pid}')
        self.check_nothing_left(native)

    def test_a_failed_setup_and_a_second_close(self):
        kept, result = [], unittest.TestResult()

        class Inner(NativeCase):
            def setUp(self):
                super().setUp()
                kept.append(self.native)
                self.native.popen([PYTHON, '-c', 'import time; time.sleep(600)'])
                raise OSError('on purpose')

            def runTest(self):
                raise AssertionError('not reached')
        Inner().run(result)
        self.assertEqual((len(result.errors), result.failures), (1, []))
        self.check_nothing_left(kept[0], kept[0].roots[0].pid)
        kept[0].close()
        with self.assertRaises(RuntimeError):
            kept[0].popen([PYTHON, '-c', ''])

    def test_a_process_that_cannot_be_ended_is_an_error(self):
        native = NativeSandbox()
        native.leftovers = lambda: ['process 1']
        with mock.patch('native_support.CLEANUP_SECONDS', 0), \
                self.assertRaisesRegex(AssertionError, 'left by the test: process 1'):
            native.close()
        self.assertFalse(native.root.exists())


class Isolation(NativeCase):
    def ask(self, code, *args):
        process = self.native.popen([PYTHON, '-c', code, *args])
        self.assertEqual(process.wait(30), 0, output(process))
        return json.loads(output(process))

    def test_the_folders_of_a_process_are_in_the_sandbox(self):
        for folder in self.ask(FOLDERS):
            self.assertTrue(Path(folder).resolve().is_relative_to(self.native.root), folder)
        self.assertFalse(self.native.root.is_relative_to(ROOT))

    def test_settings_of_the_user_are_not_passed_on(self):
        with mock.patch.dict(os.environ, {'U07_SECRET': 'x', 'HOME': str(REAL_HOME)}):
            seen = self.ask('import json, os; print(json.dumps(dict(os.environ)))')
        self.assertNotIn('U07_SECRET', seen)
        self.assertEqual(seen['HOME'], str(self.native.home))

    def test_nothing_is_written_outside(self):
        with NativeSandbox() as other:
            target = other.root / 'x'
            self.assertEqual(self.ask(WRITE_OUTSIDE, target),
                             [[name, True] for name in ('open', 'mkdir', 'rename', 'remove', 'child')])
            self.assertFalse(target.exists())

    def test_no_connection_leaves_the_computer(self):
        with socket.socket() as server:
            server.bind(('127.0.0.1', 0))
            server.listen()
            self.assertEqual(self.ask(CONNECT, server.getsockname()[1]), ['native test: no network'] * 2)

    def test_only_a_process_with_the_guard_is_started(self):
        with self.assertRaises(ValueError):
            self.native.popen(['git', '--version'])
        with self.assertRaisesRegex(AssertionError, 'did not load the guard'):
            self.native.popen([PYTHON, '-I', '-c', 'pass'])     # -I ignores the environment
        self.assertEqual(self.native.leftovers(), [])


class Waits(NativeCase):
    def test_a_wait_has_a_limit_and_says_what_was_missing(self):
        with self.assertRaisesRegex(AssertionError, 'the moon: not within 0 s'):
            wait_until(lambda: None, 'the moon', timeout=0)
        self.assertEqual(wait_until(lambda: 7, 'a value', timeout=0), 7)

    def test_a_wait_ends_with_its_process_and_shows_the_output(self):
        process = self.native.popen([PYTHON, '-c', 'import sys; print("no disk"); sys.exit(4)'])
        with self.assertRaisesRegex(AssertionError, r'(?s)ready: the process ended with code 4.*no disk'):
            wait_until(lambda: False, 'ready', process=process)

    def test_an_error_in_the_condition_is_not_hidden(self):
        with self.assertRaises(ZeroDivisionError):
            wait_until(lambda: 1 / 0, 'a value')


class Skips(unittest.TestCase):
    def run_on(self, *systems):
        class Inner(unittest.TestCase):
            @only_on(*systems, reason='needs its files')
            def runTest(self):
                raise OSError('on purpose')
        result = unittest.TestResult()
        Inner().run(result)
        return result

    def test_a_skip_states_the_system_and_the_reason(self):
        others = [s for s in SYSTEMS if s != SYSTEM]
        result = self.run_on(*others)
        self.assertEqual([text for _, text in result.skipped],
                         [f'not on {SYSTEM} (only {", ".join(others)}): needs its files'])

    def test_a_failure_on_the_right_system_is_not_a_skip(self):
        result = self.run_on(SYSTEM)
        self.assertEqual((len(result.errors), result.skipped), (1, []))

    def test_a_skip_without_reason_or_with_an_unknown_system_is_refused(self):
        for systems, reason in (((SYSTEM,), ' '), ((), 'x'), (('Win',), 'x')):
            with self.subTest(systems=systems), self.assertRaises(ValueError):
                only_on(*systems, reason=reason)


class StandIns(NativeCase):
    def test_an_engine_alone_holds_the_lock_and_ends_when_asked(self):
        self.native.install_engine('1.0.0')
        engine = self.native.start_engine('1.0.0')
        self.assertEqual(self.native.wait_engine('1.0.0', engine), engine.pid)
        self.assertTrue(locked(self.native.instance / 'instance.lock'))
        self.assertEqual(self.native.start_engine('1.0.0').wait(30), 3)
        self.native.ask_engine_to_stop()
        self.assertEqual(engine.wait(30), 0, output(engine))
        self.assertFalse(locked(self.native.instance / 'instance.lock'))

    def test_the_supervisor_changes_version_and_ends(self):
        for version in ('1.0.0', '1.1.0'):
            self.native.install_engine(version)
        self.native.select('1.0.0')
        parent = self.native.start_supervisor()
        first = self.native.wait_engine('1.0.0', parent)
        self.native.select('1.1.0')
        second = self.native.wait_engine('1.1.0', parent)
        self.assertNotEqual(first, second)
        self.native.ask_supervisor_to_stop()
        self.assertEqual(parent.wait(30), 0, output(parent))
        self.assertEqual(self.native.leftovers(), [])

    def test_a_version_that_crashes_ends_the_supervisor_with_an_error(self):
        self.native.install_engine('1.0.0', mode='crash')
        self.native.select('1.0.0')
        parent = self.native.start_supervisor()
        self.assertEqual(parent.wait(30), 1, output(parent))
        self.assertIn('this version does not start', output(parent))

    def test_the_real_manager_updates_the_stand_in_engine(self):
        """The stand-in speaks the protocol of the product: the real parent in manager.py accepts it."""
        native = self.native

        class Channel:
            engines = native.engines
        manager = Manager(native.instance, Channel, sys.executable, spawn=native.popen, async_poll=False)

        def reach(version):
            def step():
                manager.step(poll=False)
                return manager.s['phase'] == 'ACTIVE' and manager.s['active']['tag'] == 'engine/' + version
            wait_until(step, version + ' active')
            return native.wait_engine(version, manager.proc)
        with mock.patch('builtins.print'):      # the events of the manager
            manager.s['available'] = native.install_engine('1.0.0')
            manager.start_session(explicit_run=True)
            first = reach('1.0.0')
            manager.s['available'] = native.install_engine('1.1.0')
            self.assertNotEqual(first, reach('1.1.0'))
            self.assertEqual(manager.s['last_engine']['tag'], 'engine/1.0.0')
            # This one never says that it is ready: it is not activated, and the cleanup of the test ends it.
            manager.s['available'] = native.install_engine('1.2.0', mode='never_ready')
            wait_until(lambda: manager.step(poll=False) or manager.s['phase'] == 'PROBATION', '1.2.0 on trial')
            wait_until(lambda: native.look('state', 'heartbeat.json').get('version') == '1.2.0', '1.2.0 running')
            manager.step(poll=False)
        self.assertEqual((manager.s['phase'], manager.s['active']['tag']), ('PROBATION', 'engine/1.1.0'))


class Native(NativeCase):
    """What only some systems have: on the others the report shows a skip with its reason."""

    @only_on('Windows', reason='Job Objects exist only there')
    def test_the_job_holds_the_tree(self):
        process = self.native.popen([PYTHON, '-c', WITH_FOREIGN_CHILD])
        first_number(process)
        self.assertGreaterEqual(self.native.jobs[0].active(), 2)

    @only_on('Linux', 'macOS', reason='sessions are POSIX')
    def test_the_engine_has_its_own_session(self):
        self.native.install_engine('1.0.0')
        self.native.select('1.0.0')
        parent = self.native.start_supervisor()
        engine = self.native.wait_engine('1.0.0', parent)
        self.assertEqual((os.getsid(engine), os.getsid(parent.pid)), (engine, parent.pid))


if __name__ == '__main__':
    unittest.main()
