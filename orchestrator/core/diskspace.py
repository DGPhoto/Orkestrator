"""Disk space (V43): free space, "disk full" errors, and a limit for the logs of the Git commands.
A02: a limit for the whole folder of the project, kept by removing what finished tasks leave (``Cleanup``).

Nothing here writes: files are only removed, so it also works when the disk is full.
"""
import errno
import heapq
import json
import math
import os
import re
import secrets
import shutil
import stat
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .util import OrchestratorError, safe_name, stamp

MB = 1024 * 1024
GB = 1024 * MB

# Settings read from project.json; the defaults apply when they are missing or not valid.
MIN_FREE_BYTES = GB             # monitoring.min_free_disk_bytes (0 or null: never pause)
GIT_MAX_FILES = 500             # logging.git_max_files, for each folder in logs/git (null: no limit)
GIT_MAX_BYTES = 20 * MB         # logging.git_max_bytes, for each folder in logs/git (null: no limit)

# These two decide what is deleted: with a value that is not valid nothing is removed (``cleanup_settings``).
MAX_DISK_BYTES = 20 * GB        # monitoring.max_disk_bytes, for the folder of the project (0 or null: no limit)
KEEP_FINISHED_DAYS = 7          # monitoring.keep_finished_days: what a finished task leaves stays at least this long
CLEANUP_SECONDS = 3600          # the folder is measured at the start, after each merge and at this interval

RESUME_FACTOR = 1.1            # a little more than the threshold, so that work does not stop and go
RETRY_SECONDS = 60              # after a write refused by the system, whatever the free space says
WHAT_TO_DO = 'Free some space, then Orkestrator continues by itself.'
KEEP_RATIO = 0.8                # a cleanup goes below the limit, so that it is not needed at every command

# Names given by procs._open_logs, now and in the previous versions: <UTC time>Z-...log
LOG_NAME = re.compile(r'\d{8}T\d{6,}Z-.+\.log')
_CITED = re.compile(r'\d{8}T\d{6,}Z-[^\s/\\"\'<>|:*?]+?\.log')
_FULL_ERRNO = {errno.ENOSPC, getattr(errno, 'EDQUOT', errno.ENOSPC)}
_FULL_WINERROR = (39, 112)      # ERROR_HANDLE_DISK_FULL, ERROR_DISK_FULL
_FULL_TEXT = re.compile(r'(?i)no space left on device|disk quota exceeded|not enough space on the disk')


class DiskFull(OrchestratorError):
    """A command failed because the disk is full: the step is repeated when there is space again."""


def _limit(section, key, default):
    """A positive whole number, None for "no limit", or the default for anything else."""
    value = section.get(key, default) if isinstance(section, dict) else default
    if value is None:
        return None
    return value if type(value) is int and value > 0 else default


def git_limits(data):
    section = data.get('logging')
    return _limit(section, 'git_max_files', GIT_MAX_FILES), _limit(section, 'git_max_bytes', GIT_MAX_BYTES)


def min_free(data):
    section = data.get('monitoring')
    value = section.get('min_free_disk_bytes', MIN_FREE_BYTES) if isinstance(section, dict) else MIN_FREE_BYTES
    if value is None:
        return 0
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        return MIN_FREE_BYTES
    return value


def cleanup_settings(data):
    """(limit in bytes or None, days, problem or None). A wrong value never becomes the default here: it could
    delete files that the person wanted to keep."""
    section = data.get('monitoring')
    section = section if isinstance(section, dict) else {}
    limit = section.get('max_disk_bytes', MAX_DISK_BYTES)
    days = section.get('keep_finished_days', KEEP_FINISHED_DAYS)
    if limit is not None and (type(limit) is not int or limit < 0):
        return None, days, 'monitoring.max_disk_bytes: use a whole number of bytes, or null for no limit'
    if type(days) not in (int, float) or not 0 <= days <= 36500:
        return None, days, 'monitoring.keep_finished_days: use a number of days, 0 or more'
    return limit or None, days, None


def free_bytes(path):
    """Free space for this user on the disk of ``path``; None when the system does not tell."""
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def size_text(size):
    for unit, name in ((GB, 'GB'), (MB, 'MB')):
        if size >= unit / 10:
            return f'{size / unit:.1f} {name}'
    return f'{size / 1024:.0f} KB'


def low_text(free, minimum):
    left = 'the space left is not known' if free is None else f'{size_text(free)} free'
    return f'Disk almost full: {left}, {size_text(minimum * RESUME_FACTOR)} needed. {WHAT_TO_DO}'


def full_text(text):
    """True if the output of a command says that the disk is full (commands run in English or not:
    a translated text is not recognised, and is then handled like any other failure)."""
    return bool(_FULL_TEXT.search(text or ''))


def is_disk_full(ex, text=False):
    """True if ``ex`` was caused by a full disk. With ``text``, its message counts too: a Git command
    reports the problem only in words."""
    seen = set()
    while ex is not None and id(ex) not in seen:
        seen.add(id(ex))
        if isinstance(ex, DiskFull):
            return True
        if isinstance(ex, OSError) and (ex.errno in _FULL_ERRNO or getattr(ex, 'winerror', None) in _FULL_WINERROR):
            return True
        if text and full_text(str(ex)):
            return True
        ex = ex.__cause__ or ex.__context__
    return False


# --- logs of the Git commands ------------------------------------------------------------------

def _stem(name):
    """The two files of a command (output and errors) share it."""
    return name[:-len('.stderr.log')] if name.endswith('.stderr.log') else name[:-len('.log')]


def _names(folder):
    """Log files of commands in ``folder``, one at a time: there can be millions."""
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if LOG_NAME.fullmatch(entry.name) and entry.is_file(follow_symlinks=False):
                    yield entry.name
    except OSError:
        return


def cited_logs(instance):
    """Logs named by an open question, by the state of a task, of the service or of the AI services, or
    by a message in the current log. None if something cannot be read: then nothing may be removed.

    Read from the disk, never from the memory of the engine: this runs in any thread, and also in
    ``ork doctor`` next to a running engine."""
    texts = _citing_texts(instance)
    return None if texts is None else {_stem(name) for text in texts for name in _CITED.findall(text)}


def _citing_texts(instance):
    """What can name a log (see ``cited_logs``), or None if something cannot be read."""
    instance = Path(instance)
    texts = []
    try:
        path = instance / 'questions' / 'questions.json'
        if path.exists():
            items = json.loads(path.read_text(encoding='utf-8-sig'))['items']
            texts.append(json.dumps([q for q in items if q.get('status') == 'open'], ensure_ascii=False))
        state = instance / 'state'
        for path in (state / 'service.json', state / 'services.json', *sorted((state / 'tasks').glob('*.json')),
                     instance / 'logs' / 'orchestrator.log'):
            try:
                texts.append(path.read_text(encoding='utf-8', errors='replace'))
            except FileNotFoundError:
                pass
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return texts


def prune_logs(folder, max_files, max_bytes, cited, before=None, stopped=lambda: False):
    """Remove the oldest command logs of ``folder`` when it is over a limit. Returns (files, bytes) removed.

    ``cited``: function that gives the logs to keep whatever the limits (None: remove nothing).
    ``before``: only logs with a name before this time stamp may be removed."""
    folder = Path(folder)
    if max_files is None and max_bytes is None:
        return 0, 0
    count = 0

    def counted():
        nonlocal count
        for name in _names(folder):
            count += 1
            yield name
    # Names begin with the time. Only the newest are kept in memory.
    newest = sorted(counted(), reverse=True) if max_files is None else heapq.nlargest(max_files, counted())
    sizes, total = [], 0
    for name in newest:
        try:
            size = os.stat(folder / name).st_size
        except OSError:
            size = 0
        sizes.append(size)
        total += size
    if (max_files is None or count <= max_files) and (max_bytes is None or total <= max_bytes):
        return 0, 0
    commands = {}                       # newest first: [files, bytes] of each command
    for name, size in zip(newest, sizes):
        item = commands.setdefault(_stem(name), [0, 0])
        item[0], item[1] = item[0] + 1, item[1] + size
    cutoff, files, used = None, 0, 0
    for stem, (n, size) in commands.items():
        files, used = files + n, used + size
        if ((max_files is not None and files > max_files * KEEP_RATIO)
                or (max_bytes is not None and used > max_bytes * KEEP_RATIO)):
            break
        cutoff = stem
    return _remove(folder, cited, stopped, lambda stem: (cutoff is None or stem < cutoff)
                   and (before is None or stem < before))


def _remove(folder, cited, stopped, wanted):
    keep = cited()
    removed = size = 0
    if keep is None:
        return 0, 0
    for name in _names(folder):
        if stopped():
            break
        stem = _stem(name)
        if stem in keep or not wanted(stem):
            continue
        path = folder / name
        try:
            length = os.stat(path).st_size
            path.unlink()
        except OSError:
            continue            # open in another program (Windows) or already removed: next time
        removed, size = removed + 1, size + length
    return removed, size


def git_log_folders(instance):
    try:
        return sorted(p for p in (Path(instance) / 'logs' / 'git').iterdir() if p.is_dir() and not p.is_symlink())
    except OSError:
        return []


def clear_logs(instance, before):
    """Remove every Git command log older than the time stamp ``before``, except the cited ones."""
    done = [_remove(folder, lambda: cited_logs(instance), lambda: False, lambda stem: stem < before)
            for folder in git_log_folders(instance)]
    return sum(n for n, _ in done), sum(b for _, b in done)


def usage(folder):
    """(files, bytes) in ``folder`` and in its subfolders, without following links."""
    files = size = 0
    pending = [str(folder)]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            files += 1
                            size += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return files, size


class GitLogs:
    """Keeps the folders in logs/git within the limits while the engine runs.

    Closed until the first ``sweep``: a folder left by an older version can hold millions of files, and
    the coordinator must never wait for them (its heartbeat would stop)."""

    def __init__(self, instance, limits):
        self.instance = Path(instance)
        self.limits = limits                    # function: the settings can change
        self._busy = threading.Lock()
        self._busy.acquire()
        self._swept = False
        self._guard = threading.Lock()
        self._running = {}                      # commands in progress: their files must stay
        self._failed = []                       # last failures: their message may not be saved yet
        self._stop = threading.Event()
        self._thread = None

    @contextmanager
    def command(self):
        """Around a Git command: until it ends, no log that could be its own is removed."""
        token = object()
        with self._guard:
            self._running[token] = stamp()
        try:
            yield
        finally:
            with self._guard:
                del self._running[token]

    def failed(self, path):
        with self._guard:
            self._failed = [*self._failed[-49:], _stem(Path(path).name)]

    def _cited(self):
        cited = cited_logs(self.instance)
        if cited is None:
            return None
        with self._guard:
            return cited.union(self._failed)

    def _prune(self, folder):
        with self._guard:
            before = min(self._running.values(), default=None) or stamp()
        return prune_logs(folder, *self.limits(), self._cited, before, self._stop.is_set)

    def prune(self, folder):
        """After a command that left its log. Skipped while another thread is cleaning."""
        if not self._busy.acquire(blocking=False):
            return
        try:
            self._prune(folder)
        finally:
            self._busy.release()

    def sweep(self, inline=False):
        """Bring every folder within the limits, once, in the background."""
        if self._swept:
            return
        self._swept = True
        if inline:
            self._sweep()
            return
        self._thread = threading.Thread(target=self._sweep, name='git-logs', daemon=True)
        self._thread.start()

    def _sweep(self):
        try:
            for folder in git_log_folders(self.instance):
                if self._stop.is_set():
                    break
                self._prune(folder)
        finally:
            self._busy.release()

    def close(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join()


# --- limit for the folder of the project (A02) ---------------------------------------------------

REMOVING = '.removing-'         # a working copy already checked, while it is being deleted
_REMOVING_NAME = re.compile(r'\.removing-[0-9a-f]{8}')
_LOG_STAMP = re.compile(r'\d{8}T\d{12}Z')
_TASK_LOGS = ('agents', 'validation')       # logs/<kind>/<task>: one entry for each session or check
LEFTOVER, COPY, LOG = range(3)              # order of removal
# Something of the task is still to be done or completed.
_OPEN_WORK = ('job', 'audit_request', 'blocked', 'redevelop_pending', 'restart_pending', 'publish_journal',
              'refresh_journal', 'integration_journal', 'conflict_journal', 'protocol_recovery')


def _real_dir(path):
    """True for a folder that is not a link or a Windows junction: what these lead to is never touched."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and not getattr(st, 'st_file_attributes', 0) & 0x400  # REPARSE_POINT


def _long(path):
    """Windows: a form of the path that can be longer than 260 characters."""
    path = os.path.abspath(path)
    return '\\\\?\\' + path if os.name == 'nt' and not path.startswith('\\\\') else path


class _Usage:
    """Bytes of the files in a folder, without following links. Local clones share files of the history (hard
    links): a shared file counts once, and is freed only when its last name in the folder is removed."""

    def __init__(self, folder, stopped=lambda: False):
        self.total = 0
        self._shared = {}                       # (device, file): names found in the folder
        pending = [_long(folder)]
        while pending and not stopped():
            try:
                with os.scandir(pending.pop()) as entries:
                    for entry in entries:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if os.name != 'nt' or _real_dir(entry.path):
                                    pending.append(entry.path)
                            elif entry.is_file(follow_symlinks=False):
                                self._add(entry.stat(follow_symlinks=False))
                        except OSError:
                            continue            # removed in the meantime
            except OSError:
                continue

    def _add(self, st):
        if st.st_nlink > 1 and st.st_ino:       # Windows does not tell here: each name counts
            key = (st.st_dev, st.st_ino)
            self._shared[key] = self._shared.get(key, 0) + 1
            if self._shared[key] > 1:
                return
        self.total += st.st_size

    def removed(self, st):
        key = (st.st_dev, st.st_ino)
        if key in self._shared:
            self._shared[key] -= 1
            if self._shared[key]:
                return
            del self._shared[key]
        self.total -= st.st_size


def _delete(path, removed, stopped):
    """Delete a file or a folder; a link inside it is removed, never followed. ``removed``: called with the
    ``lstat`` of each file. Returns the first error (None: everything was removed, or a stop was asked)."""
    def attempt(action):
        try:
            return action(path)
        except PermissionError:
            # Git writes read-only files (Windows); some tools leave read-only folders (other systems).
            target = path if os.name == 'nt' or action is os.listdir else os.path.dirname(path)
            mode = os.lstat(target).st_mode
            if stat.S_ISLNK(mode):
                raise                           # chmod would change what the link leads to
            os.chmod(target, stat.S_IMODE(mode) | stat.S_IRWXU)
            return action(path)

    path = str(path)
    try:
        st = os.lstat(path)
        if not _real_dir(path):
            attempt(os.unlink)
            if stat.S_ISREG(st.st_mode):
                removed(st)
            return None
        first = None
        for name in attempt(os.listdir):
            if stopped():
                return first
            error = _delete(os.path.join(path, name), removed, stopped)
            first = first or error
        if first is None and not stopped():
            attempt(os.rmdir)
        return first
    except FileNotFoundError:
        return None
    except OSError as ex:
        return ex


def _epoch(text):
    try:
        when = datetime.fromisoformat(text.replace('Z', '+00:00'))
        return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        return None


class Cleanup:
    """Keeps the folder of the project within ``monitoring.max_disk_bytes`` (R18; docs/V41-A02.md).

    Only what a merged task leaves can go, and only ``keep_finished_days`` after its merge: first its working
    copy, whose content is in the project history, then the logs of its AI sessions and checks. Everything
    else counts but is never removed. When in doubt, a file stays.

    ``settings``: gives ``cleanup_settings``, read each time; ``busy``: gives the tasks to leave alone, or None
    when nothing may be removed; ``merged(tid)``: True only if the working copy holds nothing that is not in
    the project history; ``report``: receives the result as a dictionary."""

    def __init__(self, instance, clock, settings, busy, merged, report):
        self.instance = Path(instance)
        self.clock, self.settings, self.busy, self.merged, self.report = clock, settings, busy, merged, report
        self.stop = threading.Event()
        self._thread = None
        self._asked = True
        self._last = self._used = None          # time and settings of the last run

    def request(self):
        """A task was merged: look again at the next turn of the engine."""
        self._asked = True

    def check(self, inline=False):
        """Called at every turn of the engine: measuring takes time, so it is done in another thread."""
        if self.stop.is_set() or (self._thread is not None and self._thread.is_alive()):
            return
        settings, now = self.settings(), self.clock.monotonic()
        if not self._asked and settings == self._used and now - self._last < CLEANUP_SECONDS:
            return
        if self.busy() is None:
            return
        self._asked, self._last, self._used = False, now, settings
        if inline:
            self.run(settings)
            return
        self._thread = threading.Thread(target=self.run, args=(settings,), name='disk-cleanup', daemon=True)
        self._thread.start()

    def close(self):
        self.stop.set()
        if self._thread is not None:
            self._thread.join()

    def run(self, settings):
        limit, days, problem = settings
        result = {'limit': limit, 'used': None, 'freed': 0, 'copies': 0, 'logs': 0, 'kept': 0, 'problem': problem,
                  'stopped': False}
        try:
            if limit is not None:
                self._run(limit, self.clock.now() - days * 86400, result)
        except Exception as ex:                 # the cleanup never stops the engine
            result['problem'] = f'{type(ex).__name__}: {ex}'
        result['stopped'] = result['stopped'] or self.stop.is_set()
        self.report(result)

    def _run(self, limit, before, result):
        usage = _Usage(self.instance, self.stop.is_set)
        started = result['used'] = usage.total
        if self.stop.is_set() or started <= limit:
            return
        entries, result['problem'] = self._entries(before)
        for kind, _, _, tid, path in entries:
            if usage.total <= limit:
                break
            busy = self.busy()
            if busy is None or self.stop.is_set():
                result['stopped'] = self._asked = True      # the rest at the next occasion
                break
            if tid in busy or self._finished(self._state(tid), before) is None:
                continue
            if kind == COPY and not self.merged(tid):
                result['kept'] += 1
                continue
            error = self._remove(kind, path, usage)
            if error is not None:
                # Without the path: a log named in a message would be kept for ever.
                result['problem'] = result['problem'] or f'{tid}: {error.strerror or type(error).__name__}'
            elif not os.path.lexists(path):
                result['logs' if kind == LOG else 'copies'] += 1
        result.update(used=usage.total, freed=started - usage.total)

    def _remove(self, kind, path, usage):
        if kind == COPY:
            # The new name comes first: a deletion that is interrupted never leaves half a working copy in
            # the place of a whole one, and the next cleanup knows that it was already checked.
            private = path.with_name(REMOVING + secrets.token_hex(4))
            try:
                os.rename(path, private)
            except OSError as ex:
                return ex                       # in use by another program (Windows)
            path = private
        return _delete(_long(path), usage.removed, self.stop.is_set)

    def _state(self, tid):
        try:
            path = self.instance / 'state' / 'tasks' / f'{safe_name(tid)}.json'
            state = json.loads(path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            return None
        return state if isinstance(state, dict) and state.get('id') == tid else None

    @staticmethod
    def _finished(state, before):
        """Time of the merge of a task that has nothing left to do and is old enough, or None."""
        if (not state or state.get('status') != 'DONE' or not state.get('integrated_sha')
                or any(state.get(key) for key in _OPEN_WORK)):
            return None
        when = _epoch(state.get('done_at'))
        return when if when is not None and when <= before else None

    def _entries(self, before):
        """([(kind, time, name, task, path)] in the order of removal, problem): what an interrupted deletion
        left, the working copies, the logs; for each kind the oldest first, then by name."""
        found, finished = [], []
        for path in sorted((self.instance / 'state' / 'tasks').glob('*.json')):
            try:
                tid = json.loads(path.read_text(encoding='utf-8-sig'))['id']
                if safe_name(tid) != path.stem or tid.startswith(('_', '.')):
                    continue                    # not the name of a task: no path is made with it
            except (OSError, ValueError, KeyError, TypeError):
                return [], 'the saved state of a task cannot be read, so nothing was removed'
            when = self._finished(self._state(tid), before)
            if when is not None:
                finished.append((when, tid))
        for when, tid in finished:
            for path in self._inside('worktrees', safe_name(tid)):
                kind = COPY if path.name == 'repo' else LEFTOVER if _REMOVING_NAME.fullmatch(path.name) else None
                if kind is not None and _real_dir(path):
                    found.append((kind, when, path.name, tid, path))
        texts = _citing_texts(self.instance)
        if texts is None:
            return sorted(found), 'the questions or the saved state cannot be read, so no log was removed'
        cited = {name for text in texts for name in _LOG_STAMP.findall(text)}
        for _, tid in finished:
            for folder in _TASK_LOGS:
                for path in self._inside('logs', folder, safe_name(tid)):
                    name = _LOG_STAMP.match(path.name)
                    if not name or path.name[name.end():][:1] != '-' or name[0] in cited:
                        continue
                    try:
                        when = datetime.strptime(name[0], '%Y%m%dT%H%M%S%fZ').replace(tzinfo=timezone.utc).timestamp()
                    except ValueError:
                        continue
                    if when <= before:
                        found.append((LOG, when, f'{folder}/{path.name}', tid, path))
        return sorted(found), None

    def _inside(self, *parts):
        """Content of a folder of the engine; nothing if it or one of its parents is a link."""
        folder = self.instance
        for part in parts:
            folder = folder / part
            if not _real_dir(folder):
                return []
        try:
            return list(folder.iterdir())
        except OSError:
            return []


def cleanup_text(result):
    """(level, text) that says what a cleanup did, or None when there is nothing to say."""
    problem, limit, used = result['problem'], result['limit'], result['used']
    if limit is None:
        return ('WARN', f'Automatic cleanup is off. {problem}.') if problem else None
    parts = []
    done = [f'{n} {one if n == 1 else many}' for n, one, many in (
        (result['copies'], 'working copy', 'working copies'), (result['logs'], 'old log', 'old logs')) if n]
    if done:
        parts.append(f"Automatic cleanup removed {' and '.join(done)} of finished tasks: {size_text(result['freed'])} freed.")
    over = used is not None and used > limit and not result['stopped']
    if over:
        parts.append(f'This project uses {size_text(used)} of disk, more than its limit of {size_text(limit)}, and nothing '
                     'else can be removed safely now.')
        if result['kept']:
            parts.append(f"Working copies kept because they may hold work that is not in the project: {result['kept']}.")
    if problem:
        parts.append(f'Some files could not be checked or removed ({problem}). Orkestrator will try again.')
    if over:
        parts.append('Free some space, or raise monitoring.max_disk_bytes in project.json.')
    return ('WARN' if over or problem else 'INFO', ' '.join(parts)) if parts else None
