"""G02 (C62). Exhausted credit is recognised with caution and described as a wait."""
import json
import unittest
from types import SimpleNamespace

from orchestrator.adapters.base import AgentResult
from orchestrator.adapters.claude_code import ClaudeCodeAdapter
from orchestrator.adapters.codex import CodexAdapter
from orchestrator.core.clock import FakeClock
from orchestrator.core.credit_wait import credit_exhausted, credit_wait

LOW = ('Your credit balance is too low to access the Anthropic API. '
       'Please go to Plans & Billing to upgrade or purchase credits.')
QUOTA = 'You exceeded your current quota, please check your plan and billing details.'
CLAUDE = (
    'Credit balance is too low',
    'Credit balance too low \u00b7 Add funds: https://platform.example.invalid/settings/billing',
    'API Error: 400 ' + LOW,
    'API Error: 400 ' + json.dumps({'type': 'error', 'error': {'type': 'invalid_request_error', 'message': LOW},
                                    'request_id': 'req_1'}),
    'API Error: 402 {"type":"error","error":{"type":"billing_error","message":"Payment needed"}}')
CODEX = (
    'ERROR: Quota exceeded. Check your plan and billing details.',
    '[2026-01-02T03:04:05] ERROR: Quota exceeded. Check your plan and billing details.',
    '2026-01-02T03:04:05.123Z ERROR: ' + QUOTA,
    'ERROR: Your workspace is out of credits. Add credits to continue.',
    'ERROR: Your workspace is out of credits. Ask your workspace owner to refill in order to continue.',
    'ERROR: Billing hard limit has been reached',
    'ERROR: unexpected status 402 Payment Required: no credit, url: https://api.example.invalid/v1, request id: r1',
    'ERROR: unexpected status 429 Too Many Requests: '
    '{"error":{"message":"x","type":"insufficient_quota","code":"insufficient_quota"}}, url: https://api.example.invalid/v1')
PROSE = (
    '', 'boom',
    'I handled the message "Credit balance is too low" on the billing page.',
    'Credit balance is too low is now shown in red.',
    'Credit balance is too low\nis the text I added to the page.',
    '"Credit balance is too low"',
    '- Credit balance is too low',
    'Test failed: expected "Credit balance is too low", got ""',
    'The user is out of credits.',
    'Your workspace is out of credits. Add credits to continue. This text is now translated.',
    'Quota exceeded. Check your plan and billing details. I wrote this in errors.py',
    'insufficient_quota',
    'Error: insufficient_quota is not handled in client.py',
    'Error: 402 Payment Required',
    'unexpected status 402 Payment Required in test_checkout',
    '{"error":{"type":"insufficient_quota"}}',
    'API Error: 402 {"error":{"type":"billing_error"}} is what the mock returns',
    'API Error: 400 {"error":{"type":"invalid_request_error","message":"The credit field is missing"}}',
    'API Error: 400 {"error":"billing_error"}',
    'API Error: 400 {"error":{"type":["billing_error"]}}',
    'API Error: 400 ["billing_error"]',
    'API Error: 400 {"error":{"type":"billing_error"')


def result(detail='', kind='error', **values):
    return AgentResult(kind=kind, detail=detail, exit_code=1, **values)


class Recognise(unittest.TestCase):
    def test_messages_of_the_programs(self):
        for text in CLAUDE + CODEX:
            for detail in (text, 'warning: slow\r\n' + text + '\r\n'):
                with self.subTest(detail=detail):
                    self.assertTrue(credit_exhausted(result(detail)))

    def test_prose_about_credit_is_no_proof(self):
        for text in PROSE:
            with self.subTest(text=text):
                self.assertFalse(credit_exhausted(result(text)))
                self.assertIsNone(credit_wait(result(text), 'dev', 1000))

    def test_kind_given_by_the_adapter(self):
        self.assertTrue(credit_exhausted(result('any text', 'credit')))
        for kind in ('ok', 'timeout', 'cancelled', 'transient', 'auth', 'invalid_output'):
            with self.subTest(kind=kind):
                self.assertFalse(credit_exhausted(result(CLAUDE[0], kind)))

    def test_limit_that_resets_stays_a_limit(self):
        self.assertTrue(credit_exhausted(result(CODEX[0], 'quota')))
        self.assertFalse(credit_exhausted(result(CODEX[0], 'quota', reset_at=2000.0)))
        self.assertFalse(credit_exhausted(result("You've hit your usage limit. Visit https://example.invalid to "
                                                 'purchase more credits or try again at 3:00 PM.', 'quota')))

    def finish(self, cls, stdout, stderr):
        adapter = cls('dev', {'command': ['none']}, {}, FakeClock())
        adapter.limits = lambda now: {}  # never the files of the real user
        process = SimpleNamespace(stdout=stdout, stderr=stderr, returncode=1)
        return adapter.finish('code', process, {}, AgentResult(kind='ok', exit_code=1), 1_800_000_000.0)

    def test_results_of_the_real_adapters(self):
        for text in CLAUDE:
            with self.subTest(text=text):
                out = json.dumps({'type': 'result', 'is_error': True, 'result': text})
                self.assertTrue(credit_exhausted(self.finish(ClaudeCodeAdapter, out, '')))
        for text in CODEX:
            with self.subTest(text=text):
                self.assertTrue(credit_exhausted(self.finish(CodexAdapter, '', text)))
        prose = 'The page now explains what to do when the credit has ended.'
        out = json.dumps({'type': 'result', 'is_error': True, 'result': prose})
        self.assertFalse(credit_exhausted(self.finish(ClaudeCodeAdapter, out, '')))
        self.assertFalse(credit_exhausted(self.finish(CodexAdapter, '', prose)))


class Wait(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(1_800_000_000)
        self.failed = result('Credit balance is too low')

    def wait(self, previous=None, service='dev', **values):
        return credit_wait(self.failed, service, self.clock.now(), previous, **values)

    def test_data_of_the_wait(self):
        w = self.wait(agent={'command': ['C:\\Tools\\claude.cmd', '-p']})
        self.assertEqual((w['service'], w['kind'], w['since']), ('dev', 'credit', 1_800_000_000))
        self.assertIs(w['consumes_attempt'], False)
        self.assertEqual(w['next_check_at'], 1_800_000_900)
        self.assertEqual(w['message'], 'The credit or the subscription of Claude has ended. Tasks that need it are '
                         'waiting, and nothing is lost. Renew it on the website of the service. The next check is at '
                         '2027-01-15 08:15 UTC. This wait does not count as a failed attempt.')

    def test_one_key_for_the_whole_episode(self):
        w = first = self.wait(backoff=[60, 120])
        self.assertEqual(first['next_check_at'] - self.clock.now(), 60)
        for _ in range(3):
            self.clock.t = w['next_check_at']
            w = self.wait(json.loads(json.dumps(w)), backoff=[60, 120])  # also after a restart
            self.assertEqual(w['next_check_at'] - self.clock.now(), 120)
            self.assertEqual((w['notification_key'], w['since']), (first['notification_key'], first['since']))

    def test_other_tasks_do_not_move_the_check(self):
        first = self.wait()
        self.clock.advance(10)
        self.assertEqual(self.wait(first), first)

    def test_new_episode_and_other_service_have_other_keys(self):
        first = self.wait()
        other = self.wait(first, service='rev')
        self.clock.advance(5000)
        later = self.wait()
        self.assertEqual(len({w['notification_key'] for w in (first, other, later)}), 3)

    def test_clock_set_back(self):
        first = self.wait()
        self.clock.t -= 90 * 86400
        w = self.wait(first)
        self.assertEqual(w['notification_key'], first['notification_key'])
        self.assertEqual((w['next_check_at'], w['checks']), (self.clock.now() + 900, 1))

    def test_damaged_record_starts_a_new_episode(self):
        good = self.wait()
        self.clock.advance(5000)
        fresh = self.wait()
        for bad in ([], 'x', {}, {**good, 'since': None}, {**good, 'next_check_at': 'soon'}, {**good, 'checks': 0},
                    {**good, 'notification_key': None}):
            with self.subTest(bad=bad):
                self.assertEqual(self.wait(bad), fresh)


if __name__ == '__main__':
    unittest.main()
