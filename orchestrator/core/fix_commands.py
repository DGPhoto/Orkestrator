"""Project formatters, run on the clone of a task before the fingerprint of its candidate (M20, C66).

``run_fix_commands`` runs the commands of ``validation.fix_commands`` in order. What they change inside the allowed
paths of the task stays; everything else goes back to what it was, including work of the agent that is not committed.
If a command fails, takes too long or is stopped, all the files go back to what they were before the first command.

What counts as a file is what counts for the candidate: files known to Git and new files that are not ignored.
"""
import hashlib
import os
import shutil
import stat
import sys
import threading
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from . import procs
from .gitops import IntegrityError, inside_root
from .procs import ProcessRegistryError, build_env, process_scope, run_process, unique_dir
from .util import OrchestratorError, write_json
from .validation import _append_step, _command_output, _tail

# Files of .git that a command must leave as they are. The index is put back too, but it is not reported: any
# "git status" rewrites it.
GIT_FILES = ('config', 'info/attributes', 'info/exclude', 'HEAD')
CHUNK = 50  # names in one git command: Windows limits the length of a command line


@dataclass
class FixResult:
    ok: bool = True
    cancelled: bool = False
    changed: list = field(default_factory=list)   # files inside the allowed paths that the commands changed
    undone: list = field(default_factory=list)    # changes outside the allowed paths, put back as they were
    results: list = field(default_factory=list)   # one entry per command, like the ones of run_validation


def _is_link(path):
    return os.path.islink(path) or getattr(os.path, 'isjunction', lambda p: False)(path)


def _reachable(root, name):
    """False if a folder on the way is missing, is a file or is a link (it could lead outside the clone)."""
    path = Path(root)
    for part in PurePosixPath(name).parts[:-1]:
        path = path / part
        if _is_link(path) or not path.is_dir():
            return False
    return True


def _state(root, name):
    """What is on the disk under this name, in a form that can be compared. None: nothing."""
    path = Path(root) / name
    if not _reachable(root, name) or not os.path.lexists(path):
        return None
    if _is_link(path):
        return 'link', os.readlink(path)
    if path.is_dir():
        # A plain folder is no file at all; a repository inside the clone is one thing for Git.
        return ('folder',) if path.name == '.git' or os.path.lexists(path / '.git') else None
    return 'file', hashlib.sha256(path.read_bytes()).hexdigest(), bool(path.stat().st_mode & stat.S_IXUSR)


def _remove(path):
    """Remove a file, a link (never what it points to) or a folder, also if it is read-only."""
    def again(function, name, _error):
        os.chmod(os.path.dirname(name), stat.S_IRWXU)
        os.chmod(name, stat.S_IRWXU)
        function(name)

    if not os.path.lexists(path):
        return
    if os.path.islink(path):
        os.unlink(path)
    elif _is_link(path):
        os.rmdir(path)  # Windows junction: only the link goes away
    elif os.path.isdir(path):
        # The name of the option changed in Python 3.12; the last argument is not used.
        shutil.rmtree(path, **{'onexc' if sys.version_info >= (3, 12) else 'onerror': again})
    else:
        try:
            os.unlink(path)
        except PermissionError:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
            os.unlink(path)


def _files(root, names):
    """Git names a new folder that is itself a repository as "folder/": list its files, and its .git as one."""
    found = set()
    for name in names:
        if not name.endswith('/'):
            found.add(name)
            continue
        for base, folders, files in os.walk(Path(root) / name):
            rel = Path(base).relative_to(root)
            whole = [x for x in folders if x == '.git' or _is_link(Path(base) / x)]
            folders[:] = [x for x in folders if x not in whole]
            found.update((rel / x).as_posix() for x in files + whole)
    return found


class _Snapshot:
    """The clone before the commands. Files equal to ``ref`` are in Git already: only the others are copied."""

    def __init__(self, git, cwd, ref, folder):
        self.git, self.cwd, self.ref, self.folder = git, Path(cwd), ref, folder
        self.dot = self.cwd / '.git'
        if not self.dot.is_dir():
            raise IntegrityError(f'Not the clone of a task: {cwd}')
        self.known = None
        self.had_lock = (self.dot / 'index.lock').exists()
        self.sha = git.sha(cwd)
        self.ignored = {x for x in git.run(cwd, 'ls-files', '-z', '--others', '--ignored',
                                           '--exclude-standard').split('\0') if x}
        self.before, self.copies = {}, {}
        for name in sorted(self.listed()):
            self.before[name] = found = _state(self.cwd, name)
            if found and found[0] == 'file':
                self.copies[name] = self.keep(self.cwd / name)
        self.git_files = {name: (self.dot / name).read_bytes() if (self.dot / name).is_file() else None
                          for name in GIT_FILES}
        self.index = self.keep(self.dot / 'index') if (self.dot / 'index').is_file() else None
        # Only for a person, if the engine is killed or the files cannot be put back.
        write_json(folder / 'files.json', {name: copy.name for name, copy in self.copies.items()})

    def keep(self, path):
        copy = self.folder / str(len(self.copies))
        if path == self.dot / 'index':
            copy = self.folder / 'index'
        shutil.copy2(path, copy)
        return copy

    def listed(self):
        tracked, untracked = self.git.working_changes(self.cwd, self.ref)
        return _files(self.cwd, tracked + untracked)

    def in_ref(self, name):
        if self.known is None:
            self.known = set(self.git.run(self.cwd, 'ls-tree', '-r', '--name-only', '-z', self.ref).split('\0'))
        return name in self.known

    def exposed(self, name):
        """An ignored file that was there before and shows up now, because the ignore rules changed."""
        return name not in self.before and (
            name in self.ignored or any(x.endswith('/') and name.startswith(x) for x in self.ignored))

    def touched(self):
        """Files that are not as they were."""
        new = self.listed() - set(self.before)
        return new | {name for name, was in self.before.items() if _state(self.cwd, name) != was}

    def restore_index(self):
        if self.index:
            # With its old date: Git uses it to know which files it must read again.
            shutil.copy2(self.index, self.dot / 'index')
        else:
            (self.dot / 'index').unlink(missing_ok=True)

    def restore_git(self):
        """Put back the settings, branch, commit and index of the clone. Before any git command: the settings can
        name programs to run. Returns what had changed."""
        changed = []
        for name, was in self.git_files.items():
            path = self.dot / name
            if (path.read_bytes() if path.is_file() else None) != was:
                changed.append(f'.git/{name}')
                _remove(path)
                if was is not None:
                    path.parent.mkdir(exist_ok=True)
                    path.write_bytes(was)
        if not self.had_lock:
            (self.dot / 'index.lock').unlink(missing_ok=True)  # its command has ended
        self.restore_index()
        if self.git.run(self.cwd, 'rev-parse', '--verify', '-q', 'HEAD', check=False) != self.sha:
            self.git.run(self.cwd, 'update-ref', 'HEAD', self.sha)  # the files of the commit stay on the disk
            changed.append('.git/HEAD')
        return sorted(set(changed))

    def restore(self, names):
        """Put these files back as they were. First the new ones go away: they can be in the place of others."""
        names = {x for x in names if not self.exposed(x)}
        old = {x for x in names if x not in self.before and self.in_ref(x)}
        for name in sorted(names - old - set(self.before)):
            if _reachable(self.cwd, name):
                _remove(self.cwd / name)
                self.drop_empty(name)
        for name in sorted(names & set(self.before)):
            was = self.before[name]
            if was == ('folder',):
                continue  # a repository inside the clone: its content is not copied, the caller sees the difference
            self.make_way(name, was is not None)
            path = self.cwd / name
            if was is None:
                self.drop_empty(name)
            elif was[0] == 'link':
                os.symlink(was[1], path, target_is_directory=(path.parent / was[1]).is_dir())
            else:
                shutil.copy2(self.copies[name], path)
        for name in old:
            self.make_way(name, True)
        # Git reads the attributes (line endings, filters) from the disk: those files come first.
        attributes = sorted(x for x in old if PurePosixPath(x).name == '.gitattributes')
        rest = sorted(old - set(attributes))
        for group in [attributes, *(rest[i:i + CHUNK] for i in range(0, len(rest), CHUNK))]:
            if group:
                self.git.run(self.cwd, '--literal-pathspecs', 'checkout', self.ref, '--', *group)
        self.restore_index()

    def make_way(self, name, folders):
        """Remove what is in the place of a file, or of one of its folders."""
        path = self.cwd
        for part in PurePosixPath(name).parts[:-1]:
            path = path / part
            if _is_link(path) or (os.path.lexists(path) and not path.is_dir()):
                _remove(path)
            if not path.is_dir():
                if not folders:
                    return
                path.mkdir()
        if (self.cwd / name).is_dir() and not _is_link(self.cwd / name) and self.holds_other_work(name):
            raise IntegrityError(f'{name} is now a folder with files that were there before')
        _remove(self.cwd / name)

    def holds_other_work(self, name):
        return any(x.startswith(name + '/') for x in (*self.before, *self.ignored) if self.before.get(x, True))

    def drop_empty(self, name):
        for parent in list(PurePosixPath(name).parents)[:-1]:
            try:
                (self.cwd / parent).rmdir()
            except OSError:
                return

    def failure(self, names, reason=''):
        return IntegrityError(f'Files changed by the project formatters could not be put back{reason}: '
                              f'{sorted(names)[:20]}. Copies are in {self.folder}')

    def undo(self, chosen):
        """Put back the touched files for which ``chosen(name)`` is true. Returns (put back, still touched)."""
        done = set()
        while True:
            touched = self.touched()
            names = {x for x in touched if chosen(x)}
            if not names:
                return done, touched
            # Putting back an ignore file can show other files: look again, as long as there is something new.
            if names <= done:
                raise self.failure(names)
            try:
                self.restore(names)
            except OSError as ex:  # for example, a file held by another program on Windows
                raise self.failure(names, f' ({ex})') from ex
            done |= names


def _own_scope():
    """The files must be put back also after a stop: git commands run without the stop signal of the task."""
    scope = procs._process_scope.get()
    return process_scope(scope[0], scope[1], threading.Event()) if scope else nullcontext()


def _run_one(step, number, cfg, cwd, log_dir, env, cancel):
    """(entry for the results, whole output, cancelled)"""
    command = step['command']
    entry = {'name': step.get('name') or f'fix-{number}', 'command': ' '.join(command), 'exit': -1, 'log': ''}
    try:
        r = run_process(command, cwd, log_dir, f'fix-{number}', env=env, cancel=cancel,
                        timeout=step.get('timeout_seconds', cfg.get('timeout_seconds', 900)))
    except ProcessRegistryError:
        raise  # maybe it is still running: not a failure of the command
    except OrchestratorError as ex:  # program not found, or a command that Windows cannot run
        entry['tail'] = str(ex)
        return entry, str(ex), False
    out = _command_output(r)
    if r.cancelled:
        out += '\n[cancelled]'
    elif r.timed_out:
        out += '\n[timeout]'
    entry.update(exit=-1 if r.timed_out or r.cancelled else r.returncode, log=str(r.stdout_path), tail=_tail(out))
    return entry, out, r.cancelled


def run_fix_commands(cfg, cwd, log_dir, env_cfg, git, perimeter, *, cancel=None, ref='HEAD', extra=()):
    """Run ``cfg['fix_commands']`` in the clone ``cwd`` and return a FixResult.

    ``cfg``: the ``validation`` settings. A command is a list of texts, or a group with ``command`` and, if wanted,
    ``name`` and ``timeout_seconds``. ``ref`` and ``extra``: as in Git.changed. ``log_dir`` is outside the clone.

    A failed command is a result with ``ok`` false. IntegrityError: the files could not be put back; their copies
    stay in the folder of the logs."""
    result = FixResult()
    steps = [x if isinstance(x, dict) else {'command': x} for x in cfg.get('fix_commands') or []]
    if not steps:
        return result
    cwd, log_dir = Path(cwd), Path(log_dir).resolve()
    folder = unique_dir(log_dir, lambda ident: f'fix-{ident}')
    env = build_env(env_cfg)

    def outside(name):
        return (not inside_root(cwd, name) or not (perimeter.allowed(name) or name in extra)
                or _is_link(cwd / name))

    undone, intact = set(), True
    snapshot = None
    try:
        with _own_scope():
            snapshot = _Snapshot(git, cwd, ref, folder)
        intact = False
        for number, step in enumerate(steps, 1):
            entry, output, result.cancelled = _run_one(step, number, cfg, cwd, log_dir, env, cancel)
            notes = []
            with _own_scope():
                back = set(snapshot.restore_git())
                put_back, kept = snapshot.undo(lambda name: outside(name) and not snapshot.exposed(name))
                back |= put_back
                shown = sorted(x for x in kept if snapshot.exposed(x))
                if entry['exit'] == 0 and shown:
                    entry['exit'] = -1
                    notes.append(f'The command changed the ignore rules: files that were ignored would become part '
                                 f'of the work: {shown[:20]}')
                if entry['exit'] == 0:
                    result.changed = sorted(kept)
                else:
                    snapshot.undo(lambda name: True)
                    result.ok, result.changed = False, []
                    notes.append('All the files are as they were before the project formatters.')
            undone |= back
            if back:
                notes.append(f'Changes outside the allowed paths, undone: {sorted(back)}')
            if notes:
                text = '\n' + '\n'.join(notes)
                output += text
                entry['tail'] = _tail(entry['tail'] + text)
            entry['undone'] = sorted(back)
            result.results.append(entry)
            _append_step(log_dir, entry, output, step=step)
            if not result.ok:
                break
        intact = True
    except BaseException:
        if snapshot is not None and not intact:
            try:
                with _own_scope():
                    snapshot.restore_git()
                    snapshot.undo(lambda name: True)
                intact = True
            except (OrchestratorError, OSError):
                pass  # the first problem is the one to report; the copies stay
        raise
    finally:
        if intact:
            try:
                _remove(folder)
            except OSError:
                pass  # only copies
    result.undone = sorted(undone)
    return result
