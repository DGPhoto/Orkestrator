"""U05. An engine version is installed completely or not at all. Only temporary folders; no network."""
import errno
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from supervisor_runtime import atomic_install
from supervisor_runtime.atomic_install import (MANIFEST, OWNER, OWNER_FILE, POINTER_TEMP, AtomicInstaller,
                                               InstallError, file_digests)
from supervisor_runtime.local import Lock
from supervisor_runtime.updates import (LOCK_FILE, POINTER_FILE, SWITCH_LOCK, engine_directory, read_pointer)

REPO = Path(__file__).resolve().parent.parent
OLD = {'tag': 'engine/4.0.0', 'sha': 'a' * 40}
NEW = {'tag': 'engine/4.1.0', 'sha': 'b' * 40}
# Everything that changes the disk, or reads what is verified, goes through one of these.
CALLS = ('open', 'mkdir', 'fsync', 'rename', 'replace', 'unlink', 'rmdir', 'scandir')

# Ends suddenly, like a power cut, just before the call number argv[4].
KILLED = '''
import json, os, sys
sys.path.insert(0, sys.argv[1])
from supervisor_runtime.atomic_install import AtomicInstaller
root, source, stop = sys.argv[2], sys.argv[3], int(sys.argv[4])
request = json.loads(sys.argv[5])
count = 0
def wrap(real):
    def call(*args, **kw):
        global count
        count += 1
        if count == stop:
            os._exit(9)
        return real(*args, **kw)
    return call
for name in sys.argv[6].split(','):
    setattr(os, name, wrap(getattr(os, name)))
AtomicInstaller(root).install(request['record'], source, request['files'])
'''


def write_engine(folder, version):
    for name, text in {'orchestrator/__init__.py': 'VERSION = %r\n' % version,
                       'orchestrator/core/run.py': '# run %s\n' % version,
                       'launchers/ork': '#!/bin/sh\n'}.items():
        path = Path(folder) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())


def snapshot(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes() if p.is_file() else None
            for p in sorted(Path(folder).rglob('*'))}


class Fault:
    """Fails from the call number ``at`` on, for that function and that file."""

    def __init__(self, at, error):
        self.at, self.error = at, error
        self.count = 0
        self.key = None
        self.harmless = self.committed = self.after_commit = False
        self.stack = ExitStack()

    def __enter__(self):
        for name in CALLS:
            self.stack.enter_context(patch.object(os, name, self.wrap(name, getattr(os, name))))
        return self

    def __exit__(self, *exc):
        return self.stack.__exit__(*exc)

    def wrap(self, name, real):
        def call(*args, **kw):
            self.count += 1
            key = (name, str(args[0]))
            if self.count == self.at:
                self.key, self.after_commit = key, self.committed
                self.harmless = name == 'mkdir' and os.path.isdir(args[0])  # it is there already
                frame = sys._getframe()
                while frame:
                    self.harmless |= frame.f_code.co_name in ('_remove', '_owned', '_forget')
                    frame = frame.f_back
            if key == self.key:
                raise OSError(self.error, os.strerror(self.error), str(args[0]))
            result = real(*args, **kw)
            self.committed |= name == 'replace' and Path(args[1]).name == POINTER_FILE
            return result
        return call


class Base(unittest.TestCase):
    def setUp(self):
        # Waiting for the disk hundreds of times proves nothing here. The real call is used by the first test
        # and by the processes that end suddenly.
        self.quick = patch.object(os, 'fsync', os.fstat)
        self.quick.start()
        self.addCleanup(patch.stopall)
        self.make()

    def make(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.root = self.tmp / 'runtime with spaces è'
        self.sources = {}
        for record in (OLD, NEW):
            self.sources[record['tag']] = self.tmp / record['tag'].split('/')[1]
            write_engine(self.sources[record['tag']], record['tag'])
        self.files = {tag: file_digests(folder) for tag, folder in self.sources.items()}
        self.sleeps = []
        self.installer = AtomicInstaller(self.root, wait=0, sleep=self.sleeps.append)
        self.old = self.install(OLD)
        self.before = snapshot(self.old['path'])
        self.pointer = (self.root / POINTER_FILE).read_bytes()

    def install(self, record):
        return self.installer.install(record, self.sources[record['tag']], self.files[record['tag']])

    def leftovers(self):
        return [p for p in (self.root / 'engines').iterdir() if p.name.startswith('.')]

    def assert_old(self):
        self.assertEqual((self.root / POINTER_FILE).read_bytes(), self.pointer)
        self.assertEqual(snapshot(self.old['path']), self.before)
        self.assertEqual(engine_directory(self.root, 'base'), Path(self.old['path']))

    def assert_new(self):
        path = Path(read_pointer(self.root)['path'])
        self.assertEqual(path.name, '4.1.0-' + NEW['sha'])
        found = snapshot(path)
        self.assertIsNotNone(found.pop(MANIFEST))
        self.assertEqual(found, snapshot(self.sources[NEW['tag']]))
        self.assertEqual(snapshot(self.old['path']), self.before)

    def refused(self, reason, action, *args, **kw):
        with self.assertRaises(InstallError) as caught:
            action(*args, **kw)
        self.assertEqual(caught.exception.reason, reason)
        return caught.exception


class Installation(Base):
    def test_a_new_version_is_selected_and_the_old_one_stays(self):
        self.quick.stop()
        ready = self.install(NEW)
        self.assert_new()
        self.assertEqual(engine_directory(self.root, 'base'), Path(ready['path']))
        self.assertEqual(self.leftovers(), [])
        if os.name != 'nt':
            (self.sources[OLD['tag']] / 'launchers/ork').chmod(0o755)
            atomic_install._copy(self.sources[OLD['tag']], self.tmp / 'copy')
            self.assertTrue((self.tmp / 'copy/launchers/ork').stat().st_mode & 0o100)

    def test_prepare_alone_selects_nothing(self):
        self.installer.prepare(NEW, self.sources[NEW['tag']], self.files[NEW['tag']])
        self.assert_old()

    def test_going_back_is_the_same_single_replacement(self):
        new = self.install(NEW)
        for record in (self.old, new, self.old):
            with patch.object(os, 'replace', wraps=os.replace) as replace:
                self.installer.select(record)
            replace.assert_called_once_with(self.root / POINTER_TEMP, self.root / POINTER_FILE)
            self.assertEqual(read_pointer(self.root)['path'], record['path'])
        self.assert_old()

    def test_going_back_fails_as_a_whole(self):
        self.install(NEW)
        with patch.object(os, 'replace', side_effect=PermissionError(errno.EACCES, 'in use')):
            self.refused('permission', self.installer.select, self.old)
        self.assert_new()
        self.assertFalse((self.root / POINTER_TEMP).exists())

    def test_going_back_to_the_base_installation(self):
        with patch.object(os, 'unlink', side_effect=PermissionError(errno.EACCES, 'in use')):
            self.refused('permission', self.installer.select, None)
        self.assert_old()
        for _ in range(2):
            self.installer.select(None)
            self.assertIsNone(read_pointer(self.root))

    def test_a_version_unpacked_by_the_previous_release_can_be_selected(self):
        record = {'tag': 'engine/3.9.0', 'sha': 'c' * 40}
        folder = self.root / 'engines' / ('3.9.0-' + record['sha'])
        write_engine(folder, '3.9.0')
        self.installer.select({**record, 'path': str(folder)})
        self.assertEqual(engine_directory(self.root, 'base'), folder)
        (folder / 'orchestrator/__init__.py').unlink()
        self.refused('invalid', self.installer.select, {**record, 'path': str(folder)})


class Failures(Base):
    def every_step(self, error, reason):
        at, refused = 0, 0
        while True:
            at += 1
            self.make()
            failure = None
            with Fault(at, error) as fault:
                try:
                    self.install(NEW)
                except InstallError as ex:
                    failure = ex
            if fault.key is None:
                break
            with self.subTest(call=fault.key):
                if failure:
                    refused += 1
                    self.assertEqual(failure.reason, reason)
                    self.assertFalse(fault.after_commit)
                    self.assert_old()
                else:  # only what cannot damage the installation may be passed over
                    self.assertTrue(fault.harmless or fault.after_commit)
                    self.assert_new()
                self.install(NEW)  # nothing left behind prevents another try
                self.assert_new()
        self.assertGreater(refused, 20)

    def test_full_disk_at_every_step(self):
        self.every_step(errno.ENOSPC, 'disk')

    def test_denied_access_or_locked_file_at_every_step(self):
        self.every_step(errno.EACCES, 'permission')

    def test_sudden_end_at_every_step(self):
        request = json.dumps({'record': NEW, 'files': self.files[NEW['tag']]})
        at, old, new, ended = 0, 0, 0, False
        while not ended:
            batch = []
            for _ in range(4):  # each process has folders of its own
                at += 1
                self.make()
                process = subprocess.Popen([sys.executable, '-B', '-c', KILLED, str(REPO), str(self.root),
                                            str(self.sources[NEW['tag']]), str(at), request, ','.join(CALLS)],
                                           cwd=self.tmp, stdin=subprocess.DEVNULL)
                self.addCleanup(process.wait)
                batch.append((at, process, self.root, self.sources, self.installer, self.old, self.before,
                              self.pointer))
            for (call, process, self.root, self.sources, self.installer, self.old, self.before,
                 self.pointer) in batch:
                code = process.wait()
                if code == 0:  # there is no such call: the installation came to its end
                    ended = True
                    continue
                self.assertEqual(code, 9)
                with self.subTest(call=call):
                    if (self.root / POINTER_FILE).read_bytes() == self.pointer:
                        old += 1
                        self.assert_old()
                    else:
                        new += 1
                        self.assert_new()
                    self.install(NEW)
                    self.assert_new()
                    self.assertFalse((self.root / POINTER_TEMP).exists())
                    for folder in self.leftovers():  # stopped before the proof was written: not certainly ours
                        self.assertLessEqual({p.name for p in folder.iterdir()}, {OWNER_FILE})
                        self.assertFalse(AtomicInstaller._owned(folder))
        self.assertGreater(old, 20)
        self.assertGreater(new, 0)

    def test_a_file_locked_for_a_moment_is_waited_for(self):
        for name in ('rename', 'replace'):
            self.make()
            real, errors = getattr(os, name), [PermissionError(errno.EACCES, 'in use')] * 2

            def busy(*args):
                if errors:
                    raise errors.pop()
                return real(*args)
            with patch.object(os, name, busy):
                self.install(NEW)
            self.assertEqual(self.sleeps, [.025, .05])
            self.assert_new()

    def test_another_update_in_progress(self):
        for name in (LOCK_FILE, SWITCH_LOCK):
            lock = Lock(self.root / name)
            self.assertTrue(lock.acquire())
            try:
                self.refused('busy', self.install, NEW)
                self.refused('busy', self.installer.select, None)
            finally:
                lock.release()
            self.assert_old()

    def test_the_caller_may_hold_the_locks(self):
        locks = [Lock(self.root / name) for name in (LOCK_FILE, SWITCH_LOCK)]
        try:
            self.assertTrue(all(lock.acquire() for lock in locks))
            ready = self.installer.prepare(NEW, self.sources[NEW['tag']], self.files[NEW['tag']], locked=True)
            self.installer.select(ready, locked=True)
        finally:
            for lock in locks:
                lock.release()
        self.assert_new()


class Contents(Base):
    def test_wrong_files_stop_before_selection(self):
        cases = {
            'missing file': lambda s: (s / 'orchestrator/core/run.py').unlink(),
            'unexpected file': lambda s: (s / 'orchestrator/extra.py').write_text('x'),
            'unexpected file: orchestrator/__pycache__': lambda s: (
                (s / 'orchestrator/__pycache__').mkdir(), (s / 'orchestrator/__pycache__/a.pyc').write_text('x')),
            'unexpected folder': lambda s: (s / 'empty').mkdir(),
            'altered file': lambda s: (s / 'orchestrator/core/run.py').write_bytes(b'# RUN engine/4.1.0\n'),
        }
        for text, damage in cases.items():
            with self.subTest(text):
                self.make()
                damage(self.sources[NEW['tag']])
                with patch.object(os, 'replace') as replace:
                    self.assertIn(text, str(self.refused('invalid', self.install, NEW)))
                replace.assert_not_called()
                self.assert_old()
                self.assertEqual([p.name for p in (self.root / 'engines').iterdir()], ['4.0.0-' + OLD['sha']])

    def test_a_copy_that_went_wrong_is_found(self):
        def short(old, new, size):
            new.write(old.read()[:-1])
        with patch.object(atomic_install.shutil, 'copyfileobj', short):
            self.assertIn('altered file', str(self.refused('invalid', self.install, NEW)))
        self.assert_old()

    def test_links_are_refused(self):
        try:
            os.symlink(self.sources[OLD['tag']], self.sources[NEW['tag']] / 'link', target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('links cannot be made here')
        self.assertIn('links', str(self.refused('invalid', self.install, NEW)))
        self.assert_old()

    def test_wrong_requests(self):
        source, files = self.sources[NEW['tag']], self.files[NEW['tag']]
        for record in (None, {}, {**NEW, 'sha': '../x'}, {**NEW, 'sha': None}, {**NEW, 'tag': 'engine/../4.1.0'}):
            self.refused('invalid', self.installer.install, record, source, files)
        for wrong in (None, {}, {**files, 'x': 1}, {**files, MANIFEST: 'a' * 64}, {'other.py': 'a' * 64}):
            self.refused('invalid', self.installer.install, NEW, source, wrong)
        for record in ({**OLD, 'path': str(source)}, {**NEW, 'path': self.old['path']}):
            self.refused('disk' if record['tag'] == NEW['tag'] else 'invalid', self.installer.select, record)
        self.assert_old()

    def test_a_version_already_there_is_used_but_never_written(self):
        new = self.install(NEW)
        self.installer.select(self.old)
        path = Path(new['path'])
        cache = path / 'orchestrator' / '__pycache__'
        cache.mkdir()
        (cache / 'run.pyc').write_bytes(b'x')  # Python made it while the version was working
        complete = snapshot(path)
        with patch.object(atomic_install, '_copy') as copy:
            self.install(NEW)
        copy.assert_not_called()
        self.assertEqual(snapshot(path), complete)
        self.installer.select(self.old)
        (path / 'orchestrator/core/run.py').write_bytes(b'changed')
        damaged = snapshot(path)
        self.refused('invalid', self.install, NEW)
        self.refused('invalid', self.installer.select, new)
        self.assertEqual(snapshot(path), damaged)
        self.assert_old()

    def test_a_damaged_list_of_files_is_not_ignored(self):
        new = self.install(NEW)
        self.installer.select(self.old)
        for text in ('', '[]', '{"schema": 2}', '{"schema": 1, "files": {}}', '[' * 100000):
            (Path(new['path']) / MANIFEST).write_text(text)
            self.refused('invalid', self.installer.select, new)
        self.assert_old()


class Cleaning(Base):
    def staging(self, name, claimed=None, **extra):
        folder = self.root / 'engines' / name
        (folder / 'content').mkdir(parents=True)
        (folder / 'content/file').write_text('x')
        if claimed is not None:
            (folder / OWNER_FILE).write_text(json.dumps({'schema': 1, 'owner': OWNER, 'folder': claimed, **extra}))
        return folder

    def test_only_folders_certainly_ours_are_removed(self):
        name = '.install-%016x'
        ours = self.staging(name % 1, name % 1)
        others = [self.staging(name % 2), self.staging(name % 3, name % 1), self.staging('.install-x', '.install-x'),
                  self.staging(name % 4, name % 4, owner='other'), self.staging('.stage-abc', '.stage-abc'),
                  self.staging('4.2.0-' + 'd' * 40, '4.2.0-' + 'd' * 40)]
        mixed = self.staging(name % 5, name % 5)
        (mixed / 'notes.txt').write_text('of a person')
        others.append(mixed)
        kept = [snapshot(p) for p in others]
        self.assertEqual(self.installer.clean(), [ours.name])
        self.assertFalse(ours.exists())
        self.assertEqual([snapshot(p) for p in others], kept)
        self.assert_old()

    def test_a_link_is_never_followed(self):
        name = '.install-%016x' % 1
        target = self.staging('target', name)
        try:
            os.symlink(target, self.root / 'engines' / name, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('links cannot be made here')
        self.assertEqual(self.installer.clean(), [])
        self.assertTrue((target / 'content/file').is_file())

    def test_a_removal_that_fails_keeps_the_proof_for_the_next_time(self):
        name = '.install-%016x' % 1
        folder = self.staging(name, name)
        with patch.object(atomic_install.shutil, 'rmtree'):  # a file in use on Windows
            self.assertEqual(self.installer.clean(), [])
        self.assertTrue((folder / OWNER_FILE).is_file())
        self.assertEqual(self.installer.clean(), [name])

    def test_not_while_another_installation_works(self):
        name = '.install-%016x' % 1
        folder = self.staging(name, name)
        lock = Lock(self.root / LOCK_FILE)
        self.assertTrue(lock.acquire())
        try:
            self.refused('busy', self.installer.clean)
        finally:
            lock.release()
        self.assertTrue(folder.exists())


if __name__ == '__main__':
    unittest.main()
