"""Real processes and files for the tests of engine updates, on Linux, macOS and Windows (U07, docs/V41-U07.md).

    class Update(NativeCase):
        def test_it(self):
            self.native.install_engine('1.0.0')
            self.native.select('1.0.0')
            parent = self.native.start_supervisor()
            self.native.wait_engine('1.0.0', parent)

Everything a test starts goes through ``NativeSandbox.popen`` and is ended by ``close``, whatever happened:

* each Python process loads GUARD before any other code. It registers there, so that it is found again even if it
  has its own session and its parent has ended; it cannot write outside the sandbox or open a connection;
* POSIX: a registered process holds a lock on its record, which the system releases only when it ends. What is
  left in a process group is found too, for example a program that is not Python;
* Windows: a Job Object holds the whole tree. The first process waits to be in it before it runs its own code;
* if the test program itself is killed, its processes notice it (POSIX) or the system ends them (Windows).

The waits look at real processes, so they use the monotonic clock: the limit only says when to give up.
"""
import atexit
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from helpers import ROOT
from orchestrator.core.procs import ABSENT, PRESENT, _defunct, group_live, process_lookup
from supervisor_runtime.local import Lock, locked, read, write

WINDOWS = os.name == 'nt'
SYSTEMS = ('Linux', 'macOS', 'Windows')
SYSTEM = ('Windows' if WINDOWS else 'macOS' if sys.platform == 'darwin'
          else 'Linux' if sys.platform.startswith('linux') else sys.platform)
# In a Windows virtual environment sys.executable is a launcher: it starts Python before it can be in the Job.
PYTHON = (getattr(sys, '_base_executable', None) or sys.executable) if WINDOWS else sys.executable
WAIT_SECONDS = 30
CLEANUP_SECONDS = 15
RUN_ENV, GATE_ENV = 'ORK_NATIVE_RUN', 'ORK_NATIVE_GATE'
# Taken from the real environment; anything else (keys, settings, folders of the user) is left out.
KEPT_ENV = ('PATH', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT', 'LANG', 'LC_ALL', 'LD_LIBRARY_PATH')


def only_on(*systems, reason):
    """Skip on the other systems, saying which one this is and why. It looks at the system and nothing else: an
    error during a test stays an error."""
    if not systems or any(s not in SYSTEMS for s in systems):
        raise ValueError('systems must be among ' + ', '.join(SYSTEMS))
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError('a skip needs a reason')
    return unittest.skipUnless(SYSTEM in systems, f'not on {SYSTEM} (only {", ".join(systems)}): {reason}')


def wait_until(condition, what, *, timeout=WAIT_SECONDS, process=None):
    """First true value of ``condition()``. AssertionError after ``timeout`` seconds, or at once if ``process``
    has ended without it. An exception of the condition is not hidden."""
    end = time.monotonic() + timeout
    while True:
        ended = process is not None and process.poll() is not None
        late = time.monotonic() >= end
        value = condition()     # after the two looks above: what became true just before them counts
        if value:
            return value
        if ended or late:
            why = f'the process ended with code {process.returncode}' if ended else f'not within {timeout} s'
            raise AssertionError(f'{what}: {why}{_tail(process)}')
        time.sleep(.02)


def _tail(process):
    try:
        text = Path(process.log).read_text(encoding='utf-8', errors='replace')
    except (AttributeError, OSError):
        return ''
    return '\n--- output ---\n' + text[-4000:] if text else ''


# Loaded by every Python process of the sandbox (sitecustomize), before its own code.
GUARD = r'''
import os
import sys


def begin():
    import threading
    import time
    import uuid
    run = os.environ['ORK_NATIVE_RUN']
    root = os.path.realpath(os.path.dirname(run))
    gate = os.environ.pop('ORK_NATIVE_GATE', '')
    owner = os.path.join(run, 'open')
    posix = os.name != 'nt'

    def abandoned():
        """The test has finished, or its program has ended: nobody holds the lock."""
        if not posix:
            return not os.path.exists(owner)
        try:
            fd = os.open(owner, os.O_RDONLY)
        except OSError:
            return True
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return True
        except OSError:
            return False
        finally:
            os.close(fd)

    name = os.path.join(run, '%d-%d-%s' % (os.getpid(), os.getpgrp() if posix else 0, gate or uuid.uuid4().hex))
    record = os.open(name + '.new', os.O_CREAT | os.O_RDWR)
    if posix:
        import fcntl
        fcntl.flock(record, fcntl.LOCK_EX)      # until this process ends: never closed
    else:
        os.close(record)
    os.rename(name + '.new', name + '.process')
    while not abandoned() and gate and not os.path.exists(os.path.join(run, gate + '.go')):
        time.sleep(.01)
    if abandoned():
        os._exit(87)

    def watch():
        while not abandoned():
            time.sleep(.2)
        os._exit(87)
    if posix:
        threading.Thread(target=watch, name='native-guard', daemon=True).start()

    def inside(path):
        if not isinstance(path, (str, bytes, os.PathLike)):
            return True                         # already open
        path = os.fsdecode(path)
        if path.lower() in (os.devnull, 'nul') or (posix and path.startswith('/dev/')):
            return True
        path = os.path.normcase(os.path.realpath(path))
        base = os.path.normcase(root)
        return path == base or path.startswith(base + os.sep)

    writes = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
    changes = {'os.mkdir': 1, 'os.remove': 1, 'os.rmdir': 1, 'os.rename': 2, 'os.link': 2, 'os.symlink': 2,
               'os.truncate': 1, 'os.chmod': 1, 'os.utime': 1}

    def hook(event, args):
        if event == 'open':
            paths = args[:1] if isinstance(args[2], int) and args[2] & writes else ()
        elif event in changes:
            paths = args[1:2] if event in ('os.link', 'os.symlink') else args[:changes[event]]
        elif event in ('socket.connect', 'socket.sendto', 'socket.getaddrinfo'):
            host = args[0] if event == 'socket.getaddrinfo' else args[1]
            host = host[0] if isinstance(host, tuple) else host
            if event != 'socket.getaddrinfo' and isinstance(args[1], (str, bytes)):
                return                          # a local socket, not the network
            if host not in (None, '', '127.0.0.1', '::1', 'localhost', b'127.0.0.1', b'::1', b'localhost'):
                raise PermissionError('native test: no network')
            return
        else:
            return
        for path in paths:
            if not inside(path):
                raise PermissionError('native test: outside the temporary folder: %r' % (path,))
    sys.addaudithook(hook)


if os.environ.get('ORK_NATIVE_RUN'):
    try:
        begin()
    except BaseException:
        import traceback
        traceback.print_exc()
        sys.stderr.flush()
        os._exit(88)                            # never run without the guard
'''

# A version of the engine that does no work: the start, stop and lock protocol is the one of the real engine
# (core/managed.py, cli.join_parent). ``--managed-token`` and ``--parent-token`` are both understood.
ENGINE = r'''
import json
import os
import sys
import time
from pathlib import Path

from orchestrator import MODE, __version__
from supervisor_runtime.local import Lock, read, write


def option(name):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else None


def look(path):
    try:
        return read(path, {})
    except (OSError, ValueError):               # Windows: being replaced
        return {}


def main():
    instance = Path(option('--instance'))
    token = option('--managed-token') or option('--parent-token')
    lock = Lock(instance / 'instance.lock')
    if not lock.acquire():
        print('another engine is running', flush=True)
        return 3
    if MODE == 'crash':
        print('this version does not start', flush=True)
        return 1
    active = token is None
    while True:
        manager = look(instance / 'manager' / 'state.json')
        phase = manager.get('phase')
        if token and manager.get('nonce') not in (None, token):
            return 0
        write(instance / 'state' / 'heartbeat.json',
              {'pid': os.getpid(), 'epoch': time.time(), 'managed_nonce': token, 'version': __version__})
        if not active and phase == 'ACTIVE':
            active = True
        if not active and MODE != 'never_ready':
            write(instance / 'manager' / 'ready.json',
                  {'nonce': token, 'pid': os.getpid(), 'version': __version__, 'epoch': time.time(),
                   'plan': look(instance / 'state' / 'service.json').get('plan'), 'state_schema': 1, 'ready': True})
        if phase in ('DRAIN', 'ABORT'):
            service = look(instance / 'state' / 'service.json')
            write(instance / 'state' / 'service.json', {**service, 'shutdown_reason': 'UPDATE_DRAIN'})
            return 0
        if active:
            write(instance / 'state' / 'working.json', {'pid': os.getpid(), 'version': __version__})
        time.sleep(.05)


sys.exit(main())
'''

# Keeps the version named by install/current.json running. The engine has its own session or process group, as
# with supervisor_runtime/manager.py: ending this process does not end it.
SUPERVISOR = r'''
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

from supervisor_runtime.local import Lock, read, write

install, instance = Path(sys.argv[1]), Path(sys.argv[2])
state = instance / 'manager' / 'state.json'


def look(path):
    try:
        return read(path, {})
    except (OSError, ValueError):
        return {}


def main():
    lock = Lock(instance / 'supervisor.lock')
    if not lock.acquire():
        print('another supervisor is running', flush=True)
        return 3
    flags = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {'start_new_session': True}
    while not (instance / 'manager' / 'close').exists():
        record = look(install / 'current.json')
        if not record:
            time.sleep(.05)
            continue
        token = uuid.uuid4().hex

        def tell(phase):
            write(state, {'schema': 1, 'desired': 'RUN', 'phase': phase, 'nonce': token, 'active': record})
        tell('PROBATION')
        engine = subprocess.Popen([sys.executable, '-B', '-m', 'orchestrator', '--instance', str(instance), 'start',
                                   '--managed-token', token], cwd=record['path'], **flags)
        phase = 'PROBATION'
        while engine.poll() is None:
            if phase == 'PROBATION' and look(instance / 'manager' / 'ready.json').get('nonce') == token:
                phase = 'ACTIVE'
                tell(phase)
            chosen = look(install / 'current.json') or record
            if phase != 'DRAIN' and (chosen != record or (instance / 'manager' / 'close').exists()):
                phase = 'DRAIN'
                tell(phase)
            time.sleep(.05)
        print('engine', record['tag'], 'ended with code', engine.returncode, flush=True)
        if phase != 'DRAIN':
            return 1
    return 0


sys.exit(main())
'''


class NativeSandbox:
    """A temporary folder with the home, the installation and one project, and the processes started in it."""

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='ork native è ')    # a space and a letter that is not ASCII
        self.closed = False
        self.roots = []         # Popen objects
        self.jobs = []          # Windows
        self.owner = None
        try:
            self._create()
        except BaseException:
            self.close()
            raise
        atexit.register(self.close)     # unittest runs no cleanup after Ctrl+C

    def _create(self):
        self.root = Path(self.tmp.name).resolve()
        self.home, self.install, self.instance = (self.root / n for n in ('home', 'install', 'instance'))
        self.engines = self.install / 'engines'
        self.run, self.logs, guard, temp = (self.root / n for n in ('run', 'logs', 'guard', 'temp'))
        for folder in (self.home, self.engines, self.instance, self.run, self.logs, guard, temp):
            folder.mkdir(parents=True)
        (guard / 'sitecustomize.py').write_text(GUARD, encoding='utf-8')
        self._library(self.install)
        (self.install / 'supervisor.py').write_text(SUPERVISOR, encoding='utf-8')
        self.guard = str(guard)
        self.env = {k: os.environ[k] for k in KEPT_ENV if k in os.environ}
        self.env.update({k: str(self.home) for k in ('HOME', 'USERPROFILE')})
        self.env.update({k: str(temp) for k in ('TMPDIR', 'TEMP', 'TMP')})
        for name, folder in (('APPDATA', 'AppData/Roaming'), ('LOCALAPPDATA', 'AppData/Local'),
                             ('XDG_CONFIG_HOME', '.config'), ('XDG_DATA_HOME', '.local/share'),
                             ('XDG_STATE_HOME', '.local/state'), ('XDG_CACHE_HOME', '.cache'),
                             ('ORCH_KEY_DIR', '.orchestrator/keys')):
            self.env[name] = str(self.home / folder)
        self.env.update(GIT_CONFIG_NOSYSTEM='1', PYTHONNOUSERSITE='1', PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1')
        self.owner = Lock(self.run / 'open')
        if not self.owner.acquire():
            raise RuntimeError('the lock of a new folder is already held')

    @staticmethod
    def _library(folder):
        """The real files and locks of the supervisor, for the stand-ins."""
        (folder / 'supervisor_runtime').mkdir()
        (folder / 'supervisor_runtime' / '__init__.py').write_text('', encoding='utf-8')
        shutil.copyfile(ROOT / 'supervisor_runtime' / 'local.py', folder / 'supervisor_runtime' / 'local.py')

    # -- processes
    def popen(self, command, *, cwd=None, env=None, **options):
        """subprocess.Popen for a Python command, inside the sandbox. It can be given as ``spawn`` to the real
        supervisors. The output goes to the file ``.log`` of the result, unless ``stdout`` is given.

        Of ``env`` only what differs from the environment of the tests is used."""
        if self.closed:
            raise RuntimeError('the sandbox is closed')
        command = [str(x) for x in command]
        if command[0] not in (PYTHON, sys.executable):
            raise ValueError('only Python can be started here; a program started by it is ended all the same')
        command[0] = PYTHON
        gate = uuid.uuid4().hex
        extra = {k: v for k, v in (env or {}).items() if os.environ.get(k) != v}
        paths = [self.guard] + ([extra['PYTHONPATH']] if extra.get('PYTHONPATH') else [])
        env = {**self.env, **extra, 'PYTHONPATH': os.pathsep.join(paths), RUN_ENV: str(self.run), GATE_ENV: gate}
        if WINDOWS:
            options['creationflags'] = options.get('creationflags', 0) | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            options['start_new_session'] = True
        options.setdefault('stdin', subprocess.DEVNULL)
        log = self.logs / f'{len(self.roots) + 1}.log'
        job = self._job()
        with log.open('wb') as out:
            if 'stdout' not in options:
                options['stdout'] = out
                options.setdefault('stderr', subprocess.STDOUT)
            process = subprocess.Popen(command, cwd=str(cwd or self.root), env=env, **options)
        self.roots.append(process)
        process.log = log
        try:
            if job:
                job.assign(process)
            wait_until(lambda: any(self.run.glob(f'{process.pid}-*-{gate}.process')),
                       'the process did not load the guard of the sandbox', process=process)
        except BaseException:
            process.kill()      # it has run none of its own code
            process.wait()
            raise
        (self.run / f'{gate}.go').touch()
        return process

    def _job(self):
        if not WINDOWS:
            return None
        from orchestrator.core.windows_job import WindowsJob
        job = WindowsJob.create(None)
        self.jobs.append(job)
        return job

    def _records(self):
        """(pid, group, alive) of the Python processes seen until now. POSIX."""
        found = []
        for path in self.run.glob('*.process'):
            pid, group, _ = path.name.split('-', 2)
            found.append((int(pid), int(group), locked(path)))
        return found

    def leftovers(self):
        """What is still running, as text; empty only if the system confirms that nothing is. It ends nothing."""
        for process in self.roots:
            process.poll()
        if WINDOWS:
            left = [f'job with {n} processes' for n in (job.active() for job in self.jobs) if n]
            return left + [f'process {p.pid}' for p in self.roots if p.returncode is None]
        records = self._records()
        left = [f'process {pid}' for pid, _, alive in records if alive]
        return left + [f'process group {g}' for g, _ in self._groups(records) if group_live(g) is not False]

    def _groups(self, records):
        """(group, sure) of the groups created here that can still have members. The number of a group is not used
        again while it has members: if its first process is another one now, our group is empty. An ended one that
        its parent has not collected is still ours. sure is False if the system does not say which case it is."""
        alive = {pid for pid, _, held in records if held} | {p.pid for p in self.roots if p.returncode is None}
        leaders = {p.pid for p in self.roots} | {pid for pid, group, _ in records if pid == group}
        found = []
        for group in sorted(leaders):
            state = ABSENT if group in alive else process_lookup(group)[0]
            if state != PRESENT or _defunct(group):
                found.append((group, state in (ABSENT, PRESENT)))
        return found

    def _end_all(self):
        if WINDOWS:
            for job in self.jobs:
                job.drain(CLEANUP_SECONDS)
            for process in self.roots:
                try:
                    process.kill()      # if it was never in its job
                except OSError:
                    pass                # it is ending; if not, leftovers() says so
            return
        records = self._records()
        for group, sure in self._groups(records):
            if sure and group_live(group) is True:
                self._signal(os.killpg, group)
        for pid, _, alive in records:
            if alive:
                self._signal(os.kill, pid)

    @staticmethod
    def _signal(send, number):
        try:
            send(number, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass        # ended meanwhile (macOS answers EPERM for a zombie); if not, leftovers() says so

    def close(self):
        """End every process, then remove the folder. AssertionError if a process is still there."""
        if self.closed:
            return
        self.closed = True
        try:
            if self.owner is not None:
                self.owner.release()    # from now on no process of the sandbox starts
                (self.run / 'open').unlink(missing_ok=True)
                self._end_processes()
        finally:
            try:
                for job in self.jobs:
                    job.close()         # Windows ends what is still in it
            finally:
                self._remove()
                atexit.unregister(self.close)

    def _end_processes(self):
        end = time.monotonic() + CLEANUP_SECONDS
        while True:
            self._end_all()
            left = self.leftovers()
            if not left:
                return
            if time.monotonic() >= end:
                raise AssertionError('processes left by the test: ' + ', '.join(left))
            time.sleep(.02)

    def _remove(self):
        end = time.monotonic() + CLEANUP_SECONDS
        while True:
            try:
                return self.tmp.cleanup()
            except OSError:     # Windows: a file is free a moment after the end of its process
                if time.monotonic() >= end:
                    raise
                time.sleep(.05)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    # -- stand-ins
    def install_engine(self, version, mode='work'):
        """Create a version of the stand-in engine; its record has the format of supervisor_runtime.

        mode: ``work``; ``crash``, ends at once with code 1; ``never_ready``, runs but never says it is ready."""
        if mode not in ('work', 'crash', 'never_ready'):
            raise ValueError('unknown mode: ' + str(mode))
        folder = self.engines / version
        (folder / 'orchestrator').mkdir(parents=True)
        self._library(folder)
        (folder / 'orchestrator' / '__init__.py').write_text(f'__version__ = {version!r}\nMODE = {mode!r}\n',
                                                             encoding='utf-8')
        (folder / 'orchestrator' / '__main__.py').write_text(ENGINE, encoding='utf-8')
        return self.record(version)

    def record(self, version):
        return {'tag': 'engine/' + version, 'sha': uuid.uuid5(uuid.NAMESPACE_URL, version).hex + '0' * 8,
                'path': str(self.engines / version)}

    def select(self, version):
        """The version that the stand-in supervisor has to run, from now on."""
        write(self.install / 'current.json', self.record(version))

    def start_engine(self, version):
        """The engine alone. It works at once and ends when ``ask_engine_to_stop`` is called."""
        return self.popen([PYTHON, '-B', '-m', 'orchestrator', '--instance', self.instance, 'start'],
                          cwd=self.engines / version)

    def ask_engine_to_stop(self):
        write(self.instance / 'manager' / 'state.json', {'schema': 1, 'phase': 'DRAIN'})

    def start_supervisor(self):
        return self.popen([PYTHON, '-B', self.install / 'supervisor.py', self.install, self.instance],
                          cwd=self.install)

    def ask_supervisor_to_stop(self):
        (self.instance / 'manager').mkdir(exist_ok=True)
        (self.instance / 'manager' / 'close').touch()

    def look(self, *parts):
        """A JSON file of the project; {} if it is missing or being replaced."""
        try:
            return read(self.instance.joinpath(*parts), {})
        except (OSError, ValueError):
            return {}

    def wait_engine(self, version, process=None):
        """Wait until this version works; its pid."""
        def working():
            seen = self.look('state', 'working.json')
            return seen.get('version') == version and seen['pid']
        return wait_until(working, f'engine {version} at work', process=process)


class NativeCase(unittest.TestCase):
    """``self.native``: a new NativeSandbox for each test, closed also when the test or its setUp fails."""

    def setUp(self):
        super().setUp()
        self.native = NativeSandbox()
        self.addCleanup(self.native.close)
