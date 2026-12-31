"""Install an engine version completely or not at all (4.1, U05).

    <root>/engines/.install-<id>/owner.json   proof that this module made the folder
    <root>/engines/.install-<id>/content/     the new version, while it is copied and verified
    <root>/engines/<version>-<sha>/           a complete version; nothing is ever written in it again
    <root>/engines/<version>-<sha>/.installed.json   its files and their SHA-256
    <root>/current.json                       the selected version (updates.py)

The new version is copied in a folder of its own, compared with the list of files the caller trusts, written to
the disk for good, and only then given its name. Replacing ``current.json`` is the only step that changes the
selected version, and nothing that can fail comes after it. Going back is the same step with the old version.

Callers decide when: they make sure that no project is working and keep the update journal. Nothing here starts
or stops a program.
"""
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import time
from contextlib import contextmanager
from pathlib import Path

from .inuse import WAIT_SECONDS, held
from .updates import (LOCK_FILE, POINTER_FILE, SWITCH_LOCK, _VERSION_DIR, _pointer_data, classify_local_error,
                      version_name)
from .releases import version_key

SCHEMA = 1
OWNER = 'supervisor_runtime.atomic_install'
OWNER_FILE = 'owner.json'
CONTENT = 'content'
MANIFEST = '.installed.json'
POINTER_TEMP = POINTER_FILE + '.install.tmp'
ENGINE_FILE = 'orchestrator/__init__.py'
# Python and the file managers add these to a version already installed; a new version must not have them.
ADDED_LATER = ('__pycache__', '.DS_Store', 'Thumbs.db', 'desktop.ini')
_STAGING = re.compile(r'\.install-[0-9a-f]{16}')
_DIGEST = re.compile(r'[0-9a-f]{64}')
_BINARY = getattr(os, 'O_BINARY', 0)
_CHUNK = 1024 * 1024


class InstallError(Exception):
    """The version was not installed or not selected; the version selected before still is.

    reason: 'disk', 'permission' (also a file in use on Windows), 'invalid' (wrong files) or
            'busy' (another update is in progress). step: what was being done.
    """

    def __init__(self, reason, step, detail):
        super().__init__('Could not %s: %s. The selected version was not changed.' % (step, detail))
        self.reason = reason
        self.step = step


@contextmanager
def _step(name):
    try:
        yield
    except (OSError, ValueError) as ex:
        raise InstallError(classify_local_error(ex), name, ex) from ex


# ---------------------------------------------------------------- files

def _is_link(info):
    """A symbolic link, or a folder junction of Windows."""
    return stat.S_ISLNK(info.st_mode) or (
        getattr(info, 'st_reparse_tag', 0) == getattr(stat, 'IO_REPARSE_TAG_MOUNT_POINT', -1))


def _scan(folder, skip=()):
    """(files, folders) below ``folder`` as sorted relative names with '/'. ValueError for anything else:
    a link could lead outside the version."""
    files, folders, todo = [], [], ['']
    while todo:
        prefix = todo.pop()
        with os.scandir(os.path.join(folder, prefix)) as entries:
            for entry in entries:
                if entry.name in skip:
                    continue
                name = prefix + entry.name
                info = os.lstat(entry.path)  # DirEntry.stat() leaves out some fields on Windows
                if _is_link(info):
                    raise ValueError('links are not allowed: ' + name)
                if stat.S_ISDIR(info.st_mode):
                    folders.append(name)
                    todo.append(name + '/')
                elif stat.S_ISREG(info.st_mode):
                    files.append(name)
                else:
                    raise ValueError('not a normal file: ' + name)
    return sorted(files), sorted(folders)


def _reader(path):
    return os.fdopen(os.open(path, os.O_RDONLY | _BINARY), 'rb')


def _digest(path):
    value = hashlib.sha256()
    with _reader(path) as f:
        for block in iter(lambda: f.read(_CHUNK), b''):
            value.update(block)
    return value.hexdigest()


def file_digests(folder):
    """{'relative/name': SHA-256} of a folder: the list ``prepare`` wants, made from a trusted copy."""
    return {name: _digest(os.path.join(folder, name)) for name in _scan(folder)[0]}


@contextmanager
def _writer(path, mode=0o666):
    """A new file, on the disk for good when the block ends. Never an existing one."""
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _BINARY, mode), 'wb') as f:
        yield f
        f.flush()
        os.fsync(f.fileno())


def _write_json(path, data):
    with _writer(path) as f:
        f.write((json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))


def _read_json(path):
    with _reader(path) as f:
        try:
            return json.loads(f.read().decode('utf-8'))
        except RecursionError as ex:
            raise ValueError('not a readable file') from ex


def _sync_folder(path):
    """Make the names in a folder durable. Windows does it by itself; some file systems cannot."""
    if os.name == 'nt':
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as ex:
        if ex.errno not in (errno.EINVAL, errno.ENOTSUP):
            raise
    finally:
        os.close(fd)


def _copy(source, target):
    files, folders = _scan(source)
    os.mkdir(target)
    for name in folders:
        os.mkdir(os.path.join(target, name))
    for name in files:
        with _reader(os.path.join(source, name)) as old:
            mode = 0o777 if os.fstat(old.fileno()).st_mode & stat.S_IXUSR else 0o666
            with _writer(os.path.join(target, name), mode) as new:
                shutil.copyfileobj(old, new, _CHUNK)
    for name in folders:
        _sync_folder(os.path.join(target, name))


def _check_list(files):
    if not isinstance(files, dict) or not all(
            isinstance(k, str) and isinstance(v, str) and _DIGEST.fullmatch(v) for k, v in files.items()):
        raise ValueError('the list of files is not valid')
    if ENGINE_FILE not in files or MANIFEST in files:
        raise ValueError('the list of files is not that of an engine')


def _compare(folder, files, installed=False):
    """ValueError unless ``folder`` holds exactly ``files``."""
    found, folders = _scan(folder, (MANIFEST, *ADDED_LATER) if installed else ())
    if installed:
        files = {k: v for k, v in files.items() if not set(k.split('/')) & set(ADDED_LATER)}
    for text, names in (('missing', set(files) - set(found)), ('unexpected', set(found) - set(files))):
        if names:
            raise ValueError('%s file: %s' % (text, sorted(names)[0]))
    if not installed:
        for name in folders:
            if not any(f.startswith(name + '/') for f in files):
                raise ValueError('unexpected folder: ' + name)
    for name in found:
        if _digest(os.path.join(folder, name)) != files[name]:
            raise ValueError('altered file: ' + name)


# ---------------------------------------------------------------- installer

class AtomicInstaller:
    """``locked=True`` in a method: the caller already holds the locks named there."""

    def __init__(self, root, wait=WAIT_SECONDS, sleep=time.sleep):
        self.root = Path(root)
        self.engines = self.root / 'engines'
        self.wait = wait
        self.sleep = sleep

    @contextmanager
    def _lock(self, name, locked):
        if locked:
            yield
            return
        with held(self.root / name, self.wait) as got:
            if not got:
                raise InstallError('busy', 'begin', 'another update is in progress')
            yield

    def _patiently(self, action, *args):
        """On Windows a virus scanner or a reader keeps a file for a moment: the same waits as local.write."""
        for i in range(8):
            try:
                return action(*args)
            except PermissionError:
                if i == 7:
                    raise
                self.sleep(.025 * (i + 1))

    def _destination(self, record):
        """The folder of a version. ValueError if the record does not name one exactly."""
        if not isinstance(record, dict) or not isinstance(record.get('sha'), str):
            raise ValueError('not a version')
        version_key(record.get('tag'))
        name = version_name(record) + '-' + record['sha']
        if not _VERSION_DIR.fullmatch(name):
            raise ValueError('not a version')
        return self.engines / name

    # -- the three operations
    def install(self, record, source, files):
        """``prepare`` and ``select`` under one lock. Returns the record with its 'path'."""
        with _step('begin'), self._lock(LOCK_FILE, False):
            ready = self.prepare(record, source, files, locked=True)
            with self._lock(SWITCH_LOCK, False):
                self.select(ready, locked=True)
        return ready

    def prepare(self, record, source, files, locked=False):
        """Put a complete version beside the others, without selecting it.

        source: folder with the new version. files: {'relative/name': SHA-256}, from somewhere trusted and not
        from ``source`` itself. A version already there is used if it is complete; it is never repaired in place.
        locked: update.lock.
        """
        with _step('begin'), self._lock(LOCK_FILE, locked):
            with _step('check the request'):
                destination = self._destination(record)
                _check_list(files)
            self.clean(locked=True)
            if os.path.lexists(destination):
                with _step('use the copy of this version that is already there'):
                    if _is_link(os.lstat(destination)):
                        raise ValueError('it is a link')
                    _compare(destination, files, installed=True)
            else:
                self._stage(destination, source, files)
            with _step('save the new version'):
                _sync_folder(self.engines)
                return {**record, 'path': str(destination.resolve())}

    def _stage(self, destination, source, files):
        staging = self.engines / ('.install-' + os.urandom(8).hex())
        with _step('create a folder for the new version'):
            os.makedirs(self.engines, exist_ok=True)
            os.mkdir(staging)
        try:
            with _step('create a folder for the new version'):
                _write_json(staging / OWNER_FILE, {'schema': SCHEMA, 'owner': OWNER, 'folder': staging.name})
            content = staging / CONTENT
            with _step('copy the new version'):
                _copy(source, content)
            with _step('verify the new version'):
                _compare(content, files)
            with _step('save the new version'):
                _write_json(content / MANIFEST, {'schema': SCHEMA, 'files': files})
                _sync_folder(content)
                self._patiently(os.rename, content, destination)
        finally:
            self._remove(staging)

    def select(self, record, locked=False):
        """Make a version the one that starts: a new one or, to go back, the one before. None, or a record
        without 'path', is the base installation. locked: update.lock and switch.lock."""
        with _step('begin'), self._lock(LOCK_FILE, locked), self._lock(SWITCH_LOCK, locked):
            pointer = self.root / POINTER_FILE
            if not record or not record.get('path'):
                with _step('select the base installation'):
                    try:
                        self._patiently(os.unlink, pointer)
                    except FileNotFoundError:
                        return
            else:
                with _step('verify the version to select'):
                    self._check_installed(record)
                temp = self.root / POINTER_TEMP
                with _step('select the version'):
                    try:
                        self._forget(temp)  # left by a sudden stop
                        _write_json(temp, _pointer_data(record))
                        self._patiently(os.replace, temp, pointer)
                    except BaseException:
                        self._forget(temp)
                        raise
            # The version is selected: a problem from here on must not be reported as a failed selection.
            try:
                _sync_folder(self.root)
            except OSError:
                pass

    def _check_installed(self, record):
        folder = self._destination(record)
        if _is_link(os.lstat(folder)) or Path(record['path']).resolve() != folder.resolve():
            raise ValueError('it is not in the folder of the versions')
        try:
            data = _read_json(folder / MANIFEST)
        except FileNotFoundError:  # unpacked by releases.py, which keeps no list
            if not (folder / ENGINE_FILE).is_file():
                raise ValueError('missing file: ' + ENGINE_FILE) from None
            return
        files = data.get('files') if isinstance(data, dict) and data.get('schema') == SCHEMA else None
        _check_list(files)
        _compare(folder, files, installed=True)

    # -- cleanup: never a reason to fail
    @staticmethod
    def _forget(path):
        try:
            os.unlink(path)
        except OSError:
            pass

    @staticmethod
    def _remove(staging):
        """The proof goes last: a removal stopped halfway can be finished by ``clean``."""
        shutil.rmtree(staging / CONTENT, ignore_errors=True)
        try:
            if not os.path.lexists(staging / CONTENT):
                if os.path.lexists(staging / OWNER_FILE):
                    os.unlink(staging / OWNER_FILE)
                os.rmdir(staging)
        except OSError:
            pass

    @staticmethod
    def _owned(folder):
        """True only with the exact name, the matching proof and nothing else inside."""
        try:
            info = os.lstat(folder)
            if not _STAGING.fullmatch(folder.name) or _is_link(info) or not stat.S_ISDIR(info.st_mode):
                return False
            if not set(os.listdir(folder)) <= {OWNER_FILE, CONTENT} or _is_link(os.lstat(folder / OWNER_FILE)):
                return False
            return _read_json(folder / OWNER_FILE) == {'schema': SCHEMA, 'owner': OWNER, 'folder': folder.name}
        except (OSError, ValueError):
            return False

    def clean(self, locked=False):
        """Remove what interrupted installations left; returns the names. Every installation holds update.lock,
        so a folder seen while holding it is abandoned. In doubt it stays. locked: update.lock."""
        with _step('begin'), self._lock(LOCK_FILE, locked):
            try:
                names = sorted(os.listdir(self.engines))
            except OSError:
                return []
            removed = []
            for name in names:
                folder = self.engines / name
                if self._owned(folder):
                    self._remove(folder)
                    if not os.path.lexists(folder):
                        removed.append(name)
            return removed
