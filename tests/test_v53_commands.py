"""V53: ork email, the wizard, the menu, ork status and ork doctor. Fake computer, fake local SMTP server."""
import json
import os
import unittest
from unittest.mock import patch

from test_v53_support import ME, PASSWORD, SHE, YOU, fake_smtp, files_with  # noqa: I001  (sets up the test environment first)
from test_v03_support import V03Case
from test_v04_menu import Keys
from test_v06_wizard import WizardCase
from orchestrator.core import email_notify as mail
from orchestrator.core.config import load_config
from orchestrator.ui import commands


def keep_keys_apart(case):
    folder = patch.dict(os.environ, {'ORCH_KEY_DIR': str(case.root / 'keys')})
    folder.start()
    case.addCleanup(folder.stop)


class EmailCommand(V03Case):
    def setUp(self):
        super().setUp()
        keep_keys_apart(self)
        self.smtp = fake_smtp(self)

    def settings(self):
        return json.loads((self.instance / 'project.json').read_text(encoding='utf-8')).get(
            'notifications', {}).get('email')

    def options(self, *more):
        return ('email', 'setup', '--to', f'{YOU}, {SHE}', '--from', ME, '--server',
                '127.0.0.1', '--port', str(self.smtp.port), *more)

    def configure(self, password=PASSWORD):
        self.assertEqual(self.ork(*self.options('--password-stdin'), stdin=Keys(password)), 0, self.text)

    def answers(self, *last, level='', password=PASSWORD):
        """Everything typed in the guided setup."""
        return Keys(YOU, ME, '127.0.0.1', '', str(self.smtp.port), '', password, level, *last)

    # setup
    def test_off_until_set(self):
        self.assertEqual(self.ork('email'), 0)
        self.assertIn('Notification emails: off', self.text)
        self.assertEqual(self.ork('email', 'test'), 2)
        self.assertEqual(self.ork('email', 'on'), 2)
        self.assertIn('ork email setup', self.text)
        self.assertEqual(self.ork('email', 'off'), 0)
        self.assertIsNone(self.settings())
        self.assertEqual(self.smtp.sessions, 0)

    def test_guided_setup_with_test_email(self):
        self.assertEqual(self.ork('email', 'setup', stdin=self.answers('', level='1')), 0, self.text)
        self.assertEqual(self.settings(), {
            'enabled': True, 'level': 'INFO', 'server': '127.0.0.1', 'port': self.smtp.port, 'security': 'starttls',
            'user': ME, 'from': ME, 'to': [YOU], 'group_minutes': 15})
        [message] = self.smtp.messages
        self.assertIn('test email', message['Subject'])
        self.assertIn('level INFO and the more serious ones', message.get_content())
        self.assertIn('The test email was sent', self.text)
        self.assertNotIn(PASSWORD, self.text)
        self.assertEqual(files_with(self.instance, PASSWORD), [])
        self.assertEqual(len(files_with(self.root, PASSWORD)), 1)       # only its own file

    def test_wrong_answers_are_asked_again(self):
        keys = Keys('nobody', YOU, '', 'smtp://x', '127.0.0.1', '', 'abc', '99999999999', str(self.smtp.port),
                    '', '', PASSWORD, '', 'n')
        self.assertEqual(self.ork('email', 'setup', stdin=keys), 0, self.text)
        self.assertEqual(self.settings()['from'], YOU)
        self.assertEqual(self.settings()['level'], 'WARN')
        self.assertEqual(self.smtp.sessions, 0)

    def test_again_with_enter_keeps_everything(self):
        self.configure()
        before = self.settings()
        self.assertEqual(self.ork('email', 'setup', stdin=Keys(*[''] * 9)), 0, self.text)
        self.assertEqual(self.settings(), before)
        self.assertEqual(self.smtp.logins, [(ME, PASSWORD)])

    def test_interrupted_setup_changes_nothing(self):
        before = (self.instance / 'project.json').read_bytes()
        self.assertEqual(self.ork('email', 'setup', stdin=Keys(YOU, '', '127.0.0.1')), 1)
        self.assertIn('Nothing was changed', self.text)
        self.assertEqual((self.instance / 'project.json').read_bytes(), before)
        self.assertFalse((self.root / 'keys').exists())

    def test_setup_with_options(self):
        self.configure()
        self.assertEqual(self.settings()['to'], [YOU, SHE])
        self.assertEqual(self.ork('email', 'setup', '--level', 'ERROR'), 0, self.text)
        self.assertEqual((self.settings()['level'], self.settings()['server']), ('ERROR', '127.0.0.1'))
        self.assertEqual(self.ork('email', 'test'), 0, self.text)
        self.assertEqual(self.smtp.verbs.count('RCPT'), 2)

    def test_options_that_cannot_work(self):
        self.assertEqual(self.ork('email', 'setup', '--to', YOU), 2)
        self.assertIn('server', self.text)
        self.assertEqual(self.ork(*self.options('--server', f'x:{PASSWORD}')), 2)
        self.assertNotIn(PASSWORD, self.text)
        self.assertEqual(self.ork('email', 'test', '--level', 'INFO'), 2)
        self.assertEqual(self.ork(*self.options('--password-stdin'), stdin=Keys()), 2)
        self.assertIsNone(self.settings())
        self.assertEqual(self.ork(*self.options()), 1)
        self.assertIn('The password is missing', self.text)

    def test_no_option_takes_the_password(self):
        self.assertEqual(self.ork('email', '--help'), 0)
        self.assertNotRegex(self.text, r'--password[ =]')

    def test_on_and_off_keep_the_settings(self):
        self.configure()
        self.assertEqual(self.ork('email', 'off'), 0)
        self.assertIsNone(mail.settings_of(load_config(self.instance).data))
        self.assertEqual(self.ork('email', 'on'), 0, self.text)
        self.assertEqual(self.settings()['server'], '127.0.0.1')

    def test_show_never_shows_the_password(self):
        self.configure()
        self.assertEqual(self.ork('email'), 0)
        self.assertIn('Password: set (never shown)', self.text)
        self.assertNotIn(PASSWORD, self.text)

    def test_password_from_the_environment(self):
        self.env[mail.PASSWORD_ENV] = PASSWORD
        keys = Keys(YOU, ME, '127.0.0.1', '', str(self.smtp.port), '', '', '')
        self.assertEqual(self.ork('email', 'setup', stdin=keys), 0, self.text)
        self.assertEqual(len(self.smtp.messages), 1)
        self.assertEqual(files_with(self.root, PASSWORD), [])

    def test_a_typed_password_is_hidden(self):
        class Terminal(Keys):
            def isatty(self):
                return True
        keys = Terminal()
        with patch.object(commands.sys, 'stdin', keys), patch.object(commands.getpass, 'getpass',
                                                                     return_value=PASSWORD) as hidden:
            self.assertEqual(self.system(stdin=keys).read_password('Password: '), PASSWORD)
        hidden.assert_called_once_with('Password: ')
        self.assertEqual(self.text, '')

    # test email
    def test_failed_test_email_says_why(self):
        self.configure('wrong-password')
        self.assertEqual(self.ork('email', 'test'), 1)
        self.assertIn('did not accept the user name or the password', self.text)
        self.assertNotIn('wrong-password', self.text)

    # status and doctor
    def test_status_tells_that_emails_do_not_arrive(self):
        self.configure()
        self.write_state('email.json', {'pending': {}, 'sent': {}, 'failures': 2, 'error': {'kind': 'login', 'since': 1}})
        self.assertEqual(self.ork('status'), 0)
        self.assertIn('Emails: not arriving, the server did not accept', self.text)
        self.assertLessEqual(len(self.out.getvalue().splitlines()), commands.STATUS_LINES)
        self.assertEqual(self.ork('email', 'test'), 0)      # it works again: the old problem is over
        self.ork('status')
        self.assertNotIn('Emails:', self.text)

    def test_doctor_signs_in_and_sends_nothing(self):
        self.ork('doctor')
        self.assertNotIn('email', self.text.lower())
        self.configure()
        self.ork('doctor')
        self.assertIn('Notification emails: the server 127.0.0.1 accepts the settings', self.text)
        self.assertEqual(len(self.smtp.logins), 1)
        self.assertEqual(self.smtp.messages, [])
        self.configure('wrong-password')
        self.assertEqual(self.ork('doctor'), 1)
        self.assertIn('The notification emails do not work', self.text)
        self.assertNotIn('wrong-password', self.text)

    def test_doctor_finds_a_password_in_the_project(self):
        self.configure()
        path = self.instance / 'project.json'
        data = json.loads(path.read_text(encoding='utf-8'))
        data['notifications']['email']['password'] = PASSWORD
        path.write_text(json.dumps(data), encoding='utf-8')
        self.assertEqual(self.ork('doctor'), 1)
        self.assertIn('is written in the project settings', self.text)
        self.assertNotIn(PASSWORD, self.text)

    # menu
    def test_from_the_menu(self):
        keys = self.answers('n')
        keys.items = ['7', '3', *keys.items, '0']
        self.assertEqual(self.ork('menu', stdin=keys), 0)
        self.assertIn('Notification emails: off', self.text)
        self.assertEqual(self.settings()['to'], [YOU], self.text)


class WizardEmails(WizardCase):
    BASE = ('My app', '2', '', 'y', '', '', '', '', '', 'y')     # everything up to "Create the project?"

    def setUp(self):
        super().setUp()
        keep_keys_apart(self)
        self.smtp = fake_smtp(self)

    def answers(self, *last):
        """No first task, then yes to the emails."""
        return Keys(*self.BASE, 'n', 'y', YOU, ME, '127.0.0.1', '', str(self.smtp.port), '', PASSWORD, *last)

    def test_offered_when_the_project_exists(self):
        self.assertEqual(self.orch_default('new-project', stdin=self.answers('', '')), 0, self.text)
        instance = self.engine_instances / 'my-app'
        settings = mail.settings_of(load_config(instance).data)
        self.assertEqual((settings['to'], settings['level']), ([YOU], 'WARN'))
        self.assertEqual(mail.load_password(instance, settings, {}), PASSWORD)
        self.assertEqual(len(self.smtp.messages), 1)
        self.assertEqual(files_with(instance, PASSWORD), [])
        self.assertNotIn(PASSWORD, self.text)

    def test_interrupted_answers_leave_a_good_project(self):
        self.assertEqual(self.orch_default('new-project', stdin=self.answers()), 0, self.text)
        self.assertIn('Your project is ready', self.text)
        self.assertNotIn('notifications', self.project().raw)
        self.assertEqual(files_with(self.root, PASSWORD), [])
        self.assertEqual(self.smtp.sessions, 0)

    def test_off_unless_the_person_says_yes(self):
        for last in (('n', ''), ('n', 'n'), ('n',)):
            with self.subTest(last=last):
                name = f'App {len(last)}{last[-1]}'
                self.assertEqual(self.orch_default('new-project', stdin=Keys(name, *self.BASE[1:], *last)), 0, self.text)
                self.assertIn('Do you want to receive an email', self.text)
                self.assertEqual(files_with(self.engine_instances, 'notifications'), [])

    def test_a_script_is_never_asked(self):
        self.assertEqual(self.new('--name', 'My app', '--storage', 'local', '--yes'), 0, self.text)
        self.assertNotIn('receive an email', self.text)


if __name__ == '__main__':
    unittest.main()
