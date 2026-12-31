"""M18: a secret for one agent session and nowhere else. All values are invented."""
import json
import os
import subprocess
import sys
import tempfile
import traceback
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator.core import agent_secrets as mod
from orchestrator.core import eventlog, history
from orchestrator.core.agent_secrets import AgentSecretError, SessionEnvironment, session_environment
from orchestrator.core.procs import build_env

VALUE = 'invented-Value/1+2@3=='
OTHER = 'invented-other-9876'
NAME = 'M18_SERVICE'            # not a secret-like name: the other filters do not recognise it
POSIX = os.name != 'nt'


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / 'project'
        self.private = self.root / 'private'
        self.project.mkdir()
        self.private.mkdir()
        self.file = self.private / 'secrets.json'
        self.save({'coder': {NAME: VALUE}, 'reviewer': {'M18_REVIEW': OTHER}})
        for p in (patch.object(eventlog, 'SECRET_PATTERNS', list(eventlog.SECRET_PATTERNS)),
                  patch.object(mod, '_hidden', [])):
            p.start()
            self.addCleanup(p.stop)

    def write(self, path, data):
        path.write_bytes(data)
        path.chmod(0o600)
        return path

    def save(self, agents, path=None):
        return self.write(path or self.file, json.dumps({'agents': agents}).encode())

    def session(self, agent='coder', names=(NAME,), path=None, env=None, dirs=None):
        return session_environment({'BASE': '1'} if env is None else env, agent, names, path or self.file,
                                   [self.project] if dirs is None else dirs)

    def refused(self, *words, **kw):
        with self.assertRaises(AgentSecretError) as cm:
            self.session(**kw)
        ex = cm.exception
        # Neither the message nor the errors behind it may carry a value.
        self.assertIsNone(ex.__cause__)
        self.assertIsNone(ex.__context__)
        shown = str(ex) + repr(ex) + ''.join(traceback.format_exception(type(ex), ex, ex.__traceback__))
        self.assertNotIn('invented', shown)     # every value of these tests contains it
        for word in words:
            self.assertIn(word, str(ex))


class OneAgent(Case):
    def test_only_the_selected_agent_gets_it_and_the_engine_does_not_change(self):
        before = dict(os.environ)
        base = build_env({}, 'coder')
        base_before = dict(base)
        env = self.session(env=base)
        self.assertEqual(env[NAME], VALUE)
        self.assertNotIn('M18_REVIEW', env)
        self.assertEqual({k: v for k, v in env.items() if k != NAME}, base_before)
        self.assertEqual(base, base_before)
        self.assertEqual(dict(os.environ), before)
        for other in (build_env({}), build_env({}, 'reviewer'),
                      self.session('reviewer', ['M18_REVIEW'], env=build_env({}, 'reviewer'))):
            self.assertNotIn(NAME, other)
            self.assertNotIn(VALUE, other.values())

    def test_an_agent_cannot_take_the_secret_of_another(self):
        self.refused(NAME, 'reviewer', agent='reviewer')

    def test_real_child_processes(self):
        code = f'import os; print(os.environ.get({NAME!r}))'

        def child(env):
            return subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True,
                                  check=True, timeout=60).stdout.strip()
        self.assertEqual(child(self.session(env=build_env({}, 'coder'))), VALUE)
        self.assertEqual(child(build_env({})), 'None')
        self.assertEqual(child(None), 'None')

    def test_a_changed_secret_is_used_by_the_next_session(self):
        first = self.session()
        self.save({'coder': {NAME: OTHER}})
        self.assertEqual(self.session()[NAME], OTHER)
        self.assertEqual(first[NAME], VALUE)
        # The first session may still write the old value.
        self.assertEqual(eventlog.redact(f'{VALUE} {OTHER}'), '*** ***')

    def test_without_names_the_file_is_not_read(self):
        env = self.session(names=(), path=self.private / 'missing.json')
        self.assertEqual(env, {'BASE': '1'})

    def test_replaces_a_variable_with_the_same_name_in_any_case(self):
        env = self.session(env={NAME.lower(): 'old', 'BASE': '1'})
        self.assertEqual(dict(env), {'BASE': '1', NAME: VALUE})


class NeverShown(Case):
    def test_text_forms_of_the_environment(self):
        env = self.session(names=NAME)
        for text in (repr(env), str(env), f'{env}', repr(env.copy()), repr(env | {'A': 'b'}), repr([env])):
            self.assertNotIn(VALUE, text)
            self.assertIn(NAME, text)
        self.assertIsInstance(env, SessionEnvironment)

    def test_logs_and_history_are_cleaned(self):
        self.assertIn(VALUE, eventlog.redact(f'got {VALUE}'))       # unknown before the session
        self.session()
        logs = self.root / 'logs'
        log = eventlog.EventLog(logs, echo=False)
        log.emit('INFO', 'TEST', f'got {VALUE}', detail=[f'x{VALUE}y'])
        for name in ('orchestrator.log', 'events.jsonl'):
            text = (logs / name).read_text(encoding='utf-8')
            self.assertIn('got ***', text)
            self.assertNotIn(VALUE, text)
        for text in (f'got {VALUE}', f'token: {VALUE}', f'"token": "{VALUE}"', f'--password {VALUE} next',
                     json.dumps({'a': VALUE}), 'https://x.test/?q=invented-Value%2F1%2B2%403%3D%3D'):
            for clean in (eventlog.redact, history.sanitize):
                with self.subTest(text=text, clean=clean.__name__):
                    shown = clean(text)
                    self.assertIn('***', shown)
                    self.assertNotIn('Value', shown)
                    self.assertNotIn('1+2', shown)

    def test_a_value_that_starts_like_another_is_hidden_whole(self):
        self.save({'coder': {'M18_A': OTHER, 'M18_B': OTHER + '-longer'}})
        for name in ('M18_A', 'M18_B'):
            self.session(names=[name])
        self.assertEqual(eventlog.redact(f'{OTHER}-longer {OTHER}'), '*** ***')

    def test_nothing_is_written_and_values_are_kept_once(self):
        before = sorted(self.root.rglob('*'))
        self.session()
        count = len(eventlog.SECRET_PATTERNS)
        self.session()
        self.assertEqual(len(eventlog.SECRET_PATTERNS), count)
        self.assertEqual(sorted(self.root.rglob('*')), before)

    def test_values_that_the_cleaning_could_miss_are_refused(self):
        for value in ('short', '', None, 12345678, [VALUE], 'invented with spaces', 'invented"quote',
                      "invented'quote", 'invented\\slash', 'invented\nline', 'invented-valu\u00e9', 'invented\0zero'):
            with self.subTest(value=value):
                self.save({'coder': {NAME: value}})
                self.refused(NAME, 'coder')

    def test_a_value_in_the_place_of_the_name_is_not_repeated(self):
        for name in (VALUE, 'A=B', '', None, '1A'):
            with self.subTest(name=name):
                self.refused('coder', names=[name])


class PrivateFile(Case):
    def test_damaged_file(self):
        cut = json.dumps({'agents': {'coder': {NAME: VALUE}}}).encode()[:-3]
        for data in (cut, VALUE.encode() + b'\xff', b'[]', b'{}', b'{"agents": []}', b'[' * 200000,
                     b' ' * (mod.MAX_FILE_BYTES + 1)):
            with self.subTest(data=data[:20]):
                self.write(self.file, data)
                self.refused(NAME)

    def test_agent_without_secrets_and_missing_secret(self):
        for agents in ({}, {'coder': None}, {'coder': [NAME]}, {'coder': {'M18_X': VALUE}}):
            with self.subTest(agents=agents):
                self.save(agents)
                self.refused(NAME, 'coder')

    def test_file_with_a_byte_order_mark(self):
        self.write(self.file, b'\xef\xbb\xbf' + self.file.read_bytes())
        self.assertEqual(self.session()[NAME], VALUE)

    def test_missing_relative_or_not_a_file(self):
        self.refused(NAME, 'does not exist', path=self.private / 'missing.json')
        self.refused(NAME, 'full path', path='secrets.json')
        self.refused(NAME, path=self.private)

    def test_inside_the_project_is_refused(self):
        folder = self.project / 'a'
        folder.mkdir()
        inside = self.save({'coder': {NAME: VALUE}}, folder / 's.json')
        self.refused(NAME, 'inside the project', path=inside)
        self.refused(NAME, 'inside the project', path=str(self.private / '..' / 'project' / 'a' / 's.json'))
        self.refused(NAME, 'inside the project', dirs=[self.project, self.private])
        self.refused(NAME, 'inside the project', path=inside, dirs=str(self.project))
        self.refused(NAME, 'not known', dirs=[])
        # A folder whose name only starts in the same way is outside.
        beside = self.root / 'project-private'
        beside.mkdir()
        self.assertEqual(self.session(path=self.save({'coder': {NAME: VALUE}}, beside / 's.json'))[NAME], VALUE)

    def test_links_into_and_out_of_the_project_are_refused(self):
        inside = self.save({'coder': {NAME: VALUE}}, self.project / 's.json')
        try:
            (self.private / 'link.json').symlink_to(inside)
            (self.project / 'out.json').symlink_to(self.file)
            (self.root / 'alias').symlink_to(self.project, target_is_directory=True)
        except OSError:
            self.skipTest('links are not available')
        for path in (self.private / 'link.json', self.project / 'out.json', self.root / 'alias' / 's.json'):
            with self.subTest(path=path.name):
                self.refused(NAME, 'inside the project', path=path)
        self.refused(NAME, 'inside the project', path=inside, dirs=[self.root / 'alias'])

    def test_hard_link_is_refused(self):
        try:
            os.link(self.file, self.project / 'copy.json')
        except OSError:
            self.skipTest('hard links are not available')
        self.refused(NAME, 'second name')

    @unittest.skipUnless(POSIX, 'file permissions are checked only on Linux and macOS')
    def test_file_open_to_other_users_is_refused(self):
        for mode in (0o644, 0o640, 0o604, 0o620):
            with self.subTest(mode=oct(mode)):
                self.file.chmod(mode)
                self.refused(NAME, 'chmod 600')
        self.file.chmod(0o600)
        self.assertEqual(self.session()[NAME], VALUE)

    @unittest.skipUnless(POSIX and os.geteuid(), 'needs a normal user on Linux or macOS')
    def test_file_of_another_user_is_refused(self):
        with patch.object(mod.os, 'geteuid', return_value=os.geteuid() + 1):
            self.refused(NAME, 'another user')

    @unittest.skipUnless(POSIX, 'needs POSIX file permissions')
    def test_where_permissions_cannot_be_checked_the_file_is_accepted(self):
        self.file.chmod(0o644)
        with patch.object(mod, 'CHECK_PERMISSIONS', False):
            self.assertEqual(self.session()[NAME], VALUE)

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'needs named pipes')
    def test_a_pipe_does_not_block(self):
        pipe = self.private / 'pipe'
        os.mkfifo(pipe, 0o600)
        self.refused(NAME, 'normal file', path=pipe)


if __name__ == '__main__':
    unittest.main()
