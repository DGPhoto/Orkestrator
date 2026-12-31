"""Secrets for one agent only (M18, C60).

``session_environment`` is called each time a session of an agent starts. It reads the private file of
the secrets again and returns the environment of that one child process. The values are never put in
``os.environ``, so validation, git, hooks and the other agents cannot inherit them. They are only added,
in memory, to the patterns that clean the logs (``eventlog.SECRET_PATTERNS``, used by ``redact``, by the
history and by the reports).

Storage and limits: docs/V41-M18.md.
"""
import json
import os
import re
import stat
import threading
from pathlib import Path
from urllib.parse import quote

from . import eventlog
from .util import OrchestratorError

CHECK_PERMISSIONS = os.name != 'nt'     # on Windows the mode of a file does not tell who can read it
MAX_FILE_BYTES = 1024 * 1024
MIN_VALUE_LENGTH = 8                    # same as the log cleaning: a shorter text would hide normal words
_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
# Spaces, quotes, backslashes and characters outside ASCII are written differently in JSON or are cut by
# the filters of the history: the cleaning could then miss a part of the value.
_VALUE = re.compile(r'[!#-&(-\[\]-~]{%d,}' % MIN_VALUE_LENGTH)
_lock = threading.Lock()
_hidden = []                            # values given to the log cleaning, longest first


class AgentSecretError(OrchestratorError):
    """A secret cannot be given to the agent. The message names the secret, never its value."""


class SessionEnvironment(dict):
    """Environment of one child process. Its text form shows the names of the secrets and no value."""

    def __init__(self, values=(), secret_names=()):
        super().__init__(values)
        self.secret_names = tuple(secret_names)

    def __repr__(self):
        return f'<SessionEnvironment: {len(self)} variables, secrets: {", ".join(self.secret_names) or "none"}>'

    def copy(self):
        return SessionEnvironment(self, self.secret_names)

    def __or__(self, other):
        result = self.copy()
        result.update(other)
        return result


def session_environment(env, agent_id, names, path, project_dirs):
    """A copy of ``env`` (from ``build_env``) with the secrets ``names`` of ``agent_id``.

    ``path`` is the private file, ``project_dirs`` every folder that belongs to the project (repository,
    instance, task folders). Without names the file is not read. ``env`` is not changed."""
    names = [names] if isinstance(names, str) else list(names or ())
    if not names:
        return SessionEnvironment(env)
    if not all(isinstance(n, str) and _NAME.fullmatch(n) for n in names):
        # Not repeated in the message: somebody may have written the value in the place of the name.
        raise AgentSecretError(f'A secret name for agent {agent_id} is not valid. Use only letters, digits and '
                               '"_", and do not start with a digit.')
    result = SessionEnvironment(env, names)
    values = _read(path, agent_id, names, project_dirs)
    _hide(values.values())                  # before anybody can use them
    for name, value in values.items():
        for key in [k for k in result if k.upper() == name.upper()]:
            del result[key]                 # Windows does not distinguish upper and lower case
        result[name] = value
    return result


def _read(path, agent_id, names, project_dirs):
    who = f'Secret {", ".join(names)} for agent {agent_id}'
    raw = _read_private(path, who, project_dirs)
    # Errors are raised outside "except": a JSON or decoding error carries the content of the file.
    try:
        data = json.loads(raw.decode('utf-8-sig'))
    except (ValueError, RecursionError):
        data = None
    agents = data.get('agents') if isinstance(data, dict) else None
    if not isinstance(agents, dict):
        raise AgentSecretError(f'{who}: the secrets file is not valid. It must be JSON like '
                               '{"agents": {"<agent>": {"<NAME>": "<value>"}}}.')
    own = agents.get(agent_id)
    values = {}
    for name in names:
        if not isinstance(own, dict) or name not in own:
            raise AgentSecretError(f'Secret {name} for agent {agent_id}: it is not in the secrets file.')
        value = own[name]
        if not isinstance(value, str) or not _VALUE.fullmatch(value):
            raise AgentSecretError(f'Secret {name} for agent {agent_id}: the value cannot be used. It must be a text '
                                   f'of at least {MIN_VALUE_LENGTH} English letters, digits or symbols, without '
                                   'spaces, quotes or backslashes.')
        values[name] = value
    return values


def _read_private(path, who, project_dirs):
    """The content of the file, after the checks on its position, its type and who can read it."""
    if isinstance(project_dirs, (str, os.PathLike)):
        project_dirs = [project_dirs]
    project_dirs = [Path(d) for d in project_dirs or ()]
    if not project_dirs:
        raise AgentSecretError(f'{who}: the project folders are not known, so the position of the secrets file '
                               'cannot be checked.')
    if not path or not Path(path).is_absolute():
        raise AgentSecretError(f'{who}: the secrets file must be given with its full path.')
    problem, raw = None, b''
    try:
        named = Path(os.path.abspath(path))
        real = named.resolve()
        # Both: a link inside the project is refused, and so is a link that leads into it.
        if any(_inside(p, d) for p in (named, real) for d in project_dirs):
            problem = 'the secrets file is inside the project. Move it to a private folder outside'
        else:
            # O_NONBLOCK: never wait on a pipe. The checks are on the open file, not on its name.
            flags = os.O_RDONLY
            for flag in ('O_BINARY', 'O_NOFOLLOW', 'O_NONBLOCK', 'O_CLOEXEC'):
                flags |= getattr(os, flag, 0)
            fd = os.open(real, flags)
            try:
                problem = _refusal(os.fstat(fd))
                if problem is None:
                    with os.fdopen(fd, 'rb', closefd=False) as f:
                        raw = f.read(MAX_FILE_BYTES + 1)
            finally:
                os.close(fd)
        if len(raw) > MAX_FILE_BYTES:
            problem = 'the secrets file is too large'
    except FileNotFoundError:
        problem = 'the secrets file does not exist'
    except (OSError, ValueError, RuntimeError):     # RuntimeError: a loop of links, on older Python versions
        problem = 'the secrets file cannot be read. Check its path and its permissions'
    if problem:
        raise AgentSecretError(f'{who}: {problem}.')
    return raw


def _refusal(st):
    if not stat.S_ISREG(st.st_mode):
        return 'the secrets file is not a normal file'
    if st.st_nlink > 1:
        return 'the secrets file has a second name (hard link), which could be inside the project. Make a new copy'
    if CHECK_PERMISSIONS:
        if st.st_mode & 0o077:
            return 'other users of this computer can open the secrets file. Allow only its owner (chmod 600)'
        if st.st_uid not in (0, os.geteuid()):
            return 'the secrets file belongs to another user'
    return None


def _inside(path, folder):
    """Whether ``path`` is ``folder`` or below it, also with other upper/lower case or through links."""
    folders = {os.path.normcase(os.path.abspath(folder)), os.path.normcase(folder.resolve())}
    for p in (path, *path.parents):
        if os.path.normcase(p) in folders:
            return True
        try:
            if os.path.samefile(p, folder):
                return True
        except FileNotFoundError:
            pass                            # one of the two does not exist: they are not the same
    return False


def _hide(values):
    """Adds the values to the log cleaning. They stay until the engine stops: a session that still runs
    can write a value that has already been replaced in the file."""
    with _lock:
        for value in values:
            for text in (value, quote(value, safe='')):     # also as it is written in an address
                if text in _hidden:
                    continue
                # Before the general patterns, which could cut a value, and the longest first.
                at = next((i for i, other in enumerate(_hidden) if len(other) < len(text)), len(_hidden))
                _hidden.insert(at, text)
                eventlog.SECRET_PATTERNS.insert(at, re.compile(re.escape(text)))
