"""V53: notifications by email, engine side. The SMTP server is fake and local, the clock is simulated."""
import json
import os
import ssl
import sys
import threading
import unittest
from unittest.mock import patch

from helpers import Env, agent  # noqa: I001  (sets up the test environment first)
from test_v53_support import ME, PASSWORD, SHE, YOU, fake_smtp, files_with
from orchestrator.core import email_notify as mail
from orchestrator.core.config import ConfigError, load_config
from orchestrator.core.service import Service
from orchestrator.core.util import read_json, write_json

STOP = {'code': [{'status': 'STOP', 'text': 'def secret_code(): pass  # AGENT-WORDS',
                  'write': {'src/a.txt': 'A'}}], 'review': [{'verdict': 'APPROVED'}]}


class MailCase(Env):
    def setUp(self):
        super().setUp()
        self.smtp = fake_smtp(self)

    def configure(self, password=PASSWORD, **over):
        settings = self.smtp.settings(**over)
        write_json(self.instance / 'project.json', self.project(notifications={'email': settings}))
        if password:
            mail.save_password(self.instance, settings, password)
        return settings

    def engine(self, **over):
        self.configure(**over)
        return self.service()

    def state(self):
        return read_json(self.instance / 'state' / 'email.json', {})

    def logged(self, svc, event):
        path = self.instance / 'logs' / 'events.jsonl'
        return [r for r in map(json.loads, path.read_text(encoding='utf-8').splitlines()) if r['event'] == event]


class Settings(MailCase):
    def test_off_by_default(self):
        self.assertIsNone(mail.settings_of(load_config(self.instance).data))
        svc = self.service()
        self.run_ticks(svc)
        self.assertEqual(self.tstate(svc, 'T1')['status'], 'DONE')
        self.assertEqual(self.smtp.sessions, 0)
        self.assertFalse((self.instance / 'state' / 'email.json').exists())

    def test_a_password_in_the_project_is_refused_and_never_repeated(self):
        for enabled in (True, False):
            self.configure(password=None, enabled=enabled)
            data = read_json(self.instance / 'project.json')
            data['notifications']['email']['password'] = PASSWORD
            write_json(self.instance / 'project.json', data)
            with self.assertRaises(ConfigError) as caught:
                load_config(self.instance)
            self.assertIn('notifications.email.password', caught.exception.fields)
            self.assertNotIn(PASSWORD, str(caught.exception))

    def test_wrong_values_are_named_not_shown(self):
        wrong = {'level': 'LOUD', 'server': '@'.join((f'smtp://me:{PASSWORD}', 'host')), 'port': 0, 'security': 'none',
                 'from': f'{ME}\nBcc: {YOU}', 'to': YOU, 'group_minutes': 0, 'enabled': 1, 'user': 'a\nb'}
        for key, value in wrong.items():
            with self.subTest(key=key):
                found = mail.problems(self.smtp.settings(**{key: value}))
                self.assertTrue(any(x.startswith(f'notifications.email.{key}: ') for x in found), found)
                self.assertNotIn(PASSWORD, str(found))
        self.assertEqual(mail.problems(self.smtp.settings()), [])
        self.assertEqual(len(mail.problems({'enabled': True})), 3)
        self.assertEqual(mail.problems({'enabled': False}), [])

    def test_an_unprotected_connection_cannot_be_chosen(self):
        self.assertEqual(set(mail.PORTS), {'starttls', 'tls'})

    def test_the_real_protection_verifies_the_server(self):
        patch.stopall()
        context = mail.tls_context()
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)


class Password(MailCase):
    def test_saved_outside_the_project_for_one_server_and_user(self):
        settings = self.configure()
        path = mail.password_path(self.instance)
        self.assertFalse(path.is_relative_to(self.instance))
        self.assertEqual(mail.load_password(self.instance, settings, {}), PASSWORD)
        for other in ({'server': 'smtp.example.org'}, {'user': 'other'}):
            self.assertIsNone(mail.load_password(self.instance, {**settings, **other}, {}))
        self.assertEqual(mail.load_password(self.instance, settings, {mail.PASSWORD_ENV: 'other'}), 'other')
        self.assertEqual([p.name for p in path.parent.glob('*.tmp')], [])

    @unittest.skipIf(os.name == 'nt', 'file modes; on Windows the personal folder is private')
    def test_only_the_owner_can_read_it(self):
        self.configure()
        path = mail.password_path(self.instance)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertFalse(mail.password_exposed(self.instance))
        path.chmod(0o644)
        self.assertTrue(mail.password_exposed(self.instance))
        self.configure()        # saved again: closed again
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_the_variable_never_reaches_the_programs_started(self):
        from orchestrator.core.procs import build_env
        with patch.dict(os.environ, {mail.PASSWORD_ENV: PASSWORD}):
            self.assertNotIn(PASSWORD, build_env({}, 'alpha').values())
            self.assertNotIn(PASSWORD, build_env({}).values())

    def test_never_in_a_file_of_the_project_after_good_and_bad_emails(self):
        for password in (PASSWORD, 'Wrong-Pass-123', 'pàssword-ünicode'):
            with self.subTest(password=password):
                self.configure(password=password, level='INFO')
                svc = Service(self.instance, clock=self.clock, inline=True, echo=False)
                svc.start('op')
                try:
                    self.run_ticks(svc, 4)
                    svc.enter_safe_mode('test')
                    self.run_ticks(svc, 2, advance=4000)
                finally:
                    svc.shutdown()
                self.assertGreater(self.smtp.sessions, 0)
                self.assertEqual(files_with(self.instance, password), [])
        self.assertTrue(self.smtp.messages)

    def test_no_address_in_the_log(self):
        self.engine()
        self.assertEqual(files_with(self.instance / 'logs', 'example.com'), [])


class Sending(MailCase):
    def message(self, settings):
        return mail.compose_test(settings, 'Demo', self.clock.now())

    def send(self, settings, password=PASSWORD):
        return mail.send(settings, password, self.message(settings))

    def problem(self, settings, password=PASSWORD):
        with self.assertRaises(mail.EmailProblem) as caught:
            self.send(settings, password)
        ex = caught.exception
        self.assertIsNone(ex.__cause__)
        self.assertIsNone(ex.__context__)       # the original error could contain the password
        return ex.kind

    def test_starttls_before_the_password(self):
        self.assertEqual(self.send(self.smtp.settings()), 0)
        self.assertLess(self.smtp.verbs.index('STARTTLS'), self.smtp.verbs.index('AUTH'))
        self.assertFalse(self.smtp.unprotected)
        self.assertEqual(self.context.names, ['127.0.0.1'])
        self.assertEqual(self.smtp.logins, [(ME, PASSWORD)])
        self.assertEqual(self.smtp.hello[0].split(' ')[1], '[127.0.0.1]')    # not the name of this computer
        self.assertEqual(self.smtp.messages[0]['To'], YOU)

    def test_without_starttls_nothing_is_said(self):
        self.smtp.offer_starttls = False
        self.assertEqual(self.problem(self.smtp.settings()), 'secure')
        self.assertEqual((self.smtp.logins, self.smtp.messages), ([], []))

    def test_tls_from_the_beginning(self):
        smtp = fake_smtp(self, starttls=False)
        self.assertEqual(self.send(smtp.settings()), 0)
        self.assertEqual(self.context.names, ['127.0.0.1'])
        self.assertNotIn('STARTTLS', smtp.verbs)
        self.assertEqual(len(smtp.messages), 1)

    def test_server_without_sign_in(self):
        self.assertEqual(self.send(self.smtp.settings(user=''), None), 0)
        self.assertEqual(self.smtp.logins, [])

    def test_kinds_of_problem(self):
        settings = self.smtp.settings()
        self.assertEqual(self.problem(settings, 'wrong-password'), 'login')
        self.assertEqual(self.problem(settings, 'pàssword'), 'login')
        sessions = self.smtp.sessions
        self.assertEqual(self.problem(settings, None), 'password_missing')
        self.assertEqual(self.smtp.sessions, sessions)
        self.smtp.refuse = ('you@',)
        self.assertEqual(self.problem(settings), 'recipients')
        self.assertEqual(self.send({**settings, 'to': [YOU, SHE]}), 1)
        self.smtp.refuse, self.smtp.refuse_data = (), True
        self.assertEqual(self.problem(settings), 'refused')
        with patch('smtplib.SMTP', side_effect=ConnectionRefusedError):
            self.assertEqual(self.problem(settings), 'network')
        with patch('smtplib.SMTP', side_effect=ssl.SSLCertVerificationError('x')):
            self.assertEqual(self.problem(settings), 'certificate')

    def test_a_strange_goodbye_is_not_a_failure(self):
        self.smtp.bad_quit = True       # otherwise the same email would be sent again and again
        self.assertEqual(self.send(self.smtp.settings()), 0)


class Levels(MailCase):
    def test_each_level_receives_itself_and_the_more_serious_ones(self):
        expected = {'INFO': ['integrated', 'budget_reached', 'safe_mode'], 'WARN': ['budget_reached', 'safe_mode'],
                    'ERROR': ['safe_mode']}
        for level, events in expected.items():
            with self.subTest(level=level):
                svc = self.engine(level=level)
                svc.log.info('X', 'x', event='integrated', task='T1')
                svc.log.info('X', 'x', event='budget_reached')
                svc.log.info('X', 'x', event='safe_mode')
                svc.log.info('X', 'x', event='validation_ok', task='T1')
                self.assertEqual([i['event'] for i in svc.mail.state['pending'].values()], events)
                svc.mail.flush()
                for event, (_, phrase, _) in mail.EVENTS.items():
                    self.assertEqual(phrase in self.smtp.text(), event in events, event)
                (self.instance / 'state' / 'email.json').unlink()
                svc.release()

    def test_finished_work_with_info(self):
        svc = self.engine(level='INFO')
        self.run_ticks(svc)
        text = '\n'.join(m.get_content() for m in self.smtp.messages)
        self.assertIn('INFO  Task T1 "Task T1": Finished and merged.', text)
        self.assertIn('All the planned work is complete.', text)
        self.assertFalse(self.smtp.unprotected)

    def test_a_long_wait_and_a_usage_limit(self):
        svc = self.engine()
        svc.log.info('X', 'x', agent='alpha', event='service_wait', status='WAITING_RATE_LIMIT')
        self.assertEqual(svc.mail.state['pending'], {})
        svc.log.info('X', 'x', agent='alpha', event='service_wait', status='WAITING_QUOTA')
        svc.log.warn('X', 'x', event='status', status='PAUSED', disk='full')
        self.assertEqual([i['event'] for i in svc.mail.state['pending'].values()], ['quota', 'disk_low'])


class Text(MailCase):
    def test_a_question_says_what_to_do_and_nothing_of_the_ai(self):
        self.set_scenario(STOP)
        svc = self.engine()
        self.run_ticks(svc, 4)
        [question] = svc.questions.items('open')
        self.assertIn('AGENT-WORDS', json.dumps(question))      # the question really contains it
        [message] = self.smtp.messages
        text = message.get_content()
        self.assertIn('Project: Demo generica', text)
        self.assertIn('Status: waiting for you', text)
        self.assertIn(f'WARN  Task T1 "Task T1": Work is on hold: your answer is needed. ({question["id"]})', text)
        self.assertIn('What to do: ork questions', text)
        for word in ('AGENT-WORDS', 'secret_code', 'src/a.txt', str(self.root)):
            self.assertNotIn(word, message.as_string())
        self.assertEqual(message['Subject'], '[Orkestrator] Demo generica: WARN: Task T1: Work is on hold: your '
                                             'answer is needed.')

    def test_texts_of_the_log_never_get_in(self):
        svc = self.engine()
        svc.log.error('TASK', 'diff --git a/x TRACE', task='T1', event='step_error', detail='Traceback RAW-LOG')
        svc.log.error('AI', 'token=abcdef123456', agent='alpha', event='service_requires_human')
        svc.mail.flush()
        for word in ('diff', 'TRACE', 'RAW-LOG', 'abcdef123456'):
            self.assertNotIn(word, self.smtp.messages[0].as_string())
        self.assertIn('(AI alpha)', self.smtp.text())
        self.assertIn('(and 1 more)', self.smtp.subjects[0])

    def test_names_cannot_add_lines_or_secrets(self):
        plan = self.plan()
        plan['tasks'][0]['title'] = f'Login\r\nBcc: {SHE}\npassword=hunter2hunter2'
        write_json(self.instance / 'plan.json', plan)
        self.configure()
        data = read_json(self.instance / 'project.json')
        data['project']['name'] = f'Caffè\nBcc: {SHE}'
        write_json(self.instance / 'project.json', data)
        svc = self.service()
        svc.log.error('X', 'x', task='T1', event='step_error')
        svc.mail.flush()
        [message] = self.smtp.messages
        self.assertIsNone(message['Bcc'])
        self.assertIn('Caffè', message['Subject'])
        self.assertNotIn('hunter2', message.get_content())
        self.assertEqual(self.smtp.verbs.count('RCPT'), 1)

    def test_an_approval_is_asked_only_while_it_waits(self):
        plan = self.plan()
        plan['tasks'][0]['approval_required'] = [{'id': 'go', 'role': 'operator', 'stage': 'start'}]
        write_json(self.instance / 'plan.json', plan)
        svc = self.engine()
        svc.tick()
        self.assertIn('Your approval is needed.', self.smtp.text())
        svc.mail.state['sent'].clear()
        svc.log.warn('X', 'x', task='T1', event='blocked', approval='go', stage='start')
        with patch.object(svc, 'missing_approvals', return_value=[]):      # given meanwhile
            svc.mail.flush()
        self.assertEqual(len(self.smtp.messages), 1)
        self.assertEqual(svc.mail.state['pending'], {})


class Grouping(MailCase):
    def event(self, svc, task='T1'):
        svc.log.error('X', 'x', task=task, event='step_error')
        svc.mail.flush()

    def test_equal_events_give_one_email_then_a_summary(self):
        svc = self.engine(group_minutes=10)
        for _ in range(5):
            self.event(svc)
            self.clock.advance(60)
        self.assertEqual(len(self.smtp.messages), 1)
        self.assertNotIn('times since', self.smtp.text())
        self.clock.advance(299)
        svc.mail.flush()
        self.assertEqual(len(self.smtp.messages), 1)
        self.clock.advance(1)
        svc.mail.flush()
        self.assertEqual(len(self.smtp.messages), 2)
        self.assertIn('(4 times since ', self.smtp.text())
        self.clock.advance(6000)
        svc.mail.flush()
        self.assertEqual(len(self.smtp.messages), 2)

    def test_another_task_is_another_event(self):
        svc = self.engine()
        self.event(svc)
        self.event(svc, 'T2')
        self.assertEqual(len(self.smtp.messages), 2)

    def test_events_of_the_same_turn_share_an_email(self):
        svc = self.engine()
        for n in range(60):
            svc.log.error('X', 'x', task=f'T{n}', event='step_error')
        svc.mail.flush()
        self.assertEqual(len(self.smtp.messages), 1)
        self.assertIn('And 20 more.', self.smtp.text())

    def test_the_interval_survives_a_restart(self):
        svc = self.engine()
        self.event(svc)
        self.event(svc)
        svc.release()
        svc = self.service()
        self.event(svc)
        self.assertEqual(len(self.smtp.messages), 1)
        self.clock.advance(15 * 60)
        svc.mail.flush()
        self.assertIn('(2 times since ', self.smtp.text())

    def test_a_clock_put_back_does_not_silence_the_emails(self):
        svc = self.engine()
        self.event(svc)
        self.clock.advance(-86400 * 30)
        self.event(svc)
        self.assertEqual(len(self.smtp.messages), 2)

    def test_a_question_answered_meanwhile_is_not_sent(self):
        self.set_scenario(STOP)
        svc = self.engine()
        self.smtp.refuse_data = True
        self.run_ticks(svc, 4)
        [question] = svc.questions.items('open')
        self.assertTrue(svc.mail.state['pending'])
        question['status'] = 'answered'
        self.smtp.refuse_data = False
        self.clock.advance(4000)
        svc.mail.flush()
        self.assertEqual((self.smtp.messages, svc.mail.state['pending']), ([], {}))

    def test_damaged_state_is_ignored(self):
        self.configure()
        path = self.instance / 'state' / 'email.json'
        path.parent.mkdir(exist_ok=True)
        for text in ('{', '[]', '{"pending": {"a": {"event": "x"}}, "sent": 3, "error": {"kind": []}}',
                     '{"pending": [], "sent": {"a": "b"}, "error": {"kind": "login"}}'):
            path.write_text(text, encoding='utf-8')
            svc = Service(self.instance, clock=self.clock, inline=True, echo=False)
            self.assertEqual(svc.mail.state, {'pending': {}, 'sent': {}, 'error': None, 'failures': 0}, text)


class Failures(MailCase):
    def test_the_work_goes_on_and_it_is_said_once(self):
        svc = self.engine(password='wrong-password', level='INFO')
        self.run_ticks(svc, 12, advance=4000)
        self.assertEqual(self.tstate(svc, 'T1')['status'], 'DONE')
        self.assertEqual(self.remote_sha('dev'), self.tstate(svc, 'T1')['expected_head'])
        self.assertGreater(self.smtp.sessions, 2)       # it tried again
        self.assertEqual(self.smtp.messages, [])
        [record] = self.logged(svc, 'email_failed')
        self.assertEqual(record['level'], 'WARN')
        self.assertIn('emails not sent: ', svc.svc['status_reason'])
        self.assertIn('ork email test', svc.svc['status_reason'])

    def test_tries_again_later_and_sends_everything(self):
        svc = self.engine()
        self.smtp.refuse_data = True
        svc.log.error('X', 'x', task='T1', event='step_error')
        for _ in range(5):
            svc.mail.flush()
        self.assertEqual(self.smtp.sessions, 1)     # not at every turn
        self.clock.advance(60)
        svc.mail.flush()
        self.assertEqual(self.smtp.sessions, 2)
        self.smtp.refuse_data = False
        svc.log.error('X', 'x', task='T2', event='step_error')
        self.clock.advance(300)
        svc.mail.flush()
        self.assertIn('Task T1', self.smtp.text())
        self.assertIn('Task T2', self.smtp.text())
        self.assertIsNone(self.state()['error'])
        self.assertEqual(len(self.logged(svc, 'email_failed')), 1)
        self.assertEqual(len(self.logged(svc, 'email_restored')), 1)

    def test_a_restart_does_not_say_it_again(self):
        svc = self.engine(password=None)
        svc.log.error('X', 'x', event='safe_mode')
        svc.mail.flush()
        svc.release()
        svc = self.service()
        svc.mail.flush()
        self.assertEqual(len(self.logged(svc, 'email_failed')), 1)
        self.assertEqual(self.state()['error']['kind'], 'password_missing')

    def test_a_correction_is_used_at_once(self):
        svc = self.engine(password='wrong-password')
        svc.log.error('X', 'x', event='safe_mode')
        svc.mail.flush()
        self.assertEqual(self.state()['error']['kind'], 'login')
        path = mail.save_password(self.instance, self.smtp.settings(), PASSWORD)
        os.utime(path, ns=(1, 1))       # surely another time, whatever the precision of the disk
        svc.mail.flush()
        self.assertEqual(len(self.smtp.messages), 1)
        self.assertIsNone(self.state()['error'])

    def test_a_refused_recipient_does_not_repeat_the_email_to_the_others(self):
        svc = self.engine(to=[YOU, SHE])
        self.smtp.refuse = ('she@',)
        svc.log.error('X', 'x', event='safe_mode')
        svc.mail.flush()
        self.clock.advance(4000)
        svc.mail.flush()
        self.assertEqual(len(self.smtp.messages), 1)
        self.assertEqual(self.state()['error']['kind'], 'some_recipients')

    def test_nothing_raises_into_the_engine(self):
        svc = self.engine()
        svc.log.error('X', 'x', event='safe_mode')
        for name in ('compose', 'send', 'settings_of', 'load_password', 'write_json'):
            with self.subTest(name=name), patch.object(mail, name, side_effect=OSError('broken')):
                svc.mail.next_try = 0.0
                svc.log.error('X', 'x', event='safe_mode')
                svc.mail.flush()
        self.assertTrue(svc.log.audit_ok)

    def test_a_slow_server_does_not_hold_the_engine(self):
        svc = self.engine()
        svc.inline = False
        entered, leave = threading.Event(), threading.Event()
        self.addCleanup(leave.set)

        def slow(*a):
            entered.set()
            leave.wait(30)
            return 0
        with patch.object(mail, 'send', side_effect=slow) as send:
            svc.log.error('X', 'x', task='T1', event='step_error')
            svc.mail.flush()
            self.assertTrue(entered.wait(30))
            svc.log.error('X', 'x', task='T1', event='step_error')      # again while the first is on its way
            svc.mail.flush()                                            # returns, and does not send a second one
            self.assertEqual(send.call_count, 1)
            leave.set()
            svc.mail.thread.join(30)
            svc.mail.flush()
        [left] = svc.mail.state['pending'].values()
        self.assertEqual(left['count'], 1)

    def test_turned_off_while_working(self):
        svc = self.engine(password='wrong-password')
        svc.log.error('X', 'x', event='safe_mode')
        svc.mail.flush()
        svc.config.data['notifications']['email']['enabled'] = False
        svc.mail.flush()
        self.assertEqual((self.state()['pending'], self.state()['error']), ({}, None))
        self.assertIsNone(svc.mail.problem)

    def test_settings_changed_while_working(self):
        svc = self.service()
        self.run_ticks(svc, 1)
        self.configure()
        self.run_ticks(svc, 3)
        self.assertEqual(svc.mail.settings()['server'], '127.0.0.1')
        self.assertEqual(files_with(self.instance / 'logs', 'example.com'), [])


if __name__ == '__main__':
    unittest.main()
