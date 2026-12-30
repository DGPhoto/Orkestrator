"""F03 (with F04): status, questions and requests are in English, also with a state saved by version 3."""
import contextlib
import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import Env  # noqa: I001  (sets up the test environment first)
from orchestrator import cli
from orchestrator.core.questions import block_reason, english_reason
from orchestrator.core.util import FakeClock, read_json, write_json

ITALIAN = re.compile(
    r'(?i)\b(il|di|del|della|dei|nel|non|da|stato|progetto|processo|attivo|assente|esecuzione|coda|accodata|richiesta|'
    r'servizio|domanda|domande|aperte|nessun[oa]?|passo|passi|giri|consecutivi|errore|errori|pausa|quarantena|clone di|'
    r'intervento|umano|limite|raggiunto|raccomandazione|risposta|rifiutato|avviso|fa)\b')
STEP_ERROR = "Errore nel passo publish: OSError: disco non leggibile"


def question(qid, task, kind, problem, **over):
    """A question as version 3 saved it: no topic and no technical text."""
    return {'id': qid, 'created': '2026-12-21T08:05:00Z', 'project': 'demo', 'task': task, 'recipient': 'human',
            'category': 'technical', 'kind': kind, 'problem': problem, 'context': '', 'alternatives': [],
            'recommendation': '', 'consequences': 'Il task resta fermo.', 'blocked_tasks': [task], 'phase': 'publish',
            'branch': None, 'sha': None, 'status': 'open', 'answer': None, 'answered_by': None, 'answered_at': None,
            'decision': None, 'fingerprint': 'f', **over}


class Case(unittest.TestCase):
    """The advanced commands on a temporary project folder: no engine, no other program."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.instance = Path(tmp.name) / 'instance'
        (self.instance / 'state').mkdir(parents=True)
        self.clock = FakeClock()
        for p in (patch('time.time', self.clock.now), patch('time.monotonic', self.clock.monotonic),
                  patch('time.sleep', self.clock.sleep),
                  patch('orchestrator.core.controlauth.control_key', return_value=b'test-key'),
                  patch('orchestrator.ui.sessions.note_request')):
            p.start()
            self.addCleanup(p.stop)

    def put(self, name, data):
        path = self.instance / name
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, data)
        return path

    def running(self, jobs=()):
        (self.instance / 'RUNNING.lock').write_text('', encoding='utf-8')
        self.put('state/heartbeat.json', {'epoch': self.clock.now() - 4, 'jobs': list(jobs)})

    def shown(self, call, *args, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.code = call(*args, **kw)
        return out.getvalue()

    def english(self, text):
        self.assertIsNone(ITALIAN.search(text), text)


class Status(Case):
    def test_project_without_a_state(self):
        text = self.shown(cli.cmd_status, self.instance)
        self.assertEqual(text.splitlines(), ['Project: - · plan revision -', 'Status: -',
                                             'Process: not running (pid -), heartbeat missing', 'Running: no step'])

    def test_running_project(self):
        self.put('state/service.json', {'project_name': 'Demo', 'pid': 7, 'plan': {'rev': 2}, 'status': 'RUNNING',
                                        'status_reason': 'T1:develop'})
        self.running(['T1:develop'])
        text = self.shown(cli.cmd_status, self.instance)
        self.assertEqual(text.splitlines(), ['Project: Demo · plan revision 2', 'Status: RUNNING – T1:develop',
                                             'Process: running (pid 7), heartbeat 4 s ago', 'Running: T1:develop'])

    def test_state_saved_by_version_3(self):
        service = self.put('state/service.json', {
            'project_name': 'Demo', 'pid': 7, 'plan': {'rev': 2}, 'status': 'SAFE_MODE', 'paused': True, 'paused_by': 'op',
            'status_reason': 'pausa richiesta da op',
            'safe_mode': {'reason': 'File di stato illeggibili: T9.json'},
            'quarantined': {'app:dev': {'reason': 'Clone di integrazione non pulito'}}})
        self.put('state/plan/current.json', {'tasks': [{'id': t, 'title': f'Title {t}', 'priority': 'P1'}
                                                       for t in ('T1', 'T2', 'T3')]})
        task = self.put('state/tasks/T1.json', {'id': 'T1', 'status': 'BLOCKED_TECHNICAL', 'step': 'publish',
                                                'blocked': {'question': 'Q-001', 'reason': STEP_ERROR}})
        self.put('state/tasks/T2.json', {'id': 'T2', 'status': 'WAITING_SERVICE', 'step': 'review',
                                         'waiting_reason': 'alpha: intervento umano'})
        self.put('state/tasks/T3.json', {'id': 'T3', 'status': 'BLOCKED_HUMAN', 'step': 'develop',
                                         'blocked': {'question': 'Q-002', 'reason': 'CSV or JSON?'}})
        self.put('questions/questions.json', {'next': 3, 'items': [
            question('Q-001', 'T1', 'technical_block', STEP_ERROR), question('Q-002', 'T3', 'agent_stop', 'CSV or JSON?')]})
        before = service.read_bytes(), task.read_bytes()
        text = self.shown(cli.cmd_status, self.instance)
        self.english(text)
        for line in ('Status: SAFE_MODE – pause requested by op', 'PROTECTED MODE: State files not readable: T9.json',
                     'Quarantine app:dev: The integration clone has uncommitted changes'):
            self.assertIn(line + '\n', text)
        rows = {line.split()[0]: line for line in text.splitlines() if line.startswith('  T')}
        self.assertRegex(rows['T1'], r'^  T1       P1  BLOCKED_TECHNICAL    publish .* · Q-001: \S')
        self.assertTrue(rows['T2'].endswith(' · alpha: needs a person'), rows['T2'])
        self.assertTrue(rows['T3'].endswith(' · Q-002: CSV or JSON?'), 'the words of the AI are kept')
        self.assertEqual((service.read_bytes(), task.read_bytes()), before, 'reading changes nothing')

    def test_settings_waiting_since_version_3(self):
        for old, new in (('', ''), ('AVVISO: ', 'WARNING: ')):
            with self.subTest(old=old):
                self.put('state/service.json', {'config_reload_pending': {
                    'message': old + 'ricarica di project.json in attesa di: T1 (develop), T2 (review)'}})
                self.assertIn(new + 'project.json will be read again after: T1 (develop), T2 (review)',
                              self.shown(cli.cmd_status, self.instance).splitlines())

    def test_services(self):
        self.assertEqual(self.shown(cli.cmd_services, self.instance), 'All services available (no event recorded)\n')
        words = 'words of the provider ' * 9
        path = self.put('state/services.json', {'alpha': {'status': 'DISABLED', 'reason': 'disattivato da op'},
                                                'beta': {'status': 'REQUIRES_HUMAN', 'reason': words}})
        before = path.read_bytes()
        rows = self.shown(cli.cmd_services, self.instance).splitlines()
        self.assertEqual(rows, ['alpha'.ljust(24) + ' ' + 'DISABLED'.ljust(24) + ' · disabled by op',
                                'beta'.ljust(24) + ' ' + 'REQUIRES_HUMAN'.ljust(24) + ' · ' + words[:120]])
        self.assertEqual(path.read_bytes(), before, 'reading changes nothing')

    def test_questions_file_that_cannot_be_read(self):
        self.put('state/plan/current.json', {'tasks': [{'id': 'T1', 'title': 'Title'}]})
        self.put('state/tasks/T1.json', {'id': 'T1', 'status': 'BLOCKED_TECHNICAL',
                                         'blocked': {'question': 'Q-001', 'reason': 'The task changed'}})
        path = self.put('questions/questions.json', {})
        for content in ('{', '[]'):
            path.write_text(content, encoding='utf-8')
            self.assertIn(' · Q-001: The task changed\n', self.shown(cli.cmd_status, self.instance))


class Reasons(unittest.TestCase):
    def test_reasons_of_version_3(self):
        for old, new in (
                ('nessuna attività eseguibile al momento', 'no task can start now'),
                ('2 domande aperte o approvazioni mancanti', '2 open questions or missing approvals'),
                ('limite di 5 review raggiunto', 'limit of 5 reviews reached'),
                ('branch dev in quarantena', 'branch dev in quarantine'),
                ('dev: remoto aaa diverso dalla testa registrata bbb',
                 'dev: the online version aaa differs from the recorded one bbb'),
                ('dev: cambiato esternamente (registrato a, locale b, remoto -)',
                 'dev: changed from outside (recorded a, local b, online -)'),
                ('alpha finestra al limite · 5 h 100% · prossimo tentativo 2026-12-21T08:05:00Z',
                 'alpha: waiting for its usage limit · next attempt 2026-12-21T08:05:00Z')):
            with self.subTest(old=old):
                self.assertEqual(english_reason(old), new)

    def test_other_texts_are_not_changed(self):
        for text in ('', 'no task can start now', 'stopping\n  T1 waits', 'My note: limite raggiunto'):
            self.assertEqual(english_reason(text), text)
        self.assertEqual(english_reason(None), '')

    def test_words_of_the_ai_are_never_replaced(self):
        asked = question('Q-001', 'T1', 'agent_stop', 'limite raggiunto')
        self.assertEqual(block_reason({'reason': 'limite raggiunto'}, asked), 'limite raggiunto')

    def test_reason_of_this_version_is_shown_whole(self):
        now = {'kind': 'technical_block', 'status': 'open', 'summary': 'Short.', 'technical': {'problem': 'x'}}
        self.assertEqual(block_reason({'reason': 'Conflict with dev'}, now), 'Conflict with dev')


class QuestionList(Case):
    def test_no_questions(self):
        self.assertEqual(self.shown(cli.cmd_questions, self.instance, False), 'No open questions\n')
        self.assertEqual(self.shown(cli.cmd_questions, self.instance, True), 'No questions\n')

    def test_question_of_version_3_before_and_after_the_first_start(self):
        old = question('Q-001', 'T1', 'technical_block', STEP_ERROR)
        path = self.put('questions/questions.json', {'next': 2, 'items': [old]})
        before = path.read_bytes()
        first = self.shown(cli.cmd_questions, self.instance, False)
        self.assertEqual(path.read_bytes(), before)
        from orchestrator.core.questions import Questions
        Questions(self.instance, self.clock, 'demo').save()  # as the engine does when it starts
        self.assertEqual(read_json(path)['items'][0]['problem'], STEP_ERROR, 'still readable by version 3')
        second = self.shown(cli.cmd_questions, self.instance, False)
        self.assertEqual(first, second)
        self.english(first)
        self.assertTrue(first.startswith('Q-001 [open] T1 → human (2026-12-21T08:05:00Z)\n'), first)
        self.assertIn('   Suggestion: ', first)


class Requests(Case):
    """F04: what the operator reads after a request, and what is saved."""

    def send(self, cmd='pause', args=None, **kw):
        return self.shown(cli.send, self.instance, cmd, 'op', args or {}, **kw)

    def requests(self):
        return [read_json(p) for p in sorted((self.instance / 'control' / 'inbox').glob('*.json'))]

    def test_service_not_running(self):
        text = self.send('pause') + self.send('resume')
        saved = self.requests()
        self.assertEqual(text.splitlines(), [f"Request {r['id']} queued: the service is not running, it will be applied at "
                                             'the next start.' for r in saved])
        self.assertEqual(self.code, 0)
        self.assertEqual([r['cmd'] for r in saved], ['pause', 'resume'], 'same order')
        self.assertEqual(set(saved[0]) - {'sig'}, {'id', 'cmd', 'by', 'args', 'ts'})

    def test_steps_still_running(self):
        self.running()
        text = self.send(wait=1)
        self.assertEqual(text, f"Request {self.requests()[0]['id']} queued: it will be applied at the next safe point "
                               '(steps are running).\n')
        self.assertEqual(self.code, 0)

    def test_result_of_the_service(self):
        self.running()
        for n, (result, lines, code) in enumerate((
                ({'ok': True, 'message': 'revision 2', 'warnings': ['T1 has no checks']},
                 ['OK: revision 2', 'warning: T1 has no checks'], 0),
                ({'ok': False, 'error': 'the task does not exist'}, ['REFUSED: the task does not exist'], 1))):
            self.put(f'control/processed/r{n}.json', {'result': result})
            with patch.object(cli, 'post', return_value=f'r{n}'):
                self.assertEqual(self.send().splitlines(), lines)
            self.assertEqual(self.code, code)


class Dashboard(Env):
    def test_reasons_of_version_3_in_the_engine(self):
        svc = self.service()
        task = svc.task('T1')
        write_json(self.instance / 'questions' / 'questions.json',
                   {'next': 2, 'items': [question('Q-001', 'T1', 'technical_block', STEP_ERROR)]})
        svc.questions = type(svc.questions)(self.instance, self.clock, 'demo')
        blocked = {'status': 'BLOCKED_TECHNICAL', 'blocked': {'question': 'Q-001', 'reason': STEP_ERROR}}
        status, why = svc.display_status(task, {'T1': blocked})
        self.assertEqual(status, 'BLOCKED_TECHNICAL')
        self.assertTrue(why.startswith('Q-001 '), why)
        self.assertIsNone(ITALIAN.search(why), why)
        waiting = {'status': 'WAITING_SERVICE', 'waiting_reason': 'alpha: intervento umano'}
        self.assertEqual(svc.display_status(task, {'T1': waiting}), ('WAITING_SERVICE', 'alpha: needs a person'))
        svc.svc['safe_mode'] = {'reason': 'File di stato illeggibili: T9.json'}
        svc.update_status()
        self.assertEqual(svc.svc['status_reason'].splitlines()[0], 'State files not readable: T9.json')
        self.assertNotIn('illeggibili', json.dumps(svc.svc['status_reason']))


if __name__ == '__main__':
    unittest.main()
