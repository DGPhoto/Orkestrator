"""Check and try an AI agent that uses a model on this computer or on a trusted network (M08, D24).

``check_local_agent`` yields a ``Finding`` for each result, while it works: the model server, the model, the program and,
only if the person agrees, a short trial. The trial uses a small sample project made for it, never the project of the
person: the path of a project is not even a parameter here. Everything it creates is removed at the end.
"""
import http.client
import ipaddress
import json
import os
import queue
import shutil
import socket
import ssl
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

from ..adapters import base, make_adapter
from ..core.procs import CommandNotFound, build_env, process_scope
from ..core.storage import ENGINE_IDENTITY
from ..core.util import OrchestratorError

# What a finding is about. Each one has its own message.
SERVER_OK, MODEL_OK, PROGRAM_OK, TRIAL_OK = 'server_ok', 'model_ok', 'program_ok', 'trial_ok'
NETWORK_NOTE, LOGS_NOTE = 'network_note', 'logs_note'
NOT_LOCAL = 'server_not_local'
BAD_SETTINGS = 'server_settings'
SERVER_DOWN = 'server_not_answering'
SERVER_REFUSED = 'server_refused'           # it answers, but wants a key
SERVER_UNKNOWN = 'server_not_recognized'    # it answers, but not as this kind of server
MODEL_NOT_SET = 'model_not_set'
MODEL_MISSING = 'model_missing'
PROGRAM_MISSING = 'program_missing'
PROGRAM_FAILED = 'program_failed'
NO_CHANGE = 'no_file_change'
BAD_MESSAGE = 'invalid_final_message'
TIME_LIMIT = 'time_limit'
CANCELLED = 'trial_cancelled'
TRIAL_SKIPPED = 'trial_skipped'
TRIAL_NOT_READY = 'trial_not_ready'         # the sample project could not be prepared
LEFT_BEHIND = 'trial_folder_left'

OLLAMA, LM_STUDIO, OPENAI = 'ollama', 'lmstudio', 'openai'
LABELS = {OLLAMA: 'Ollama', LM_STUDIO: 'LM Studio', OPENAI: 'an OpenAI-compatible server'}
DEFAULT_URLS = {OLLAMA: 'http://localhost:11434', LM_STUDIO: 'http://localhost:1234/v1'}
START = {OLLAMA: 'Start Ollama, then try again.',
         LM_STUDIO: 'Open LM Studio and start its local server, then try again.',
         OPENAI: 'Start the model server and check its address, then try again.'}

ANSWER_SECONDS = 10         # for the whole answer of the server
TRIAL_SECONDS = 600         # a local model can need minutes only to load
ANSWER_BYTES = 8 * 1024 * 1024
GIT_SECONDS = 60

NETWORK_TEXT = ('This check cannot prove on which networks the model server listens: also a server with a local address '
                'can accept connections from other computers. Make sure that it listens only on this computer or on a '
                'network you trust.')
LOGS_TEXT = 'The logs of Orkestrator stay on this computer.'

SAMPLE = 'sample.txt'
BEFORE = 'Sample file of a short trial.\ncolor: red\nDo not change this line.\n'
AFTER = BEFORE.replace('red', 'blue')
PROMPT = f"""This is a short trial in a sample project. Work only in the current folder.

1. In the file {SAMPLE} replace the line "color: red" with "color: blue". Change nothing else and create no files.
2. Then write the final message: one short sentence that says what you did and, alone on the last line,
the text between quotes, without the quotes: "STATUS: DONE"

If a JSON reply with a schema is required, use instead: status "DONE", your sentence in report, category "technical",
an empty list in options and empty texts in question and recommendation.
"""


class Finding(NamedTuple):
    """``finding[1:]`` is (level, message, fix), as the checks of ``ork doctor`` yield them."""
    kind: str
    level: str
    message: str
    fix: str = None


@dataclass
class Server:
    """The model server in the settings. ``url`` may be left out for Ollama and LM Studio."""
    kind: str
    model: str = ''
    url: str = ''
    api_key: str = field(default='', repr=False)


class _Settings(ValueError):
    pass


def _plain(text, limit=300):
    """Text of a server or of a program on one line, without characters that could control the terminal."""
    text = ' '.join(''.join(c if c.isprintable() else ' ' for c in str(text)).split())
    return text if len(text) <= limit else text[:limit - 3] + '...'


# --- the model server -----------------------------------------------------------------------------

def _address(server):
    """(split address, path of the list of the models). The messages never show a value that can be a password."""
    if server.kind not in LABELS:
        raise _Settings(f'The kind of model server is not known. Use one of: {", ".join(LABELS)}.')
    text = (server.url or DEFAULT_URLS.get(server.kind, '')).strip()
    try:
        url = urlsplit(text)
        good = (url.scheme in ('http', 'https') and url.hostname and url.port != 0
                and text.isascii() and text.isprintable() and ' ' not in text)
    except ValueError:
        good = False
    if not good:
        raise _Settings('The address of the model server is missing or not valid.')
    if url.username is not None or url.password is not None:
        raise _Settings('The address of the model server contains a user name or a password.')
    if server.api_key and not (server.api_key.isascii() and server.api_key.isprintable()):
        raise _Settings('The key of the model server contains characters that are not allowed.')
    path = url.path.rstrip('/')
    if server.kind == OLLAMA:       # its OpenAI-compatible address is often the one in the settings
        return url, path.removesuffix('/v1').removesuffix('/api') + '/api/tags'
    return url, (path or '/v1') + '/models'


def _shown(url):
    host = f'[{url.hostname}]' if ':' in url.hostname else url.hostname
    return f'{url.scheme}://{host}' + (f':{url.port}' if url.port else '')


def is_local(host):
    """True only if the name or the number certainly means this computer. No name is looked up."""
    host = (host or '').rstrip('.').lower()
    if host == 'localhost' or host.endswith('.localhost'):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return (getattr(ip, 'ipv4_mapped', None) or ip).is_loopback


def _get(url, path, api_key, limit):
    """(status, body) within ``limit`` seconds for the whole answer. No proxy and no redirect: the request, and the
    key in it, reach only the address in the settings."""
    secure = url.scheme == 'https'
    conn = (http.client.HTTPSConnection if secure else http.client.HTTPConnection)(
        url.hostname, url.port or (443 if secure else 80), timeout=limit)
    headers = {'Accept': 'application/json'}
    if api_key:
        headers['Authorization'] = 'Bearer ' + api_key
    answers = queue.Queue()

    def ask():
        try:
            conn.request('GET', path, headers=headers)
            response = conn.getresponse()
            answers.put((response.status, response.read(ANSWER_BYTES + 1)))
        except Exception as ex:         # given to the caller, in the other thread
            answers.put(ex)
        finally:
            conn.close()

    # The time limit of a socket starts again at each piece of the answer: a thread gives a limit to the whole.
    threading.Thread(target=ask, name='model-server-check', daemon=True).start()
    try:
        answer = answers.get(timeout=limit)
    except queue.Empty:
        sock = conn.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)     # the thread ends too
            except OSError:
                pass
        raise TimeoutError from None
    if isinstance(answer, Exception):
        raise answer
    return answer


def _why(ex, limit):
    if isinstance(ex, TimeoutError):
        return f'no complete answer within {limit:g} seconds'
    if isinstance(ex, ConnectionRefusedError):
        return 'no program accepts connections there'
    if isinstance(ex, socket.gaierror):
        return 'the name of the computer was not found'
    if isinstance(ex, ssl.SSLError):
        return 'the secure connection could not be verified'
    return 'the connection did not work'


def _model_names(kind, body):
    """Names in the list of the models; None if the answer is not such a list."""
    group, name = ('models', 'name') if kind == OLLAMA else ('data', 'id')
    try:
        names = [row[name] for row in json.loads(body.decode('utf-8-sig'))[group] or []]
    except (ValueError, KeyError, TypeError, RecursionError):
        return None
    return names if all(isinstance(n, str) for n in names) else None


def _has_model(kind, wanted, names):
    if kind != OLLAMA:
        return wanted in names

    def full(name):                     # Ollama adds ":latest" to a name without a version
        name = name.lower()
        return name if ':' in name.rpartition('/')[2] else name + ':latest'
    return full(wanted) in map(full, names)


def _unknown(kind, shown):
    return Finding(SERVER_UNKNOWN, 'ERROR',
                   f'A server answers at {shown}, but not with a list of models as {LABELS[kind]} does.',
                   'Check the kind and the address of the model server.')


def _missing_model(server, names):
    model = _plain(server.model)
    found = ', '.join(_plain(n, 80) for n in names[:10]) + (f' and {len(names) - 10} more' if len(names) > 10 else '')
    fixes = {OLLAMA: f'Download it with: ollama pull {model}',
             LM_STUDIO: 'Download it in LM Studio and load it, or correct the name of the model.',
             OPENAI: 'Load it in the model server, or correct the name of the model.'}
    return Finding(MODEL_MISSING, 'ERROR', f'The model server does not have the model "{model}". '
                   + (f'It has: {found}.' if names else 'It has no models.'), fixes[server.kind])


def check_server(server, limit=ANSWER_SECONDS):
    """Yield the findings about the server and its model. It asks only for the list of the models."""
    try:
        url, path = _address(server)
    except _Settings as ex:
        yield Finding(BAD_SETTINGS, 'ERROR', str(ex),
                      'Use an address like http://localhost:8000/v1, without a user name or a password. '
                      'Write the key, if there is one, on one line.')
        return
    shown = _shown(url)
    if not is_local(url.hostname):
        yield Finding(NOT_LOCAL, 'WARN',
                      f'The address of the model server ({shown}) is not an address of this computer only: your code can '
                      'leave this computer.' + (' The connection is not encrypted.' if url.scheme == 'http' else ''),
                      'Use it only on a network you trust, or use a server on this computer (localhost).')
    yield Finding(NETWORK_NOTE, 'OK', NETWORK_TEXT)
    yield Finding(LOGS_NOTE, 'OK', LOGS_TEXT)
    try:
        status, body = _get(url, path, server.api_key, limit)
    except OSError as ex:
        yield Finding(SERVER_DOWN, 'ERROR', f'The model server does not answer at {shown}: {_why(ex, limit)}.',
                      START[server.kind])
        return
    except (http.client.HTTPException, ValueError):     # something answered, but it is not a web server
        yield _unknown(server.kind, shown)
        return
    if status in (401, 403):
        yield Finding(SERVER_REFUSED, 'ERROR', f'The model server at {shown} refused the request: it wants a valid key.',
                      'Check the key of the model server.')
        return
    names = _model_names(server.kind, body) if status == 200 and len(body) <= ANSWER_BYTES else None
    if names is None:
        yield _unknown(server.kind, shown)
        return
    yield Finding(SERVER_OK, 'OK', f'The model server answers at {shown}')
    if not server.model:
        yield Finding(MODEL_NOT_SET, 'WARN', 'No model is written in the settings, so it could not be checked.',
                      'Write the name of the model.')
    elif _has_model(server.kind, server.model, names):
        yield Finding(MODEL_OK, 'OK', f'The model server has the model "{_plain(server.model)}"')
    else:
        yield _missing_model(server, names)


# --- the program ----------------------------------------------------------------------------------

def _program(agent):
    command = (agent.get('commands') or {}).get('code') or agent.get('command') or ['']
    return str(command[0])


def _no_program(program):
    return Finding(PROGRAM_MISSING, 'ERROR', f'The program "{_plain(program)}" was not found.' if program
                   else 'The settings of the agent do not name a program.',
                   'Install it, or correct the command of the agent.')


def check_program(agent, which=shutil.which):
    """Finding about the program that writes the code. It is not started."""
    program = _program(agent)
    if not program or not which(program):
        return _no_program(program)
    return Finding(PROGRAM_OK, 'OK', f'The program "{_plain(program)}" is installed')


# --- the trial ------------------------------------------------------------------------------------

PLACES = ('PWD', 'OLDPWD', 'INIT_CWD')


def _trial_env(env_cfg):
    """The environment settings of the agent, without what could lead git or the program to another folder."""
    env_cfg = env_cfg or {}
    kept = {k: v for k, v in (env_cfg.get('set') or {}).items()
            if not k.upper().startswith('GIT_') and k.upper() not in PLACES}
    return {**env_cfg, 'set': kept, 'remove_prefixes': [*(env_cfg.get('remove_prefixes') or []), 'GIT_'],
            'remove': [*(env_cfg.get('remove') or []), *PLACES]}


def _make_clone(root, env_cfg):
    """A sample project and its clone, both in ``root``. The git settings of the person are not used."""
    source, clone, settings = root / 'sample', root / 'clone', root / 'gitconfig'
    settings.write_bytes(b'')
    env = build_env(env_cfg, extra={'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': str(settings)})
    git = shutil.which('git')
    if not git:
        raise FileNotFoundError('git')

    def run(cwd, *args):
        subprocess.run([git, '-c', f"user.name={ENGINE_IDENTITY['name']}",
                        '-c', f"user.email={ENGINE_IDENTITY['email']}", '-c', 'core.autocrlf=false', *args],
                       cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=GIT_SECONDS, check=True)
    source.mkdir()
    (source / SAMPLE).write_bytes(BEFORE.encode())
    run(source, 'init', '-q', '--template=')
    run(source, 'add', SAMPLE)
    run(source, 'commit', '-q', '-m', 'Sample project')
    run(root, 'clone', '-q', '--template=', str(source), str(clone))
    return clone


def _change(clone):
    """'done', 'none' or 'other': what happened to the sample file."""
    path = clone / SAMPLE
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 10_000:
            return 'other'
        lines = path.read_bytes().decode('utf-8-sig').rstrip().splitlines()
    except (OSError, ValueError):
        return 'other'
    if lines == AFTER.splitlines():
        return 'done'
    return 'none' if lines == BEFORE.splitlines() else 'other'


def _link(path):
    info = os.lstat(path)       # 0x400: on Windows also a junction leads to another folder
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & 0x400)


def _make_removable(root):
    """Read-only files and folders (git makes some) can be removed again. Links are never followed."""
    os.chmod(root, 0o700)
    for folder, names, files in os.walk(root):
        for name in list(names):
            path = os.path.join(folder, name)
            if _link(path):
                names.remove(name)
            else:
                os.chmod(path, 0o700)
        if os.name == 'nt':         # elsewhere only the folder counts
            for name in files:
                path = os.path.join(folder, name)
                if not _link(path):
                    os.chmod(path, stat.S_IWRITE)


def _remove(root, attempts=10):
    """True if ``root`` no longer exists. Windows can keep a file busy for a moment after its program ended."""
    for n in range(attempts):
        try:
            _make_removable(root)
            shutil.rmtree(root)
        except OSError:
            pass
        if not os.path.lexists(root):
            return True
        if n < attempts - 1:
            time.sleep(.2)
    return False


def _judge(res, clone, limit):
    if res.kind == base.TIMEOUT:
        return [Finding(TIME_LIMIT, 'ERROR', f'The trial did not end within {limit:g} seconds and was stopped.',
                        'Use a smaller or faster model, or try again: the first time the model may still be loading.')]
    if res.kind == base.CANCELLED:
        return [Finding(CANCELLED, 'WARN', 'The trial was stopped before the end.')]
    if res.kind not in (base.OK, base.INVALID_OUTPUT):
        lines = [line for line in (res.detail or res.text or '').splitlines() if line.strip()]
        return [Finding(PROGRAM_FAILED, 'ERROR', f'The program ended with an error (code {res.exit_code}).'
                        + (f' It wrote: {_plain(lines[-1])}' if lines else ''),
                        'Start the program by hand and check that it can use the model.')]
    out, change = [], _change(clone)
    if change != 'done':
        out.append(Finding(NO_CHANGE, 'ERROR', 'The program did not change the file of the trial.' if change == 'none'
                           else 'The program did not make the requested change: the file of the trial is not as expected.',
                           'Check that the program may change files, or use a model that can use tools.'))
    status = (res.structured or {}).get('status')
    if res.kind == base.INVALID_OUTPUT or status != 'DONE':
        why = _plain(res.detail) if res.kind == base.INVALID_OUTPUT else f'it says {status}, not DONE'
        out.append(Finding(BAD_MESSAGE, 'ERROR', f'The final message of the program is not valid: {why}.',
                           'Use a stronger model, or check that the program writes only its final message as output.'))
    return out or [Finding(TRIAL_OK, 'OK', 'Trial passed: the agent changed a file and wrote a valid final message')]


def _try_in(root, agent_id, agent, env_cfg, limit, cancel):
    try:
        clone = _make_clone(root, env_cfg)
    except (OSError, subprocess.SubprocessError):
        return [Finding(TRIAL_NOT_READY, 'ERROR', 'The trial could not start: git could not make the sample project.',
                        'Check git with: ork doctor')]
    try:
        registry = root / 'processes'
        registry.mkdir()
        adapter = make_adapter(agent_id, agent, env_cfg)
        adapter.quota_checked_at_dispatch = True        # a local model has no quota to read
        with process_scope(registry, 'trial', cancel):  # also what the program leaves running is ended
            res = adapter.run('code', PROMPT, clone, root / 'job', timeout=limit, cancel=cancel)
    except CommandNotFound:
        return [_no_program(_program(agent))]
    except (OSError, ValueError, KeyError, IndexError, OrchestratorError) as ex:
        return [Finding(PROGRAM_FAILED, 'ERROR', f'The program could not be started or stopped correctly: {_plain(ex)}',
                        'Check the command of the agent.')]
    return _judge(res, clone, limit)


def try_agent(agent_id, agent, env_cfg=None, *, limit=TRIAL_SECONDS, cancel=None, temp=None):
    """Start the agent once on the sample project and return the findings. Call it only with the consent of the person.

    ``agent``, ``env_cfg``: as in the settings of a project. ``temp``: where to make the temporary folder."""
    try:
        root = Path(tempfile.mkdtemp(prefix='ork-trial-', dir=temp)).resolve()
    except OSError:
        return [Finding(TRIAL_NOT_READY, 'ERROR', 'The trial could not start: no temporary folder could be made.',
                        'Check the free space and the permissions of the temporary folder.')]
    try:
        out = _try_in(root, agent_id, agent, _trial_env(env_cfg), limit, cancel)
    finally:
        removed = _remove(root)         # also after Ctrl+C
    if not removed:
        out.append(Finding(LEFT_BEHIND, 'WARN', f'The temporary folder of the trial could not be removed: {root}',
                           'Remove it by hand.'))
    return out


def consent_text(agent, limit=TRIAL_SECONDS):
    return (f'Try the agent now? "{_plain(_program(agent))}" starts once, with your account, on a small sample project '
            f'in a temporary folder, for at most {limit / 60:g} minutes. Your project is not used and the folder is '
            'removed at the end.')


def check_local_agent(agent_id, agent, server, confirm, env_cfg=None, *, which=shutil.which, cancel=None, temp=None,
                      answer_limit=ANSWER_SECONDS, trial_limit=TRIAL_SECONDS):
    """Yield all the findings. ``confirm(text)`` asks the person: only ``True`` starts the trial."""
    ready = True
    for finding in check_server(server, answer_limit):
        ready = ready and finding.level != 'ERROR'
        yield finding
    program = check_program(agent, which)
    yield program
    if not ready or program.level == 'ERROR':
        yield Finding(TRIAL_SKIPPED, 'WARN', 'The trial was not made, because of the problems above.')
    elif confirm(consent_text(agent, trial_limit)) is not True:
        yield Finding(TRIAL_SKIPPED, 'WARN', 'The trial was not made: it is not known if the agent can do basic work.')
    else:
        yield from try_agent(agent_id, agent, env_cfg, limit=trial_limit, cancel=cancel, temp=temp)


def passed(findings):
    """True only if the trial was made and passed, and nothing is wrong."""
    findings = list(findings)
    return any(f.kind == TRIAL_OK for f in findings) and all(f.level != 'ERROR' for f in findings)
