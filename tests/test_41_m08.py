"""M08: a local AI agent is checked and tried before it is used.

The model server is a small web server of the test and the agent a Python script: no real AI program is started. The
two time limits are tested with a server that never answers and a program that never ends, so speed does not matter.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import helpers  # noqa: F401  (the guard against real AI programs and the real home folder)
from orchestrator.ui import local_agent_check as lac

# Arguments: what to do, a file that tells where it worked, the folder of the real project.
AGENT = r'''
import os, subprocess, sys, threading
from pathlib import Path
prompt = sys.stdin.read()
what = sys.argv[1].split(',')
here = Path(os.environ.get('PWD') or os.getcwd())
with open(sys.argv[2], 'a') as seen:
    seen.write(str(here) + '\n')
if 'hang' in what:
    threading.Event().wait()
if 'crash' in what:
    sys.exit('the model \x1b[31mcannot be loaded')
sample = here / 'sample.txt'
if 'change' in what:
    assert 'color: blue' in prompt
    sample.write_text(sample.read_text().replace('red', 'blue'))
if 'wrong' in what:
    sample.write_text('color: blue')
if 'commit' in what:
    subprocess.run(['git', 'add', '-A'], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(['git', '-c', 'user.name=a', '-c', 'user.email=a@example.invalid', 'commit', '-q', '-m', 'x'], check=True)
if 'mess' in what:
    (here / 'deep').mkdir()
    (here / 'deep' / 'file').write_text('x')
    try:
        os.symlink(sys.argv[3], here / 'deep' / 'link', target_is_directory=True)
    except OSError:
        pass                    # Windows without the permission to make links
    os.chmod(here / 'deep' / 'file', 0o400)
    os.chmod(here / 'deep', 0o500)
print('I changed the color.')
if 'done' in what:
    print('STATUS: DONE')
if 'stop' in what:
    print('STATUS: STOP\nQUESTION: which color?')
if 'two' in what:
    print('STATUS: DONE\nSTATUS: STOP')
'''


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.asked.append((self.path, self.headers.get('Authorization')))
        status, body = self.server.answers.get(self.path, (404, b'not here'))
        self.send_response(status)
        if status == 302:
            self.send_header('Location', '/v1/models')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def tree(folder):
    return {str(p.relative_to(folder)): (p.lstat().st_mode, p.read_bytes() if p.is_file() else None)
            for p in Path(folder).rglob('*')}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        self.temp = self.dir / 'temp'
        self.temp.mkdir()
        self.script, self.seen = self.dir / 'agent.py', self.dir / 'seen.txt'
        self.script.write_text(AGENT)
        self.project = self.dir / 'project'
        self.project.mkdir()
        (self.project / 'sample.txt').write_text(lac.BEFORE)
        subprocess.run(['git', 'init', '-q', '--template=', str(self.project)], check=True)

    def serve(self, answers):
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.answers = {k: (v if isinstance(v, tuple) else (200, json.dumps(v).encode())) for k, v in answers.items()}
        self.asked = server.asked = []
        threading.Thread(target=server.serve_forever, args=(.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f'http://127.0.0.1:{server.server_port}'

    def closed_port(self):
        busy = socket.socket()              # the port is taken, but nobody listens
        self.addCleanup(busy.close)
        busy.bind(('127.0.0.1', 0))
        return f'http://127.0.0.1:{busy.getsockname()[1]}'

    def agent(self, what):
        return {'command': [sys.executable, '-B', str(self.script), what, str(self.seen), str(self.project)]}

    def trial(self, what, env_cfg=None, limit=120, **kwargs):
        out = lac.try_agent('local', self.agent(what), env_cfg, temp=self.temp, limit=limit, **kwargs)
        self.assertEqual(list(self.temp.iterdir()), [], 'the temporary folder must be removed')
        return out

    def kinds(self, findings):
        return [f.kind for f in findings]

    def problems(self, server, **kwargs):
        return [f for f in lac.check_server(server, **kwargs) if f.level == 'ERROR']


class ServerTest(Base):
    def test_the_three_kinds_of_server(self):
        url = self.serve({'/api/tags': {'models': [{'name': 'coder:latest'}]}, '/v1/models': {'data': [{'id': 'coder'}]}})
        for kind, address in ((lac.OLLAMA, url), (lac.OLLAMA, url + '/v1/'), (lac.LM_STUDIO, url),
                              (lac.OPENAI, url + '/v1')):
            with self.subTest(kind=kind, address=address):
                found = list(lac.check_server(lac.Server(kind, 'coder', address)))
                self.assertEqual(self.kinds(found), [lac.NETWORK_NOTE, lac.LOGS_NOTE, lac.SERVER_OK, lac.MODEL_OK])
        self.assertIn('cannot prove on which networks', found[0].message)
        self.assertIn('stay on this computer', found[1].message)

    def test_missing_model(self):
        url = self.serve({'/api/tags': {'models': [{'name': 'coder:7b'}]}, '/v1/models': {'data': []}})
        found, = self.problems(lac.Server(lac.OLLAMA, 'coder', url))        # coder means coder:latest
        self.assertEqual(found.kind, lac.MODEL_MISSING)
        self.assertIn('It has: coder:7b.', found.message)
        self.assertIn('ollama pull coder', found.fix)
        found, = self.problems(lac.Server(lac.OPENAI, 'coder', url))
        self.assertIn('It has no models', found.message)
        self.assertIn(lac.MODEL_NOT_SET, self.kinds(lac.check_server(lac.Server(lac.OPENAI, '', url))))

    def test_nothing_accepts_connections(self):
        # A long limit: Windows tries a refused connection again for about two seconds.
        found, = self.problems(lac.Server(lac.OLLAMA, 'm', self.closed_port()), limit=60)
        self.assertEqual(found.kind, lac.SERVER_DOWN)
        self.assertIn('no program accepts connections', found.message)

    def test_a_server_that_never_ends_its_answer(self):
        for start in (b'', b'HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n{'):
            with self.subTest(start=start), socket.socket() as server:
                server.bind(('127.0.0.1', 0))
                server.listen()
                held = []

                def accept():
                    held.append(server.accept()[0])
                    held[0].sendall(start)
                thread = threading.Thread(target=accept, daemon=True)
                thread.start()
                found, = self.problems(lac.Server(lac.OPENAI, 'm', f'http://127.0.0.1:{server.getsockname()[1]}'),
                                       limit=.3)
                thread.join(10)
                for conn in held:
                    conn.close()
                self.assertEqual(found.kind, lac.SERVER_DOWN)
                self.assertIn('within 0.3 seconds', found.message)

    def test_answers_that_are_not_a_list_of_models(self):
        for answer in ((200, b'<html>'), (200, b'[]'), {'data': [{}]}, {'data': [7]}, (500, b''), (302, b'')):
            with self.subTest(answer=answer):
                url = self.serve({'/other/models': answer, '/v1/models': {'data': [{'id': 'm'}]}})
                found, = self.problems(lac.Server(lac.OPENAI, 'm', url + '/other'))
                self.assertEqual(found.kind, lac.SERVER_UNKNOWN)
                self.assertEqual(len(self.asked), 1)        # a redirect is not followed

    def test_key(self):
        server = lac.Server(lac.OPENAI, 'm', self.serve({'/v1/models': (401, b'')}), 'hidden-key')
        found, = self.problems(server)
        self.assertEqual(found.kind, lac.SERVER_REFUSED)
        self.assertEqual(self.asked, [('/v1/models', 'Bearer hidden-key')])
        self.assertNotIn('hidden-key', repr((server, found)))

    def test_a_proxy_is_not_used(self):
        url = self.serve({'/v1/models': {'data': [{'id': 'm'}]}})
        with patch.dict(os.environ, {'http_proxy': 'http://127.0.0.1:1', 'HTTP_PROXY': 'http://127.0.0.1:1'}):
            self.assertEqual(self.problems(lac.Server(lac.OPENAI, 'm', url)), [])

    def test_settings_that_are_not_valid(self):
        for server in (lac.Server('other'), lac.Server(lac.OPENAI), lac.Server(lac.OPENAI, url='file:///x'),
                       lac.Server(lac.OPENAI, url='http://localhost:abc'), lac.Server(lac.OPENAI, url='http://a b'),
                       lac.Server(lac.OPENAI, url='http://me:hidden@localhost'),
                       lac.Server(lac.OPENAI, url='http://localhost', api_key='hidden\n')):
            with self.subTest(server=server), patch.object(lac, '_get', side_effect=AssertionError):
                found, = lac.check_server(server)
                self.assertEqual(found.kind, lac.BAD_SETTINGS)
                self.assertNotIn('hidden', found.message)

    def test_address_that_is_not_local(self):
        for host, local in (('localhost', True), ('127.0.0.1', True), ('127.9.9.9', True), ('[::1]', True),
                            ('[::ffff:127.0.0.1]', True), ('192.168.1.5', False), ('0.0.0.0', False),
                            ('gpu.lan', False), ('localhost.example.com', False), ('[fd00::1]', False)):
            with self.subTest(host=host), patch.object(lac, '_get', return_value=(200, b'{"data": []}')):
                found = list(lac.check_server(lac.Server(lac.OPENAI, '', f'http://{host}:8000/v1')))
                warned = [f for f in found if f.kind == lac.NOT_LOCAL]
                self.assertEqual([f.level for f in warned], [] if local else ['WARN'])
                self.assertIn(lac.NETWORK_NOTE, self.kinds(found))


class TrialTest(Base):
    def test_success_needs_both_the_change_and_the_message(self):
        for what, expected in (('change,done', [lac.TRIAL_OK]), ('done', [lac.NO_CHANGE]), ('wrong,done', [lac.NO_CHANGE]),
                               ('change', [lac.BAD_MESSAGE]), ('change,stop', [lac.BAD_MESSAGE]),
                               ('change,two', [lac.BAD_MESSAGE]), ('nothing', [lac.NO_CHANGE, lac.BAD_MESSAGE])):
            with self.subTest(what=what):
                found = self.trial(what)
                self.assertEqual(self.kinds(found), expected)
                self.assertEqual(lac.passed(found), what == 'change,done')

    def test_program_that_fails_or_is_missing(self):
        found, = self.trial('crash')
        self.assertEqual(found.kind, lac.PROGRAM_FAILED)
        self.assertIn('cannot be loaded', found.message)
        self.assertNotIn('\x1b', found.message)
        missing = {'command': ['no-such-program-m08']}
        self.assertEqual(lac.check_program(missing).kind, lac.PROGRAM_MISSING)
        self.assertEqual(lac.check_program({}).kind, lac.PROGRAM_MISSING)
        found, = lac.try_agent('local', missing, temp=self.temp)
        self.assertEqual(found.kind, lac.PROGRAM_MISSING)
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_time_limit(self):
        found, = self.trial('hang', limit=.5)
        self.assertEqual(found.kind, lac.TIME_LIMIT)

    def test_cancelled(self):
        stop = threading.Event()
        stop.set()
        self.assertEqual(self.kinds(self.trial('change,done', cancel=stop)), [lac.CANCELLED])
        self.assertFalse(self.seen.exists())

    def test_interrupted_by_the_person(self):
        with patch.object(lac, '_judge', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.trial('change,done')
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_the_real_project_is_never_touched(self):
        """Also when the variables around Orkestrator point git and the program to the project."""
        before = tree(self.project)
        around = {'GIT_DIR': str(self.project / '.git'), 'GIT_WORK_TREE': str(self.project), 'PWD': str(self.project),
                  'PLACE': str(self.project)}
        settings = {'set': {'GIT_DIR': '$PLACE', 'PWD': '$PLACE'}}
        with patch.dict(os.environ, around):
            for what, kind in (('change,commit,mess,done', lac.TRIAL_OK), ('crash', lac.PROGRAM_FAILED)):
                self.assertEqual(self.kinds(self.trial(what, settings)), [kind])
        self.assertEqual(tree(self.project), before)
        places = self.seen.read_text().splitlines()
        self.assertEqual(len(places), 2)
        for place in places:
            self.assertTrue(Path(place).resolve().is_relative_to(self.temp), place)

    def test_folder_that_cannot_be_removed(self):
        with patch.object(lac.shutil, 'rmtree', side_effect=PermissionError), patch.object(lac.time, 'sleep'):
            found = lac.try_agent('local', self.agent('change,done'), temp=self.temp, limit=120)
        self.assertEqual(self.kinds(found), [lac.TRIAL_OK, lac.LEFT_BEHIND])
        left, = self.temp.iterdir()
        self.assertIn(str(left), found[1].message)

    def test_sample_project_that_cannot_be_made(self):
        with patch.object(lac.subprocess, 'run', side_effect=OSError):
            self.assertEqual(self.kinds(self.trial('change,done')), [lac.TRIAL_NOT_READY])


class WholeCheckTest(Base):
    def check(self, confirm, model='m'):
        url = self.serve({'/v1/models': {'data': [{'id': 'm'}]}})
        return list(lac.check_local_agent('local', self.agent('change,done'), lac.Server(lac.OPENAI, model, url), confirm,
                                          temp=self.temp, trial_limit=120))

    def test_with_consent(self):
        asked = []
        found = self.check(lambda text: asked.append(text) or True)
        self.assertTrue(lac.passed(found))
        self.assertEqual(self.kinds(found)[-2:], [lac.PROGRAM_OK, lac.TRIAL_OK])
        self.assertEqual(len(asked), 1)
        self.assertIn('Your project is not used', asked[0])
        self.assertEqual(found[-1][1:], ('OK', found[-1].message, None))    # as in ork doctor

    def test_without_consent_nothing_starts(self):
        for answer in (False, None, 'no'):
            found = self.check(lambda text: answer)
            self.assertEqual(found[-1].kind, lac.TRIAL_SKIPPED)
            self.assertFalse(lac.passed(found))
        self.assertFalse(self.seen.exists())

    def test_no_trial_after_a_problem(self):
        found = self.check(lambda text: self.fail('no question is expected'), model='other')
        self.assertIn(lac.MODEL_MISSING, self.kinds(found))
        self.assertEqual(found[-1].kind, lac.TRIAL_SKIPPED)
        self.assertFalse(self.seen.exists())

    def test_each_failure_has_its_own_message(self):
        url = self.serve({'/v1/models': {'data': []}})
        found = [*self.problems(lac.Server(lac.OPENAI, 'm', self.closed_port())),
                 *self.problems(lac.Server(lac.OPENAI, 'm', url)), lac.check_program({'command': ['no-such-program-m08']}),
                 *self.trial('done'), *self.trial('change'), *self.trial('hang', limit=.5)]
        self.assertEqual(self.kinds(found), [lac.SERVER_DOWN, lac.MODEL_MISSING, lac.PROGRAM_MISSING, lac.NO_CHANGE,
                                             lac.BAD_MESSAGE, lac.TIME_LIMIT])
        self.assertEqual(len({f.message for f in found}), 6)
        self.assertTrue(all(f.fix for f in found))


if __name__ == '__main__':
    unittest.main()
