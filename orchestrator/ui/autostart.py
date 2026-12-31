"""Optional restart after a reboot (M13, R09), for one chosen project. Off unless the person turns it on.

  enable(instance, ctx) | disable(instance, ctx) | status(instance, ctx)      each returns a ``Report``
  run(instance)       what the computer runs: the normal ``ork start --resume``, if the work may continue

One entry for each project, in the person's own account and without administrator rights: a systemd user service
on Linux, a LaunchAgent on macOS, a scheduled task on Windows. Its name comes from the project folder, so enabling
twice keeps one entry and disabling touches no other. The entry only calls ``run`` once: whether the project may
start is decided then, with the rule of every automatic restart (``core/recovery.py``) and the locks of ``ork start``.

``ctx`` is ``commands.System``: tests replace the platform, the commands, the environment and the home folder.
"""
import argparse
import hashlib
import io
import os
import plistlib
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape

from ..core import history
from ..core.projects import path_key
from ..core.recovery import recovery_denial
from ..core.util import iso
from .commands import EXIT_BUSY, System, computer_reason, engine_state, main as ork, one_line, project_name

ON, OFF, INCOMPLETE, UNKNOWN = 'on', 'off', 'incomplete', 'unknown'
AT_BOOT, AT_LOGIN = 'boot', 'login'
PREFIX = 'orkestrator-autostart-'
LOG = 'autostart.log'                   # in the logs folder of the project
LOG_BYTES = 256 * 1024
COMMAND_SECONDS = 30
# Folders only, never keys or passwords. systemd and launchd start programs with a very short PATH, without the
# folders where Git and the AI assistants usually are.
KEPT_ENV = ('PATH', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'CLAUDE_CONFIG_DIR', 'CODEX_HOME')

# The entry names the installation, which can be older than this file: the version chosen by the updates (V11) is
# looked up there, then used. One line, because not every system can store more. The first place where Python looks
# for code is replaced: with -c it is the current folder, where a file could have the name of a Python module.
BOOT = ("import sys; from pathlib import Path; base = sys.argv.pop(1); sys.path[0] = base; "
        "from orchestrator.ui.updates import runtime; from supervisor_runtime.updates import confirmed_engine; "
        "chosen = confirmed_engine(runtime(Path(base))); sys.path[0] = str(chosen['path']) if chosen else base; "
        "[sys.modules.pop(m) for m in list(sys.modules) if m.split('.')[0] in ('orchestrator', 'supervisor_runtime')]; "
        "from orchestrator.ui.autostart import main; sys.exit(main())")


@dataclass
class Report:
    """``state``: what is true now, also after a failure. ``ok``: the request was carried out. ``when``: 'boot' or
    'login'. ``lines``: [(text, level)] for ``ctx.write``."""
    state: str
    ok: bool = True
    when: str = AT_LOGIN
    lines: list = field(default_factory=list)

    def show(self, ctx):
        for text, level in self.lines:
            ctx.write(text, level)


class Failed(Exception):
    """A reason in plain words. The caller says what the state is now."""


# --- the computer --------------------------------------------------------------------------------

def _text(data):
    if not isinstance(data, bytes):
        return data or ''
    data = data.replace(b'\0', b'')         # schtasks can answer in UTF-16
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError:
        return data.decode('oem' if os.name == 'nt' else 'utf-8', 'replace')


def _call(ctx, *argv):
    """(it worked, its output or the reason in plain words)."""
    try:
        done = ctx.run(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       timeout=COMMAND_SECONDS)
    except subprocess.TimeoutExpired:
        return False, f'"{argv[0]}" did not answer in {COMMAND_SECONDS} seconds.'
    except OSError as ex:
        return False, f'"{argv[0]}" could not be used: {computer_reason(ex)}.'
    if done.returncode == 0:
        return True, _text(done.stdout)
    said = one_line(_text(done.stderr).strip() or _text(done.stdout).strip())
    return False, f'"{" ".join(argv[:3])}" failed (code {done.returncode})' + (f': {said}' if said else '.')


def _must(ctx, *argv):
    worked, text = _call(ctx, *argv)
    if not worked:
        raise Failed(text)
    return text


def _read(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _write(path, data):
    """Whole or not at all, and only for this account."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix='.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(handle, 'wb') as f:
            f.write(data)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def _uid():
    return str(getattr(os, 'getuid', lambda: 0)())


class Entry:
    """The registration of one project on one system."""
    kind = ''
    program = ''        # the command of the system that this needs
    missing = ''        # what to say without it

    def __init__(self, instance, ctx):
        self.instance, self.ctx = instance, ctx
        key = '\n'.join(path_key(instance, ctx.platform)).encode('utf-8', 'surrogatepass')
        self.id = hashlib.sha256(key).hexdigest()[:16]
        self.name = PREFIX + self.id
        self.marker = f'Created by Orkestrator for one project ({self.name}).'

    def command(self):
        return [str(self.ctx.python), '-c', BOOT, str(self.ctx.engine), '--instance', str(self.instance)]

    def environment(self):
        found = {name: self.ctx.env.get(name) for name in KEPT_ENV}
        return {k: v for k, v in found.items() if v and _plain(v)}

    def check(self):
        """Raise ``Failed`` if this project cannot be registered here."""
        for text in self.command():
            if not _plain(text):
                raise Failed('The name of a folder contains characters that cannot be used here (for example a line '
                             'break). Rename the folder, then try again.')
        if not self.ctx.which(self.program):
            raise Failed(self.missing)

    def not_mine(self):
        return Failed(f'{self.where()} exists, but Orkestrator did not create it or it was changed. It was not '
                      'touched. Look at it, and remove it yourself if you do not need it.')

    def when(self):
        return AT_LOGIN


def _plain(text):
    try:
        text.encode('utf-8')
    except UnicodeEncodeError:
        return False
    return not re.search(r'[\x00-\x1f\x7f]', text)


class FileEntry(Entry):
    """Linux and macOS: the entry is a file in the home folder of the person."""

    def where(self):
        return str(self.path)

    def mine(self, data):
        raise NotImplementedError

    def previous(self):
        data = _read(self.path)
        if data is not None and not self.mine(data):
            raise self.not_mine()
        return data

    def enable(self):
        before, state = self.previous(), self.state()[0]
        try:
            _write(self.path, self.content())
            self.register()
        except BaseException:
            # The same state as before, never half an entry.
            if before is not None and state == ON:
                _write(self.path, before)
            else:
                self.remove()
            self.reread()
            raise

    def disable(self):
        if self.previous() is None and self.state()[0] == OFF:
            return None
        self.remove()
        return self.reread()

    def remove(self):
        self.path.unlink(missing_ok=True)

    def reread(self):
        """Tell the system that the file changed. A problem in plain words, or None."""


class Systemd(FileEntry):
    kind = 'systemd user service'
    program = 'systemctl'
    missing = ('This computer does not have systemd (the command "systemctl" was not found), which starts programs for '
               'you on Linux. Without it Orkestrator cannot restart by itself: after a reboot use: ork --resume')

    def __init__(self, instance, ctx):
        super().__init__(instance, ctx)
        config = ctx.env.get('XDG_CONFIG_HOME')
        base = Path(config) if config and os.path.isabs(config) else ctx.home / '.config'
        self.unit = self.name + '.service'
        self.path = base / 'systemd' / 'user' / self.unit
        self.link = self.path.parent / 'default.target.wants' / self.unit

    def mine(self, data):
        return self.marker.encode() in data

    def content(self):
        def quoted(text):
            text = text.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%')
            return f'"{text}"'
        program, *rest = self.command()
        command = ' '.join([quoted(program), *(quoted(x).replace('$', '$$') for x in rest)])
        lines = [f'# {self.marker}', '# Turn it off from Orkestrator, not by hand.', '[Unit]',
                 'Description=Orkestrator: continue one project after a restart', '', '[Service]',
                 # It runs once and leaves the engine working by itself: systemd never stops or restarts the engine.
                 'Type=oneshot', 'RemainAfterExit=yes', 'KillMode=process',
                 *(f'Environment={quoted(f"{k}={v}")}' for k, v in self.environment().items()),
                 f'ExecStart={command}', '', '[Install]', 'WantedBy=default.target', '']
        return '\n'.join(lines).encode('utf-8')

    def register(self):
        try:
            _must(self.ctx, 'systemctl', '--user', 'daemon-reload')
        except Failed as ex:
            raise Failed(f'{ex} systemd may not be in use for your account: log in to this computer in the normal way '
                         'and try again. Without it, after a reboot use: ork --resume') from ex
        _must(self.ctx, 'systemctl', '--user', 'enable', self.unit)     # without --now: nothing starts today
        if not os.path.lexists(self.link):
            raise Failed(f'systemd accepted the request, but {self.link} was not created.')

    def remove(self):
        self.link.unlink(missing_ok=True)       # first: a file that is left alone starts nothing
        super().remove()

    def reread(self):
        if not self.ctx.which(self.program):
            return None
        worked, text = _call(self.ctx, 'systemctl', '--user', 'daemon-reload')
        return None if worked else text

    def state(self):
        there, linked = self.path.is_file(), os.path.lexists(self.link)
        if there and linked:
            return ON, None
        return (INCOMPLETE, 'The service is there only in part.') if there or linked else (OFF, None)

    def when(self):
        """At boot only if the account may run programs while nobody is logged in ("linger")."""
        if self.ctx.which('loginctl'):
            worked, text = _call(self.ctx, 'loginctl', 'show-user', _uid(), '--property=Linger')
            if worked and 'Linger=yes' in text:
                return AT_BOOT
        return AT_LOGIN

    def when_lines(self, when):
        wsl = (['On WSL, Linux itself starts only when you open it from Windows.'] if self.ctx.env.get('WSL_DISTRO_NAME')
               else [])
        if when == AT_BOOT:
            return ['It happens when the computer starts, before you log in.', *wsl]
        return ['It happens the next time you log in after a restart of the computer, not before. A project started this '
                'way can end when you log out, and continues at the next login. To start when the computer starts, and '
                'keep working while you are logged out, run once: loginctl enable-linger', *wsl]


class LaunchAgent(FileEntry):
    kind = 'LaunchAgent'
    program = 'launchctl'
    missing = ('The command "launchctl", which starts programs for you on macOS, was not found. Without it Orkestrator '
               'cannot restart by itself: after a reboot use: ork --resume')

    def __init__(self, instance, ctx):
        super().__init__(instance, ctx)
        self.path = ctx.home / 'Library' / 'LaunchAgents' / f'{self.name}.plist'
        self.domain = f'gui/{_uid()}'

    def mine(self, data):
        try:
            found = plistlib.loads(data)
            return found.get('Label') == self.name
        except Exception:       # not a property list: plistlib has no single error for it
            return False

    def content(self):
        return plistlib.dumps({
            'Label': self.name, 'ProgramArguments': self.command(), 'EnvironmentVariables': self.environment(),
            'RunAtLoad': True, 'AbandonProcessGroup': True})    # launchd leaves the engine alone when this ends

    def blocked(self):
        text = _must(self.ctx, 'launchctl', 'print-disabled', self.domain)
        return bool(re.search(rf'"{self.name}"\s*=>\s*(disabled|true)', text))

    def register(self):
        # macOS reads the folder at every login. It is not loaded now, because loading it would start the project.
        if self.blocked():
            _must(self.ctx, 'launchctl', 'enable', f'{self.domain}/{self.name}')

    def state(self):
        if not self.path.is_file():
            return OFF, None
        try:
            if self.blocked():
                return INCOMPLETE, 'It was switched off in macOS.'
        except Failed as ex:
            return ON, f'It could not be checked whether macOS blocks it. {ex}'
        return ON, None

    def when_lines(self, when):
        return ['It happens the next time you log in to this Mac after a restart, not before. macOS can also show it in '
                'System Settings, General, Login Items: if you switch it off there, it does not start.']


class ScheduledTask(Entry):
    kind = 'scheduled task'
    program = 'schtasks'
    missing = ('The command "schtasks", which manages the Windows Task Scheduler, was not found. Without it Orkestrator '
               'cannot restart by itself: after a reboot use: ork --resume')

    def where(self):
        return f'The scheduled task "{self.name}"'

    def command(self):
        program, *rest = super().command()
        # pythonw opens no black window at every login.
        quiet = Path(program).with_name('pythonw.exe')
        if Path(program).name.lower() == 'python.exe' and quiet.is_file():
            program = str(quiet)
        return [program, *rest]

    def check(self):
        super().check()
        if any(re.search(r'%[^%]+%|\$\(', x) for x in self.command()):
            raise Failed('The name of a folder contains %...% or $(, which the Windows Task Scheduler replaces with '
                         'something else. Rename the folder, then try again.')
        if not self.ctx.env.get('USERNAME'):
            raise Failed('Windows did not say the name of your account (USERNAME), so the task cannot be created.')

    def user(self):
        domain = self.ctx.env.get('USERDOMAIN')
        return (domain + '\\' if domain else '') + self.ctx.env['USERNAME']

    def content(self):
        program, *rest = self.command()
        user = escape(self.user())
        # Only the logon of this account: a task for every account needs an administrator. No password is stored
        # (InteractiveToken). Without the settings below Windows ends a task after three days or on battery power.
        return f'''<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>{self.marker}</Description></RegistrationInfo>
  <Triggers><LogonTrigger><Enabled>true</Enabled><UserId>{user}</UserId></LogonTrigger></Triggers>
  <Principals><Principal id="Author"><UserId>{user}</UserId><LogonType>InteractiveToken</LogonType>\
<RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>5</Priority>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author"><Exec><Command>{escape(program)}</Command>\
<Arguments>{escape(subprocess.list2cmdline(rest))}</Arguments></Exec></Actions>
</Task>
'''.encode('utf-16')

    def query(self):
        """The task as Windows has it, or None. The error for a missing task has the same code as any other and is in
        the language of Windows: only the list of the tasks tells them apart."""
        worked, text = _call(self.ctx, 'schtasks', '/Query', '/TN', self.name, '/XML')
        if worked:
            return text
        if self.name in _must(self.ctx, 'schtasks', '/Query', '/FO', 'CSV', '/NH'):
            raise Failed(text)
        return None

    def previous(self):
        found = self.query()
        if found is not None and self.marker not in found:
            raise self.not_mine()
        return found

    def enable(self):
        self.previous()
        with tempfile.TemporaryDirectory(prefix='orkestrator-') as folder:
            path = Path(folder) / 'task.xml'
            path.write_bytes(self.content())
            # Windows replaces the task in one step: if this fails, an earlier one is still there.
            _must(self.ctx, 'schtasks', '/Create', '/TN', self.name, '/XML', str(path), '/F')
        if self.query() is None:
            raise Failed('Windows accepted the request, but the scheduled task is not there.')

    def disable(self):
        if self.previous() is not None:
            _must(self.ctx, 'schtasks', '/Delete', '/TN', self.name, '/F')
            if self.query() is not None:
                raise Failed('Windows accepted the request, but the scheduled task is still there.')

    def state(self):
        if not self.ctx.which(self.program):
            return UNKNOWN, self.missing
        try:
            found = self.query()
        except Failed as ex:
            return UNKNOWN, str(ex)
        if found is None:
            return OFF, None
        if re.search(r'<Enabled>\s*false', found):
            return INCOMPLETE, 'It was switched off in the Windows Task Scheduler.'
        return ON, None

    def when_lines(self, when):
        return ['It happens the next time you log in to Windows after a restart, not before.']


def entry(instance, ctx):
    kind = {'win32': ScheduledTask, 'darwin': LaunchAgent}.get(ctx.platform, Systemd)
    return kind(Path(instance).expanduser().resolve(), ctx)


# --- what the person asks -------------------------------------------------------------------------

STATE_TEXT = {ON: ('is on', 'OK'), OFF: ('is off', None),
              INCOMPLETE: ('is not working: turn it on again, or turn it off', 'WARN'),
              UNKNOWN: ('could not be checked', 'WARN')}
RULES = ('Orkestrator then continues the work by itself and uses your AI subscriptions. A project that you stopped or '
         'paused is not started.')


def _report(item, ok=True, problem=None):
    lines = [(problem, 'ERROR')] if problem else []
    try:
        state, detail = item.state()
        if state in (ON, INCOMPLETE):
            item.previous()                 # an entry of somebody else says nothing about this project
    except Failed as ex:
        state, detail = UNKNOWN, str(ex)
    except OSError as ex:
        state, detail = UNKNOWN, f'{item.where()} could not be read: {computer_reason(ex)}.'
    text, level = STATE_TEXT[state]
    lines.append((f'Restart after a reboot {text} for the project "{project_name(item.instance)}".', level))
    if detail and detail != problem:
        lines.append((detail, 'WARN'))
    when = AT_LOGIN
    if state == ON:
        when = item.when()
        lines += [(x, None) for x in (*item.when_lines(when), RULES)]
    return Report(state, ok, when, lines)


def status(instance, ctx):
    """The state now. Nothing is changed."""
    return _report(entry(instance, ctx))


def _change(item, action):
    """Run ``action`` and tell the state that is really there afterwards, also when it fails."""
    try:
        note = action()
    except Failed as ex:
        return _report(item, False, str(ex))
    except OSError as ex:
        return _report(item, False, f'{item.where()} could not be changed: {computer_reason(ex)}.')
    report = _report(item)
    if note:
        report.lines.append((f'{note} The entry was removed all the same: nothing starts after a reboot.', 'WARN'))
    return report


def enable(instance, ctx):
    """Register this project, and no other. Nothing is started now."""
    item = entry(instance, ctx)

    def action():
        if not (item.instance / 'project.json').is_file():
            raise Failed(f'No project was found in {item.instance}.')
        item.check()
        item.enable()
    return _change(item, action)


def disable(instance, ctx):
    """Remove the entry of this project. An engine that is working is not stopped. The project folder may be gone."""
    item = entry(instance, ctx)
    return _change(item, item.disable)


# --- what the computer runs -----------------------------------------------------------------------

DENIALS = (('no previously installed plan', 'it has no plan in use yet. Start it yourself with: ork start'),
           ('operator STOP', 'you stopped it. Start it yourself with: ork --resume'),
           ('paused or protected service', 'its work is paused, or it needs your attention. See: ork status'),
           ('supervisor restart', 'it stopped too many times in a row. See: ork doctor'),
           ('pending operator request', 'a request of yours is still waiting. Start it yourself with: ork --resume'))


def _denial(instance):
    """Why this project must not start by itself, or None. In doubt it does not start."""
    try:
        reason = recovery_denial(instance)
    except (OSError, ValueError, AttributeError, RecursionError):
        return 'its saved state could not be read. See: ork doctor'
    return reason and next((text for start, text in DENIALS if reason.startswith(start)), reason)


def _open_log(instance):
    path = instance / 'logs' / LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    big = path.is_file() and path.stat().st_size > LOG_BYTES
    return open(path, 'w' if big else 'a', encoding='utf-8')


def _console_python(python):
    """The entry of Windows runs pythonw, which has no console. The engine needs python.exe: its hidden console is
    shared by Git and by the AI assistants, which would each open a window without it."""
    path = Path(python)
    normal = path.with_name('python.exe')
    return str(normal) if path.name.lower() == 'pythonw.exe' and normal.is_file() else str(python)


def run(instance, make_system=System):
    """Continue the project after a restart of the computer. Called by the entry, with nobody watching: everything is
    written in logs/autostart.log of the project."""
    instance = Path(instance)
    if not (instance / 'project.json').is_file():       # moved, removed, or on a disk that is not connected
        if sys.stderr:                                  # None with pythonw
            print(f'No project was found in {instance}. Nothing was started.', file=sys.stderr)
        return 1
    with _open_log(instance) as log:
        ctx = make_system(stdout=log, stderr=log, stdin=io.StringIO(), python=_console_python(sys.executable),
                          open_window=lambda *a, **k: (False, 'No window is opened by an automatic start.'))
        ctx.write(f'--- {iso(ctx.now())} automatic start ---')
        if engine_state(instance, ctx) != 'stopped':
            ctx.write('The project is already running. No second copy was started.')
            return 0
        denial = _denial(instance)
        if denial:
            ctx.write(f'The project was not started: {denial}')
            return 0
        # With the options of the session that was interrupted, for example how often the person is asked.
        words = ['start', '--resume'] if history.last_session(instance) else ['start']
        code = ork(['--instance', str(instance), *words], ctx)
        if code == EXIT_BUSY and engine_state(instance, ctx) != 'stopped':
            return 0            # the person was faster
        return code


def main(argv=None):
    p = argparse.ArgumentParser(prog='autostart')
    p.add_argument('--instance', required=True)
    return run(p.parse_args(argv).instance)
