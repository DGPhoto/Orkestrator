"""V41 (AUDIT-V31-INSTALL, X05 and OPEN-1): log paths with the longest names, and which cmd.exe runs."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import helpers  # noqa: F401  (audit guard: no real AI tools, no real home)
from orchestrator.core import procs
from orchestrator.core.diskspace import LOG_NAME
from orchestrator.ui import wizard

NAME_MAX = 64            # the longest project or task id that the engine accepts (config._ID, plan._ID)


def err_path(folder, label):
    name = f'20260101T000000000000Z-{"a" * procs.LOG_ID}-{procs.log_label(folder, label, True)}.stderr.log'
    return folder + '\\' + name


class LongestLogPath(unittest.TestCase):
    def folder(self, project, task):
        session = '20260101T000000000000Z-aaaaaaaa-recover-review'
        return '\\'.join(['C:\\Orkestrator\\instances', project, 'logs\\agents', task, session])

    def test_the_longest_names_fit(self):
        project = max(wizard.project_id('x' * 200), 'p' * NAME_MAX, key=len)
        for task in ('T01', 't' * 32, 't' * NAME_MAX):
            with self.subTest(task=len(task)):
                path = err_path(self.folder(project, task), 'validate-' + 'x' * 150)
                self.assertLess(len(path), 260)
                self.assertRegex(path.rsplit('\\', 1)[1], LOG_NAME)       # still found by the cleanup of logs

    def test_the_label_is_complete_when_there_is_room(self):
        folder = self.folder('demo', 'T01')
        self.assertEqual(procs.log_label(folder, 'x' * 150, True), 'x' * procs.LOG_LABEL)
        self.assertEqual(procs.log_label('/' + 'd' * 400, 'git', False), 'git', 'only Windows has the limit')

    def test_the_logs_use_it(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(procs, 'log_label', return_value='') as label:
            out, err, *files = procs._open_logs(Path(tmp), 'git')
            for f in files:
                f.close()
            label.assert_called_once_with(os.path.abspath(tmp), 'git')
            self.assertTrue(out.is_file() and err.is_file())
            self.assertRegex(out.name, LOG_NAME)


class SystemCmd(unittest.TestCase):
    def line(self, **env):
        with patch.dict(os.environ, env):
            for name in ('SystemRoot', 'ComSpec'):
                if name not in env:
                    os.environ.pop(name, None)
            return procs.cmd_command(['C:\\npm\\agent.cmd', 'a']).raw_line()

    def test_always_a_full_path(self):
        """OPEN-1: with only "cmd.exe", Windows looks in the folder of the project before System32."""
        rest = ' /e:on /v:off /d /s /c ""C:\\npm\\agent.cmd" a"'
        for env, program in (({'SystemRoot': 'D:\\WINDOWS'}, 'D:\\WINDOWS\\System32\\cmd.exe'),
                             ({'SystemRoot': 'D:\\My Windows\\'}, '"D:\\My Windows\\System32\\cmd.exe"'),
                             ({}, 'C:\\Windows\\System32\\cmd.exe'),
                             ({'SystemRoot': '.', 'ComSpec': 'cmd.exe'}, 'C:\\Windows\\System32\\cmd.exe')):
            with self.subTest(env=env):
                self.assertEqual(self.line(**env), program + rest)

    @unittest.skipUnless(os.name == 'nt', 'native Windows')
    def test_a_cmd_exe_in_the_project_never_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / 'project'
            project.mkdir()
            (project / 'cmd.exe').write_bytes(b'not a program')
            shim = Path(tmp) / 'agent.cmd'
            shim.write_bytes(b'@echo off\r\necho fine\r\n')
            r = procs.run_process([str(shim)], project, Path(tmp) / 'logs', 'agent', timeout=60,
                                  env=dict(os.environ))
            self.assertEqual((r.returncode, r.stdout.strip()), (0, 'fine'), r.stderr)
            self.assertTrue(Path(subprocess.list2cmdline([procs.system_cmd()]).strip('"')).is_file())


if __name__ == '__main__':
    unittest.main()
