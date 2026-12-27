"""A fake SMTP server on this computer for the V53 tests. No email ever leaves: the port is on 127.0.0.1.

The protection of the connection is simulated: ``PlainContext`` takes the place of the TLS context and records when it
was used, so no certificate or private key is needed. The server refuses a sign-in before STARTTLS, like a real one."""
import base64
import os
import socketserver
import threading
from email import message_from_bytes, policy
from unittest.mock import patch

import helpers  # noqa: F401  (audit guard: no real AI tools, no real home)
from orchestrator.core import email_notify

PASSWORD = 'correct-horse-battery'
# Reserved domain, never delivered. Made of parts: no whole address is written in the v4 tests (V22).
YOU, ME, SHE = ('@'.join((name, 'example.com')) for name in ('you', 'me', 'she'))


class PlainContext:
    def __init__(self):
        self.names = []

    def wrap_socket(self, sock, server_hostname=None, **kw):
        self.names.append(server_hostname)
        return sock


class _Session(socketserver.StreamRequestHandler):
    timeout = 10

    def say(self, line):
        self.wfile.write(line.encode('ascii') + b'\r\n')

    def handle(self):
        server, secure = self.server, not self.server.starttls
        server.sessions += 1
        self.say('220 fake')
        while True:
            line = self.rfile.readline()
            if not line:
                return
            word = line.decode('ascii', 'replace').strip()
            verb = word.split(' ')[0].upper()
            server.verbs.append(verb)
            if verb == 'EHLO':
                server.hello.append(word)
                self.say('250-fake')
                if server.starttls and server.offer_starttls and not secure:
                    self.say('250-STARTTLS')
                self.say('250 AUTH PLAIN')
            elif verb == 'STARTTLS':
                self.say('220 go')
                secure = True
            elif verb == 'AUTH':
                if not secure:
                    server.unprotected = True
                user, password = base64.b64decode(word.split(' ')[2]).decode().split('\0')[1:]
                server.logins.append((user, password))
                # Like some real servers, the refusal repeats what was sent.
                self.say('235 ok' if password == PASSWORD else f'535 wrong {user} {password}')
            elif verb == 'RCPT':
                self.say('550 no' if any(x in word for x in server.refuse) else '250 ok')
            elif verb == 'DATA':
                self.say('354 go')
                data = b''
                while not data.endswith(b'\r\n.\r\n'):
                    data += self.rfile.readline()
                if server.refuse_data:
                    self.say('554 no')
                    continue
                server.messages.append(message_from_bytes(data[:-5], policy=policy.default))
                self.say('250 ok')
            elif verb == 'QUIT':
                self.say('500 strange answer' if server.bad_quit else '221 bye')
                return
            else:
                self.say('250 ok')


class FakeSmtp(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, starttls=True):
        super().__init__(('127.0.0.1', 0), _Session)
        self.starttls, self.offer_starttls = starttls, True
        self.refuse, self.refuse_data, self.bad_quit, self.unprotected = (), False, False, False
        self.sessions, self.verbs, self.hello, self.logins, self.messages = 0, [], [], [], []

    @property
    def port(self):
        return self.server_address[1]

    @property
    def subjects(self):
        return [m['Subject'] for m in self.messages]

    def text(self, n=-1):
        return self.messages[n].get_content()

    def settings(self, **over):
        return {'enabled': True, 'level': 'WARN', 'server': '127.0.0.1', 'port': self.port,
                'security': 'starttls' if self.starttls else 'tls', 'user': ME,
                'from': ME, 'to': [YOU], **over}


def fake_smtp(case, **kw):
    """A server and the simulated protection, until the end of the test."""
    server = FakeSmtp(**kw)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    thread.start()

    def stop():
        server.shutdown()
        server.server_close()
        thread.join(10)
    case.addCleanup(stop)
    case.context = PlainContext()
    context = patch.object(email_notify, 'tls_context', return_value=case.context)
    context.start()
    case.addCleanup(context.stop)
    environment = patch.dict(os.environ)    # the variable of the person is never used
    environment.start()
    case.addCleanup(environment.stop)
    os.environ.pop(email_notify.PASSWORD_ENV, None)
    return server


def files_with(root, text):
    """Files under ``root`` that contain ``text``."""
    return [p for p in root.rglob('*') if p.is_file() and text.encode() in p.read_bytes()]
