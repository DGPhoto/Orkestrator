"""Notifications by email (V53, decision D20). Off unless ``notifications.email.enabled`` is true.

What goes in an email is written here, never taken from a message of the engine or of an AI: a fixed sentence for
each kind of event, the task (number and title), the status of the project and the command to type. So code, logs,
differences, secrets and the text of a question cannot get in.

The password is never in project.json, in the logs or in the saved state. It is in the environment variable
``ORCH_SMTP_PASSWORD`` (the engine removes every ``ORCH_`` name from the programs it starts), or in a file next to the
keys of ``controlauth``, outside the project, readable only by its owner. That file also names the server and the user
it was given for: if the settings change, it is not sent to somebody else.

The errors of ``smtplib`` can contain the password or what the server answered: only a kind of problem leaves ``send``.
"""
import ipaddress
import json
import os
import re
import threading
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid

from ..ui.activity import local_time
from . import controlauth
from .util import read_json, write_json

LEVELS = {'INFO': 1, 'WARN': 2, 'ERROR': 3}
PORTS = {'starttls': 587, 'tls': 465}
DEFAULTS = {'enabled': False, 'level': 'WARN', 'server': '', 'port': None, 'security': 'starttls', 'user': '',
            'from': '', 'to': [], 'group_minutes': 15}
PASSWORD_ENV = 'ORCH_SMTP_PASSWORD'
STATE_FILE = 'email.json'
SOCKET_SECONDS = 20
CLOSE_SECONDS = 5                       # how long a stop waits for an email that is being sent
RETRY_SECONDS = (60, 300, 900, 3600)    # after a failure; then always the last one
MAX_LINES = 40                          # events described in one email
OWN_NAME = '[127.0.0.1]'                # said to the server instead of the name of this computer

QUESTIONS, STATUS, LOG, DOCTOR = 'ork questions', 'ork status', 'ork log', 'ork doctor'
# Event of the technical log: (level, sentence, command). Everything else never becomes an email.
EVENTS = {
    'integrated': ('INFO', 'Finished and merged.', STATUS),
    'plan_complete': ('INFO', 'All the planned work is complete.', 'ork task add'),
    'blocked': ('WARN', 'Work is on hold: your answer is needed.', QUESTIONS),
    'approval': ('WARN', 'Your approval is needed.', 'ork menu (then choice 4)'),
    'question_open': ('WARN', 'Your answer is needed.', QUESTIONS),
    'storage_changes': ('WARN', 'Files in the project folder were changed by hand: your answer is needed.', QUESTIONS),
    'process_hold': ('WARN', 'Work waits for the end of an earlier process.', QUESTIONS),
    'budget_reached': ('WARN', 'A limit you set was reached: work waits.', STATUS),
    'quota': ('WARN', 'The usage limit of an AI assistant was reached. Work continues by itself later.', STATUS),
    'quota_warning': ('WARN', 'An AI assistant has used a large part of its quota.', STATUS),
    'quota_switch': ('WARN', 'Another AI assistant took over, because of a usage limit.', STATUS),
    'quota_wait': ('WARN', 'An AI assistant is at the usage limit you set. Work continues when its quota resets.', STATUS),
    'service_long_wait': ('WARN', 'An AI assistant has not been available for hours.', STATUS),
    'storage_unavailable': ('WARN', 'The project folder is not available.', STATUS),
    'disk_low': ('WARN', 'The disk is almost full: work is paused.', DOCTOR),
    'safe_mode': ('ERROR', 'Work is paused for safety.', QUESTIONS),
    'quarantine': ('ERROR', 'Work was isolated for safety.', QUESTIONS),
    'service_requires_human': ('ERROR', 'An AI assistant needs your attention.', QUESTIONS),
    'step_error': ('ERROR', 'A step failed.', LOG),
    'storage_error': ('ERROR', 'The project folder could not be updated.', LOG),
    'config_reload_rejected': ('ERROR', 'The new settings have a problem: the previous ones remain in use.', DOCTOR),
    'unsigned_request': ('ERROR', 'A request could not be verified and was ignored.', LOG),
}
PROJECT_STATUS = {
    'RUNNING': 'working', 'IDLE': 'nothing can start now', 'WAITING_QUOTA': 'waiting for the usage limit of an AI',
    'WAITING_HUMAN': 'waiting for you', 'WAITING_TASKS': 'waiting for new tasks',
    'WAITING_BUDGET': 'waiting: a limit you set was reached', 'DEGRADED': 'some services are not available',
    'SAFE_MODE': 'paused for safety', 'PAUSED': 'paused', 'STOPPED': 'stopped',
}
# Kind of problem: (what happened, what to do).
PROBLEMS = {
    'password_missing': ('the password is missing, or was saved for another server or user', 'ork email setup'),
    'login': ('the server did not accept the user name or the password (many services want an "app password")',
              'ork email setup'),
    'certificate': ('the identity of the server could not be verified', 'ork email setup'),
    'secure': ('a protected connection (TLS) could not be opened. Check the port and the kind of protection',
               'ork email setup'),
    'network': ('the server could not be reached. Check its name, the port and the internet connection',
                'ork email test'),
    'sender': ('the server refused the sender address', 'ork email setup'),
    'recipients': ('the server refused every address of the recipients', 'ork email setup'),
    'some_recipients': ('the server refused some addresses of the recipients', 'ork email setup'),
    'refused': ('the server refused the email', 'ork email test'),
    'unexpected': ('an unexpected problem', 'ork email test'),
}
_ADDRESS = re.compile(r'[A-Za-z0-9.!#$%&\'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?')
_HOST = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?')


class EmailProblem(Exception):
    """An email that was not sent. ``kind``: a key of PROBLEMS; nothing else is kept."""

    def __init__(self, kind):
        super().__init__(PROBLEMS[kind][0])
        self.kind = kind


# --- settings ------------------------------------------------------------------------------------

def valid_address(text):
    return isinstance(text, str) and len(text) <= 254 and bool(_ADDRESS.fullmatch(text))


def valid_server(text):
    if not isinstance(text, str):
        return False
    if _HOST.fullmatch(text):
        return True
    try:
        return bool(ipaddress.ip_address(text))
    except ValueError:
        return False


def _plain(value):
    return isinstance(value, str) and len(value) <= 254 and value.isprintable()


_CHECKS = {
    'enabled': (lambda v: type(v) is bool, 'true or false'),
    'level': (lambda v: isinstance(v, str) and v in LEVELS, 'INFO, WARN or ERROR'),
    'server': (lambda v: v == '' or valid_server(v), 'the name of the mail server, without port or password'),
    'port': (lambda v: v is None or (type(v) is int and 1 <= v <= 65535), 'a whole number from 1 to 65535'),
    'security': (lambda v: isinstance(v, str) and v in PORTS, '"starttls" or "tls"'),
    'user': (_plain, 'a text'),
    'from': (lambda v: v == '' or valid_address(v), 'one email address'),
    'to': (lambda v: isinstance(v, list) and all(map(valid_address, v)), 'a list of email addresses'),
    'group_minutes': (lambda v: type(v) in (int, float) and 1 <= v <= 1440, 'a number from 1 to 1440'),
}


def problems(value):
    """Problems of ``notifications.email``, as "<setting>: <reason>". The values are never repeated: one of them
    could be a password written in the wrong place."""
    where = 'notifications.email'
    if value is None:
        return []
    if not isinstance(value, dict):
        return [f'{where}: a group of settings is required']
    out = []
    for key, given in value.items():
        if key not in _CHECKS:
            out.append(f'{where}.{key}: unknown setting (a password never goes in this file: use ork email setup)')
        elif not _CHECKS[key][0](given):
            out.append(f'{where}.{key}: {_CHECKS[key][1]}')
    if value.get('enabled') is True:
        out += [f'{where}.{key}: required to send emails' for key in ('server', 'from', 'to') if not value.get(key)]
    return out


def settings_of(data, even_off=False):
    """Complete email settings from the data of project.json, or None if emails are off or not usable."""
    group = data.get('notifications') if isinstance(data, dict) else None
    value = group.get('email') if isinstance(group, dict) else None
    if not isinstance(value, dict) or problems(value) or not (even_off or value.get('enabled')):
        return None
    out = {**DEFAULTS, **value}
    out['port'] = out['port'] or PORTS[out['security']]
    return out


# --- password ------------------------------------------------------------------------------------

def password_path(instance):
    return controlauth.key_path(instance).with_suffix('.smtp')


def save_password(instance, settings, password):
    """In a file outside the project, created already closed to the other users (Windows: the personal folder is)."""
    path = password_path(instance)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f'{path.name}.{os.getpid()}.tmp')
    tmp.unlink(missing_ok=True)
    try:
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump({'server': settings['server'], 'user': settings['user'], 'password': password}, f)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def load_password(instance, settings, env=None):
    """The password for this server and user, or None."""
    given = (os.environ if env is None else env).get(PASSWORD_ENV)
    if given:
        return given
    try:
        saved = json.loads(password_path(instance).read_text(encoding='utf-8'))
    except (OSError, ValueError, RuntimeError):
        return None
    if not isinstance(saved, dict) or (saved.get('server'), saved.get('user')) != (settings['server'], settings['user']):
        return None
    password = saved.get('password')
    return password if isinstance(password, str) and password else None


def password_exposed(instance):
    """True if other users of this computer can read the file of the password."""
    try:
        return os.name != 'nt' and bool(password_path(instance).stat().st_mode & 0o077)
    except (OSError, RuntimeError):
        return False


# --- the text ------------------------------------------------------------------------------------

def one_line(text, limit):
    text = ' '.join(''.join(c if c.isprintable() else ' ' for c in str(text or '')).split())
    return text if len(text) <= limit else text[:limit - 3] + '...'


def _message(settings, subject, lines, now):
    message = EmailMessage()
    message['Subject'] = subject
    message['From'] = settings['from']
    message['To'] = ', '.join(settings['to'])
    message['Date'] = format_datetime(datetime.fromtimestamp(now, timezone.utc))
    message['Message-ID'] = make_msgid(domain=settings['from'].rpartition('@')[2])  # not the name of this computer
    message['Auto-Submitted'] = 'auto-generated'
    message.set_content('\n'.join(lines) + '\n', cte='quoted-printable')
    return message


def compose(settings, project, status, items, now, tz=None):
    """One email about all the ``items`` (dictionaries made by ``EmailNotices.add``)."""
    project = one_line(project, 80)
    items = sorted(items, key=lambda i: (-LEVELS[EVENTS[i['event']][0]], i['first']))

    def subject_of(item):
        return f"Task {item['task']}: " if item.get('task') else ''
    level, phrase, _ = EVENTS[items[0]['event']]
    subject = f'[Orkestrator] {project}: {level}: {subject_of(items[0])}{phrase}'
    if len(items) > 1:
        subject += f' (and {len(items) - 1} more)'
    lines = [f'Project: {project}', f"Status: {PROJECT_STATUS.get(status, 'not known')}", '']
    for item in items[:MAX_LINES]:
        level, phrase, command = EVENTS[item['event']]
        name = f"Task {item['task']}" + (f" \"{item['title']}\"" if item.get('title') else '') + ': ' \
            if item.get('task') else ''
        about = [x for x in (item.get('agent') and f"AI {item['agent']}", item.get('question')) if x]
        lines.append(f"{level}  {name}{phrase}" + (f" ({', '.join(about)})" if about else ''))
        when = f"  When: {local_time(item['last'], tz)}"
        if item['count'] > 1:
            when += f" ({item['count']} times since {local_time(item['first'], tz)})"
        lines += [when, f'  What to do: {command}', '']
    if len(items) > MAX_LINES:
        lines += [f'And {len(items) - MAX_LINES} more. See them with: ork log', '']
    lines += ['Type the commands on the computer where Orkestrator works. If this is not your default project, add: '
              '--instance FOLDER', 'To change or stop these emails: ork email setup, or ork email off']
    return _message(settings, subject, lines, now)


def compose_test(settings, project, now):
    project = one_line(project, 80)
    return _message(settings, f'[Orkestrator] {project}: test email', [
        f'Project: {project}', 'This is a test: the notification emails of Orkestrator work.',
        f"You will receive the events of level {settings['level']}"
        + (' and the more serious ones.' if settings['level'] != 'ERROR' else ' only.')], now)


# --- sending -------------------------------------------------------------------------------------

# smtplib and ssl are loaded only here: a Python without ssl still runs everything else.

def tls_context():
    import ssl
    context = ssl.create_default_context()      # verifies the certificate and the name of the server
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _kind(stage, ex):
    import smtplib
    import ssl
    if isinstance(ex, ssl.SSLCertVerificationError):
        return 'certificate'
    if isinstance(ex, ssl.SSLError):
        return 'secure'
    if isinstance(ex, smtplib.SMTPRecipientsRefused):
        return 'recipients'
    if isinstance(ex, smtplib.SMTPSenderRefused):
        return 'sender'
    if isinstance(ex, (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError)):
        return 'network'
    if stage == 'login' and isinstance(ex, (smtplib.SMTPException, UnicodeError)):
        return 'login'
    if stage == 'secure' and isinstance(ex, smtplib.SMTPException):
        return 'secure'
    if isinstance(ex, smtplib.SMTPException):   # after the others: it is an OSError too
        return 'refused'
    return 'network' if isinstance(ex, (OSError, UnicodeError)) else 'unexpected'


def send(settings, password, message=None):
    """Send ``message``; without it only connect and sign in. How many recipients were refused, if not all.

    Nothing is ever sent, the password included, before the connection is protected. EmailProblem says only the
    kind of failure: it is raised outside the ``except``, so that it carries no original error."""
    if settings['user'] and not password:
        raise EmailProblem('password_missing')
    import smtplib
    client, stage, refused, kind = None, 'connect', {}, None
    options = {'timeout': SOCKET_SECONDS, 'local_hostname': OWN_NAME}
    try:
        context = tls_context()
        if settings['security'] == 'tls':
            client = smtplib.SMTP_SSL(settings['server'], settings['port'], context=context, **options)
        else:
            client = smtplib.SMTP(settings['server'], settings['port'], **options)
            stage = 'secure'
            client.starttls(context=context)
        if settings['user']:
            stage = 'login'
            client.login(settings['user'], password)
        stage = 'send'
        if message is not None:
            refused = client.send_message(message, settings['from'], settings['to'])
    except Exception as ex:
        kind = _kind(stage, ex)
    if client is not None:
        try:
            if kind is None:
                client.quit()
        except Exception:
            pass    # the email was already accepted
        client.close()
    if kind:
        raise EmailProblem(kind)
    return len(refused)


# --- the engine side -----------------------------------------------------------------------------

class EmailNotices:
    """Collects the events, joins the equal ones and sends them. No failure here ever reaches the engine.

    ``add`` can be called by any thread. ``flush`` and ``close`` only by the main one, which also writes in the log
    and decides; the sending itself is done by another thread, so that a slow server does not hold the work.

    Saved in state/email.json (never addresses or passwords): ``pending`` events not sent yet, ``sent`` time of the
    last email about each event, ``error`` shown by ``ork status``, ``failures`` in a row."""

    def __init__(self, service):
        self.service = service
        self.path = service.store.state_dir / STATE_FILE
        self.lock = threading.RLock()
        self.thread = None
        self.outcome = None         # (kind of problem or None, items) left by the thread
        self.next_try = 0.0
        self.used = None            # settings of the last look: a correction is tried at once
        self.state = self._read()

    def _read(self):
        empty = {'pending': {}, 'sent': {}, 'error': None, 'failures': 0}
        try:
            saved = read_json(self.path, {})
        except (OSError, ValueError, RecursionError):
            return empty
        if not isinstance(saved, dict):
            return empty

        def good(item):
            return (isinstance(item, dict) and str(item.get('event')) in EVENTS and type(item.get('count')) is int
                    and all(type(item.get(k)) in (int, float) for k in ('first', 'last')))
        pending, sent, error = saved.get('pending'), saved.get('sent'), saved.get('error')
        if isinstance(pending, dict):
            empty['pending'] = {k: v for k, v in pending.items() if good(v)}
        if isinstance(sent, dict):
            empty['sent'] = {k: v for k, v in sent.items() if type(v) in (int, float)}
        if isinstance(error, dict) and str(error.get('kind')) in PROBLEMS and type(error.get('since')) in (int, float):
            empty['error'] = error
            empty['failures'] = saved['failures'] if type(saved.get('failures')) is int else 1
        return empty

    def _save(self):
        try:
            write_json(self.path, self.state, attempts=1)
        except OSError:
            pass    # for example a full disk: what is in memory is still sent

    def settings(self):
        return settings_of(self.service.config.data)

    @property
    def problem(self):
        """One line about the emails that are not arriving, or None."""
        error = self.state['error']
        return f"emails not sent: {PROBLEMS[error['kind']][0]}. Check with: ork email test" if error else None

    # events
    def listen(self, record):
        """Listener of the log: only the kind of event and its names are used, never its text."""
        event, data = record.get('event'), record.get('data') or {}
        if event == 'status':
            event = 'disk_low' if data.get('disk') else None
        elif event == 'service_wait':
            event = 'quota' if data.get('status') == 'WAITING_QUOTA' else None
        elif event == 'approval' or (event == 'blocked' and data.get('approval')):
            event = 'approval' if event == 'blocked' else None      # "approval" in the log: already given
        if event in EVENTS:
            self.add(event, record.get('task'), record.get('agent'), data.get('question'),
                     approval=data.get('approval'), stage=data.get('stage'))

    def add(self, event, task=None, agent=None, question=None, **more):
        settings = self.settings()
        if (settings is None or LEVELS[EVENTS[event][0]] < LEVELS[settings['level']]
                or self.service._plock.fd is None):     # a look at the project, not the engine at work
            return
        from .eventlog import redact
        now = self.service.clock.now()
        title = (self.service.task(task) or {}).get('title') if task else None
        with self.lock:
            key = '|'.join([event, task or '', agent or ''])
            old = self.state['pending'].get(key)
            self.state['pending'][key] = {
                'event': event, 'task': task, 'title': one_line(redact(str(title or '')), 100), 'agent': agent,
                'question': question, **{k: v for k, v in more.items() if v},
                'count': old['count'] + 1 if old else 1, 'first': old['first'] if old else now, 'last': now}
            self._save()

    def _over(self, item):
        """A question or an approval that no longer waits: asking for it would be wrong."""
        if item.get('approval') and item.get('stage'):
            task = self.service.task(item['task'])
            return task is None or item['approval'] not in self.service.missing_approvals(task, item['stage'])
        return bool(item.get('question')) and item['question'] not in self.open_questions()

    def open_questions(self):
        return {q['id'] for q in self.service.questions.items('open')}

    # sending
    def flush(self):
        """Send what is due. Called at every turn of the engine; never raises."""
        try:
            self._flush()
        except Exception:
            self.thread = self.thread if self.thread and self.thread.is_alive() else None

    def _flush(self):
        if self.thread:
            if self.thread.is_alive():
                return
            self._finish()
        settings = self.settings()
        if settings is None:
            if self.state['pending'] or self.state['error']:
                with self.lock:
                    self.state.update(pending={}, sent={}, error=None, failures=0)
                    self._save()
            self.used = None
            return
        now = self.service.clock.now()
        self._look_for_corrections(settings)
        if not self.state['pending'] or now < self.next_try <= now + RETRY_SECONDS[-1]:
            return
        interval = settings['group_minutes'] * 60
        with self.lock:
            pending, sent = self.state['pending'], self.state['sent']
            before = len(pending)
            for key in [k for k, i in pending.items()
                        if LEVELS[EVENTS[i['event']][0]] < LEVELS[settings['level']] or self._over(i)]:
                del pending[key]
            # A time in the future means that the clock was put back.
            self.state['sent'] = sent = {k: t for k, t in sent.items() if 0 <= now - t < interval}
            due = {k: dict(i) for k, i in pending.items() if k not in sent}
            if len(pending) != before:
                self._save()
        if not due:
            return
        args = (settings, self.service.config.project_name, self.service.svc.get('status'), due, now)
        if self.service.inline:
            self._send(*args)
            self._finish()
        else:
            self.thread = threading.Thread(target=self._send, args=args, name='email', daemon=True)
            self.thread.start()

    def _look_for_corrections(self, settings):
        try:
            saved = password_path(self.service.instance).stat().st_mtime_ns
        except (OSError, RuntimeError):
            saved = None
        used = (settings, saved)
        if self.used is not None and used != self.used:
            self.next_try = 0.0
            if self.state['error']:
                with self.lock:
                    self.state.update(error=None, failures=0)
                    self._save()
        self.used = used

    def _send(self, settings, project, status, due, now):
        try:
            message = compose(settings, project, status, list(due.values()), now, self.service.log.activity_tz)
            password = load_password(self.service.instance, settings)
            kind = 'some_recipients' if send(settings, password, message) else None
        except EmailProblem as ex:
            kind = ex.kind
        except BaseException:
            kind = 'unexpected'
        self.outcome = (kind, due)

    def _finish(self):
        """Record how the last email ended. A series of failures is written in the log once."""
        self.thread = None
        outcome, self.outcome = self.outcome, None
        if outcome is None:
            return
        kind, due = outcome
        now = self.service.clock.now()
        with self.lock:
            earlier = self.state['error']
            if kind in (None, 'some_recipients'):
                for key, item in due.items():
                    self.state['sent'][key] = now
                    left = self.state['pending'].get(key)
                    if left and left['count'] > item['count']:      # it happened again meanwhile
                        left.update(count=left['count'] - item['count'], first=left['last'])
                    else:
                        self.state['pending'].pop(key, None)
                self.state['failures'], self.next_try = 0, 0.0
            else:
                self.next_try = now + RETRY_SECONDS[min(self.state['failures'], len(RETRY_SECONDS) - 1)]
                self.state['failures'] += 1
            self.state['error'] = {'kind': kind, 'since': earlier['since'] if earlier else now} if kind else None
            self._save()
        if kind and not earlier:
            text = f'Notification emails: {PROBLEMS[kind][0]}. The work goes on. Next: {PROBLEMS[kind][1]}'
            self.service.log.warn('EMAIL', text, event='email_failed', summary=text)
        elif earlier and not kind:
            self.service.log.info('EMAIL', 'Notification emails are sent again', event='email_restored')

    def close(self):
        """At the end of the engine: what is not sent yet stays saved for the next start."""
        try:
            if self.thread:
                self.thread.join(CLOSE_SECONDS)
                if not self.thread.is_alive():
                    self._finish()
        except Exception:
            pass
