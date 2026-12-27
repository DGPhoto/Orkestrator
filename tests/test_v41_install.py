"""V41 (AUDIT-V31-INSTALL): an installation stopped at any point, a damaged record, an assistant that is
not yet in the command list, folders that macOS does not let us use, launchers with an old or missing part."""
import errno
import os
import re
import shutil
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_v07_support import ROOT, V07Case, installer  # noqa: I001

SH = shutil.which('sh') or '/bin/sh'
POSIX = os.name != 'nt' and Path(SH).is_file()


class PowerOff(BaseException):
    """The process dies: nothing after this point runs, not even the cleanup."""


class Base(V07Case):
    def setUp(self):
        super().setUp()
        self.new = self.make_release(self.root / 'download2', '4.0.1-test')
        # Only in the new version, and only in the previous one.
        (self.new / 'examples').mkdir()
        (self.new / 'examples' / 'plan.json').write_text('{}', encoding='utf-8')
        (self.src / 'CHANGELOG.md').write_text('old\n', encoding='utf-8')

    def run_install(self, *args, source=None):
        return self.install('--yes', '--no-path', '--no-shortcuts', '--target', str(self.target), *args,
                            source=source or self.src)

    def first(self):
        self.assertEqual(self.run_install(), 0, self.text)
        self.make_project(self.target / 'instances' / 'demo')

    def files(self):
        """Everything in the engine folder except projects and settings of the updates."""
        names = [p.name for p in self.target.iterdir() if p.name not in ('instances', 'supervisor.json')]
        return installer.inventory_of(self.target, names)

    def leftovers(self):
        return [p.name for p in self.target.iterdir()
                if p.name.startswith('.orchestrator-') and p.name != installer.MANIFEST]

    def version(self):
        return installer._engine_version(self.target)

    def assert_engine_matches_manifest(self):
        for rel, digest in self.manifest()['files'].items():
            self.assertEqual(installer._sha256(self.target / rel), digest, rel)

    def swap_moves(self):
        """How many times an update calls os.replace while it changes the engine files."""
        calls = []
        real = os.replace

        def count(src, dst):
            if '.orchestrator-' in str(src) + str(dst):
                calls.append(1)
            return real(src, dst)
        with patch.object(installer.os, 'replace', count):
            self.assertEqual(self.run_install(source=self.new), 0, self.text)
        return len(calls)

    def fail_at(self, index, error, after=False):
        """os.replace that raises ``error`` at the given move, before or after doing it."""
        real, left = os.replace, [index]

        def replace(src, dst):
            if '.orchestrator-' not in str(src) + str(dst):
                return real(src, dst)
            left[0] -= 1
            if left[0] == 0 and not after:
                raise error
            real(src, dst)
            if left[0] == 0:
                raise error
        return patch.object(installer.os, 'replace', replace)

    def again(self):
        """A new test folder, for the next point of the same test."""
        self.doCleanups()
        self.setUp()


class StoppedWithCtrlC(Base):
    """X01."""

    def test_at_every_move(self):
        self.first()
        moves = self.swap_moves()
        self.assertGreater(moves, 15)
        for index in range(1, moves + 1):
            with self.subTest(move=index):
                self.again()
                self.first()
                before = self.files()
                with self.fail_at(index, KeyboardInterrupt()):
                    code = self.run_install(source=self.new)
                self.assertEqual(code, 130, self.text)
                self.assertIn('Run the installation again', self.text)
                self.assertEqual(self.leftovers(), [])
                if self.version() == '4.0.0-test':
                    self.assertEqual(self.files(), before)
                else:                                    # after the swap: the new version, complete
                    self.assert_engine_matches_manifest()
                self.assertTrue((self.target / 'instances' / 'demo' / 'project.json').is_file())
                self.assertEqual(self.run_install(source=self.new), 0, self.text)
                self.assertEqual(self.version(), '4.0.1-test')
                self.assertFalse((self.target / installer.KEPT).exists())

    def test_a_real_signal_waits_for_a_safe_point(self):
        """Also between a move and its note, where an exception could not be undone."""
        self.first()
        before = self.files()
        real, seen = os.replace, []

        def replace(src, dst):
            real(src, dst)
            if '.orchestrator-old-' in str(dst) and not seen:
                seen.append(1)
                signal.raise_signal(signal.SIGINT)
        handler = signal.getsignal(signal.SIGINT)
        self.addCleanup(signal.signal, signal.SIGINT, handler)
        signal.signal(signal.SIGINT, signal.default_int_handler)
        with patch.object(installer.os, 'replace', replace):
            self.assertEqual(self.run_install(source=self.new), 130, self.text)
        self.assertTrue(seen)
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler, 'Ctrl+C works again')
        self.assertEqual(self.files(), before)
        self.assertEqual(self.leftovers(), [])


class PoweredOff(Base):
    """X02: the cleanup never ran. The next installation or removal repairs everything."""

    def cut(self, index, after, source):
        nothing = patch.multiple(installer, prune=lambda *a: True, restore_previous=self.dead)
        with nothing, self.fail_at(index, PowerOff(), after), self.assertRaises(PowerOff):
            self.run_install(source=source)

    @staticmethod
    def dead(*_args):
        raise PowerOff

    def points(self):
        self.first()
        # The swap only: the previous items out, the new items in, the manifest.
        out = len(self.manifest()['items'])
        self.assertEqual(self.run_install(source=self.new), 0)
        total = out + len(self.manifest()['items']) + 1
        return [(index, after) for index in range(1, total + 1) for after in (False, True)]

    def test_update_then_installation(self):
        for index, after in self.points():
            with self.subTest(move=index, after=after):
                self.again()
                self.first()
                self.cut(index, after, self.new)
                self.assertTrue(self.leftovers())
                self.assertEqual(self.run_install(source=self.new), 0, self.text)
                self.assertIn('was interrupted', self.text)
                self.assertEqual(self.leftovers(), [])
                self.assertEqual(self.version(), '4.0.1-test')
                self.assert_engine_matches_manifest()
                self.assertFalse((self.target / 'CHANGELOG.md').exists())
                self.assertTrue((self.target / 'instances' / 'demo' / 'project.json').is_file())
                self.assertFalse((self.target / installer.KEPT).exists(), 'only files of the installation')

    def test_update_then_removal(self):
        for index, after in self.points():
            with self.subTest(move=index, after=after):
                self.again()
                self.first()
                self.cut(index, after, self.new)
                self.assertEqual(self.run_install('--uninstall', source=self.new), 0, self.text)
                self.assertEqual([p.name for p in self.target.iterdir()], ['instances'])

    def test_first_installation(self):
        self.first()
        total = len(self.manifest()['items']) + 1
        for index in range(1, total + 1):
            for after in (False, True):
                with self.subTest(move=index, after=after):
                    self.again()
                    self.cut(index, after, self.src)
                    if (index, after) != (total, True):
                        self.assertEqual(self.run_install('--uninstall'), 1)
                        self.assertIn('was interrupted', self.text)
                    self.assertEqual(self.run_install(), 0, self.text)
                    self.assertEqual(self.leftovers(), [])
                    self.assert_engine_matches_manifest()

    def test_the_previous_version_goes_back_before_anything_else(self):
        self.first()
        before = self.files()
        self.cut(len(self.manifest()['items']) + 3, True, self.new)
        with patch.object(installer, 'confirm_replacing', side_effect=installer.Refused('no')):
            self.assertEqual(self.run_install(source=self.new), 1)
        self.assertIn('The previous files were put back first.', self.text)
        self.assertEqual(self.files(), before)

    def test_old_leftovers_never_replace_a_good_engine(self):
        """Left by a version before V41 and already repaired by a new installation."""
        self.first()
        shutil.copytree(str(self.target / 'orchestrator'),
                        str(self.target / '.orchestrator-old-abcd_123' / 'orchestrator'))
        (self.target / '.orchestrator-new-abcd_123').mkdir()
        mine = self.target / '.orchestrator-old-abcd_123' / 'orchestrator' / 'mine.txt'
        mine.write_text('my work', encoding='utf-8')
        self.assertEqual(self.run_install(source=self.new), 0, self.text)
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(self.version(), '4.0.1-test')
        [kept] = (self.target / installer.KEPT).rglob('mine.txt')
        self.assertEqual(kept.read_text(encoding='utf-8'), 'my work')

    def test_a_folder_with_other_files_is_still_refused(self):
        self.target.mkdir()
        (self.target / '.orchestrator-new-abcd_123').mkdir()
        (self.target / 'letter.txt').write_text('mine', encoding='utf-8')
        self.assertEqual(self.run_install(), 1)
        self.assertIn('already has other files', self.text)
        self.assertTrue((self.target / '.orchestrator-new-abcd_123').is_dir())


class DamagedRecord(Base):
    """X03."""

    def test_removal_says_what_to_do_and_it_works(self):
        for damage in (lambda raw: raw[:200], lambda raw: b'', lambda raw: b'\xff\x00\x81'):
            with self.subTest(damage=damage(b'x' * 300)[:3]):
                self.again()
                self.first()
                path = self.target / installer.MANIFEST
                path.write_bytes(damage(path.read_bytes()))
                self.assertEqual(self.run_install('--uninstall'), 1)
                self.assertNotIn('No Orkestrator installation was found', self.text)
                self.assertIn('is damaged', self.text)
                self.assertIn(f'--target "{self.target}"', self.text)
                self.assertTrue((self.target / 'ork').is_file())
                # Without --target too, the folder of the settings is repaired, not a new one.
                self.assertEqual(self.install('--yes', '--no-path', '--no-shortcuts'), 0, self.text)
                self.assertEqual(self.run_install('--uninstall'), 0, self.text)

    def test_missing_record_is_still_not_an_installation(self):
        self.target.mkdir()
        self.assertEqual(self.run_install('--uninstall'), 1)
        self.assertIn('No Orkestrator installation was found', self.text)

    def test_text_is_on_the_disk_before_the_name(self):
        self.target.mkdir()
        events, real_sync, real_replace = [], os.fsync, os.replace

        def fsync(fd):
            events.append(('sync', os.fstat(fd).st_size))
            real_sync(fd)

        def replace(src, dst):
            events.append(('replace', os.path.getsize(src)))
            real_replace(src, dst)
        with patch.object(installer.os, 'fsync', fsync), patch.object(installer.os, 'replace', replace):
            installer.write_manifest(self.target, {'version': '1'})
        size = (self.target / installer.MANIFEST).stat().st_size
        self.assertEqual(events[:2], [('sync', size), ('replace', size)])

    def test_failed_write_leaves_the_previous_record(self):
        self.target.mkdir()
        installer.write_manifest(self.target, {'version': '1'})
        with patch.object(installer.os, 'fsync', side_effect=OSError(errno.ENOSPC, 'full')), \
                self.assertRaises(OSError):
            installer.write_manifest(self.target, {'version': '2'})
        self.assertEqual(self.manifest(), {'version': '1'})
        self.assertEqual(self.leftovers(), [])


class AssistantOutsideTheCommandList(Base):
    """X04."""

    def test_found_before_offering_to_install_it(self):
        del self.which_map['claude']
        self.which_map.update(curl='/usr/bin/curl', bash='/bin/bash')
        folder = self.home / '.local' / 'bin'
        folder.mkdir(parents=True)
        (folder / 'claude').write_text('', encoding='utf-8')
        self.assertEqual(self.run_install(), 0, self.text)
        self.assertNotIn('No AI assistant was found', self.text)
        self.assertIn('AI assistants found: claude', self.text)
        self.assertEqual(self.ex.ran('claude.ai'), [])
        [doctor] = [env for (argv, _), env in zip(self.ex.runs, self.ex.envs) if 'doctor' in argv]
        self.assertTrue(doctor['PATH'].startswith(str(folder)))


class MacPermission(Base):
    """X06."""
    platform = 'darwin'

    def broken(self, error, platform=None):
        with patch.object(installer, 'copy_engine', side_effect=error):
            self.assertEqual(self.install('--yes', '--target', str(self.target), platform=platform), 1)
        return self.text

    def test_explained_only_when_macos_refused(self):
        denied = OSError(errno.EPERM, 'Operation not permitted', '/x')
        many = shutil.Error([('a', 'b', str(denied))])
        for error in (denied, many):
            text = self.broken(error)
            self.assertIn('Privacy & Security, Files and Folders', text)
            self.assertNotIn('Check that the folder can be written', text)
        for text in (self.broken(OSError(errno.ENOSPC, 'full')), self.broken(denied, 'linux')):
            self.assertIn('Check that the folder can be written', text)
            self.assertNotIn('Privacy', text)


@unittest.skipUnless(POSIX, 'POSIX shell scripts')
class ShellStarters(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def run_script(self, *command):
        return subprocess.run([SH, *command], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30,
                              env={'PATH': os.environ.get('PATH', ''), 'HOME': str(self.root)}, cwd=str(self.root))

    def check_denied(self, done):
        self.assertEqual(done.returncode, 1)
        self.assertIn('This window cannot read the Orkestrator folder', done.stdout)
        self.assertIn('Files and Folders', done.stdout)
        self.assertIn('Press Enter to close this window.', done.stdout)

    def test_install_command_in_a_folder_that_cannot_be_opened(self):
        """X06: the script text with a $0 in a folder where "cd" fails."""
        text = (ROOT / 'install.command').read_text(encoding='utf-8')
        self.check_denied(self.run_script('-c', text, str(self.root / 'missing' / 'install.command')))

    @unittest.skipIf(POSIX and os.geteuid() == 0, 'root can read every file')
    def test_install_command_with_files_that_cannot_be_read(self):
        shutil.copy2(str(ROOT / 'install.command'), str(self.root / 'install.command'))
        (self.root / 'install.py').write_text('', encoding='utf-8')
        (self.root / 'install.py').chmod(0)
        self.check_denied(self.run_script(str(self.root / 'install.command')))

    def test_ork_without_the_program(self):
        """X02: between the interruption and the repair."""
        (self.root / 'launchers').mkdir()
        for name in ('ork', 'orkestrator'):
            shutil.copy2(str(ROOT / 'launchers' / name), str(self.root / 'launchers' / name))
        shutil.copy2(str(ROOT / 'launchers' / 'ork'), str(self.root / 'ork'))
        for name in ('ork', 'launchers/ork', 'launchers/orkestrator'):
            with self.subTest(name=name):
                done = self.run_script(str(self.root / name), 'version')
                self.assertEqual(done.returncode, 1)
                self.assertIn('Run the installation again', done.stderr)
                self.assertNotIn('No module', done.stderr)


class WindowsLauncherChoice(unittest.TestCase):
    """X07: the lines of ork.cmd that choose Python, followed for each kind of computer."""

    RULE = re.compile(r'(?:if not defined PYEXE )where (py|python) >nul 2>nul && (?:(py -3|python) -c '
                      r'"import sys(; sys\.exit\(sys\.version_info < \(3, 10\)\))?" >nul 2>nul && )?'
                      r'set "(PYEXE|STOREALIAS)=([^"]*)"')

    def outcome(self, name, py, python):
        """``py`` and ``python``: None (missing), 'alias' (Microsoft Store) or a version."""
        lines = (ROOT / name).read_bytes().decode('ascii').split('\r\n')
        have = {'py': py, 'python': python}
        values = {'PYEXE': '', 'STOREALIAS': ''}
        for line in lines[lines.index('set "SAVED="'):lines.index('if not defined PYEXE goto nopython')]:
            m = self.RULE.fullmatch(line)
            if line == 'if defined PYEXE set "STOREALIAS="':
                if values['PYEXE']:
                    values['STOREALIAS'] = ''
            elif m is None:
                self.assertNotRegex(line, r'^if not defined PYEXE', 'a line that this test does not read')
            elif not values['PYEXE'] and have[m.group(1)] is not None:
                found = have[m.group(1)]
                if m.group(2) is None or (found != 'alias' and (not m.group(3) or found >= (3, 10))):
                    values[m.group(4)] = m.group(5)
        if not values['PYEXE']:
            return 'store' if values['STOREALIAS'] else 'missing'
        return values['PYEXE'] if have[values['PYEXE'].split()[0]] >= (3, 10) else 'too old'

    def test_every_computer(self):
        old, good = (3, 9), (3, 12)
        cases = [(old, 'alias', 'too old'), (old, None, 'too old'), (old, good, 'python'), (old, old, 'too old'),
                 (good, 'alias', 'py -3'), (None, good, 'python'), (None, old, 'too old'),
                 (None, 'alias', 'store'), (None, None, 'missing')]
        for name in ('launchers/ork.cmd', 'launchers/orkestrator.cmd'):
            for py, python, expected in cases:
                with self.subTest(name=name, py=py, python=python):
                    self.assertEqual(self.outcome(name, py, python), expected)

    def test_missing_program_is_said_before_looking_for_python(self):
        for name in ('launchers/ork.cmd', 'launchers/orkestrator.cmd'):
            lines = (ROOT / name).read_bytes().decode('ascii').split('\r\n')
            check = lines.index('if not exist "%ENGINE%orchestrator\\__init__.py" goto incomplete')
            self.assertLess(check, lines.index('set "SAVED="'))
            block = lines[lines.index(':incomplete'):lines.index(':nopython')]
            self.assertIn('Run the installation again', ' '.join(block))
            self.assertIn('exit /b 1', block)


if __name__ == '__main__':
    unittest.main()
