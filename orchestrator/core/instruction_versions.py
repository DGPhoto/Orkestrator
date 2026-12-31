"""Versions of the project instructions given to the agents (C68, docs/V41-M21.md).

The version is calculated from the content of the instruction files. A session works on a kept copy, so an edit
made meanwhile is used from the next session. Who may change the instructions follows from where they are read:
the engine starts a session only with texts of the project, never with those of a working copy, where an agent
writes.

Texts are passed as {name: text}, with None for a file that does not exist. A name is relative and is part of the
version: an absolute path would give another version on another computer.
"""
import re
import threading
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import NamedTuple

from . import modes
from .util import OrchestratorError, canonical_json, iso, read_json, sha256_bytes, write_json

KEY = 'instruction_versions'    # field of the task state: list of records, oldest first
FOLDER = 'instructions'         # kept copies, inside the state folder of the instance
VERSION = re.compile(r'[0-9a-f]{64}')
_writing = threading.Lock()     # two steps may keep the same version, with the same temporary file, at once


class InstructionsError(OrchestratorError):
    """The instructions cannot be used. The text says why."""


class Session(NamedTuple):
    record: dict                # to save in the task: version, at, role
    texts: MappingProxyType     # what the agent follows until the session ends


class Changes(NamedTuple):
    authorised: list            # changed in the project: used from the next session
    unauthorised: list          # changed only in the working copy: to be blocked


class _Unusable:
    """Content of a file of a working copy that cannot be compared: different from every text."""

    def __repr__(self):
        return 'UNUSABLE'


UNUSABLE = _Unusable()


# --- version
def _name(name):
    clean = str(name).replace('\\', '/')
    path = PurePosixPath(clean)
    if not path.parts or path.is_absolute() or PureWindowsPath(clean).drive or '..' in path.parts:
        raise InstructionsError(f'The name of an instructions file must be relative, without "..": {name}')
    return path.as_posix()


def _normal(texts):
    """The same texts with one form of names and line endings, which may differ between systems."""
    out = {}
    for name, text in texts.items():
        clean = _name(name)
        if clean in out:
            raise InstructionsError(f'The instructions file {clean} is listed twice')
        out[clean] = text.replace('\r\n', '\n').replace('\r', '\n') if isinstance(text, str) else text
    return out


def version_of(texts):
    """Version of the content: the same on every computer, whatever the order of the files."""
    return sha256_bytes(canonical_json(_normal(texts)).encode('utf-8'))


# --- reading
def read_files(paths, clones=()):
    """Texts of the instruction files of the project, from {name: path}. OSError or ModeProblem as ``modes.read_own``.

    ``clones``: folders where agents write. A file inside one of them, also through a link, is refused."""
    folders, out = [Path(c).resolve() for c in clones], {}
    for name, path in paths.items():
        real = Path(path).resolve()
        if any(real == f or f in real.parents for f in folders):
            raise InstructionsError(f'The instructions file {path} is in the working copy of a task, where an agent can '
                                    'change it. Move it to the folder of the project.')
        out[name] = modes.read_own(real)
    return _normal(out)


def read_clone(root, names):
    """Texts that the working copy ``root`` has now for ``names``, only to compare them. Never raises for the content:
    what an agent made unreadable, or a link that leaves the working copy, is UNUSABLE."""
    out = {}
    for name in map(_name, names):
        try:
            base = Path(root).resolve()
            real = (base / name).resolve()
            out[name] = modes.read_own(real) if base in real.parents else UNUSABLE
        except (FileNotFoundError, NotADirectoryError):
            out[name] = None
        except (OSError, RuntimeError, ValueError):      # ModeProblem and link loops are RuntimeError
            out[name] = UNUSABLE
    return out


# --- sessions
def _copy_path(state_dir, version):
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise InstructionsError(f'Not a version of the instructions: {version!r}')
    return Path(state_dir) / FOLDER / f'{version}.json'


def load(state_dir, version):
    """The kept texts of ``version``. InstructionsError if the copy is missing or is no longer the original."""
    path = _copy_path(state_dir, version)
    try:
        texts = read_json(path)['texts']
        whole = all(t is None or isinstance(t, str) for t in texts.values()) and version_of(texts) == version
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, InstructionsError) as ex:
        raise InstructionsError(f'The kept copy of the instructions is missing or damaged: {path}') from ex
    if not whole:
        raise InstructionsError(f'The kept copy of the instructions was changed: {path}')
    return texts


def begin(state_dir, role, texts, now):
    """Start a session of ``role`` with the present ``texts`` of the project. The copy is on the disk on return."""
    texts = _normal(texts)
    if not texts:
        raise InstructionsError('No instructions were given for the session')
    if not isinstance(role, str) or not role:
        raise InstructionsError('A session needs a role')
    version = version_of(texts)
    with _writing:
        try:
            load(state_dir, version)
        except InstructionsError:                       # new, or damaged: the right content is known here
            write_json(_copy_path(state_dir, version), {'texts': texts})
    return Session({'version': version, 'at': iso(now), 'role': role}, MappingProxyType(texts))


def resume(state_dir, record):
    """Go on with a session already started, also after a restart: same version, whatever the project has now."""
    found = _record(record)
    if found is None:
        raise InstructionsError('The task has no usable record of the instructions of this session')
    return Session(found, MappingProxyType(load(state_dir, found['version'])))


# --- changes
def compare(kept, project, clone=None):
    """What changed since a session started. ``kept``: its texts; ``project``: the texts of the project now;
    ``clone``: result of ``read_clone``. Text that the working copy received from the project is authorised."""
    kept, project, clone = _normal(kept), _normal(project), _normal(clone or {})
    return Changes(
        sorted(n for n in kept.keys() | project.keys() if kept.get(n) != project.get(n)),
        sorted(n for n, text in clone.items() if text != kept.get(n) and text != project.get(n)))


# --- state of the task
def _record(value):
    if (isinstance(value, dict) and isinstance(value.get('version'), str) and VERSION.fullmatch(value['version'])
            and all(isinstance(value.get(k), str) and value[k] for k in ('at', 'role'))):
        return dict(value)
    return None


def records(task_state):
    """Records of the task, oldest first. [] for a task of an earlier version; entries not readable are left out."""
    value = task_state.get(KEY) if isinstance(task_state, dict) else None
    return [r for r in map(_record, value if isinstance(value, list) else []) if r]


def last(task_state, role):
    """The record in use for ``role``, or None if it is not known."""
    return next((r for r in reversed(records(task_state)) if r['role'] == role), None)


def with_record(task_state, record):
    """The list to save in ``task_state[KEY]``. Sessions of a role with an unchanged version share the first record,
    so the list grows only when the instructions change."""
    found = _record(record)
    if found is None:
        raise InstructionsError('Not a record of the instructions')
    before = last(task_state, found['role'])
    out = records(task_state)
    return out if before and before['version'] == found['version'] else out + [found]
