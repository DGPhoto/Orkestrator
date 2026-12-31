"""M13: the optional restart after a reboot. The commands of the three systems are fake and act on a temporary home
folder: no real service, LaunchAgent or scheduled task is ever read or written."""
import json
import os
import plistlib
import re
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from test_v04_menu import MenuCase  # noqa: I001  (sets up the test environment first)
from orchestrator.core import history
from orchestrator.core.util import ProcessLock
from orchestrator.ui import autostart, commands

ROOT = Path(__file__).resolve().parents[1]
TASK = '{http://schemas.microsoft.com/windows/2004/02/mit/task}'
SECRET = 'sk-very-secret'


def unquote_systemd(line):
    """The words of a line as systemd reads them, for the escapes used here."""
    words = re.findall(r'"((?:[^"\\]|\\.)*)"', line)
    return [re.sub(r'\\(.)', r'\1', w).replace('%%', '%').replace('$$', '$') for w in words]


class Computer:
    """The commands of the system. ``fail``: words of a command that must fail, or raise the given error."""

    def __init__(self, case):
        self.case, self.calls, self.tasks = case, [], {}
        self.fail, self.linger, self.disabled = {}, False, set()
        self.lie = False                    # commands that answer "done" and do nothing

    def __call__(self, argv, **options):
        self.calls.append(argv)
        self.case.assertIsInstance(argv, list)
        self.case.assertGreater(options['timeout'], 0)
        for word, error in self.fail.items():
            if word in argv:
                if isinstance(error, BaseException):
                    raise error
                return self.answer(1, err=error)
        if self.lie and ({'enable', '/Create', '/Delete'} & set(argv)):
            return self.answer(0)
        return getattr(self, argv[0])(argv)

    @staticmethod
    def answer(code, out='', err=''):
        return subprocess.CompletedProcess([], code, out.encode('utf-8'), err.encode('utf-8'))

    def systemctl(self, argv):
        self.case.assertEqual(argv[1], '--user')        # never the system itself
        if argv[2] == 'enable':
            self.case.assertEqual(len(argv), 4)         # no --now
            folder = self.case.units
            if not (folder / argv[3]).is_file():
                return self.answer(1, err='Unit not found')
            (folder / 'default.target.wants').mkdir(exist_ok=True)
            (folder / 'default.target.wants' / argv[3]).write_text('link', encoding='utf-8')
        else:
            self.case.assertEqual(argv[2:], ['daemon-reload'])
        return self.answer(0)

    def loginctl(self, argv):
        return self.answer(0, f'Linger={"yes" if self.linger else "no"}\n')

    def launchctl(self, argv):
        if argv[1] == 'print-disabled':
            return self.answer(0, '\n'.join(['disabled services = {', '\t"com.example" => disabled',
                                             *(f'\t"{x}" => disabled' for x in self.disabled), '}']))
        self.case.assertEqual(argv[1], 'enable')        # nothing that starts the project now
        self.disabled.discard(argv[2].split('/')[-1])
        return self.answer(0)

    def schtasks(self, argv):
        name = argv[argv.index('/TN') + 1] if '/TN' in argv else None
        if argv[1] == '/Create':
            self.case.assertIn('/F', argv)              # never a question
            self.tasks[name] = Path(argv[argv.index('/XML') + 1]).read_bytes().decode('utf-16')
        elif name is None:
            return self.answer(0, ''.join(f'"\\{x}","N/A","Ready"\r\n' for x in self.tasks))
        elif name not in self.tasks:
            return self.answer(1, err='ERRORE: impossibile trovare il file specificato.')
        elif argv[1] == '/Delete':
            del self.tasks[name]
        else:
            return self.answer(0, self.tasks[name])
        return self.answer(0)


class Case(MenuCase):
    def setUp(self):
        super().setUp()
        self.computer = Computer(self)
        self.units = self.root / 'config' / 'systemd' / 'user'
        self.agents = self.home / 'Library' / 'LaunchAgents'
        self.env.update(PATH='/opt/my tools/bin:/usr/bin', ANTHROPIC_API_KEY=SECRET, USERNAME='Zoë', USERDOMAIN='PC')
        self.which_map = {x: '/bin/' + x for x in ('systemctl', 'loginctl', 'launchctl', 'schtasks')}
        self.other = self.root / 'other'
        self.other.mkdir()
        (self.other / 'project.json').write_bytes((self.instance / 'project.json').read_bytes())

    def ctx(self, platform, **over):
        return self.system(platform=platform, run=self.computer, **over)

    def files(self):
        """Every file of the fake computer that belongs to the system, not to the projects."""
        found = [p for folder in (self.units, self.agents) if folder.is_dir() for p in folder.rglob('*') if p.is_file()]
        return {str(p): p.read_bytes() for p in found}

    def registered(self):
        """Number of entries, on any system."""
        return sum('default.target.wants' not in p for p in self.files()) + len(self.computer.tasks)

    def text_of(self, report):
        return '\n'.join(text for text, _ in report.lines)

    def everywhere(self):
        for platform in ('linux', 'darwin', 'win32'):
            with self.subTest(platform=platform):
                self.computer.__init__(self)
                yield platform, self.ctx(platform)

    def stored_command(self, platform, instance):
        """The command that the system would run, read back as the system reads it."""
        name = autostart.entry(instance, self.ctx(platform)).name
        if platform == 'linux':
            text = (self.units / f'{name}.service').read_text(encoding='utf-8')
            return unquote_systemd(re.search(r'(?m)^ExecStart=(.*)$', text).group(1))
        if platform == 'darwin':
            return plistlib.loads((self.agents / f'{name}.plist').read_bytes())['ProgramArguments']
        action = ET.fromstring(self.computer.tasks[name].split('?>', 1)[1]).find(f'.//{TASK}Exec')
        line = action.find(TASK + 'Arguments').text
        return [action.find(TASK + 'Command').text, *self.split_windows(line)]

    @staticmethod
    def split_windows(line):
        """The rule of the C library of Windows."""
        out, word, quoted, slashes, started = [], '', False, 0, False
        for c in line + ' ':
            if c == '\\':
                slashes, started = slashes + 1, True
                continue
            if c == '"':
                word, odd, slashes, started = word + '\\' * (slashes // 2), slashes % 2, 0, True
                if odd:
                    word += '"'
                else:
                    quoted = not quoted
                continue
            word, slashes = word + '\\' * slashes, 0
            if c == ' ' and not quoted:
                if started:
                    out.append(word)
                word, started = '', False
            else:
                word, started = word + c, True
        return out


class Registration(Case):
    def test_off_until_asked_and_reading_changes_nothing(self):
        for _, ctx in self.everywhere():
            report = autostart.status(self.instance, ctx)
            self.assertEqual((report.state, report.ok), ('off', True))
            self.assertEqual((self.files(), self.computer.tasks), ({}, {}))

    def test_a_start_registers_nothing(self):
        self.assertEqual(self.ork('start', run=self.computer), 0, self.text)
        self.assertEqual((self.computer.calls, self.registered()), ([], 0))

    def test_only_the_chosen_project_once_and_only_it_is_removed(self):
        for platform, ctx in self.everywhere():
            start = self.registered()
            for _ in range(2):
                report = autostart.enable(self.instance, ctx)
                self.assertEqual((report.state, report.ok), ('on', True), self.text_of(report))
            self.assertEqual(self.registered(), start + 1)
            self.assertEqual(autostart.status(self.other, ctx).state, 'off')
            autostart.enable(self.other, ctx)
            other = self.stored_command(platform, self.other)
            self.assertEqual(self.registered(), start + 2)
            self.assertEqual(self.stored_command(platform, self.instance)[-1], str(self.instance))
            for _ in range(2):
                report = autostart.disable(self.instance, ctx)
                self.assertEqual((report.state, report.ok), ('off', True), self.text_of(report))
            self.assertEqual(self.registered(), start + 1)
            self.assertEqual(self.stored_command(platform, self.other), other)
            autostart.disable(self.other, ctx)
            self.assertEqual(self.registered(), start)
        self.assertEqual(self.files(), {})
        self.assertEqual(self.popen_calls, [])          # nothing was started by turning it on or off

    def test_a_removed_project_can_still_be_disabled(self):
        for _, ctx in self.everywhere():
            autostart.enable(self.other, ctx)
            (self.other / 'project.json').rename(self.other / 'kept')
            self.assertEqual(autostart.disable(self.other, ctx).state, 'off')
            report = autostart.enable(self.other, ctx)
            self.assertEqual((report.ok, report.state, self.registered()), (False, 'off', 0))
            (self.other / 'kept').rename(self.other / 'project.json')

    def test_difficult_folder_names(self):
        names = ['with  spaces', "l'été ñ 日本", '100% $HOME ${x}', 'a %h & <b>' if os.name != 'nt' else 'a %h & b']
        if os.name != 'nt':
            names.append('quote " back\\slash\\')
        for platform, ctx in self.everywhere():
            for name in names:
                folder = self.root / name
                folder.mkdir(exist_ok=True)
                (folder / 'project.json').write_text('{}', encoding='utf-8')
                report = autostart.enable(folder, ctx)
                self.assertTrue(report.ok, self.text_of(report))
                self.assertEqual(self.stored_command(platform, folder), [
                    '/usr/bin/python3', '-c', autostart.BOOT, str(self.root / 'engine'), '--instance', str(folder)])

    @unittest.skipIf(os.name == 'nt', 'Windows does not allow these folder names')
    def test_names_that_cannot_be_written_are_refused(self):
        for platform, ctx in self.everywhere():
            for name in ('two\nlines', *(['%TEMP%', '$(Arg0)'] if platform == 'win32' else [])):
                folder = self.root / name
                folder.mkdir(exist_ok=True)
                (folder / 'project.json').write_text('{}', encoding='utf-8')
                report = autostart.enable(folder, ctx)
                self.assertEqual((report.ok, report.state, self.registered()), (False, 'off', 0))
                self.assertIn('Rename the folder', self.text_of(report))

    def test_no_secrets_and_no_administrator(self):
        for platform, ctx in self.everywhere():
            autostart.enable(self.instance, ctx)
            stored = b''.join(self.files().values()).decode('utf-8') + ''.join(self.computer.tasks.values())
            self.assertNotIn(SECRET, stored)
            self.assertNotIn('API_KEY', stored)
            if platform == 'win32':
                task = ET.fromstring(stored.split('?>', 1)[1])
                self.assertEqual(task.find(f'.//{TASK}RunLevel').text, 'LeastPrivilege')
                self.assertEqual(task.find(f'.//{TASK}LogonType').text, 'InteractiveToken')
                self.assertEqual({x.text for x in task.iter(TASK + 'UserId')}, {'PC\\Zoë'})
            else:
                self.assertIn('/opt/my tools/bin:/usr/bin', stored)     # or Git and the AI assistants are not found
            autostart.disable(self.instance, ctx)

    def test_when_it_happens(self):
        for platform, ctx in self.everywhere():
            report = autostart.enable(self.instance, ctx)
            self.assertEqual(report.when, 'login')
            self.assertIn('next time you log in', self.text_of(report))
            autostart.disable(self.instance, ctx)
        self.computer.linger = True
        report = autostart.enable(self.instance, self.ctx('linux'))
        self.assertEqual(report.when, 'boot')
        self.assertIn('when the computer starts, before you log in', self.text_of(report))

    def test_windows_uses_the_python_without_a_window(self):
        for name in ('python.exe', 'pythonw.exe'):
            (self.root / name).write_text('', encoding='utf-8')
        normal, quiet = str(self.root / 'python.exe'), str(self.root / 'pythonw.exe')
        autostart.enable(self.instance, self.ctx('win32', python=normal))
        self.assertEqual(self.stored_command('win32', self.instance)[0], quiet)
        self.assertEqual(autostart._console_python(quiet), normal)      # the engine needs the other one


class Trouble(Case):
    ENABLING = {'linux': ('daemon-reload', 'enable'), 'darwin': ('print-disabled',), 'win32': ('/Create', '/Query')}

    def test_a_failed_command_leaves_what_was_there(self):
        for platform, ctx in self.everywhere():
            for word in self.ENABLING[platform]:
                for error in ('Access is denied.', subprocess.TimeoutExpired('x', 30), FileNotFoundError()):
                    with self.subTest(word=word, error=error):
                        self.computer.fail = {word: error}
                        report = autostart.enable(self.instance, ctx)
                        self.assertFalse(report.ok)
                        self.assertEqual(report.lines[0][1], 'ERROR')
                        if isinstance(error, str):
                            self.assertIn(error, self.text_of(report))
                        self.assertEqual((self.files(), self.computer.tasks), ({}, {}))
                        # Windows cannot be asked when its own question fails: this is said, not guessed.
                        self.assertEqual(report.state, 'unknown' if word == '/Query' else 'off')
                        # It was already on: it stays on, exactly as it was.
                        self.computer.fail = {}
                        self.assertTrue(autostart.enable(self.instance, ctx).ok)
                        before = self.files(), dict(self.computer.tasks)
                        self.computer.fail = {word: error}
                        changed = self.ctx(platform, python='/another/python3')
                        report = autostart.enable(self.instance, changed)
                        self.assertEqual((report.ok, report.state), (False, 'unknown' if word == '/Query' else 'on'))
                        self.assertEqual((self.files(), self.computer.tasks), before)
                        self.computer.fail = {}
                        self.assertEqual(autostart.disable(self.instance, ctx).state, 'off')

    def test_disabling_with_a_failing_system(self):
        ctx = self.ctx('win32')
        autostart.enable(self.instance, ctx)
        self.computer.fail = {'/Delete': 'Access is denied.'}
        report = autostart.disable(self.instance, ctx)
        self.assertEqual((report.ok, report.state), (False, 'on'))
        self.assertIn('Access is denied.', self.text_of(report))
        # On Linux the files decide: they are removed also when systemd does not answer, and it is said.
        ctx = self.ctx('linux')
        autostart.enable(self.instance, ctx)
        self.computer.fail = {'daemon-reload': 'no bus'}
        report = autostart.disable(self.instance, ctx)
        self.assertEqual((report.ok, report.state, self.files()), (True, 'off', {}))
        self.assertIn('no bus', self.text_of(report))

    def test_a_command_that_says_done_and_does_nothing(self):
        for platform in ('linux', 'win32'):
            with self.subTest(platform=platform):
                self.computer.lie = True
                report = autostart.enable(self.instance, self.ctx(platform))
                self.assertEqual((report.ok, report.state, self.registered()), (False, 'off', 0))
                self.computer.lie = False
                autostart.enable(self.instance, self.ctx(platform))
                self.computer.lie = platform == 'win32'
                report = autostart.disable(self.instance, self.ctx(platform))
                self.assertEqual((report.ok, report.state), (False, 'on') if platform == 'win32' else (True, 'off'))

    def test_the_system_facility_is_missing(self):
        self.which_map = {}
        for platform, ctx in self.everywhere():
            report = autostart.enable(self.instance, ctx)
            self.assertEqual((report.ok, self.registered(), self.computer.calls), (False, 0, []))
            self.assertIn('was not found', self.text_of(report))
            self.assertIn('ork --resume', self.text_of(report))

    def test_an_entry_of_somebody_else_is_never_touched(self):
        for platform, ctx in self.everywhere():
            item = autostart.entry(self.instance, ctx)
            if platform == 'win32':
                self.computer.tasks[item.name] = '<Task>mine</Task>'
            else:
                item.path.parent.mkdir(parents=True, exist_ok=True)
                item.path.write_text('mine', encoding='utf-8')
            before = self.files(), dict(self.computer.tasks)
            for action in (autostart.enable, autostart.disable):
                report = action(self.instance, ctx)
                self.assertEqual((report.ok, report.state), (False, 'unknown'))
                self.assertIn('did not create it', self.text_of(report))
            self.assertEqual((self.files(), self.computer.tasks), before)

    def test_switched_off_outside_orkestrator(self):
        for platform, ctx in self.everywhere():
            item = autostart.entry(self.instance, ctx)
            autostart.enable(self.instance, ctx)
            if platform == 'linux':
                item.link.unlink()
            elif platform == 'darwin':
                self.computer.disabled.add(item.name)
            else:
                self.computer.tasks[item.name] = self.computer.tasks[item.name].replace(
                    '<Enabled>true</Enabled>\n  </Settings>', '<Enabled>false</Enabled>\n  </Settings>')
            self.assertEqual(autostart.status(self.instance, ctx).state, 'incomplete')
            self.assertEqual(autostart.enable(self.instance, ctx).state, 'on')
            self.assertEqual(autostart.disable(self.instance, ctx).state, 'off')


class AfterTheReboot(Case):
    """What the entry runs. The engine is a fake process; the start is the real ``ork start``."""

    def setUp(self):
        super().setUp()
        self.install_plan(self.example_plan())

    def service(self, **values):
        path = self.instance / 'state' / 'service.json'
        self.write_state('service.json', {**json.loads(path.read_text(encoding='utf-8')), **values})

    def reboot(self):
        self.popen_calls.clear()
        self.window_calls.clear()
        return autostart.run(self.instance, lambda **kw: self.system(**{**kw, 'python': '/usr/bin/python3'}))

    @property
    def log(self):
        return (self.instance / 'logs' / 'autostart.log').read_text(encoding='utf-8')

    def test_the_interrupted_work_continues_with_its_options(self):
        self.assertEqual(self.ork('start', '--autonomy', 'supervised'), 0, self.text)
        self.clock.t += 3600                            # the computer was turned off: nobody closed the session
        self.assertEqual(self.reboot(), 0, self.log)
        [(argv, _)] = self.popen_calls
        self.assertEqual(argv, ['/usr/bin/python3', '-m', 'orchestrator', '--instance', str(self.instance), 'supervise'])
        self.assertEqual(history.last_session(self.instance)['options'], {'autonomy': 'supervised', 'log_window': True})
        self.assertEqual(self.window_calls, [])

    def test_a_project_of_an_earlier_version_without_sessions(self):
        self.assertEqual(self.reboot(), 0, self.log)
        self.assertEqual(len(self.popen_calls), 1)
        self.assertNotIn('--approve-plan', self.popen_calls[0][0])

    def test_no_second_engine(self):
        for name in ('instance.lock', 'supervisor.lock'):
            with self.subTest(name=name):
                lock = ProcessLock(self.instance / name)
                self.assertTrue(lock.try_acquire())
                self.assertEqual(self.reboot(), 0)
                lock.release()
                self.assertEqual(self.popen_calls, [])
                self.assertIn('No second copy was started', self.log)

    def test_the_person_starts_it_in_the_same_moment(self):
        lock = ProcessLock(self.instance / 'state' / 'launcher.lock')
        self.assertTrue(lock.try_acquire())
        self.addCleanup(lock.release)
        self.reboot()
        self.assertEqual(self.popen_calls, [])
        self.assertIn('already starting', self.log)

    def test_never_against_the_person(self):
        for values, words in (({'stopped_by_operator': True}, 'you stopped it'),
                              ({'stop_requested': True}, 'you stopped it'),
                              ({'paused': True}, 'paused'), ({'safe_mode': {'reason': 'x'}}, 'attention')):
            with self.subTest(values=values):
                self.install_plan(self.example_plan())
                self.service(**values)
                self.assertEqual(self.reboot(), 0)
                self.assertEqual(self.popen_calls, [])
                self.assertIn(words, self.log.splitlines()[-1])

    def test_a_stop_that_no_engine_received_is_kept(self):
        inbox = self.instance / 'control' / 'inbox'
        inbox.mkdir(parents=True)
        request = inbox / 'r0000000001-x.json'
        request.write_text(json.dumps({'cmd': 'stop'}), encoding='utf-8')
        self.assertEqual(self.reboot(), 0)
        self.assertEqual(self.popen_calls, [])
        self.assertTrue(request.is_file())

    def test_repeated_crashes_missing_plan_or_damaged_state(self):
        self.write_state('supervisor-hold.json', {'reason': 'x'})
        self.reboot()
        self.assertIn('too many times', self.log)
        (self.instance / 'state' / 'supervisor-hold.json').unlink()
        (self.instance / 'state' / 'service.json').write_text('{', encoding='utf-8')
        self.reboot()
        self.assertIn('could not be read', self.log)
        (self.instance / 'state' / 'service.json').unlink()
        self.reboot()
        self.assertIn('no plan in use', self.log)
        self.assertEqual(self.popen_calls, [])          # and a plan is never approved by itself

    def test_a_missing_project_folder_is_not_created(self):
        gone = self.root / 'gone'
        with patch('sys.stderr', self.err):
            self.assertEqual(autostart.run(gone), 1)
        self.assertFalse(gone.exists())

    def test_the_registered_command_really_runs(self):
        """The exact words that are stored, with the real Python and the real engine folder. The project was stopped,
        so nothing starts. The current folder has a file with the name of a Python module: it must not be used."""
        self.service(stopped_by_operator=True)
        (self.root / 'json.py').write_text('raise SystemExit("wrong file")', encoding='utf-8')
        ctx = self.system(platform=sys.platform, python=sys.executable, engine=ROOT)
        argv = autostart.Entry(self.instance, ctx).command()
        env = {**os.environ, 'HOME': str(self.home), 'USERPROFILE': str(self.home), 'PYTHONDONTWRITEBYTECODE': '1'}
        done = subprocess.run(argv, cwd=self.root, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('you stopped it', self.log)

    def test_the_version_chosen_by_the_updates_is_used(self):
        """The installation can be older than this feature: the entry runs the version installed by the updates."""
        base, newer = self.root / 'base', self.root / 'newer'
        for folder, files in (
                (base, {'orchestrator/__init__.py': '', 'orchestrator/ui/__init__.py': '',
                        'orchestrator/ui/updates.py': 'def runtime(b): return b', 'supervisor_runtime/__init__.py': '',
                        'supervisor_runtime/updates.py': f'def confirmed_engine(r): return {{"path": {str(newer)!r}}}'}),
                (newer, {'orchestrator/__init__.py': '', 'orchestrator/ui/__init__.py': '',
                         'orchestrator/ui/autostart.py': 'import sys\ndef main(): print("newer", sys.argv[1:])'})):
            for name, text in files.items():
                (folder / name).parent.mkdir(parents=True, exist_ok=True)
                (folder / name).write_text(text, encoding='utf-8')
        argv = [sys.executable, '-c', autostart.BOOT, str(base), '--instance', 'x']
        done = subprocess.run(argv, cwd=self.root, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout.split()[:1]), (0, [b'newer']), done.stderr)
        self.assertIn(b"['--instance', 'x']", done.stdout)


if __name__ == '__main__':
    unittest.main()
