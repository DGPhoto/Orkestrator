"""``ork email`` and the same questions in the project wizard and in the menu (V53).

The settings go in project.json, group ``notifications.email``. The password never does: it is typed without being
shown (or read with ``--password-stdin``) and saved outside the project, see ``core/email_notify.py``. It is never an
option of the command, because the options stay in the history of the terminal.
"""
import json

from ..core import email_notify as mail
from ..core.config import STRUCTURE_ERRORS, ConfigError, load_config
from ..core.util import write_json
from .commands import (Stop, computer_reason, engine_state, find_instance, project_name, settings_problem, _read)

ACTIONS = ('show', 'setup', 'test', 'on', 'off')
LEVEL_CHOICES = (
    ('INFO', 'INFO: everything, also each finished task'),
    ('WARN', 'WARN: when your answer is needed or work is held, and problems'),
    ('ERROR', 'ERROR: only serious problems. You get no email when your answer is needed'),
)
SECURITY_CHOICES = (
    ('starttls', 'STARTTLS, usually port 587 (the most common)'),
    ('tls', 'TLS from the beginning, usually port 465'),
)
APP_PASSWORD = 'Many mail services do not accept your usual password here: create an "app password" in their settings.'
OFF = 'Notification emails: off. Turn them on with: ork email setup'


def add_options(sp):
    sp.add_argument('action', nargs='?', choices=ACTIONS, default='show',
                    help='show: the present settings (also without a word); setup: set them, step by step or with the '
                         'options below; test: send a test email; on, off: turn the emails on or off')
    sp.add_argument('--to', metavar='ADDRESSES', help='setup: who receives the emails, separated by commas')
    sp.add_argument('--from', dest='sender', metavar='ADDRESS', help='setup: address that sends the emails')
    sp.add_argument('--server', metavar='NAME', help='setup: outgoing (SMTP) server of that address')
    sp.add_argument('--port', type=int, metavar='N', help='setup: port of the server (without it: 587, or 465 with tls)')
    sp.add_argument('--security', choices=tuple(mail.PORTS), help='setup: how the connection is protected')
    sp.add_argument('--user', metavar='NAME', help='setup: user name for the server ("" if it needs no sign-in)')
    sp.add_argument('--level', choices=tuple(mail.LEVELS), help='setup: events of this level and more serious ones')
    sp.add_argument('--group-minutes', type=float, metavar='N',
                    help='setup: an equal event is not sent again before this time (without it: 15)')
    sp.add_argument('--password-stdin', action='store_true',
                    help='setup: read the password from the input, one line (never write it as an option)')


# --- project.json ---------------------------------------------------------------------------------

def current(data):
    """The email settings written in the project, complete, also if the emails are off."""
    return mail.settings_of(data, even_off=True) or dict(mail.DEFAULTS)


def stored(settings):
    """What is written in project.json: a port that follows from the protection is left out."""
    out = dict(settings)
    if out['port'] in (None, mail.PORTS[out['security']]):
        del out['port']
    return out


def checked(settings):
    """Stop, naming the settings and not their values, if they cannot be used."""
    wrong = mail.problems(settings)
    if wrong:
        raise Stop('These email settings are not usable: ' + '; '.join(x.partition('email.')[2] for x in wrong)
                   + '. Nothing was changed.', 2)
    return settings


def save(instance, settings):
    path = instance / 'project.json'
    try:
        raw = json.loads(path.read_bytes().decode('utf-8-sig'))
        group = raw.setdefault('notifications', {})
        group['email'] = stored(settings)
        load_config(instance, json.dumps(raw).encode('utf-8'))      # the new file must stay valid
        write_json(path, raw)
    except OSError as ex:
        raise Stop(f'The settings could not be saved in {path}: {computer_reason(ex)}.', 1) from ex
    except (ConfigError, *STRUCTURE_ERRORS) as ex:
        raise Stop(f'{settings_problem(ex)} Check your computer with: ork doctor') from ex


def note(ctx, instance, settings):
    """In the history (V10): never the addresses, the server or the user."""
    from . import sessions
    sessions.note(ctx, instance, 'settings', changes={
        'notification emails': f"on, {settings['level']}" if settings['enabled'] else 'off'})


def save_password(instance, settings, password):
    try:
        mail.save_password(instance, settings, password)
    except (OSError, RuntimeError) as ex:
        why = computer_reason(ex) if isinstance(ex, OSError) else 'your personal folder was not found'
        raise Stop(f'The password could not be saved: {why}.', 1) from None


# --- questions ------------------------------------------------------------------------------------

def ask(io, now, saved_password=False):
    """(settings, new password or None). ``io``: menu.Menu; ``now``: complete settings. EOFError if nobody answers."""
    def text(prompt, default, good, error):
        while True:
            answer = io.read(prompt + (f' [{default}]' if default else '') + ': ') or default
            if good(answer):
                return answer
            io.say(error, 'ERROR')

    def addresses(answer):
        return [x.strip() for x in answer.split(',') if x.strip()]
    out = {**now, 'enabled': True}
    io.say('Orkestrator can send you an email when something happens. It sends only the name of the task, what '
           'happened and the command to type: never code or logs.')
    out['to'] = addresses(text('Who receives the emails? (more than one address: separate them with commas)',
                               ', '.join(now['to']), lambda x: addresses(x) and all(map(mail.valid_address, addresses(x))),
                               'Type a complete email address: a name, the sign @ and the name of the service'))
    out['from'] = text('Address that sends the emails (it can be the same)', now['from'] or out['to'][0],
                       mail.valid_address, 'Type one complete email address: a name, the sign @ and the name of the service')
    same = out['from'] == now['from']
    io.say('The next answers are in the help pages of your mail service, under "SMTP" or "outgoing mail".')
    out['server'] = text('Outgoing (SMTP) server', (same and now['server']) or 'smtp.' + out['from'].rpartition('@')[2],
                         mail.valid_server, 'Type only the name of the server, for example smtp.example.com')
    out['security'] = io.ask_choice('How is the connection protected?', SECURITY_CHOICES, now['security'])
    port = now['port'] if now['port'] and out['security'] == now['security'] else mail.PORTS[out['security']]
    out['port'] = int(text('Port', str(port), lambda x: x.isascii() and x.isdigit() and 1 <= int(x[:9]) <= 65535,
                           'Type a number from 1 to 65535'))
    user = text('User name for that server (type none if it needs no sign-in)',
                (now['user'] or 'none') if same and now['server'] else out['from'],
                lambda x: x and x.isprintable() and len(x) <= 254, 'Type the user name in one line')
    out['user'] = '' if user.lower() == 'none' else user
    password = None
    if out['user'] and io.ctx.env.get(mail.PASSWORD_ENV):
        io.say(f'The password is the one in the environment variable {mail.PASSWORD_ENV}. It is not saved.')
    elif out['user']:
        io.say(APP_PASSWORD)
        keep = saved_password and (out['server'], out['user']) == (now['server'], now['user'])
        while not password:
            password = io.ctx.read_password('Password (it is not shown while you type'
                                            + ('; Enter keeps the present one' if keep else '') + '): ')
            if keep and not password:
                break
            if not password:
                io.say('Type the password, or press Ctrl+C to stop.', 'ERROR')
    out['level'] = io.ask_choice('Which events do you want to receive?', LEVEL_CHOICES, now['level'])
    return out, password


def describe(settings):
    """Lines that show the settings, without the password."""
    if not settings['enabled']:
        return [OFF]
    label = dict(LEVEL_CHOICES)[settings['level']]
    return [f"Notification emails: on, to {', '.join(settings['to'])}",
            f'  Events: {label}. An equal event is sent again only after {settings["group_minutes"]:g} minutes.',
            f"  From {settings['from']} through {settings['server']}, port {settings['port']} "
            f"({settings['security'].upper()})" + (f", user {settings['user']}" if settings['user'] else ', no sign-in')]


def try_email(ctx, instance, settings, name, password=None):
    """Send the test email. True if it was accepted. ``password``: just typed, otherwise the saved one."""
    ctx.write(f"Sending a test email to {', '.join(settings['to'])}...")
    try:
        password = password or mail.load_password(instance, settings, ctx.env)
        refused = mail.send(settings, password, mail.compose_test(settings, name, ctx.now()))
    except mail.EmailProblem as ex:
        what, command = mail.PROBLEMS[ex.kind]
        ctx.write(f'The test email was not sent: {what}. Next: {command}', 'ERROR')
        return False
    if refused:
        ctx.write(f'The test email was sent, but {mail.PROBLEMS["some_recipients"][0]}. Correct them with: '
                  'ork email setup', 'WARN')
        return False
    ctx.write('The test email was sent. If it does not arrive in a few minutes, look in the spam folder.', 'OK')
    return True


# --- the command ----------------------------------------------------------------------------------

def from_options(a, ctx, now):
    """(settings, new password or None) from the options of the command."""
    given = {'to': None if a.to is None else [x.strip() for x in a.to.split(',') if x.strip()], 'from': a.sender,
             'server': a.server, 'security': a.security, 'port': a.port, 'user': a.user, 'level': a.level,
             'group_minutes': a.group_minutes}
    out = {**now, 'enabled': True, **{k: v for k, v in given.items() if v is not None}}
    if a.port is None and out['security'] != now['security']:
        out['port'] = None
    if a.user is None and not now['user'] and a.sender:
        out['user'] = a.sender
    password = None
    if a.password_stdin:
        password = (ctx.stdin.readline() if ctx.stdin is not None else '').rstrip('\r\n')
        if not password:
            raise Stop('No password was given on the input. Nothing was changed.', 2)
    out['port'] = mail.PORTS[out['security']] if out['port'] is None else out['port']
    return checked(out), password


def setup(ctx, instance, now, answers, offer_test=None):
    """Save the answers; then, if a person is typing (``offer_test``: menu.Menu), offer the test email."""
    settings, password = answers
    if password:        # first: the settings never point to a password that is not there
        save_password(instance, settings, password)
    save(instance, settings)
    note(ctx, instance, settings)
    ctx.write('Saved.' + (' Orkestrator uses the new settings as soon as the steps running now end.'
                          if engine_state(instance, ctx) != 'stopped' else ''), 'OK')
    for line in describe(settings):
        ctx.write(line)
    if settings['user'] and not mail.load_password(instance, settings, ctx.env):
        ctx.write('The password is missing: no email can be sent yet. Set it with: ork email setup', 'WARN')
        return 1
    if offer_test is None:
        ctx.write('Try it with: ork email test')
        return 0
    if offer_test.confirm('Send a test email now?', default=True):
        return 0 if test(ctx, instance, settings) else 1
    return 0


def test(ctx, instance, settings):
    if not try_email(ctx, instance, settings, project_name(instance)):
        return False
    path = instance / 'state' / mail.STATE_FILE
    state = _read(path, {})
    if state.get('error') and engine_state(instance, ctx) == 'stopped':     # a running engine notices by itself
        try:
            write_json(path, {**state, 'error': None, 'failures': 0})
        except OSError:
            pass
    return True


def ask_and_save(ctx, instance, data, io):
    now = current(data)
    try:
        saved = bool(now['server'] and mail.load_password(instance, now, {}))
        answers = ask(io, now, saved)
    except EOFError:
        raise Stop('No more answers were given. Nothing was changed.', 1) from None
    try:
        return setup(ctx, instance, now, answers, io)
    except EOFError:    # at the offer of the test email: everything is saved
        return 0


def cmd_email(a, ctx):
    from .menu import Menu
    instance = find_instance(a, ctx)
    options = any(x is not None for x in (a.to, a.sender, a.server, a.port, a.security, a.user, a.level,
                                          a.group_minutes)) or a.password_stdin
    if options and a.action != 'setup':
        raise Stop('To change the email settings, type: ork email setup, followed by the options.')
    try:
        data = load_config(instance).data
    except (ConfigError, OSError, *STRUCTURE_ERRORS) as ex:
        raise Stop(f'{settings_problem(ex)} Check your computer with: ork doctor') from ex
    now = current(data)
    if a.action == 'setup':
        if options:
            return setup(ctx, instance, now, from_options(a, ctx, now))
        return ask_and_save(ctx, instance, data, Menu(a, ctx))
    if a.action == 'show':
        for line in describe(now):
            ctx.write(line)
        if now['enabled']:
            missing = now['user'] and not mail.load_password(instance, now, ctx.env)
            ctx.write('  Password: ' + ('missing. Set it with: ork email setup' if missing else 'set (never shown)'
                                        if now['user'] else 'not needed'), 'WARN' if missing else None)
            problem = status_line(instance, data)
            if problem:
                ctx.write(problem, 'WARN')
        return 0
    if a.action == 'off':
        if now['enabled']:
            save(instance, {**now, 'enabled': False})
            note(ctx, instance, {**now, 'enabled': False})
        ctx.write('Notification emails are off. The other settings are kept: ork email on', 'OK')
        return 0
    if a.action == 'on':
        if mail.problems({**now, 'enabled': True}):
            raise Stop('The emails are not set yet. Set them with: ork email setup')
        return setup(ctx, instance, now, ({**now, 'enabled': True}, None))
    if not now['enabled']:
        raise Stop(OFF)
    return 0 if test(ctx, instance, now) else 1


# --- status and doctor ----------------------------------------------------------------------------

def status_line(instance, data):
    """The line of ``ork status`` when the emails do not arrive, or None."""
    error = _read(instance / 'state' / mail.STATE_FILE, {}).get('error')
    if mail.settings_of(data) is None or not isinstance(error, dict) or str(error.get('kind')) not in mail.PROBLEMS:
        return None
    what, command = mail.PROBLEMS[error['kind']]
    return f'Emails: not arriving, {what}. The work goes on. Next: {command}'


def checks(ctx, instance, data):
    """Yield (level, message, fix) for ``ork doctor``. It connects and signs in, but sends no email."""
    settings = mail.settings_of(data)
    if settings is None:
        return
    if mail.password_exposed(instance):
        path = mail.password_path(instance)
        yield 'WARN', 'Other users of this computer can read the file with the email password.', \
            f'Type: chmod 600 "{path}"'
    try:
        mail.send(settings, mail.load_password(instance, settings, ctx.env))
    except mail.EmailProblem as ex:
        what, command = mail.PROBLEMS[ex.kind]
        yield 'ERROR' if ex.kind != 'network' else 'WARN', f'The notification emails do not work: {what}.', \
            f'Type: {command}'
    else:
        yield 'OK', f"Notification emails: the server {settings['server']} accepts the settings. Try it with: " \
            'ork email test', None
