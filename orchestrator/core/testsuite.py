"""Named validation tests: isolated work copies, bounded parallelism and replay.

This is directory isolation for trusted configured commands, NOT an OS sandbox.
A parallel-safe test must not share databases, ports or other external state.
"""
import argparse
import concurrent.futures
import configparser
import glob
import os
import re
import shlex
import shutil
import stat
import sys
from contextvars import copy_context
from fnmatch import fnmatch, fnmatchcase
from pathlib import Path, PurePosixPath

from .procs import LOG_LABEL, CommandNotFound, run_process, unique_dir
from .util import safe_name, stamp
from .validation_progress import digest


def _below(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _lexically_inside(parent, target):
    # A relative link must never step out of a relocated root, even if it
    # re-enters the original root by name (../original_repo/file).
    depth = len(parent.parts)
    for part in target.parts:
        if part == '..':
            if depth == 0:
                return False
            depth -= 1
        elif part != '.':
            depth += 1
    return True


def _copy(source, dest, cancel, **kw):
    def copy_file(src, dst):
        if _cancelled(cancel):
            raise InterruptedError('copy cancelled')
        return shutil.copy2(src, dst)
    if _cancelled(cancel):
        raise InterruptedError('copy cancelled')
    return shutil.copytree(source, dest, copy_function=copy_file, **kw)


def _snapshot(source, dest, cancel=None):
    """Copy current files (including uncommitted/ignored inputs), not Git metadata.

    Relative internal links can be reproduced without sharing writable files.
    Reject absolute, dangling, external or ambiguous Windows reparse links.
    Never use hard links to the candidate or between test copies.
    """
    root = Path(source).resolve()
    for directory, dirs, files in os.walk(root, followlinks=False):
        if _cancelled(cancel):
            raise InterruptedError('isolated copy cancelled')
        dirs[:] = [n for n in dirs if n.casefold() != '.git']
        for name in dirs + [n for n in files if n.casefold() != '.git']:
            p = Path(directory) / name
            info = p.lstat()
            if p.is_symlink():
                target = Path(os.readlink(p))
                if (target.is_absolute() or target.drive or not _lexically_inside(p.parent.relative_to(root), target)
                        or not _below(p.resolve(strict=True), root)):
                    raise ValueError(f'Link that cannot be isolated: {p.relative_to(root)}')
                # Git metadata is excluded from copies, even if linked locally.
                if any(part.casefold() == '.git' for part in p.resolve(strict=True).relative_to(root).parts):
                    raise ValueError(f'Link to Git metadata: {p.relative_to(root)}')
            elif getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0):
                raise ValueError(f'Reparse point that cannot be isolated: {p.relative_to(root)}')
            elif not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise ValueError(f'Special file that cannot be isolated: {p.relative_to(root)}')
    _copy(root, dest, cancel, symlinks=True, ignore=lambda _d, names: [n for n in names if n.casefold() == '.git'])



def _retry_readonly_delete(root, fn, path, error):
    """Retry only deletion of a verified, local Windows read-only entry.

    Do not chmod a symlink/junction, traverse a reparse parent, or relax ACLs.
    Any second error propagates, so cleanup cannot become a false green gate.
    """
    if (not isinstance(error, PermissionError) or getattr(error, 'winerror', None) != 5
            or fn not in (os.unlink, os.remove, os.rmdir)):
        raise error
    p = Path(os.path.abspath(path))
    try:
        relative = p.relative_to(root)
    except ValueError:
        raise error
    # lstat every component without following links. The caller has already
    # drained the contained process group, and owns this private directory.
    current = root
    for part in ('', *relative.parts):
        current = current / part
        info = current.lstat()
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise error
    if not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_READONLY:
        raise error
    # Hard links made by a test might refer to files outside the private tree.
    if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
        raise error
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise error
    os.chmod(p, stat.S_IWRITE)
    fn(p)


def _remove_tree(path):
    if os.name != 'nt':
        shutil.rmtree(path)
        return
    root = Path(os.path.abspath(path))
    # Do not resolve the root: a test might have replaced it with a junction.
    info = root.lstat()
    if (not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise OSError(f'Unsafe folder for the cleanup: {root}')

    def onexc(fn, name, error):
        _retry_readonly_delete(root, fn, name, error)

    if sys.version_info >= (3, 12):
        shutil.rmtree(root, onexc=onexc)
    else:
        shutil.rmtree(root, onerror=lambda fn, name, exc: onexc(fn, name, exc[1]))

def suite_command(step):
    return 'test_suite:' + step['name']


def _cancelled(cancel):
    return cancel is not None and cancel.is_set()


# --- Which test files the parts of a suite select (F17) ---

NO_TESTS = 5            # exit code of pytest, and of unittest from Python 3.12, when they find no test
SHOWN_FILES = 10       # names in the message of a failure; the log of the suite has all of them
PYTEST_FILES = ('test_*.py', '*_test.py')
PYTEST_SKIPPED = ('*.egg', '.*', '_darcs', 'build', 'CVS', 'dist', 'node_modules', 'venv', '{arch}')
UNITTEST_FLAGS = ('-v', '--verbose', '-q', '--quiet', '--locals', '-f', '--failfast', '-c', '--catch', '-b', '--buffer')
PYTEST_FLAGS = ('-v', '--verbose', '-q', '--quiet', '-s', '-x', '--exitfirst', '-l', '--showlocals', '--strict',
                '--strict-markers', '--strict-config', '--no-header', '--no-summary', '--disable-warnings',
                '--disable-pytest-warnings', '--full-trace', '--cache-clear', '--no-cov', '--cov-append', '--cov-branch')
PYTEST_VALUES = ('-r', '-p', '-n', '--numprocesses', '--dist', '-W', '--tb', '--maxfail', '--color', '--durations',
                 '--durations-min', '--junitxml', '--junit-xml', '--cov-report', '--cov-config', '--cov-fail-under',
                 '--import-mode', '--capture', '--basetemp', '--timeout', '--show-capture', '--log-level',
                 '--log-cli-level', '--verbosity')


class Unreadable(Exception):
    """The files that a command tests cannot be known without running it."""


class _Words(argparse.ArgumentParser):
    """The options of a test program. An option that is not known makes the command unreadable."""

    def __init__(self, flags, values, **kw):
        super().__init__(add_help=False, **kw)
        for name in flags:
            self.add_argument(name, action='store_true', dest='_flag')
        for name in values:
            self.add_argument(name, dest='_value')

    def error(self, message):
        raise Unreadable(message)


def _unittest_words():
    words = _Words(UNITTEST_FLAGS, ('--durations',))
    words.add_argument('-s', '--start-directory', dest='start', default='.')
    words.add_argument('-p', '--pattern', default='test*.py')
    words.add_argument('-t', '--top-level-directory', dest='top')
    for name in ('start', 'pattern', 'top'):
        words.add_argument(name, nargs='?', default=argparse.SUPPRESS)
    return words


def _pytest_words():
    words = _Words(PYTEST_FLAGS, PYTEST_VALUES, allow_abbrev=False)
    words.add_argument('--cov', nargs='?', dest='_value')
    words.add_argument('--ignore', action='append', default=[])
    words.add_argument('--ignore-glob', action='append', default=[])
    words.add_argument('paths', nargs='*')
    return words


def _place(root, word):
    """A path of a command, relative to the project folder, with / ('' is the project folder)."""
    if Path(word).is_absolute():
        raise Unreadable(f'{word} is not a path relative to the project folder')
    try:
        relative = (root / word).resolve(strict=True).relative_to(root).as_posix()
    except (OSError, ValueError, RuntimeError):
        raise Unreadable(f'{word} is not in the project folder') from None
    return '' if relative == '.' else relative


def _steps_below(folder, name):
    """The names from ``folder`` down to a file; None if the file is not there."""
    folder, name = (os.path.normcase(x).replace('\\', '/') for x in (folder, name))
    try:
        return PurePosixPath(name).relative_to(folder).parts
    except ValueError:
        return None


def _family(pattern):
    """The names of which ``pattern`` takes a part: check_*.py for check_[a-l]*.py. None if it does not tell."""
    start = re.match(r'[^*?\[]*', pattern).group()
    if '_' in start[1:]:
        return start[:start.index('_', 1) + 1] + '*.py'
    if start:
        return start + '*.py' if start != pattern else None
    end = re.split(r'[*?\]]', pattern)[-1]
    return '*' + end[end.rindex('_'):] if '_' in end else None


def _unittest_files(root, words):
    """(function that says if a file is selected, [(folder, names that are tests there)])."""
    names = [w for w in words if w not in UNITTEST_FLAGS]
    if words and words[0].lower() == 'discover':
        a = _unittest_words().parse_args(words[1:])
    elif not names:                             # without names it looks for the tests, like discover
        a = _unittest_words().parse_args([])
    else:
        chosen = set()
        for word in names:
            # A name that is not a whole file (a class, an option such as -k) is refused here.
            place = _place(root, word if word.endswith('.py') else word.replace('.', '/') + '.py')
            chosen.add(place)
        return chosen.__contains__, []
    start = a.start
    if not (root / start).is_dir() and re.fullmatch(r'\w+(\.\w+)+', start):
        start = start.replace('.', '/')         # the name of a package
    folder = _place(root, start)
    if not (root / folder).is_dir():
        raise Unreadable(f'{a.start} is not a folder')

    def selects(name):
        below = _steps_below(folder, name)
        if not below or not re.match(r'[_a-z]\w*\.py$', below[-1], re.IGNORECASE):
            return False
        # unittest enters only the folders that are packages.
        parents = list(PurePosixPath(name).parents)[:len(below) - 1]
        return (fnmatch(PurePosixPath(name).name, a.pattern)
                and all((root / p / '__init__.py').is_file() for p in parents))
    return selects, [(folder, x) for x in ('test*.py', _family(a.pattern)) if x]


def _toml(text):
    try:
        import tomllib
    except ImportError:                         # Python 3.10
        if 'tool.pytest' in text:
            raise Unreadable('the settings of pytest in pyproject.toml need Python 3.11') from None
        return {}
    try:
        return tomllib.loads(text)
    except ValueError:
        raise Unreadable('pyproject.toml is not valid') from None


def _pytest_settings(root, places):
    """(folder of the settings file, its settings), found like pytest does, but only inside the project."""
    folders = [p if (root / p).is_dir() else PurePosixPath(p).parent.as_posix() for p in places]
    folder = PurePosixPath(os.path.commonpath(folders).replace('\\', '/') if all(folders) else '')
    for place in (folder, *folder.parents):
        for name in ('pytest.toml', '.pytest.toml', 'pytest.ini', '.pytest.ini', 'pyproject.toml', 'tox.ini',
                     'setup.cfg'):
            path = root / place / name
            if not path.is_file():
                continue
            if name.endswith('pytest.toml'):
                raise Unreadable(f'the settings in {name}')
            try:
                text = path.read_text(encoding='utf-8-sig')
            except (OSError, ValueError):
                raise Unreadable(f'{name} cannot be read') from None
            if name == 'pyproject.toml':
                tool = _toml(text).get('tool')
                table = tool.get('pytest') if isinstance(tool, dict) else None
                if table is None:
                    continue
                if (not isinstance(table, dict) or set(table) != {'ini_options'}
                        or not isinstance(table['ini_options'], dict)):
                    raise Unreadable('the settings of pytest in pyproject.toml')
                return place, table['ini_options']
            ini = configparser.ConfigParser(interpolation=None, strict=False, allow_no_value=True)
            try:
                ini.read_string(text)
            except configparser.Error:
                if 'pytest' not in text and 'pytest' not in name:
                    continue
                raise Unreadable(f'{name} is not valid') from None
            section = 'tool:pytest' if name == 'setup.cfg' else 'pytest'
            if ini.has_section(section):
                return place, dict(ini[section])
            if name.endswith('pytest.ini'):
                return place, {}
    return folder, {}


def _split(value):
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return value
    try:
        return shlex.split(value or '')
    except (ValueError, AttributeError, TypeError):
        raise Unreadable('the settings of pytest') from None


def _pytest_files(root, words, files, env):
    """Like ``_unittest_files``, for pytest with the settings of the project."""
    typed = _pytest_words().parse_intermixed_args(words)
    base, settings = _pytest_settings(root, [_place(root, p) for p in typed.paths] or [''])
    a = _pytest_words().parse_intermixed_args(
        [*_split(settings.get('addopts')), *_split(env.get('PYTEST_ADDOPTS')), *words])
    names = _split(settings.get('python_files')) or list(PYTEST_FILES)
    skipped = _split(settings.get('norecursedirs')) or list(PYTEST_SKIPPED)
    if any('/' in x or '\\' in x for x in names + skipped):
        raise Unreadable('the settings of pytest')
    for name in files:
        if PurePosixPath(name).name == 'conftest.py':
            try:
                text = (root / name).read_text(encoding='utf-8', errors='replace')
            except OSError:
                raise Unreadable(f'{name} cannot be read') from None
            if re.search(r'collect_ignore|pytest_ignore_collect|pytest_collect_(file|directory)', text):
                raise Unreadable(f'{name} chooses the files')
    paths = a.paths
    if not paths and base == PurePosixPath():
        paths = [os.path.relpath(found, root) for word in _split(settings.get('testpaths'))
                 for found in glob.glob(os.path.join(glob.escape(str(root)), word), recursive=True)]
    places = [_place(root, word) for word in paths or ['.']]     # file.py::name is refused: not a whole file
    ignored = [Path(os.path.normpath(root / x)) for x in a.ignore]
    ignored_globs = [os.path.normpath(root / x) for x in a.ignore_glob]

    def selects(name):
        path = root / name
        above = [root / p for p in PurePosixPath(name).parents][:-1]
        if any(p in ignored or any(fnmatch(str(p), g) for g in ignored_globs) for p in (path, *above)):
            return False
        for place in places:
            below = _steps_below(place, name)
            if below == ():
                return True                     # the file itself: its name does not matter
            if (below and any(fnmatch(below[-1], n) for n in names)
                    and not any(fnmatch(folder, n) for folder in below[:-1] for n in skipped)):
                return True
        return False
    return selects, [('', n) for n in names]


def _selection(command, root, files, env):
    """What ``command`` tests, without running it. ``Unreadable`` if it is not a plain unittest or pytest."""
    program = re.split(r'[/\\]', command[0])[-1].lower().removesuffix('.exe')
    words = list(command[1:])
    if program in ('pytest', 'py.test'):
        return _pytest_files(root, words, files, env)
    if not re.fullmatch(r'(python|pypy|py)[\d.]*w?', program):
        raise Unreadable(f'program {program}')
    while words and words[0] != '-m':
        word = words.pop(0)
        if word in ('-W', '-X') and words:
            words.pop(0)
        elif not re.fullmatch(r'-[bBdEIOPqsSuv]+|-[WX].+|-\d[\d.]*(-\d+)?', word):
            raise Unreadable(f'program {program} {word[:40]}')
    module = words[1] if len(words) > 1 else ''
    if module == 'unittest':
        return _unittest_files(root, words[2:])
    if module in ('pytest', 'py.test'):
        return _pytest_files(root, words[2:], files, env)
    raise Unreadable(f'program {program} -m {module}' if module else f'program {program}')


def _project_files(root, log_dir, env, cancel):
    """The files of the working copy, with /. Those that git ignores are not part of the project."""
    if (root / '.git').exists():
        try:
            r = run_process(['git', '-c', 'core.fsmonitor=false', 'ls-files', '-z', '--cached', '--others',
                             '--exclude-standard'], root, log_dir, 'files', timeout=120, env=env, cancel=cancel)
        except CommandNotFound:
            r = None
        if r is not None and r.returncode == 0 and not (r.timed_out or r.cancelled):
            for path in (r.stdout_path, r.stderr_path):
                try:
                    Path(path).unlink()
                except OSError:
                    pass                        # held by another program (Windows)
            return sorted({n for n in r.stdout.split('\0') if n and (root / n).is_file()})
    found = []
    for directory, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in ('__pycache__', 'node_modules') and not d.startswith('.')
                   and not os.path.isfile(os.path.join(directory, d, 'pyvenv.cfg'))]
        found += [(Path(directory) / n).relative_to(root).as_posix() for n in names]
    return sorted(found)


def suite_coverage(step, root, files, env, others=()):
    """Compare the test files of the project with those that the parts of a divided suite select.

    ``files``: all the files of the project. ``others``: the checks of the project; a file that another one
    selects is not missing. Return ``missing`` (files), ``twice`` ({file: parts}), ``unread`` ({part: reason})
    and ``empty`` (parts that select no file, while another part has something to run).
    With a part that cannot be read, ``missing`` holds files that this part may still run.
    """
    root = Path(root).resolve()
    parts, unread = {}, {}
    families = [('', 'test_*.py')]
    for case in step['tests']:
        try:
            parts[case['name']], names = _selection(case['command'], root, files, env)
            families += names
        except Unreadable as ex:
            unread[case['name']] = str(ex)
    if not parts:
        return {'missing': [], 'twice': {}, 'unread': unread, 'empty': []}
    elsewhere = []
    for other in others:
        if other['name'] == step['name'] or other.get('type') == 'http_smoke':
            continue
        for case in other['tests'] if other.get('type') == 'test_suite' else [other]:
            try:
                elsewhere.append(_selection(case['command'], root, files, env)[0])
            except Unreadable:
                pass
    missing, twice, used = [], {}, set()
    for name in files:
        chosen = [part for part, selects in parts.items() if selects(name)]
        used.update(chosen)
        if len(chosen) > 1:
            twice[name] = chosen
        if chosen or any(fnmatchcase(name, x) for x in step.get('ignored_tests', [])):
            continue
        if (any(_steps_below(folder, name) and fnmatch(PurePosixPath(name).name, x) for folder, x in families)
                and not any(selects(name) for selects in elsewhere)):
            missing.append(name)
    # A suite in which no part has a file tests nothing: no part of it is excused.
    empty = [part for part in parts if part not in used] if used or unread else []
    return {'missing': missing, 'twice': twice, 'unread': unread, 'empty': empty}


def _some(names):
    more = len(names) - SHOWN_FILES
    return ', '.join(names[:SHOWN_FILES]) + (f' and {more} more' if more > 0 else '')


def _coverage_notes(found):
    """(lines for the log, warning or None)."""
    notes, warning = [], None
    if found['twice']:
        warning = 'WARNING: test files selected by more than one part run more than once: ' + _some(
            [f'{name} ({", ".join(parts)})' for name, parts in found['twice'].items()])
        notes.append(warning)
    if found['unread']:
        note = ('NOTE: it cannot be checked that the parts run every test file. The files of these parts cannot be '
                'read from their commands: ' + '; '.join(f'{n} ({why})' for n, why in found['unread'].items()) + '.')
        if found['missing']:
            note += ' No other part selects: ' + ', '.join(found['missing']) + '.'
        notes.append(' '.join(note.split()))
    return notes, warning


def _refuse_gap(step, missing, notes, result, summary):
    """The result of a suite that leaves test files out: nothing was run."""
    count = f'{len(missing)} test files are' if len(missing) > 1 else '1 test file is'
    head = f'{count} not selected by any part of "{step["name"]}". No test was run.'
    fix = ('Fix: in validation.steps of project.json add a part that selects them, or widen the pattern of a part. '
           'A file that is not a test can be renamed, or listed in "ignored_tests" of this step.')
    # Below the phase of the tests: once every file is selected, failing tests are a step forward.
    result.update(exit=1, tail=f'{head}\nNot selected: {_some(missing)}\n{fix}', progress={
        'profile': digest(step), 'phase': -1, 'stage': 'suite_coverage',
        'metric': {'kind': 'suite_coverage', 'ids': {digest(n): 1 for n in missing}}})
    summary.write_text('\n'.join([*notes, head, *(f'- {n}' for n in missing), fix]) + '\n', encoding='utf-8')
    return result


def _case(case, index, snapshot, directory, env, timeout, cancel):
    name = case['name']
    root = directory / f'case-{index:04d}-{safe_name(name)}'
    root.mkdir()
    work, tmp = root / 'work', root / 'tmp'
    result = {'name': name, 'command': ' '.join(case['command']), 'exit': -1,
              'log': '', 'stderr_log': '', 'tail': '', 'complete': False, 'directory': str(root)}
    if _cancelled(cancel):
        result['tail'] = 'cancelled'
        return result
    # Each child gets its own copy and temporary location. A failure during
    # preparation must not be interpreted as a complete test result.
    try:
        _copy(snapshot, work, cancel, symlinks=True)
        tmp.mkdir()
    except (OSError, ValueError) as ex:
        result['tail'] = f'The isolated folder could not be prepared: {ex}'
        return result
    run_env = {**env, 'TMPDIR': str(tmp), 'TMP': str(tmp), 'TEMP': str(tmp),
               'PWD': str(work), 'XDG_CACHE_HOME': str(tmp / 'cache')}
    command = list(case['command'])
    executable = Path(command[0])
    if not executable.is_absolute() and ('/' in command[0] or '\\' in command[0]):
        path = (work / executable).resolve()
        if not _below(path, work):
            result['tail'] = 'The relative program is outside the isolated folder'
            return result
        command[0] = str(path)
    # The caller copies the process registry ContextVar into EACH worker.
    # If process containment raises, let it propagate and retain the work
    # directory for recovery instead of deleting a possibly live cwd.
    try:
        r = run_process(command, work, root, 'test', timeout=case.get('timeout_seconds', timeout),
                        env=run_env, cancel=cancel)
    except CommandNotFound as ex:
        result['tail'] = str(ex)
    else:
        result.update(exit=-1 if r.timed_out or r.cancelled else r.returncode,
                      log=str(r.stdout_path), stderr_log=str(r.stderr_path), duration_seconds=r.duration,
                      tail=(r.stdout + ('\n[stderr]\n' + r.stderr if r.stderr else ''))[-1800:] +
                      ('\n[timeout]' if r.timed_out else ''), complete=r.returncode >= 0 and not (r.timed_out or r.cancelled))
    try:
        _remove_tree(work)
        _remove_tree(tmp)
    except OSError as ex:
        # No successful gate if isolated workspace cleanup is uncertain.
        result.update(exit=-1, complete=False, tail=result['tail'] + f'\nThe folder could not be removed: {ex}')
    return result


def _execute(cases, snapshot, directory, env, timeout, workers, cancel):
    """Run contiguous parallel-safe cases in bounded batches; exclusive cases
    are barriers. Results remain in original configured order, not finish order.
    """
    results = []
    batch = []

    def flush():
        if not batch:
            return
        if workers == 1:
            for i, case in batch:
                results.append(_case(case, i, snapshot, directory, env, timeout, cancel))
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                # Keep at most `workers` cases submitted, even for large suites.
                # Containment exceptions propagate BEFORE launching replacements.
                pending, completed = {}, {}
                remaining = iter(batch)

                def submit_next():
                    item = next(remaining, None)
                    if item is not None:
                        i, case = item
                        future = pool.submit(copy_context().run, _case, case, i, snapshot,
                                             directory, env, timeout, cancel)
                        pending[future] = i

                for _ in range(min(workers, len(batch))):
                    submit_next()
                while pending:
                    done, _ = concurrent.futures.wait(pending, return_when=concurrent.futures.FIRST_COMPLETED)
                    for future in done:
                        completed[pending.pop(future)] = future.result()
                    for _ in done:
                        submit_next()
                results.extend(completed[i] for i, _ in batch)
        batch.clear()

    for i, case in cases:
        if case.get('parallel_safe', False):
            batch.append((i, case))
        else:
            flush()
            results.append(_case(case, i, snapshot, directory, env, timeout, cancel))
    flush()
    return results


def run_suite(step, cwd, log_dir, env, timeout, cancel=None, only=None, others=()):
    """Run all named cases, or all previous failures only. Failed-first can
    never satisfy validation_ok; normal validation must still follow it.

    A full run starts only if the parts select every test file (F17).
    ``others``: the configured checks, which may select the files left.
    """
    cases = step['tests']
    known = {case['name'] for case in cases}
    chosen = set(only) if only is not None else known
    base = Path(log_dir).resolve()
    if _below(base, Path(cwd).resolve()):
        raise ValueError('The folder for the test logs must be outside the project folder')
    # Short id and name, created exclusively (V31, V4UX-24): long Windows paths stay under 260 characters.
    now, name = stamp(), safe_name(step['name'])[:LOG_LABEL]
    directory = unique_dir(base, lambda ident: f'{now}-{ident}-suite-{name}')
    summary = directory / 'summary.log'
    snapshot = directory / 'snapshot'
    result = {'name': step['name'], 'command': suite_command(step), 'exit': -1,
              'log': str(summary), 'tail': '', 'failed_tests': [], 'test_results': [],
              'focused': only is not None}
    if not chosen or not chosen <= known or _cancelled(cancel):
        result['tail'] = 'The selection of tests is not valid or was cancelled'
        summary.write_text(result['tail'], encoding='utf-8')
        return result
    notes = []
    # Also for the tests that failed before: a part may have lost its only file since then.
    files = _project_files(Path(cwd).resolve(), directory, env, cancel)
    found = suite_coverage(step, cwd, files, env, others)
    if only is None:
        notes, warning = _coverage_notes(found)
        if warning:
            result['warning'] = warning
        if found['missing'] and not found['unread'] and not _cancelled(cancel):
            return _refuse_gap(step, found['missing'], notes, result, summary)
    try:
        _snapshot(cwd, snapshot, cancel)
    except (OSError, ValueError, RuntimeError) as ex:
        result['tail'] = f'The isolated copy is not available: {ex}'
        summary.write_text(result['tail'], encoding='utf-8')
        return result
    results = _execute([(i, c) for i, c in enumerate(cases) if c['name'] in chosen], snapshot,
                       directory, env, timeout, step.get('parallelism', 1), cancel)
    # The last part of a complete division is often empty: finding no test is then the correct result.
    # A part that has files, or that cannot be read, still fails with this code.
    empty = [r['name'] for r in results
             if r['name'] in found['empty'] and r['complete'] and r['exit'] in (0, NO_TESTS)]
    for r in results:
        if r['name'] in empty:
            r['exit'] = 0
    failed = [r for r in results if r['exit'] != 0]
    result['test_results'] = [{k: v for k, v in r.items() if k != 'tail'} for r in results]
    result['failed_tests'] = [r['name'] for r in failed]
    result['exit'] = 1 if failed else 0
    try:
        _remove_tree(snapshot)
    except OSError as ex:
        result['exit'] = -1
        result['tail'] = f'The isolated copy could not be removed: {ex}\n'
    complete = (len(results) == len(chosen) and all(r['complete'] for r in results)
                and not _cancelled(cancel) and result['exit'] in (0, 1))
    if not complete:
        result['exit'] = -1
    if failed and complete:
        result['progress'] = {'profile': digest(step), 'phase': 0, 'stage': 'test_suite',
                              'metric': {'kind': 'test_suite', 'ids': {digest(r['name']): 1 for r in failed}}}
    lines = [*notes, f'{"FAILED-FIRST" if only is not None else "FULL"}: {len(results)} test, {len(failed)} failed']
    for r in results:
        lines.append(f'{r["name"]}: exit={r["exit"]} · stdout={r["log"]} · stderr={r["stderr_log"]}')
        if r['name'] in empty:
            lines.append(f'part {r["name"]}: no test file yet. This is not a failure.')
        if r['exit'] != 0:
            lines.append(r['tail'])
    details = '\n'.join(lines) + '\n' + result['tail']
    summary.write_text(details, encoding='utf-8')
    result['tail'] = details[-4500:]
    return result
