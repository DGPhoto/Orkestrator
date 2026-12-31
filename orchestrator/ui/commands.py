"""Simple commands for the ``ork`` and ``orkestrator`` launchers (short and full name, same command).

  ork start [--no-log-window] [--approve-plan] [--autonomy LEVEL] [--authors N]
  ork --resume                                    continue the last work session (V10, see sessions.py)
  ork settings | approvals | approve T01 | history    the choices of the menu as commands (V10)
  ork stop [--now] [--wait SECONDS]
  ork pause | resume | status | questions | doctor | version | help
  ork log [--lines N] [--no-follow]               ork answer Q-007 "text" | --file FILE
  ork menu                                        numbered menu (also: ork alone, in a terminal)
  ork task add                                    describe a new task, step by step (same as menu choice 6)
  ork email [setup | test | on | off]             notifications by email (V53, see emails.py)
  ork task deliver T1 [--show]                    take the new version of work done outside, or show its review (V52)
  ork review again T1 [--with ASSISTANT]          one more review by another AI, also after the merge (V36)
  ork progress [--watch] | report [--format html] the whole project on one screen, or in a file (V13, see progress.py)
  ork projects [--remove NAME | --move [NAME]]    the projects of this computer (V14, see projects.py)
  ork new-project [--name N --storage S --project-dir D --github-url U --yes ...]
                                                  create a project step by step (V06, see wizard.py)

Every command works on the project given with ``--project NAME`` or ``--instance FOLDER``, else on the one of
the current folder, else on the last used one (V14). ``status``, ``log``, ``stop``, ``progress`` and
``report`` accept ``--all``. The engine commands of version 3 stay unchanged.
Processes, windows, PATH lookups, clock and streams (input too) come from ``System`` so tests
never start a real engine, terminal or AI assistant.
"""
import argparse
import difflib
import errno
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .. import __version__
from ..core import modes
from ..core.config import (ROOT_FIELD, SECRET_IN_ENV_SET, SESSION_ENV, STRUCTURE_ERRORS, ConfigError,
                           IdentityError, ModeNotUsable, load_config)
from ..core.diskspace import WHAT_TO_DO, free_bytes, low_text, min_free
from ..core.external import is_external, source_branch
from ..core.plan import AUTONOMY_LEVELS
from ..core.questions import ONLY_CHOICES, resolve, upgrade
from ..core.util import (InstallationBusy, InstallationUse, acquire_stable, iso, is_locked, pid_alive as _pid_alive,
                         read_json, write_json)
from . import doctor, home, platform_open
from .activity import NOTIFIED, STARTED_LINES, local_time
from .term import colorize

LAUNCHER_RECORD = 'launcher.json'      # state/launcher.json: PID of the last background start
LAUNCHER_LOCK = 'launcher.lock'         # state/launcher.lock: held by a background start (and by the wizard)
STARTING_GRACE_SECONDS = 120           # a fresh background start counts as running before it locks
START_CONFIRM_SECONDS = 20
REQUEST_WAIT_SECONDS = 10
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
EXIT_BUSY = 3
NO_PROJECT = ('No project is selected. Create one with: ork new-project '
              '(or choose an existing project folder with --instance FOLDER).')
NO_TASKS = 'Your project has no tasks yet.'
ADD_TASK = 'Add one with: ork task add (or menu: New task)'
LEVEL_NAMES = ('OK', 'INFO', 'WARN', 'ERROR', 'QUESTION')


def _read_limits(aid, agent, env, now):
    from ..adapters.provider_limits import read_limits
    return read_limits(agent.get('adapter', 'command'), agent, env, aid, now)


class System:
    """Everything that touches the computer. Tests replace any part of it."""

    def __init__(self, platform=None, env=None, home_dir=None, which=None, popen=None, run=None,
                 sleep=None, now=None, python=None, version_info=None, stdout=None, stderr=None,
                 open_window=None, pid_alive=None, tz=None, engine=None, stdin=None, open_url=None,
                 detect_drive=None, cwd=None, disk_free=None, boot=None, window_size=None, open_file=None,
                 wait_enter=None, read_limits=None):
        self.platform = sys.platform if platform is None else platform
        self.env = os.environ if env is None else env
        self._home = home_dir
        self.which = which or shutil.which
        self.popen = popen or subprocess.Popen
        self.run = run or subprocess.run
        self.sleep = sleep or time.sleep
        self.now = now or time.time
        self.python = python or sys.executable
        self.version_info = version_info or sys.version_info
        self.stdout = stdout or sys.stdout
        self.stderr = stderr or sys.stderr
        self.stdin = sys.stdin if stdin is None else stdin
        self.open_window = open_window or platform_open.open_log_window
        self.pid_alive = pid_alive or _pid_alive
        self.tz = tz
        self.engine = Path(engine) if engine else home.ENGINE_DIR
        self.open_url = open_url or (lambda url: _open_url(url, self.platform, self.env))
        self._detect_drive = detect_drive
        self._cwd = cwd
        self.disk_free = disk_free or free_bytes
        self.boot = boot                # when the computer started; None: ask the system (history, V10)
        self.output_closed = False      # nobody reads the output any more (for example: ork status | head -2)
        self.window_size = window_size or (lambda: tuple(shutil.get_terminal_size()))   # (columns, rows), V13
        self.open_file = open_file or (lambda path: platform_open.open_file(
            path, self.platform, self.which, self.popen, self.env, self.sleep))
        self.wait_enter = wait_enter or self._wait_enter
        self.read_limits = read_limits or _read_limits     # (agent id, its settings, env settings, now), V15

    def _wait_enter(self, seconds):
        """Wait at most ``seconds``. True as soon as Enter is pressed, or if nobody can press it (V13)."""
        if self.stdin is None:
            return True
        try:
            real = self.stdin.isatty() and self.stdin.fileno() >= 0
        except (AttributeError, ValueError, OSError):
            real = False
        if not real:                    # answers from a script: the next line is the Enter
            self.sleep(seconds)
            self.stdin.readline()
            return True
        if sys.platform == 'win32':
            import msvcrt
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                while msvcrt.kbhit():
                    key = msvcrt.getwch()
                    if key == '\x03':
                        raise KeyboardInterrupt
                    if key in '\r\n':
                        return True
                time.sleep(0.05)
            return False
        import select
        if not select.select([self.stdin], [], [], seconds)[0]:
            return False
        self.stdin.readline()
        return True

    def detect_drive(self):
        """Google Drive for desktop folders ("My Drive"), for the project wizard."""
        if self._detect_drive is not None:
            return self._detect_drive()
        from ..core.storage import detect_google_drive
        system = {'win32': 'Windows', 'darwin': 'Darwin'}.get(self.platform, 'Linux')
        return detect_google_drive(system=system, env=self.env, home=self.home)

    @property
    def home(self):
        return Path.home() if self._home is None else Path(self._home)

    @property
    def cwd(self):
        """Folder where the command was given: relative paths typed by the person start here."""
        return Path.cwd() if self._cwd is None else Path(self._cwd)

    @property
    def settings(self):
        return home.settings_path(self.platform, self.env, self.home)

    def read_password(self, prompt):
        """One line that is not shown while it is typed, and never written again (V53)."""
        if self.stdin is None or self.output_closed:
            raise EOFError
        if self.stdin is sys.stdin and self.stdin.isatty():
            return getpass.getpass(prompt)
        self.write(prompt)
        line = self.stdin.readline()
        if not line:
            raise EOFError
        return line.rstrip('\r\n')

    def write(self, text, level=None, err=False, end='\n'):
        stream = self.stderr if err else self.stdout
        if self.output_closed and not err:
            return
        if level and 'NO_COLOR' not in self.env:
            text = colorize(text, level, stream)
        try:
            try:
                stream.write(text + end)
            except UnicodeEncodeError:
                encoding = getattr(stream, 'encoding', None) or 'ascii'
                stream.write((text + end).encode(encoding, 'replace').decode(encoding))
            stream.flush()
        except OSError as ex:
            if not _reader_gone(ex, self.platform):
                raise
            # The command goes on quietly: what the person asked for is never left half done (V28, V4UX-15).
            self.output_closed = self.output_closed or not err
            _discard(stream)


def _reader_gone(ex, platform):
    """The program that was reading our output has ended. Windows reports it as an invalid argument."""
    return isinstance(ex, BrokenPipeError) or (platform == 'win32' and ex.errno == errno.EINVAL)


def _discard(stream):
    """Send what is still to be written nowhere, so that Python does not complain again when it exits."""
    if stream not in (sys.__stdout__, sys.__stderr__):
        return
    try:
        nowhere = os.open(os.devnull, os.O_WRONLY)
        os.dup2(nowhere, stream.fileno())
        os.close(nowhere)
    except (OSError, ValueError):
        pass


def _open_url(url, platform=None, env=None):
    """Open the address in a window of the browser. False when there is none: the caller shows the address.
    A text browser is never started: it would take over the terminal of the wizard (V28, V4UX-21)."""
    import webbrowser
    platform = sys.platform if platform is None else platform
    env = os.environ if env is None else env
    if platform not in ('win32', 'darwin') and not (env.get('DISPLAY') or env.get('WAYLAND_DISPLAY')):
        return False
    try:
        browser = webbrowser.get()
        if type(browser) is webbrowser.GenericBrowser:  # the class used for browsers that need a terminal
            return False
        return bool(browser.open(url))
    except Exception:  # no browser on this computer
        return False


class Stop(Exception):
    """A user-facing error with its exit code."""

    def __init__(self, message, code=2):
        super().__init__(message)
        self.code = code


# --- project and engine state ------------------------------------------------------------------

def _read(path, default):
    try:
        data = read_json(path, default)
    except (OSError, ValueError):
        return default
    return data if isinstance(data, type(default)) else default


def one_line(error, limit=400):
    text = ' '.join(str(error).split())
    return text if len(text) <= limit else text[:limit - 3] + '...'


def computer_reason(ex):
    """An error of the operating system in plain words, never the name of an exception (V38)."""
    if isinstance(ex, FileNotFoundError):
        return 'it was not found'
    if isinstance(ex, PermissionError):
        return 'there is no permission to use it, or another program is using it'
    if isinstance(ex, IsADirectoryError):
        return 'it is a folder, not a file'
    if ex.errno == errno.ENOSPC:
        return 'the disk is full'
    return 'the computer reported an error' + (f' (number {ex.errno})' if ex.errno else '')


def unreadable(what, ex):
    """One English sentence for a JSON file that cannot be read or is not JSON; None for other errors."""
    if isinstance(ex, json.JSONDecodeError):
        return (f'{what} file (near line {ex.lineno}, column {ex.colno}). '
                'Check for a missing quote, comma or bracket.')
    if isinstance(ex, UnicodeError):
        return (f'{what} file: it contains characters that are not in UTF-8. Save it again choosing the UTF-8 '
                'encoding (most editors offer it in "Save as").')
    if isinstance(ex, RecursionError):
        return f'{what} file: it has too many brackets, one inside another.'
    if isinstance(ex, ValueError):
        return f'{what} file: it contains a number with too many digits.'
    return None


def find_instance(a, ctx, ask=True):
    """The project of this command (order in ``projects.choose``). ``ask``: in a terminal, when it is not clear."""
    from . import projects
    path = projects.find(a, ctx, ask)
    if not (path / 'project.json').is_file():
        raise Stop(f'No project was found in {path}. Create one with: ork new-project '
                   '(or choose another project folder with --instance FOLDER).')
    return path


def engine_state(instance, ctx):
    """'running', 'starting' (background start not yet locked) or 'stopped'."""
    if is_locked(instance / 'instance.lock') or is_locked(instance / 'supervisor.lock'):
        return 'running'
    return 'starting' if start_in_progress(instance, ctx) else 'stopped'


def start_in_progress(instance, ctx):
    """A recent background start whose process is alive but does not hold the engine locks yet."""
    record = _read(instance / 'state' / LAUNCHER_RECORD, {})
    epoch = record.get('epoch')
    return bool(type(epoch) in (int, float) and 0 <= ctx.now() - epoch < STARTING_GRACE_SECONDS
                and ctx.pid_alive(record.get('pid')))


def project_name(instance):
    return _read(instance / 'state' / 'service.json', {}).get('project_name') or instance.name


def others_running(instance, ctx):
    """Other projects of this person that are working now, the default one first. A look only: no file is
    created in them."""
    from . import projects
    folders = [home.default_instance(ctx.settings), *(path for _, path in projects.known(ctx))]
    out = []
    for folder in folders:
        try:
            path = folder.expanduser().resolve() if folder else None
            if (path and path != instance and path not in out and (path / 'project.json').is_file()
                    and any((path / name).is_file() and is_locked(path / name)
                            for name in ('instance.lock', 'supervisor.lock'))):
                out.append(path)
        except (OSError, RuntimeError):
            continue
    return out


def others_note(others):
    names = ', '.join(f'"{project_name(p)}"' for p in others)
    return (f'Still running: {names} (another project). ' if len(others) == 1 else f'Still running: {names} (other '
            'projects). ') + f'Stop {"it" if len(others) == 1 else "the first"} with: ork stop --instance "{others[0]}"'


SETTINGS_FILE = 'the project settings (project.json)'


def settings_problem(ex):
    """One English sentence for a project.json problem. The internal diagnosis is not shown here:
    the engine writes it in its technical log (logs/orchestrator.log) when it rejects the file."""
    text = str(ex)
    name = SETTINGS_FILE[0].upper() + SETTINGS_FILE[1:]
    if isinstance(ex, IdentityError):
        return identity_problem(ex.who, ex.roles)
    if isinstance(ex, ModeNotUsable):       # V51: already written for the person
        return text
    keys = getattr(ex, 'fields', [])
    if keys or 'Settings not valid' in text:
        # Valid JSON of the wrong shape or wrong values (V26): name the settings, never the internal text.
        # The names come from the check itself, not from the words of its message (V38).
        if keys == [ROOT_FIELD] and 'wrong structure' not in text:
            return (f'{SETTINGS_FILE[0].upper()}{SETTINGS_FILE[1:]} must contain one group of settings '
                    'written between { and }.')
        keys = [k for k in keys if k != ROOT_FIELD]
        if keys:
            shown = ', '.join(keys[:8]) + (f' and {len(keys) - 8} more' if len(keys) > 8 else '')
            return f'Some settings in {SETTINGS_FILE} are missing or wrong: {shown}.'
        return (f'Some settings in {SETTINGS_FILE} have the wrong kind of value (for example null or a '
                'list where a group of settings between { and } is expected).')
    if isinstance(ex, FileNotFoundError) or 'project.json is missing' in text:
        return f'{name} are missing.'
    if isinstance(ex, OSError):
        return f'{name} could not be read: {computer_reason(ex)}.'
    return (unreadable(f'{name} are not a valid settings', ex.__cause__ if isinstance(ex, ConfigError) else ex)
            or f'{name} have a problem.')


def identity_problem(who, roles=None):
    if roles is None:
        return (f'The project settings use "{who}" as your name, but "{who}" is not in the list of people of '
                'this project. In project.json, under "governance", set "default_human" to a name listed in '
                '"humans" (or remove it to use "human").')
    if not roles:
        return 'No one is allowed to do this yet. Add the needed roles in project.json, under "governance".'
    return (f'"{who}" is not authorized to do this. In project.json, under "governance", give "{who}" '
            f'one of these roles: {", ".join(roles)}.')


TECHNICAL_LOG = ("The details are in the technical log (logs/orchestrator.log in Orkestrator's own folder for this "
                 'project; ork status shows where it is).')
# Engine refusals that reach the simple commands (pause, resume, stop, answer), in plain English. The Italian
# ones were written before 4.0: results and logs saved then can still be read (V40).
REFUSALS = (
    ('protected mode: ', 'Work is paused for safety: only stop, pause, resume and answers are accepted now. '
                         'See the open questions with: ork questions'),
    ('the question does not exist', 'This question does not exist. See the open questions with: ork questions'),
    ('the question is already', 'This question was already answered or closed.'),
    ('Earlier processes must end before the answer',
     'This question closes by itself when an earlier process has ended; it does not need an answer.'),
    ('An earlier answer is still being saved', 'An earlier answer is still being saved. Restart Orkestrator '
                                               '(ork stop, then ork start) and try again.'),
    ('request without a valid signature', 'The request could not be verified and was ignored.'),
    ('the plan is not the expected one', 'The plan changed in the meantime, so nothing was changed. Try again.'),
    ('Wait for the running steps to end', 'Some work is still running. Wait until it ends, then try again.'),
    ('This approval does not exist or is not clear',
     'This approval is not needed any more. See what is waiting with: ork questions'),
    ('modalità protetta', 'Work is paused for safety: only stop, pause, resume and answers are accepted now. '
                          'See the open questions with: ork questions'),
    ('domanda inesistente', 'This question does not exist. See the open questions with: ork questions'),
    ('domanda già', 'This question was already answered or closed.'),
    ('Processi da riconciliare prima della risposta',
     'This question closes by itself when an earlier process has ended; it does not need an answer.'),
    ('Risposta precedente da riconciliare', 'An earlier answer is still being saved. Restart Orkestrator '
                                            '(ork stop, then ork start) and try again.'),
    ('richiesta senza firma valida', 'The request could not be verified and was ignored.'),
    ('hash del piano diverso', 'The plan changed in the meantime, so nothing was changed. Try again.'),
    ('Attendere la fine dei passi in corso', 'Some work is still running. Wait until it ends, then try again.'),
    ('Approvazione inesistente', 'This approval is not needed any more. See what is waiting with: ork questions'),
)
# Words of the engine's internal messages (Italian). A text with any of them never reaches the person.
INTERNAL_WORDS = re.compile(
    r'(?i)\b(non|di|il|lo|gli|del|dello|della|dei|delle|dal|dalla|nel|nella|un|una|con|da|deve|devono|serve|'
    r'nessun[oa]?|mancant[ei]|sconosciut[oai]|inesistent[ei]|assent[ei]|valid[oai]|invalid[oai]|obbligatori[oa]?|'
    r'riconciliare|process[oi]|piano|comando|richiesta|domanda|revisione|azione|attesa|avviato|completato|'
    r'richiede|ruolo|campo|errori|integrazione|occupato|incoerent[ei]|diverso|duplicat[oi]|lista|oggetto|stringa|vuot[oa]|ciclo|dipendenza)\b')

# A text is shown only if it also looks like a sentence in English (V38).
ENGLISH_WORDS = re.compile(
    r'(?i)\b(the|this|that|these|is|are|was|were|has|have|not|cannot|could|to|of|with|your|my|and|or|'
    r'changed|closed|allowed|refused|already|reason)\b')


def refusal(error):
    """English reason for a request refused by the engine. Its own text stays in the technical log;
    an identity problem never suggests --as, an option of the version 3 commands only."""
    text = one_line(error or '')
    who = re.search(r"'([^']*)'", text)
    name = who.group(1) if who else 'human'
    if text.startswith('Unknown identity'):
        return identity_problem(name)
    if 'is not authorized' in text:
        roles = text.split('one of these roles:', 1)[1].strip(' .').split(', ') if 'one of these roles:' in text else []
        return identity_problem(name, roles)
    if text.startswith('No roles are authorized'):
        return identity_problem(name, [])
    if 'cannot answer this question' in text:
        role = re.search(r'recipient \(([^)]*)\)', text)
        return (f'"{name}" cannot answer this question. In project.json, under "governance", give "{name}" '
                f'the role "{role.group(1) if role else "operator"}" or an operator role.')
    if not text:
        return 'no reason given.'
    for start, english in REFUSALS:
        if start in text:
            return english
    if ('--as' in text or not text.isascii() or re.match(r'[A-Z][A-Za-z]*Error: ', text)
            or INTERNAL_WORDS.search(text) or not ENGLISH_WORDS.search(text)):
        return 'Orkestrator could not apply it now. ' + TECHNICAL_LOG
    return text


def active_identity(instance):
    """Identity of the settings the running engine verified and uses (published in state/service.json)."""
    who = _read(instance / 'state' / 'service.json', {}).get('default_human')
    return who if isinstance(who, str) and who else 'human'


def missing_identity(cfg):
    """True for a project of version 3 that names its people but not the one who gives the commands (V48)."""
    governance = cfg.data['governance']
    return 'default_human' not in governance and 'human' not in governance['humans']


def choose_identity(ctx, instance, cfg, group):
    """Find, propose and save ``governance.default_human`` for a project of version 3: without it every simple
    command would stop. With one possible person it is that one; otherwise the person typing chooses."""
    from .menu import Menu, interactive
    people = list(cfg.data['governance']['humans'])

    def able(who, field):
        return any(cfg.human_has_role(who, role) for role in cfg.data['governance'][field])
    names = ([w for w in people if able(w, 'operator_roles') and able(w, 'plan_approvers')]
             or [w for w in people if able(w, group or 'operator_roles')])
    if not names:
        cfg.resolve_human(None, group)  # raises the usual explanation
    ctx.write('This project comes from an earlier version and does not say which of its people gives the commands '
              'on this computer.')
    who = names[0]
    if interactive(ctx):
        io = Menu(argparse.Namespace(instance=str(instance)), ctx)
        try:
            if len(names) > 1:
                who = io.ask_choice('Who are you?', [(w, w) for w in names], who)
            elif not io.confirm(f'Use "{who}" from now on?', default=True):
                raise Stop('Choose a name of the list "humans" in project.json and write it as "default_human", under '
                           '"governance".', 1)
        except EOFError:
            raise Stop('No answer was given. Nothing was changed.', 1) from None
    elif len(names) > 1:
        raise Stop(f'Say who you are: type this command again in a terminal window and choose one of: '
                   f'{", ".join(names)}. (Or write the name as "default_human", under "governance", in '
                   f'{instance / "project.json"}.)', 1)
    path = instance / 'project.json'
    try:
        # Read again: the file may have changed while the person was answering.
        raw = json.loads(path.read_bytes().decode('utf-8-sig'))
        raw['governance'].setdefault('default_human', who)
        load_config(instance, json.dumps(raw).encode('utf-8')).resolve_human()  # the new file must be valid
        write_json(path, raw)
    except IdentityError as ex:
        raise Stop(settings_problem(ex)) from ex
    except OSError as ex:
        raise Stop(f'Your name could not be saved in {path}: {computer_reason(ex)}.', 1) from ex
    except (ConfigError, *STRUCTURE_ERRORS) as ex:
        raise Stop(f'{settings_problem(ex)} Check your computer with: ork doctor') from ex
    ctx.write(f'Saved: commands on this project are given as "{raw["governance"]["default_human"]}" (setting '
              '"default_human" in project.json).', 'OK')


def identity(instance, group, live=False, ctx=None):
    """Default identity for a request. With ``ctx``, a project of version 3 without one gets it now (V48).

    With ``live`` (engine running) an unreadable or rejected project.json does not block the request: the engine
    keeps its last valid settings, so the identity comes from them and the engine checks the roles again before
    applying anything."""
    try:
        cfg = load_config(instance)
    except (ConfigError, OSError, UnicodeError, *STRUCTURE_ERRORS) as ex:
        # Any problem of the file, also valid JSON of the wrong shape (V26, V4RC11-X02).
        if live:
            return active_identity(instance)
        raise Stop(f'{settings_problem(ex)} Check your computer with: ork doctor') from ex
    try:
        if ctx is not None and missing_identity(cfg):
            choose_identity(ctx, instance, cfg, group)
            cfg = load_config(instance)
        return cfg.resolve_human(None, group)
    except IdentityError as ex:
        raise Stop(settings_problem(ex)) from ex
    except (ConfigError, *STRUCTURE_ERRORS) as ex:
        if live:
            return active_identity(instance)
        raise Stop(f'{settings_problem(ex)} Check your computer with: ork doctor') from ex


def request(ctx, instance, cmd, args, group, done, queued):
    """Send an operator request; wait briefly for the engine to apply it."""
    from .. import cli
    from . import sessions
    running = engine_state(instance, ctx) != 'stopped'
    who = identity(instance, group, live=running, ctx=ctx)
    rid = None
    try:
        rid = cli.post(instance, cmd, who, args)
        sessions.note_request(ctx, instance, cmd, args)
        if not running:
            ctx.write(queued)
            ctx.write('If it is refused then, the reason appears in the activity log: ork log')
            return 0
        end = ctx.now() + REQUEST_WAIT_SECONDS
        while ctx.now() < end:
            result = cli.processed_result(instance, rid)
            if result is not None:
                if result.get('ok'):
                    ctx.write(done, 'OK')
                    return 0
                ctx.write(f"The request was refused: {refusal(result.get('error'))}", 'ERROR')
                return 1
            ctx.sleep(0.5)
        ctx.write('The request was received. It will be applied when the current step ends.')
    except KeyboardInterrupt:
        # Ctrl+C ends the wait, it does not take the request back: never call this "cancelled".
        ctx.write('')
        ctx.write(('The request was already sent' if rid else 'The request may already have been sent')
                  + ' and cannot be taken back: Orkestrator will still read it. Check with: ork status', 'WARN')
    return 0


# --- start / stop ------------------------------------------------------------------------------

KEEP_WINDOW_OPEN = 'Keep this window open, or start Orkestrator from a normal Command Prompt.'


def spawn_engine(ctx, command, log, session=None):
    options = {'cwd': str(ctx.engine), 'stdin': subprocess.DEVNULL, 'stdout': log, 'stderr': subprocess.STDOUT,
               'env': {**ctx.env, 'PYTHONUNBUFFERED': '1', 'PYTHONIOENCODING': 'utf-8'}}
    if session:
        options['env'][SESSION_ENV] = session   # the options of this session are for this engine only (V10)
    if ctx.platform == 'win32':
        # Hidden console shared by git and the AI tools; survives closing this window.
        flags = CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        try:
            return ctx.popen(command, creationflags=flags | CREATE_BREAKAWAY_FROM_JOB, **options)
        except OSError:
            # Some terminals forbid leaving their job; the engine still runs in the background, but closing
            # that terminal ends it.
            process = ctx.popen(command, creationflags=flags, **options)
            ctx.write(KEEP_WINDOW_OPEN, 'WARN')
            return process
    return ctx.popen(command, start_new_session=True, **options)


def _tail(path, count=3):
    try:
        lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError:
        return []
    return [x.strip() for x in lines if x.strip()][-count:]


PLAN_FILE = 'The project plan (plan.json)'


def plan_problem(instance):
    """One English sentence if plan.json exists but cannot be used as a plan, else None. A missing
    plan is left to the engine, which explains it itself."""
    path = instance / 'plan.json'
    try:
        data = json.loads(path.read_bytes().decode('utf-8-sig'))
    except FileNotFoundError:
        return None
    except OSError as ex:
        return f'{PLAN_FILE} could not be read: {computer_reason(ex)}.'
    except (ValueError, RecursionError) as ex:
        return unreadable(f'{PLAN_FILE} is not a valid plan', ex)
    if not isinstance(data, dict) or not isinstance(data.get('tasks'), list):
        return f'{PLAN_FILE} must contain a group of settings between {{ and }} with a list of "tasks".'
    return plan_mode_problem(instance, data)


def plan_mode_problem(instance, plan):
    """What to correct in the mode chosen by ``plan``, or None (V51). The text of the check is for the person."""
    if not isinstance(plan, dict) or 'mode' not in plan:
        return None
    try:
        modes.find(plan['mode'], instance)
    except modes.ModeProblem as ex:
        return f'{PLAN_FILE} has problems. {ex}'
    return None


def installed_mode_problem(instance):
    """The same for the plan already installed, which the engine reads at every start."""
    return plan_mode_problem(instance, _read(instance / 'state' / 'plan' / 'current.json', {}))


def tasks_to_approve(instance):
    """Task count for the first start, including a queued plan for an empty project."""
    if _read(instance / 'state' / 'service.json', {}).get('plan') or plan_problem(instance):
        return None
    tasks = _read(instance / 'plan.json', {}).get('tasks')
    if not tasks:
        from ..cli import signed_requests
        from ..core.plan import validate_plan
        queued = False
        for _, req in signed_requests(instance, ('plan-apply',)):
            queued = True
            try:
                plan = req['args']['plan']
                errors, _ = validate_plan(plan)
            except STRUCTURE_ERRORS:
                continue
            if not errors:
                return len(plan['tasks'])
        if queued:
            return None  # Let the engine explain the refusal instead of suggesting a new task.
    return len(tasks) if isinstance(tasks, list) else None


def plan_errors(errors):
    """The plan problems found by the engine rules, in plain English: only the tasks they are about are
    named (the rules write their reasons for the technical log)."""
    for error in errors:
        if str(error).startswith('mode: '):     # V51: already written for the person
            return f'{PLAN_FILE} has problems. {str(error)[6:]}'
    names = []
    for error in errors:
        match = re.match(r'([A-Za-z0-9][\w.-]*): ', str(error))
        if match and match.group(1) not in ('tasks', *names):
            names.append(match.group(1))
    where = f' Look at: {", ".join(names[:8])}.' if names else ''
    return f'{PLAN_FILE} has problems.{where}'


# Reasons the engine gives when it refuses to start (logged as "Start refused: ..."), in plain English. The
# Italian ones were written before 4.0 and can still be in the logs (V40).
# Any other reason is shown only if it is clearly English; else the message points to the technical log (V38).
START_REFUSALS = (
    ('The queued plan could not be installed', 'The plan is still queued. Check the plan and your permissions. '
     'Send a corrected plan with plan apply, then run ork start again.'),
    *((start, f'{PLAN_FILE} has problems. Correct it, then start again.')
      for start in ('The plan is not valid', 'Piano non valido')),
    *((start, 'The saved copy of the approved plan does not match. Do not delete the state '
              'folder; ask for help with the technical log.')
      for start in ('The installed plan', 'The data of the installed plan',
                    'Piano installato', 'Metadati del piano installato', 'Hash o revisione del piano installato')),
    ('Project folder:', 'The project folder cannot be used.'),
    ('Automatic restart refused', 'It stopped too many times in a row, so it was not started again by itself.'),
    ('Managed ', 'Another program is already looking after this project.'),
    *((start, 'The project settings or the saved state could not be read.')
      for start in ('Settings or saved state not readable', 'Configurazione o stato non leggibile')),
    ('No plan installed.', f'No plan installed. {ADD_TASK}'),
    ('The project changed while it was starting.',
     'The project changed while it was starting. Check the plan, then start again.'),
)


REFUSED_START = re.compile(r'(?:Start refused|Avvio rifiutato): ')


def start_refusal(lines):
    """The engine's own reason from the console output, in English, or None. Only the engine's
    refusal line is used: other console lines (tracebacks, internal error names, supervisor notes)
    are never shown, they stay in the console and technical logs (V26, V4RC11-X05)."""
    for line in reversed(lines):
        found = REFUSED_START.search(line)
        if not found:
            continue
        reason = one_line(line[found.end():])
        for start, english in START_REFUSALS:
            if reason.startswith(start):
                return english
        english = refusal(reason)
        return None if english.startswith('Orkestrator could not apply it now') else english
    return None


def state_problem(instance):
    """What to do if state/service.json is damaged, or None (also if it only cannot be read now) (V11)."""
    try:
        if isinstance(read_json(instance / 'state' / 'service.json', {}), dict):
            return None
    except OSError:
        return None
    except (ValueError, RecursionError):
        pass
    from supervisor_runtime.updates import message_damaged
    return message_damaged()


def start_problem(instance, approve, console):
    """Operational diagnosis of a start that failed: settings, saved state, plan, then the engine's reason."""
    try:
        load_config(instance)
    except (ConfigError, OSError, UnicodeError, *STRUCTURE_ERRORS) as ex:
        return settings_problem(ex)
    problem = (state_problem(instance) or installed_mode_problem(instance)
               or (plan_problem(instance) if approve else None))
    problem = problem or start_refusal(_tail(console, 20))
    if not problem and approve and not (instance / 'plan.json').exists():
        return f'{PLAN_FILE} is missing. {ADD_TASK}'
    return problem


def cmd_start(a, ctx):
    if getattr(a, 'resume', False):
        from .sessions import resume
        return resume(a, ctx)
    from . import projects
    projects.finish_moves(ctx)
    launched = []
    try:
        return _start(a, ctx, launched)
    except KeyboardInterrupt:
        if not launched:
            raise
        ctx.write('')
        ctx.write(f'Orkestrator was already launched (process {launched[0].pid}) and keeps working in the '
                  'background. Check with: ork status', 'WARN')
        ctx.write('Stop it with: ork stop')
        return 0
    except OSError as ex:
        # For example a full disk: the state or log folder of the project cannot be written (V38).
        if not launched:
            raise Stop(f'Orkestrator could not start: a file could not be read or written '
                       f'({computer_reason(ex)}). Check your computer with: ork doctor', 1) from ex
        ctx.write('')
        ctx.write(f'Orkestrator was already launched (process {launched[0].pid}), but a file could not be read or '
                  f'written ({computer_reason(ex)}). Check with: ork status', 'WARN')
        return 0


def open_log(ctx, instance):
    """Open the activity window, or say how to follow the activity."""
    opened, message = ctx.open_window(instance, platform=ctx.platform, which=ctx.which, popen=ctx.popen,
                                      env=ctx.env, python=ctx.python, engine=ctx.engine, sleep=ctx.sleep)
    ctx.write(message, None if opened else 'WARN')
    if opened:
        ctx.write('If no window appears, follow the activity with: ork log')


def open_progress(ctx, instance):
    """Open the window of ``ork progress --watch``, or say how to see the progress (V13)."""
    opened, message = platform_open.open_progress_window(
        instance, platform=ctx.platform, which=ctx.which, popen=ctx.popen, env=ctx.env, python=ctx.python,
        engine=ctx.engine, sleep=ctx.sleep)
    ctx.write(message, None if opened else 'WARN')


def continue_work(ctx, instance):
    """``ork --resume``: end a pause asked in the last session, with the same request as ``ork resume``."""
    from .. import cli
    from . import sessions
    from .menu import queued
    asked = [r.get('cmd') for r in queued(instance) if r.get('cmd') in ('pause', 'resume')]
    paused = asked[-1] == 'pause' if asked else _read(instance / 'state' / 'service.json', {}).get('paused')
    if paused:
        cli.post(instance, 'resume', identity(instance, 'operator_roles', ctx=ctx), {})
        sessions.note_request(ctx, instance, 'resume', {})
        ctx.write('Work was paused: it continues now.')


def _start(a, ctx, launched):
    from . import sessions
    options = sessions.check_options(a)
    window = options.setdefault('log_window', True)
    instance = find_instance(a, ctx)
    # Stable: the wizard removes this file, while it holds it, when it replaces a project (V32).
    guard = acquire_stable(instance / 'state' / LAUNCHER_LOCK)
    if guard is None:
        ctx.write('Orkestrator is already starting. No second copy was started.', 'WARN')
        return EXIT_BUSY
    # Until the engine holds its own use of the installation, this start holds one, so that an
    # installation, update or removal cannot begin in between (V20, X09).
    use = InstallationUse(ctx.engine, instance, 'ork start', env={})
    session = None
    try:
        use.acquire()
    except InstallationBusy as ex:
        guard.release()
        ctx.write(str(ex), 'WARN')
        return EXIT_BUSY
    try:
        if engine_state(instance, ctx) != 'stopped':
            ctx.write('Orkestrator is already running. No second copy was started.', 'WARN')
            ctx.write('See what it is doing with: ork status')
            return EXIT_BUSY
        svc = _read(instance / 'state' / 'service.json', {})
        approve = a.approve_plan or not svc.get('plan')
        if tasks_to_approve(instance) == 0:
            # A new project: nothing is wrong, one step is missing (V28, V4UX-06).
            ctx.write(f'{NO_TASKS} {ADD_TASK}', 'WARN')
            return 0
        identity(instance, 'plan_approvers' if approve else 'operator_roles', ctx=ctx)
        problem = installed_mode_problem(instance) or (plan_problem(instance) if approve else None)
        if problem:
            # The engine would only fail and retry: say why now, in plain English (V26, V4RC11-X05).
            raise Stop(f'Orkestrator was not started. {problem}', 1)
        command = [ctx.python, '-m', 'orchestrator', '--instance', str(instance), 'supervise']
        if approve:
            command.append('--approve-plan')
            ctx.write('The project plan will be approved and installed at the first start.')
        console = instance / 'logs' / 'engine-console.log'
        console.parent.mkdir(parents=True, exist_ok=True)
        resuming = getattr(a, 'continue_work', False)
        if sessions.settle(ctx, instance) and not resuming:     # ork --resume has already said it
            ctx.write('The last session did not end normally (the computer was turned off, or the program was '
                      'closed). The saved work is kept and continues.', 'WARN')
        if resuming:
            continue_work(ctx, instance)
        session = sessions.begin(ctx, instance, options, getattr(a, 'typed', None) or ['start'])
        only_now = ', '.join(f'{sessions.OPTION_TEXT[k]}: {options[k]}' for k in ('autonomy', 'authors') if k in options)
        if only_now:
            ctx.write(f'Only for this work session: {only_now}. The project settings stay as they are.')
        started = ctx.now()
        with open(console, 'ab') as log:
            log.write(f'--- {iso(started)} ork start ---\n'.encode('utf-8'))
            log.flush()
            try:
                proc = spawn_engine(ctx, command, log, session)
            except OSError as ex:
                raise Stop(f'Orkestrator could not start ({computer_reason(ex)}). '
                           'Check your computer with: ork doctor', 1) from ex
        launched.append(proc)
        write_json(instance / 'state' / LAUNCHER_RECORD,
                   {'pid': proc.pid, 'started': iso(started), 'epoch': started, 'command': command[4:]})
        ctx.write('Starting Orkestrator', end='')
        outcome = 'pending'
        while ctx.now() - started < START_CONFIRM_SECONDS:
            beat = _read(instance / 'state' / 'heartbeat.json', {}).get('epoch')
            if type(beat) in (int, float) and beat >= started:
                outcome = 'running'
                break
            if proc.poll() is not None:
                outcome = 'failed'
                break
            ctx.write('.', end='')
            ctx.sleep(0.5)
        ctx.write('')
        if outcome == 'failed':
            sessions.finish(ctx, instance, session, outcome='error')
    except BaseException:
        if session and not launched:
            sessions.finish(ctx, instance, session, outcome='error')
        raise
    finally:
        use.release()
        guard.release()
    if outcome == 'failed':
        ctx.write('Orkestrator could not start.', 'ERROR')
        # The console output is never copied here: it holds internal messages and tracebacks (V26, X05).
        problem = start_problem(instance, approve, console)
        if problem:
            ctx.write('  ' + problem)
        ctx.write(f'{TECHNICAL_LOG} The engine output is in {console}. Check your computer with: ork doctor')
        return 1
    if outcome == 'running':
        ctx.write(f'Orkestrator is running in the background (process {proc.pid}).', 'OK')
    else:
        ctx.write(f'Orkestrator is still starting (process {proc.pid}). Check with: ork status', 'WARN')
    if window:
        open_log(ctx, instance)
    else:
        ctx.write('Follow the activity with: ork log')
    if getattr(a, 'progress_window', False):
        open_progress(ctx, instance)
    ctx.write('Stop it with: ork stop')
    return 0


def cmd_stop(a, ctx):
    from .. import cli
    from . import projects, sessions
    if getattr(a, 'all', False):
        return projects.stop_all(a, ctx)
    instance = find_instance(a, ctx)
    if engine_state(instance, ctx) == 'stopped':
        others = others_running(instance, ctx)
        if others:
            ctx.write(f'The project "{project_name(instance)}" is not running.')
            ctx.write(others_note(others), 'WARN')
        else:
            ctx.write('Orkestrator is not running.')
        return 0
    rid = cli.post(instance, 'stop', identity(instance, 'operator_roles', live=True, ctx=ctx), {'now': a.now})
    sessions.note_request(ctx, instance, 'stop', {'now': a.now})
    projects.stopped_alone(ctx, instance)
    ctx.write('Stopping now. Unfinished work is kept for later.' if a.now
              else 'Stopping. Work in progress finishes first; this can take a while.')
    ctx.write('Waiting', end='')
    end = ctx.now() + a.wait
    try:
        while ctx.now() < end:
            if engine_state(instance, ctx) == 'stopped':
                sessions.finish_current(ctx, instance)
                ctx.write('')
                ctx.write('Orkestrator stopped.', 'OK')
                others = others_running(instance, ctx)
                if others:
                    ctx.write(others_note(others), 'WARN')
                return 0
            result = cli.processed_result(instance, rid)
            if result is not None and not result.get('ok'):
                ctx.write('')
                ctx.write(f"The stop request was refused: {refusal(result.get('error'))}", 'ERROR')
                return 1
            ctx.write('.', end='')
            ctx.sleep(1)
    except KeyboardInterrupt:
        pass
    ctx.write('')
    ctx.write('Orkestrator is still finishing its current work and will stop by itself. '
              'Check with: ork status', 'WARN')
    return 0


def cmd_pause(a, ctx):
    return request(ctx, find_instance(a, ctx), 'pause', {}, 'operator_roles',
                   'Work is paused. Running steps finish first. Continue with: ork resume',
                   'Orkestrator is not running. Work will stay paused when it starts.')


def cmd_resume(a, ctx):
    return request(ctx, find_instance(a, ctx), 'resume', {}, 'operator_roles',
                   'Work continues.', 'Orkestrator is not running. Work will continue when it starts.')


# --- questions ---------------------------------------------------------------------------------

def _questions(instance):
    items = _read(instance / 'questions' / 'questions.json', {}).get('items')
    # V29: open questions saved by an earlier version are shown in plain English, also in the menu.
    return [upgrade(q) for q in items or [] if isinstance(q, dict)]


DETAILS_CHARS = 600


def _choices(ctx, q, problem):
    """Numbered choices. The questions about the project folder already have theirs in the text."""
    options = [str(c).replace('\n', ' ')[:300] for c in q.get('alternatives') or []]
    if q.get('technical'):
        lines = [f'{n}. {c}' for n, c in enumerate(options, 1)]
    else:
        lines = [f'- {c}' for c in options if c.strip() and c not in problem][:10]
    if lines:
        ctx.write('   Choices:')
        for line in lines:
            ctx.write('   ' + line)


def _when(value, ctx):
    try:
        return local_time(value, ctx.tz)
    except (ValueError, TypeError, OverflowError, OSError, AttributeError):
        return str(value)


def _show_approvals(ctx, approvals):
    from .menu import STAGES, approval_name
    ctx.write('')
    ctx.write(f'{len(approvals)} approval(s) waiting for you:', 'QUESTION')
    for ap in approvals:
        title = f' "{ap["title"]}"' if ap.get('title') else ''
        ctx.write('')
        ctx.write(f'{approval_name(ap)}{title}', 'QUESTION')
        ctx.write(f"   You are asked for {STAGES.get(ap['stage'], 'approval for the step ' + repr(ap['stage']))}.")
        ctx.write('   Give it with: ork menu, then choice 4')


def cmd_questions(a, ctx):
    from .menu import pending_approvals
    instance = find_instance(a, ctx)
    items = [q for q in _questions(instance) if q.get('status') == 'open']
    approvals = pending_approvals(instance)
    if not items:
        ctx.write('No questions are waiting for your answer.', None if approvals else 'OK')
        if approvals:
            _show_approvals(ctx, approvals)
        return 0
    ctx.write(f'{len(items)} question(s) waiting for your answer:', 'QUESTION')
    for q in items:
        about = f"Task {q['task']}" if q.get('task') else 'General'
        ctx.write('')
        ctx.write(f"{q.get('id')}  {about}  (asked {_when(q.get('created'), ctx)})", 'QUESTION')
        problem = str(q.get('problem') or '')[:800]
        ctx.write('   ' + problem.replace('\n', '\n   '))
        _choices(ctx, q, problem)
        if q.get('recommendation'):
            ctx.write('   Suggested answer: ' + str(q['recommendation'])[:400])
        if not q.get('technical'):
            ctx.write(f'   Answer with: ork answer {q.get("id")} "your answer"')
            continue
        ctx.write(f'   Answer with: ork answer {q.get("id")} 1   (the number of your choice'
                  + (')' if q.get('kind') in ONLY_CHOICES else ', or your own words in quotes)'))
        details = str(q.get('context') or '')
        if details:
            if len(details) > DETAILS_CHARS:
                details = details[:DETAILS_CHARS] + '... (all of it: ork menu, choice 4)'
            ctx.write('   ' + details.replace('\n', '\n      '))
    if approvals:
        _show_approvals(ctx, approvals)
    return 0


def approve_words(ap, waiting):
    """What to type after ``ork approve``: the task, and the step when the task waits for more than one."""
    same = [x for x in waiting if x['task'] == ap['task']]
    if len(same) == 1:
        return str(ap['task'])
    if sum(x['stage'] == ap['stage'] for x in same) == 1:
        return f"{ap['task']} --stage {ap['stage']}"
    return f"{ap['id']} --task {ap['task']} --stage {ap['stage']}"


def cmd_approvals(a, ctx):
    """The approvals of menu choice 4, with the command that gives each one (V10)."""
    from .menu import STAGES, approval_name, waiting_for_you
    (_, waiting), (_, sent) = waiting_for_you(find_instance(a, ctx))
    for ap in sent:
        ctx.write(f'{approval_name(ap)}: sent. Orkestrator reads it when it runs.')
    if not waiting:
        ctx.write('No approvals are waiting for you.', 'OK')
        return 0
    ctx.write(f'{len(waiting)} approval(s) waiting for you:', 'QUESTION')
    for ap in waiting:
        ctx.write('')
        ctx.write(approval_name(ap) + (f' "{ap["title"]}"' if ap.get('title') else ''), 'QUESTION')
        ctx.write(f"   You are asked for {STAGES.get(ap['stage'], 'approval for the step ' + repr(ap['stage']))}.")
        ctx.write(f'   Give it with: ork approve {approve_words(ap, waiting)}')
    return 0


def cmd_approve(a, ctx):
    from .menu import Menu, waiting_for_you
    if not a.approval:
        raise Stop('Say which approval to give, for example: ork approve T01. See what is waiting with: ork approvals')
    instance = find_instance(a, ctx)
    (_, waiting), (_, sent) = waiting_for_you(instance)

    def wanted(ap):
        return (a.approval.casefold() in (str(ap['id']).casefold(), str(ap['task']).casefold())
                and a.task in (None, ap['task']) and a.stage in (None, ap['stage']))
    found = [ap for ap in waiting if wanted(ap)]
    if not found:
        if any(map(wanted, sent)):
            ctx.write('This approval was already sent. Orkestrator reads it when it runs.')
            return 0
        raise Stop(f'No approval "{one_line(a.approval, 60)}" is waiting for you. See what is waiting with: '
                   'ork approvals', 1)
    if len(found) > 1:
        raise Stop('More than one approval has this name. Type one of these: '
                   + '; '.join(f'ork approve {approve_words(ap, waiting)}' for ap in found), 1)
    # The same project, even if another one becomes the last used one now (V14).
    return Menu(argparse.Namespace(instance=str(instance)), ctx).approve(found[0], ask=False, note=a.note)


def find_question(items, typed):
    """The question with the number typed. ``q-3``, ``Q3`` and ``3`` are Q-003 (V48)."""
    exact = [q for q in items if q.get('id') == typed]
    number = re.fullmatch(r'(?i)q?-?0*([0-9]{1,9})', typed.strip())
    if exact or not number:
        return exact[0] if exact else None
    same = [q for q in items if re.fullmatch(f'Q-0*{number.group(1)}', str(q.get('id')))]
    return same[0] if len(same) == 1 else None


def cmd_answer(a, ctx):
    instance = find_instance(a, ctx)
    if a.file:
        try:
            text = Path(a.file).read_text(encoding='utf-8')
        except OSError as ex:
            raise Stop(f'The file {a.file} could not be read: {computer_reason(ex)}.') from ex
        except UnicodeError as ex:
            raise Stop(f'The file {a.file} is not plain text in UTF-8. Save it again choosing the UTF-8 '
                       'encoding (most editors offer it in "Save as"), then repeat the command.') from ex
    else:
        text = a.text
    if not text or not text.strip():
        raise Stop(f'Write the answer after the question number, for example: ork answer {a.question} "Yes, go ahead"')
    question = find_question(_questions(instance), a.question)
    if question is None:
        raise Stop(f'Question {a.question} was not found. See the open questions with: ork questions', 1)
    if question.get('status') != 'open':
        raise Stop(f'Question {question["id"]} was already answered or closed.', 1)
    try:
        # Checked here too: a stopped engine reads the answer later, when nobody sees a refusal.
        chosen, _ = resolve(question, text)
    except ValueError as ex:
        raise Stop(f'{ex} See the choices with: ork questions') from ex
    if chosen != text:
        ctx.write(f'Your choice: {chosen}')
        text = chosen
    return request(ctx, instance, 'answer', {'question': question['id'], 'text': text, 'lift_quarantine': False}, None,
                   'Your answer was saved.', 'Your answer was saved. It will be used when Orkestrator starts.')


# --- log ---------------------------------------------------------------------------------------

def _level(line):
    parts = line.split(None, 4)
    return parts[3] if len(parts) > 3 and parts[3] in LEVEL_NAMES else None


def _noise(line):
    """A line that means nothing to a person (V48)."""
    return line.split(None, 4)[4:] == [NOTIFIED]


def _show(ctx, line):
    if not _noise(line):
        ctx.write(line, _level(line))


def cmd_log(a, ctx):
    from . import projects
    if getattr(a, 'all', False):
        return projects.log_all(a, ctx)
    instance = find_instance(a, ctx)
    projects.window_title(ctx, project_name(instance))
    path = instance / 'logs' / 'activity.log'
    def identity_of(st):
        return (st.st_dev, st.st_ino)

    position, pending, ident = 0, b'', None
    try:
        lines = []
        try:
            with open(path, 'rb') as f:
                st = os.fstat(f.fileno())
                ident, position = identity_of(st), st.st_size
                # Only the last lines are read, from the end: a long log is never loaded whole.
                for line in lines_backwards(f, position):
                    if len(lines) >= a.lines:
                        break
                    if not _noise(line):
                        lines.append(line)
        except FileNotFoundError:
            ctx.write('No activity yet.')
        for line in reversed(lines):
            _show(ctx, line)
        if a.no_follow:
            return 0
        ctx.write('Following the activity. Press Ctrl+C to close.')
        while not ctx.output_closed:
            ctx.sleep(1)
            try:
                with open(path, 'rb') as f:
                    st = os.fstat(f.fileno())
                    if identity_of(st) != ident or st.st_size < position:  # new or truncated file
                        ident, position, pending = identity_of(st), 0, b''
                    if st.st_size == position:
                        continue
                    f.seek(position)
                    chunk = f.read()
            except OSError:
                continue
            position += len(chunk)
            pending += chunk
            *complete, pending = pending.split(b'\n')
            for raw in complete:
                _show(ctx, raw.decode('utf-8', 'replace').rstrip('\r'))
        return 0
    except KeyboardInterrupt:
        ctx.write('')
        return 0


# --- status ------------------------------------------------------------------------------------

STATUS_LINES = 8
IN_PROGRESS = ('DEVELOPING', 'VALIDATING', 'REVIEWING', 'FIXING', 'INTEGRATING')
BLOCKED = ('BLOCKED_HUMAN', 'BLOCKED_TECHNICAL', 'SUSPENDED')


def lines_backwards(f, end, block=65536):
    """Lines of the binary file ``f`` before offset ``end``, last line first, read in blocks from
    the end. Lines are cut on newline bytes, so a character is never split. The empty text after a
    final newline is not a line."""
    pos, rest, last = end, b'', True
    while pos > 0:
        size = min(block, pos)
        pos -= size
        f.seek(pos)
        parts = (f.read(size) + rest).split(b'\n')
        rest = parts[0]
        for raw in reversed(parts[1:]):
            if not (last and raw == b''):
                yield raw.decode('utf-8', 'replace').rstrip('\r')
            last = False
    if rest or not last:
        yield rest.decode('utf-8', 'replace').rstrip('\r')


def mode_words(instance):
    """The words of the mode in use, saved by the engine (V51)."""
    words = _read(instance / 'state' / 'service.json', {}).get('mode')
    return {'task': 'task', 'tasks': 'tasks', **(words if isinstance(words, dict) else {})}


def capital(word):
    return word[:1].upper() + word[1:]


def last_error(instance):
    """Most recent ERROR line of the activity log since the last start (searched from the end), or None:
    an error from before the last start is over (V28, V4UX-12), and so is the error of a task that is now
    finished (V48)."""
    path = instance / 'logs' / 'activity.log'
    finished = {}
    word = re.escape(capital(mode_words(instance)['task']))

    def over(line):
        task = re.match(rf'(?:Task|{word}) ([A-Za-z0-9][\w.-]*) ', (line.split(None, 4)[4:] or [''])[0])
        if not task:
            return False
        tid = task.group(1)
        if tid not in finished:
            finished[tid] = _read(instance / 'state' / 'tasks' / f'{tid}.json', {}).get('status') == 'DONE'
        return finished[tid]
    try:
        with open(path, 'rb') as f:
            for line in lines_backwards(f, os.fstat(f.fileno()).st_size):
                if _level(line) == 'ERROR' and not over(line):
                    return line
                if _level(line) == 'INFO' and (line.split(None, 4)[4:] or [''])[0] in STARTED_LINES:
                    return None
    except OSError:
        return None
    return None


def disk_problem(ctx, instance, svc, state):
    """Why work is held for lack of disk space, or None. A completely full disk refuses also the state of the
    engine, so the free space is looked at here too (V43B).

    The saved reason counts only while the engine runs: after a crash, or a stop that could not be saved, it
    stays in the file even when there is space again."""
    low = svc.get('disk_low') if state == 'running' else None
    if isinstance(low, dict) and low.get('message'):
        return low['message']
    data = _read(instance / 'project.json', {})
    minimum, free = min_free(data if isinstance(data, dict) else {}), ctx.disk_free(instance)
    return low_text(free, minimum) if minimum and free is not None and free < minimum else None


def ended_suddenly(ctx, instance, state):
    """Why the first line says more than "stopped", or None (V48). The engine removes RUNNING.lock whenever it ends
    by itself: the file without a running engine means a crash, a killed program or a computer turned off."""
    if state != 'stopped' or not (instance / 'RUNNING.lock').exists() or engine_state(instance, ctx) != 'stopped':
        return None  # looked at again: an engine that starts now has just written the file
    epoch = _read(instance / 'state' / 'heartbeat.json', {}).get('epoch')
    when = f' Last sign of activity: {_when(epoch, ctx)}.' if type(epoch) in (int, float) else ''
    return ('it did not stop normally (for example the computer was turned off, or the program was closed).' + when
            + ' The saved work is kept.')


def approvals_line(approvals):
    """What the person has to do about the approvals that are waiting (V48)."""
    from .menu import STAGES
    ap = approvals[0]
    if len(approvals) > 1:
        what = f'{len(approvals)} approvals are waiting for you'
    else:
        what = (f"1 approval is waiting for you, task {ap['task']}: "
                + STAGES.get(ap['stage'], f'approval for the step "{ap["stage"]}"'))
    return f'To do: {what}. Give {"it" if len(approvals) == 1 else "them"} with: ork menu, then choice 4'


def limit_problems(instance, ctx):
    """[(sentence, level)] for the AI services of a project that cannot be used now."""
    from ..core.progress_report import _limited
    problems = []
    for sid, s in sorted(_read(instance / 'state' / 'services.json', {}).items()):
        if not _limited(s, ctx.now()):      # available, or a limit whose time has passed (F16)
            continue
        if s['status'] in ('WAITING_QUOTA', 'WAITING_RATE_LIMIT', 'TEMPORARILY_UNAVAILABLE'):
            text = 'subscription limit reached' if s['status'] == 'WAITING_QUOTA' else 'temporarily unavailable'
            when = s.get('next_attempt') or s.get('until')
            name = f'AI {sid}'
            if sid.startswith('network:'):
                name, text = f'Online copy of the project "{sid[8:]}"', 'cannot be reached'
            problems.append((f'{name}: {text}.' + (f' Next attempt at {_when(when, ctx)}.' if when else ''), 'WARN'))
        else:
            cause = re.search(r': (auth|credit|missing) \(', str(s.get('reason') or ''))
            text = {'auth': 'not signed in', 'credit': 'its credit or subscription has ended',
                    'missing': 'its program was not found'}.get(cause.group(1) if cause else '', 'needs your attention')
            problems.append((f'AI {sid}: {text}. See: ork questions', 'ERROR'))
    return problems + quota_lines(instance, ctx)


def quota_lines(instance, ctx):
    """[(sentence, level)] for the usage limits of the project (V15), as the engine saw them last."""
    from ..core.quota_watch import state_lines
    record = _read(instance / 'state' / 'service.json', {}).get('quota') or {}
    return [(f'AI {label}: {text}.', level) for label, text, level in state_lines(record, ctx.now(), ctx.tz)]


def balance_lines(instance):
    """Who got the last work and why, while the work of a role is shared (V35)."""
    from ..core.quota_policy import balance_lines as lines
    return lines(_read(instance / 'state' / 'service.json', {}).get('balancing'))


def review_lines(instance, tasks):
    """[(sentence, level)], at most two: second reviews that were skipped and reviews after the merge to look at (V36)."""
    skipped, later = [], []
    for task in tasks:
        state = _read(instance / 'state' / 'tasks' / f"{task.get('id')}.json", {}) if isinstance(task, dict) else {}
        second, audits = state.get('second_review'), state.get('audits')
        if isinstance(second, dict) and second.get('state') == 'skipped':
            skipped.append((task['id'], str(second.get('reason') or 'reason not known')))
        last = audits[-1] if isinstance(audits, list) and audits and isinstance(audits[-1], dict) else {}
        if last and last.get('verdict') != 'APPROVED':
            later.append(task['id'])

    def names(ids):
        return ', '.join(map(str, ids[:5])) + (f' and {len(ids) - 5} more' if len(ids) > 5 else '')
    out = []
    if skipped:
        why = {reason for _, reason in skipped}
        out.append((f'Second review skipped: {names([tid for tid, _ in skipped])}'
                    + (f' ({one_line(why.pop(), 100)}).' if len(why) == 1 else '. See why with: ork report'), 'WARN'))
    if later:
        out.append((f'Not approved by a review after the merge: {names(later)}. See: ork report', 'WARN'))
    return out


def cmd_status(a, ctx):
    from . import projects
    if getattr(a, 'all', False):
        return projects.status_all(a, ctx)
    instance = find_instance(a, ctx)
    svc = _read(instance / 'state' / 'service.json', {})
    state = engine_state(instance, ctx)
    problem = disk_problem(ctx, instance, svc, state)
    disk = f'. {problem}' if problem else ''
    sudden = ended_suddenly(ctx, instance, state)
    if state == 'running' and (svc.get('paused') or disk):
        ctx.write('Orkestrator: running, work is paused'
                  + (' (continue with: ork resume)' if svc.get('paused') else '') + disk, 'WARN')
    elif state == 'running':
        ctx.write('Orkestrator: running', 'OK')
    elif state == 'starting':
        ctx.write('Orkestrator: starting' + disk, 'WARN')
    elif sudden:
        ctx.write(f'Orkestrator: stopped, but {sudden} Continue with: ork start'
                  + disk.replace(WHAT_TO_DO, 'Free some space before you start it.'), 'WARN')
    else:
        ctx.write('Orkestrator: stopped (start it with: ork start)'
                  + disk.replace(WHAT_TO_DO, 'Free some space before you start it.'), 'WARN' if disk else None)
    ctx.write(f"Project: {svc.get('project_name') or instance.name} ({instance})")
    if svc.get('safe_mode'):
        ctx.write('Work is paused for safety. See the open questions with: ork questions', 'ERROR')

    plan = _read(instance / 'state' / 'plan' / 'current.json', {}).get('tasks') or []
    counts = {'done': 0, 'in progress': 0, 'blocked': 0, 'waiting': 0}
    for task in plan:
        if not isinstance(task, dict) or task.get('status', 'approved') != 'approved':
            continue
        status = _read(instance / 'state' / 'tasks' / f"{task.get('id')}.json", {}).get('status')
        key = ('done' if status == 'DONE' else 'in progress' if status in IN_PROGRESS
               else 'blocked' if status in BLOCKED else 'waiting')
        counts[key] += 1
    if plan:
        ctx.write(capital(mode_words(instance)['tasks']) + ': ' + ', '.join(f'{n} {k}' for k, n in counts.items()),
                  'ERROR' if counts['blocked'] else None)
    else:
        ready = tasks_to_approve(instance)
        ctx.write('Tasks: none yet' if ready is None else f'Tasks: none yet. {ADD_TASK}' if not ready
                  else f'Tasks: {ready} ready for the first start')

    waiting = [q for q in _questions(instance) if q.get('status') == 'open']
    from .menu import waiting_for_you
    approvals = waiting_for_you(instance)[0][1]  # without those already given and not read yet
    if waiting:
        ctx.write(f'Questions: {len(waiting)} waiting for your answer. See them with: ork questions'
                  + (f'. {approvals_line(approvals)}' if approvals else ''), 'QUESTION')
    elif approvals:
        ctx.write(approvals_line(approvals), 'QUESTION')
    else:
        ctx.write('Questions: none')

    # At most STATUS_LINES lines in all: beyond the room left, the AI services are grouped in one line.
    others = others_running(instance, ctx)
    from .emails import status_line
    emails = status_line(instance, _read(instance / 'project.json', {}))
    shared = balance_lines(instance)
    room = STATUS_LINES - 5 - bool(svc.get('safe_mode')) - bool(others) - bool(emails) - len(shared)
    reviews = review_lines(instance, plan)[:max(0, room - 1)]
    room = max(1, room - len(reviews))
    problems = limit_problems(instance, ctx)
    if len(problems) > room:
        rest = problems[room - 1:]
        attention = any(level == 'ERROR' for _, level in rest)
        problems = problems[:room - 1] + [(
            f'AI: {len(rest)} more services are limited or unavailable.'
            + (' Some need your attention. See: ork questions' if attention else ''),
            'ERROR' if attention else 'WARN')]
    for text, level in problems:
        ctx.write(text, level)
    if not problems:
        ctx.write('AI limits: none reached')
    for line in shared:
        ctx.write(line)
    for text, level in reviews:
        ctx.write(text, level)

    error = (last_error(instance) or (problem and 'not enough free space on the disk, see the first line')
             or (sudden and 'the last run ended suddenly, see the first line'))
    ctx.write(f'Last error: {error}' if error else 'Last error: none', 'ERROR' if error else None)
    if emails:
        ctx.write(emails, 'WARN')
    if others:
        ctx.write(f'{others_note(others)}. {projects.SHARED_LIMITS} See them all with: ork status --all', 'WARN')
    return 0


# --- doctor ------------------------------------------------------------------------------------

GIT_FIX = {'win32': 'Install it with: winget install --id Git.Git -e (or from https://git-scm.com)',
           'darwin': 'Install it with: xcode-select --install'}
GIT_FIX_DEFAULT = 'Install git with your package manager, or see https://git-scm.com/downloads'
AGENT_FIX = ('Install Claude Code (https://docs.claude.com/en/docs/claude-code) or Codex CLI '
             '(https://github.com/openai/codex), then sign in once.')
# The program of one assistant (V48): the other program, installed alone, does not solve the problem.
PROGRAM_FIX = {
    'claude': 'Install Claude Code (https://docs.claude.com/en/docs/claude-code), then sign in once. Codex CLI alone '
              'is not enough for this project.',
    'codex': 'Install Codex CLI (https://github.com/openai/codex), then sign in once. Claude Code alone is not '
             'enough for this project.',
}
PROGRAM_FIX_DEFAULT = 'Install that program, or correct the "command" of this assistant in {path}'


def _writable(path):
    """True if a file can be created in ``path`` (or in its nearest existing parent)."""
    path = Path(path)
    while not path.exists():
        if path.parent == path:
            return False
        path = path.parent
    # mkstemp creates a new file exclusively (O_EXCL, never through a link): only that file is removed.
    try:
        fd, probe = tempfile.mkstemp(prefix='.ork-doctor-', suffix='.tmp', dir=path)
    except OSError:
        return False
    try:
        os.close(fd)
    finally:
        try:
            os.unlink(probe)
        except OSError:
            pass
    return True


def _available(ctx, program):
    if Path(program).is_absolute() or os.sep in program or (os.altsep and os.altsep in program):
        return Path(program).is_file()
    return bool(ctx.which(program))


# V33 (C59): "env.set" reaches every program Orkestrator starts, also the tests and scripts run to
# check the work, which the AI assistants write. A secret there could be read and sent elsewhere.
SECRET_ENV_PROBLEM = ('These variables in "env.set" look like secrets: {names}. Every program Orkestrator '
                      'starts gets them, also the tests and scripts that check the work.')
SECRET_ENV_FIX = ('Remove them from "env.set". Set the secret in the environment where Orkestrator starts, '
                  'and list its name under "env.agent_private" with the AI assistants allowed to use it, '
                  'for example "MY_TOKEN": ["assistant-1"].')


def secret_env_names(ex):
    """Names refused in env.set because they look like secrets (V33), in the order of the error."""
    names = []
    for name, reason in re.findall(r'^- env\.set\.(.+?): (.*)$', str(ex), re.M):
        if SECRET_IN_ENV_SET in reason and name not in names:
            names.append(name)
    return names


def doctor_checks(ctx, instance=None, project_error=None):
    """Yield (level, message, fix). Never sends requests to the AI assistants."""
    v = ctx.version_info
    if tuple(v[:2]) >= (3, 10):
        yield 'OK', f'Python {v[0]}.{v[1]}.{v[2]}', None
    else:
        yield 'ERROR', f'Python {v[0]}.{v[1]} is too old.', 'Install Python 3.10 or newer from https://www.python.org/downloads/'

    yield from doctor.folder_checks(ctx)

    git = ctx.which('git')
    git_fix = GIT_FIX.get(ctx.platform) or doctor.linux_git_fix(ctx) or GIT_FIX_DEFAULT
    if doctor.apple_tools_missing(ctx, git):
        git = None
        yield 'ERROR', "Apple's developer tools are missing. They contain git, which Orkestrator uses internally " \
            'to keep versions.', 'Install them with: xcode-select --install'
    elif not git:
        yield 'ERROR', 'git is missing (Orkestrator uses it internally to keep versions).', git_fix
    else:
        try:
            out = ctx.run([git, '--version'], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
            ok = out.returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
        if ok:
            yield 'OK', 'git is installed', None
        else:
            yield 'ERROR', 'git is installed but does not work.', 'Reinstall it. ' + git_fix

    found = [name for name in ('claude', 'codex') if ctx.which(name)]
    if found:
        yield 'OK', 'AI assistants found: ' + ', '.join(found), None
    else:
        yield 'ERROR', 'No AI assistant was found on this computer.', AGENT_FIX

    settings = ctx.settings
    if _writable(settings.parent):
        yield 'OK', f'Settings folder can be written ({settings.parent})', None
    else:
        yield 'ERROR', f'The settings folder cannot be written ({settings.parent}).', \
            'Check the folder permissions, or ask the computer administrator.'

    if instance is None:
        if git and ok:
            yield from doctor.identity_checks(ctx, git)
        yield 'WARN', project_error or 'No project is selected.', 'Create a project with: ork new-project'
        return
    yield 'OK', f"Project: {project_name(instance)} (Orkestrator's files for it: {instance})", None
    for folder in (instance, instance / 'logs', instance / 'state'):
        if not _writable(folder):
            yield 'ERROR', f'The folder {folder} cannot be written.', \
                'Check the folder permissions, or move the project to a folder you own.'
    try:
        cfg = load_config(instance)
    except (ConfigError, OSError, ValueError, TypeError, KeyError, AttributeError) as ex:
        yield 'ERROR', f'The project settings have a problem. {settings_problem(ex)}', \
            f'Correct {instance / "project.json"} or create the project again with: ork new-project'
        secrets = secret_env_names(ex)
        if secrets:
            yield 'ERROR', SECRET_ENV_PROBLEM.format(names=', '.join(secrets)), SECRET_ENV_FIX
        if 'notifications.email.password' in getattr(ex, 'fields', ()):     # V53
            yield 'ERROR', 'The password of the notification emails is written in the project settings.', \
                'Remove it from there, then type: ork email setup (it is saved outside the project).'
        yield from doctor.disk_checks(ctx, instance)
        return
    yield 'OK', 'Project settings are valid', None
    # Only if an assistant does not have a name of its own ("git_identity") for the versions it saves (V48).
    if git and ok and any(not agent.get('git_identity') for agent in cfg.agents.values()):
        yield from doctor.identity_checks(ctx, git)
    yield from doctor.disk_checks(ctx, instance, cfg.data)
    problem = None if _read(instance / 'state' / 'service.json', {}).get('plan') else plan_problem(instance)
    if problem:
        yield 'ERROR', problem, f'Correct {instance / "plan.json"}, or ask for help.'
    elif tasks_to_approve(instance) == 0:
        yield 'WARN', NO_TASKS, ADD_TASK
    for aid, agent in sorted(cfg.agents.items()):
        command = agent.get('command') or []
        program = str(command[0]) if command else ''
        if program and not _available(ctx, program):
            yield 'ERROR', f'The AI assistant "{aid}" needs the program "{program}", which was not found.', \
                PROGRAM_FIX.get(program) or PROGRAM_FIX_DEFAULT.format(path=instance / 'project.json')
    from . import emails
    yield from emails.checks(ctx, instance, cfg.data)
    if (cfg.data.get('storage') or {}).get('mode', 'github') != 'github':
        return
    env = {**ctx.env, 'GIT_TERMINAL_PROMPT': '0', 'GCM_INTERACTIVE': 'never'}
    for rid, repo in sorted(cfg.data.get('repositories', {}).items()):
        if not git or not repo.get('url'):
            continue
        try:
            out = ctx.run([git, 'ls-remote', '--heads', repo['url']], capture_output=True, text=True,
                          timeout=60, stdin=subprocess.DEVNULL, env=env)
            ok = out.returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
        if ok:
            yield 'OK', f'Online project copy "{rid}" can be reached', None
        else:
            yield 'ERROR', f'The online project copy "{rid}" cannot be reached.', \
                'Check the internet connection and that you are signed in to GitHub on this computer.'


def cmd_doctor(a, ctx):
    instance, project_error = None, None
    try:
        instance = find_instance(a, ctx)
    except Stop as ex:
        project_error = str(ex).split(' Create one')[0]
    code = _report_checks(ctx, instance, project_error)
    if instance is not None:
        doctor.offer_cleanup(ctx, instance)
    return code


def _report_checks(ctx, instance, project_error):
    errors = warnings = 0
    for level, message, fix in doctor_checks(ctx, instance, project_error):
        ctx.write(f'{level:<6} {message}', level)
        if fix:
            ctx.write(f'       Fix: {fix}')
        errors += level == 'ERROR'
        warnings += level == 'WARN'
    ctx.write('')
    if errors:
        ctx.write(f'{errors} problem(s) found. Follow the "Fix" lines above, then run: ork doctor', 'ERROR')
        return 1
    if warnings:
        ctx.write('This computer is ready, but something is still to do: follow the "Fix" lines above.', 'WARN')
    else:
        ctx.write('Everything needed is in place.', 'OK')
    return 0


# --- version, help and later commands ----------------------------------------------------------

HELP = """Orkestrator commands:
  (ork is the short name of orkestrator: type either one, they work the same)
  ork start           Start working in the background and open the activity window
                      (--no-log-window: do not open the window)
  ork stop            Stop after the current work (--now: stop immediately, work is kept)
  ork pause           Pause new work            ork resume     Continue the work
  ork status          Show what is happening
  ork log             Follow the activity (--lines N: lines shown first; Ctrl+C closes)
  ork questions       Show the questions waiting for your answer
  ork answer Q-007 "your answer"
  ork task add        Describe a new task, step by step, and add it to the plan
  ork doctor          Check this computer and tell how to fix problems
  ork menu            Menu with numbered choices (also: ork with nothing after it)
  ork new-project     Create a new project, step by step
  ork version         Show the version
  ork help            Show this help
Every command uses your default project; add --instance FOLDER to use another project folder."""


# Shown after HELP, whose exact text is also in the guides (docs/guide).
HELP_UPDATES = """New versions of Orkestrator:
  ork update          Look for a new version and install it now (--check: only look)
  ork settings --auto-update on|off --update-channel stable|preview
                      Change the automatic updates
Without questions, for example in a script:
  ork settings        Show the settings of the project. Change them with: --autonomy LEVEL --authors N
                      --author ASSISTANT --reviewer ASSISTANT --validation "COMMAND"
  ork start --autonomy LEVEL --authors N
                      The same, but only for this work session
  ork task add --title "..." --description "..." --criteria "..." --paths src/
                      Add a task (--whole-project instead of --paths lets it change every file; also --priority;
                      repeat --criteria for more points)
  ork approvals       Show the approvals waiting for you    ork approve T01    Give one
Work sessions (docs/V4-V10.md):
  ork --resume        Continue the last session, with the same options (also: ork start --resume)
  ork history         Show the last sessions and what you did (--session ID, --last N, --since 2026-12-31,
                      --grep TEXT)
AI assistants and usage limits (docs/V4-V15.md):
  ork agents          Show the assistants, what each one does and how much of its quota is used
  ork agents set --author ASSISTANT --reviewer ASSISTANT
                      Change who writes and who checks (also --author-fallback, --reviewer-fallback: who takes
                      over at the usage limit)
  ork agents add      Add an assistant for a program found on this computer
  ork settings --warn-at 50,75 --stop-at 90
                      When to warn about the quota, and when to start no new work (off: never)
  ork settings --authors-pool codex,claude --balancing on
                      Share the work between several assistants, according to the quota that each one has
                      left (also --reviewers-pool; docs/V4-V35.md)
A second review by another AI (docs/V4-V36.md):
  ork settings --second-review always
                      Merge only what another AI approves too (also when_same_llm, sampled, on_demand, off;
                      --second-reviewer ASSISTANT, --second-percent N, --second-on-quota wait|skip)
  ork review again T1 --with ASSISTANT
                      One more review of the task T1. After the merge it is only an opinion: nothing is undone
Notifications by email (docs/V4-V53.md):
  ork email           Show the settings (setup: set them, step by step; test: send a test email;
                      on, off: turn the emails on or off)
Work done outside Orkestrator, by people or other tools (docs/V4-V52.md):
  ork task deliver T1 Take the new version from the branch of the task T1, then check and review it
                      (--show: show the versions already taken and the last review)
How the whole project is going (docs/V4-V13.md):
  ork progress        Every task, the questions and the limits on one screen, with the time still needed
                      (--watch: keep it updated, for a second window;
                      --interval N: every N seconds, without it: every 30 seconds)
  ork start --progress-window
                      Open that view in a new window when the work starts
  ork report          Save a report of the plan, point by point (--format md|html, --out FILE, --open)
Several projects, also at the same time (docs/V4-V14.md):
  ork projects        Show your projects (--remove NAME: take one off the list, its files stay)
  ork status --all    What is happening in every project    ork log --all     The activity of all of them
  ork stop --all      Stop every project; ork --resume continues all the projects that were working
  ork progress --all  The same view for every project   ork report --all  One report with all of them
  ork COMMAND --project NAME
                      Use this project. Without it: the one of the present folder, else the last one used
More about one command: ork COMMAND --help, for example: ork start --help"""

# One line for each command, in "ork COMMAND --help".
ABOUT = {
    'start': 'Start working on your project in the background and open the activity window.',
    'stop': 'Stop after the current work. The work is kept: ork start continues it.',
    'pause': 'Pause new work. The work that is already running ends normally.',
    'resume': 'Continue the work after a pause.',
    'status': 'Show what is happening in your project.',
    'progress': 'Show the whole project on one screen: every task, what waits for you, the limits and the time still needed.',
    'report': 'Save a report of the plan, point by point, to read or to share.',
    'log': 'Follow the activity of your project in this window. Ctrl+C closes it; the work goes on.',
    'questions': 'Show the questions and the approvals that are waiting for you.',
    'answer': 'Answer a question of your project, for example: ork answer Q-007 "Yes, go ahead"',
    'doctor': 'Check this computer and your project, and tell how to fix the problems.',
    'version': 'Show the version of Orkestrator.',
    'help': 'Show all the commands.',
    'menu': 'Open the menu with numbered choices.',
    'new-project': 'Create a new project, step by step. With --name nothing is asked.',
    'task': 'Describe a new task, step by step or with the options, and add it to the plan (add), or take the new '
            'version of a task done outside Orkestrator (deliver).',
    'update': 'Look for a new version of Orkestrator and install it now.',
    'settings': 'Show or change the settings of your project and the automatic updates.',
    'review': 'Ask another AI assistant to review a task again. Before the merge its approval is needed too; after the '
              'merge it is only an opinion: nothing is undone.',
    'approvals': 'Show the approvals that are waiting for you.',
    'approve': 'Give an approval that is waiting for you, without other questions.',
    'history': 'Show the last work sessions: when they began and ended, their options and what you did.',
    'projects': 'Show your projects, take one off the list, or move their files out of the program folder.',
    'agents': 'Show the AI assistants, what each one does and how much of its quota is used; change who does what, or '
              'add one.',
    'email': 'Receive an email when something happens in your project: set it up, try it, turn it on or off.',
}

# One example for each command, in "ork COMMAND --help" (V10).
EXAMPLES = {
    'start': 'ork start --autonomy supervised --authors 2', 'stop': 'ork stop --now', 'pause': 'ork pause',
    'resume': 'ork resume', 'status': 'ork status', 'log': 'ork log --lines 50', 'questions': 'ork questions',
    'answer': 'ork answer Q-007 "Yes, go ahead"', 'approvals': 'ork approvals', 'approve': 'ork approve T01',
    'doctor': 'ork doctor', 'version': 'ork version', 'help': 'ork help', 'menu': 'ork menu',
    'new-project': 'ork new-project --name "My app" --storage local --autonomy balanced --yes',
    'task': 'ork task add --title "Monthly report" --description "Print the monthly report" '
            '--criteria "The report opens without errors" --paths src/ --priority P1',
    'update': 'ork update --check',
    'settings': 'ork settings --autonomy balanced --authors 2 --validation "python -m pytest"',
    'history': 'ork history --last 3 --grep approved', 'email': 'ork email test',
    'projects': 'ork projects --remove my-app',
    'progress': 'ork progress --watch', 'report': 'ork report --format html --open',
    'agents': 'ork agents set --author claude --reviewer codex', 'review': 'ork review again T1 --with claude',
}


def cmd_version(a, ctx):
    v = ctx.version_info
    ctx.write(f'Orkestrator {__version__} (Python {v[0]}.{v[1]}.{v[2]})')
    return 0


def cmd_help(a, ctx):
    ctx.write(HELP)
    ctx.write(HELP_UPDATES)
    return 0


def unknown_command(name, ctx):
    close = difflib.get_close_matches(name.lower(), COMMANDS, 1)
    hint = f' Did you mean: ork {close[0]}?' if close else ''
    ctx.write(f'"{name}" is not an Orkestrator command.{hint} See: ork help', 'ERROR', err=True)
    return 2


def cmd_menu(a, ctx):
    from .menu import cmd_menu as run_menu
    return run_menu(a, ctx)


def show_deliveries(ctx, instance, task):
    """The versions taken for an outside task and the last review, for the person who does the work (V52)."""
    state = _read(instance / 'state' / 'tasks' / f"{task['id']}.json", {})
    ctx.write(f"Task {task['id']} \"{task.get('title') or ''}\", work done on the branch {source_branch(task)}")
    versions = [d for d in [*(state.get('deliveries') or []), state.get('delivery')] if isinstance(d, dict)]
    if not versions:
        ctx.write('No version was taken yet.')
    for d in versions:
        ctx.write(f"  {d.get('n')}. {d.get('sha')} from {d.get('branch')}, taken {_when(d.get('at'), ctx)}: "
                  f"{d.get('result') or 'not finished yet'}")
    report = next((d['report'] for d in reversed(versions) if d.get('report')), None)
    if report:
        ctx.write('')
        ctx.write(f'Last review ({report}):')
        try:
            ctx.write(Path(report).read_text(encoding='utf-8'))
        except (OSError, UnicodeError):
            ctx.write('This file cannot be read.', 'WARN')
    return 0


def cmd_deliver(a, ctx):
    instance = find_instance(a, ctx)
    if not a.task:
        raise Stop('Write the number of the task, for example: ork task deliver T1')
    tasks = [t for t in _read(instance / 'state' / 'plan' / 'current.json', {}).get('tasks') or [] if isinstance(t, dict)]
    task = next((t for t in tasks if str(t.get('id')).casefold() == a.task.casefold()), None)
    if task is None:
        raise Stop(f'The task {a.task} is not in the plan in use.', 1)
    if not is_external(task):
        raise Stop(f'The task {task["id"]} is done by the AI, not outside Orkestrator: there is no version to take.', 1)
    if a.show:
        return show_deliveries(ctx, instance, task)
    return request(ctx, instance, 'task-deliver', {'task': task['id']}, 'operator_roles',
                   f'The present version of the branch {source_branch(task)} will be taken, checked and reviewed.',
                   'Orkestrator is not running. The version will be taken when it starts.')


def cmd_review(a, ctx):
    """``ork review again TASK --with ASSISTANT`` (V36)."""
    from .agents import _load
    instance = find_instance(a, ctx)
    if not a.task:
        raise Stop('Write the number of the task, for example: ork review again T1')
    tasks = [t for t in _read(instance / 'state' / 'plan' / 'current.json', {}).get('tasks') or [] if isinstance(t, dict)]
    task = next((t for t in tasks if str(t.get('id')).casefold() == a.task.casefold()), None)
    if task is None:
        raise Stop(f'The task {a.task} is not in the plan in use.', 1)
    state, cfg = _read(instance / 'state' / 'tasks' / f"{task['id']}.json", {}), _load(instance)
    if not state.get('started'):
        raise Stop(f"The task {task['id']} has not started yet: there is nothing to review.", 1)
    merged = state.get('status') == 'DONE'
    agent = _another_reviewer(cfg, task, state, a.agent, merged)
    if merged:
        done = (f"{agent} will review the task {task['id']} as it was merged. Nothing is undone. See the result with: "
                'ork report')
    else:
        done = f"{agent} must approve the task {task['id']} too before it is merged."
    return request(ctx, instance, 'review-again', {'task': task['id'], 'agent': agent}, 'operator_roles', done,
                   'Orkestrator is not running. The review will be done when it starts.')


def _another_reviewer(cfg, task, state, typed, merged):
    """The assistant for one more review: the one typed (its name or its program), else the one of the settings, else any
    that can do it. The engine checks it again."""
    from .settings import program_of
    author = None if is_external(task) else cfg.provider(state.get('developed_by') or cfg.role_agent('author'))
    first = state.get('reviewed_by') or cfg.role_agent('reviewer')
    able = [aid for aid, agent in cfg.agents.items() if 'review' in agent['capabilities'] and cfg.provider(aid) != author
            and (merged or aid != first) and typed in (None, aid, program_of(agent))]
    able.sort(key=lambda aid: (aid != typed, aid != cfg.second_review.agent, aid == first))
    if able:
        return able[0]
    if typed:
        raise Stop(f'"{typed}" cannot review this task again. ' + ANOTHER_AI.format('' if merged else ', and not the first reviewer'), 1)
    raise Stop('No assistant of this project can review this task again. '
               + ANOTHER_AI.format('' if merged else ', and not the first reviewer'), 1)


ANOTHER_AI = ('It must be another AI than the author{}. See the assistants with: ork agents. Add one with: ork agents add '
              'PROGRAM --role reviewer')


TASK_OPTIONS = ('title', 'description', 'criteria', 'paths', 'whole_project', 'priority', 'repository', 'branch')


def cmd_task(a, ctx):
    """``ork task add``: the same steps as menu choice 6. ``ork task deliver``: see ``cmd_deliver``."""
    if a.action == 'deliver':
        return cmd_deliver(a, ctx)
    if a.task or a.show:
        raise Stop('To add a task type only: ork task add')
    from .menu import Menu
    given = any(getattr(a, name, None) is not None for name in TASK_OPTIONS)
    try:
        return Menu(a, ctx).do_new_task(a if given else None)
    except EOFError:  # closed window or end of a script, before the confirmation
        ctx.write('No more answers were given. Nothing was saved.', 'WARN')
        return 1


def cmd_update(a, ctx):
    from .updates import cmd_update as run
    return run(a, ctx)


def cmd_settings(a, ctx):
    from .settings import cmd_settings as run
    return run(a, ctx)


def cmd_agents(a, ctx):
    from .agents import cmd_agents as run
    return run(a, ctx)


def cmd_history(a, ctx):
    from .sessions import cmd_history as run
    return run(a, ctx)


def cmd_email(a, ctx):
    from .emails import cmd_email as run
    return run(a, ctx)


def cmd_projects(a, ctx):
    from .projects import cmd_projects as run
    return run(a, ctx)


def cmd_progress(a, ctx):
    from .progress import cmd_progress as run
    return run(a, ctx)


def cmd_report(a, ctx):
    from .progress import cmd_report as run
    return run(a, ctx)


def cmd_new_project(a, ctx):
    from .wizard import cmd_new_project as run_wizard
    return run_wizard(a, ctx)


COMMANDS = {
    'start': cmd_start, 'stop': cmd_stop, 'pause': cmd_pause, 'resume': cmd_resume, 'status': cmd_status,
    'log': cmd_log, 'questions': cmd_questions, 'answer': cmd_answer, 'doctor': cmd_doctor,
    'version': cmd_version, 'help': cmd_help,
    'menu': cmd_menu, 'new-project': cmd_new_project, 'task': cmd_task,
    'update': cmd_update, 'settings': cmd_settings, 'email': cmd_email,
    'approvals': cmd_approvals, 'approve': cmd_approve, 'history': cmd_history,
    'projects': cmd_projects, 'progress': cmd_progress, 'report': cmd_report, 'agents': cmd_agents,
    'review': cmd_review,
}
DEFAULT_COMMAND = 'help'    # ork alone when nobody is typing (scripts, pipes)
INTERACTIVE_COMMAND = 'menu'


class HelpWanted(Exception):
    """``ork COMMAND --help``: the text to show, whatever else was typed."""


class CommandHelp(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        raise HelpWanted(parser.format_help().rstrip())


def parser():
    p = argparse.ArgumentParser(prog='ork', description='Orkestrator simple commands.', add_help=False)
    p.add_argument('--instance', metavar='FOLDER', help='project folder (without it: the present one, else the last used)')
    p.add_argument('--project', metavar='NAME', help='name of the project, as shown by: ork projects')
    p.add_argument('-h', '--help', action='store_true', help=argparse.SUPPRESS)
    p.add_argument('--version', action='store_true', help=argparse.SUPPRESS)
    p.add_argument('--resume', action='store_true', help=argparse.SUPPRESS)     # see with_command
    sub = p.add_subparsers(dest='cmd', metavar='COMMAND')

    def add(name):
        sp = sub.add_parser(name, add_help=False, description=ABOUT[name], epilog=f'Example: {EXAMPLES[name]}')
        sp.add_argument('-h', '--help', action=CommandHelp, nargs=0, default=argparse.SUPPRESS,
                        help='show this help')
        sp.add_argument('--instance', metavar='FOLDER', default=argparse.SUPPRESS,
                        help='project folder (without it: the present one, else the last used)')
        if name not in ('new-project', 'projects'):     # there a name is something else
            sp.add_argument('--project', metavar='NAME', default=argparse.SUPPRESS,
                            help='name of the project, as shown by: ork projects')
        return sp

    def every(sp, text):
        sp.add_argument('--all', action='store_true', help=text)

    sp = add('start')
    window = sp.add_mutually_exclusive_group()
    window.add_argument('--no-log-window', action='store_true', help='do not open the activity window')
    window.add_argument('--log-window', action='store_true',
                        help='open it: for --resume, when the last session did not')
    sp.add_argument('--progress-window', action='store_true',
                    help='also open a window with the progress of the whole project, which keeps itself updated')
    sp.add_argument('--approve-plan', action='store_true',
                    help='approve and install the present plan file (plan.json), also if a plan is already in use')
    from .settings import add_options as add_settings
    from .wizard import SameOption, add_options
    sp.add_argument('--autonomy', choices=AUTONOMY_LEVELS,
                    help='how often your permission is asked, only for this work session')
    sp.add_argument('--authors', '--coders', action=SameOption, type=int, metavar='N',
                    help='how many tasks can be written at the same time, 1 to 3, only for this work session')
    sp.add_argument('--resume', action='store_true',
                    help='continue the last work session with its options; the options given here come first')
    sp = add('stop')
    sp.add_argument('--now', action='store_true', help='stop immediately; the work done so far is kept')
    sp.add_argument('--wait', type=float, default=600, metavar='SECONDS',
                    help='how long to wait for the end of the current work (without it: 600)')
    every(sp, 'stop every project that is running')
    every(add('status'), 'show every project in one line')
    sp = add('progress')
    sp.add_argument('--watch', action='store_true', help='keep it updated until Ctrl+C, for example in a second window')
    sp.add_argument('--interval', type=int, metavar='N', help='with --watch: update every N seconds (without it: 30)')
    every(sp, 'every project, one after the other')
    sp = add('report')
    sp.add_argument('--format', choices=('md', 'html'),
                    help='md: text for GitHub and editors (used without this option); html: a page for the browser')
    sp.add_argument('--out', metavar='FILE',
                    help="where to save it (without it: a new file in the folder reports of Orkestrator's files)")
    sp.add_argument('--open', action='store_true', help='open it when it is ready')
    every(sp, 'one report with a section for every project')
    from .projects import add_options as add_projects
    add_projects(add('projects'))
    for name in ('pause', 'resume', 'questions', 'approvals', 'doctor', 'version', 'help', 'menu'):
        add(name)
    add('update').add_argument('--check', action='store_true', help='only look for a new version')
    add_settings(add('settings'))
    from .agents import add_options as add_agents
    add_agents(add('agents'))
    sp = add('approve')
    sp.add_argument('approval', metavar='ID', nargs='?', help='task, or name of the approval, as shown by: ork approvals')
    sp.add_argument('--task', help='only the approval of this task')
    sp.add_argument('--stage', help='only the approval for this step: start or integrate')
    sp.add_argument('--note', default='', help='a note to keep with the approval')
    sp.add_argument('--yes', action='store_true', help='accepted for scripts: this command never asks')
    sp = add('history')
    sp.add_argument('--session', metavar='ID', help='only this session')
    sp.add_argument('--last', type=int, metavar='N', help='only the last N sessions (without options: 10)')
    sp.add_argument('--since', metavar='YYYY-MM-DD', help='only from this day')
    sp.add_argument('--grep', metavar='TEXT', help='only the lines with this text')
    from . import emails
    emails.add_options(add('email'))
    add_options(add('new-project'))
    sp = add('review')
    sp.add_argument('action', nargs='?', choices=('again',), default='again', help='again: ask for one more review')
    sp.add_argument('task', nargs='?', metavar='TASK', help='number of the task, for example T1')
    sp.add_argument('--with', dest='agent', metavar='ASSISTANT',
                    help='who reviews: a name shown by ork agents, codex or claude; not the same AI as the author (without it: '
                         'the second reviewer of the settings)')
    sp = add('task')
    sp.add_argument('action', nargs='?', choices=('add', 'deliver'), default='add',
                    help='add: describe a new task; deliver: take the new version of work done outside')
    sp.add_argument('task', nargs='?', metavar='TASK', help='number of the task, only for deliver')
    sp.add_argument('--show', action='store_true',
                    help='only for deliver: show the versions taken and the last review')
    sp.add_argument('--title', help='add: a few words that name the task; with it nothing is asked')
    sp.add_argument('--description', help='add: what should be done, in plain words')
    sp.add_argument('--criteria', action='append', metavar='TEXT',
                    help='add: how you will know it is done (repeat it for more points)')
    sp.add_argument('--paths', action='append', nargs='+', metavar='PATH',
                    help='add: files or folders that may be changed (needed, unless you write --whole-project)')
    sp.add_argument('--whole-project', action='store_const', const=True,
                    help='add: allow changes to every file of the project, instead of --paths')
    sp.add_argument('--priority', help='add: how urgent it is, for example P1 (without it: the middle one)')
    sp.add_argument('--repository', help='add: part of the project, when there is more than one')
    sp.add_argument('--branch', help='add: where the finished work goes, when there is more than one place')
    sp.add_argument('--yes', action='store_true', help='add: confirm that the approvals given are asked again')
    sp = add('log')
    sp.add_argument('--lines', type=int, default=20, metavar='N', help='lines shown first (without it: 20)')
    sp.add_argument('--no-follow', action='store_true', help='show the last lines and end')
    every(sp, 'the activity of every project, with its name in front of each line')
    sp = add('answer')
    sp.add_argument('question', help='number of the question, for example Q-007')
    sp.add_argument('text', nargs='?', help='your answer, in quotes')
    sp.add_argument('--file', help='read the answer from this text file')
    return p


def typed_command(argv):
    """The word typed as the command, or None (only options, or an option this parser explains itself)."""
    words = iter(argv)
    for word in words:
        if word in ('--instance', '--project', '--autonomy', '--authors', '--coders'):   # options of ork --resume too
            next(words, None)
        elif not word.startswith('-'):
            return word
    return None


def with_command(argv):
    """``ork --resume ...`` is ``ork start --resume ...``."""
    argv = list(argv)
    if '--resume' not in argv or typed_command(argv[:argv.index('--resume')]) is not None:
        return argv
    return ['start', *argv]


def main(argv=None, ctx=None):
    ctx = ctx or System()
    given = list(sys.argv[1:] if argv is None else argv)
    argv = with_command(given)
    typed = typed_command(argv)
    if typed is not None and typed not in COMMANDS:
        return unknown_command(typed, ctx)
    try:
        a = parser().parse_args(argv)
    except HelpWanted as ex:
        ctx.write(str(ex))
        return 0
    a.typed = given         # for the history
    if a.help:
        name = 'help'
    elif a.version:
        name = 'version'
    elif a.cmd:
        name = a.cmd
    else:
        from .menu import interactive
        name = INTERACTIVE_COMMAND if interactive(ctx) else DEFAULT_COMMAND
    try:
        return COMMANDS[name](a, ctx)
    except Stop as ex:
        ctx.write(str(ex), 'ERROR', err=True)
        return ex.code
    except KeyboardInterrupt:
        ctx.write('')
        return 130
