"""M14: important notifications, once each, and the daily summary. Only data and a supplied clock."""
import copy
import json
import unittest
from unittest import mock

from orchestrator.core import notification_policy as np
from orchestrator.core.clock import FakeClock
from orchestrator.core.util import iso

DAY = 86400


def rec(event, task=None, agent=None, **data):
    r = {'ts': '2027-01-15T08:00:00Z', 'level': 'WARN', 'project': 'p', 'component': 'X', 'task': task,
         'agent': agent, 'event': event, 'message': 'free text', 'pid': 1, 'seq': 1}
    return {**r, 'data': data} if data else r


def question(qid, created='2027-01-15T07:00:00Z', status='open', kind='decision', **more):
    return {'id': qid, 'created': created, 'status': status, 'kind': kind, 'task': 'T1', **more}


IMPORTANT = (
    (rec('blocked', 'T1', question='Q-001'), np.DECISION),
    (rec('blocked', 'T1', approval='A1', stage='start'), np.DECISION),
    (rec('question_open', question='Q-001'), np.DECISION),
    (rec('storage_changes', question='Q-001'), np.DECISION),
    (rec('process_hold', 'T1', question='Q-001'), np.PERSON),
    (rec('quarantine', 'T1', question='Q-001'), np.PERSON),
    (rec('service_requires_human', agent='a'), np.PERSON),
    (rec('safe_mode'), np.PERSON),
    (rec('status', status='PAUSED', disk='full'), np.PERSON),
    (rec('service_wait', agent='a', status='WAITING_QUOTA'), np.QUOTA),
    (rec('quota_wait', agent='a'), np.QUOTA),
    (rec('quota_switch', agent='a'), np.QUOTA),
    (rec('budget_reached'), np.QUOTA),
    (rec('plan_complete'), np.MILESTONE),
    (rec('milestone', milestone='beta'), np.MILESTONE),
    (rec('stale_lock'), np.STOPPED),
    (rec('keyboard_interrupt'), np.STOPPED),
    (rec('abnormal_stop'), np.STOPPED),
    (rec('release_ready', version='4.1.0'), np.RELEASE),
)


class Base(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(1_800_000_000.0)      # 2027-01-15T08:00:00Z
        self.state = np.load(None)

    def see(self, *records, questions=()):
        for r in records:
            self.state = np.observe(self.state, r, self.clock.now(), questions)

    def look(self, **seen):
        self.state = np.reconcile(self.state, self.clock.now(), **seen)

    def announce(self):
        """What a caller does before running the hook. The state goes through its file."""
        found = np.pending(self.state)
        self.state = np.mark_announced(self.state, [m['key'] for m in found], self.clock.now())
        self.restart()
        return [m['key'] for m in found]

    def restart(self):
        self.state = np.load(json.loads(json.dumps(self.state)))

    def summary(self, **more):
        data, self.state = np.daily_summary(self.state, 'p', self.clock.now(), **more)
        return data


class Classification(Base):
    def test_the_six_types_are_selected(self):
        for record, expected in IMPORTANT:
            with self.subTest(record['event'], data=record.get('data')):
                self.assertEqual(np.classify(record)['type'], expected)
                state = np.observe(np.load(None), record, self.clock.now())
                self.assertEqual([m['type'] for m in np.pending(state)], [expected])
        self.assertEqual({t for _, t in IMPORTANT}, set(np.TYPES))
        self.assertEqual(len(np.TYPES), 6)

    def test_ordinary_events_are_not(self):
        ordinary = ('step_start', 'develop_done', 'published', 'integrated', 'validation_failed', 'step_error',
                    'network_retry', 'service_available', 'quota_warning', 'quota_resumed', 'approval', 'answer',
                    'recovered', 'start', 'stopped', 'stop_requested', 'notify', 'plan_installed', 'unheard_of')
        for record in (*(rec(e, 'T1', 'a') for e in ordinary), rec('status', status='RUNNING'),
                       rec('service_wait', agent='a', status='WAITING_NETWORK'), rec('blocked', 'T1'),
                       rec('release_ready'), {}, None, 'text', dict(rec('blocked'), data='x')):
            with self.subTest(record=record):
                self.assertIsNone(np.classify(record))
                self.assertEqual(np.pending(np.observe(self.state, record, self.clock.now())), [])

    def test_a_question_is_a_decision_or_a_problem_by_its_kind(self):
        record = rec('blocked', 'T1', question='Q-001')
        for kind, expected in (('agent_stop', np.DECISION), ('quota_limit', np.DECISION),
                               ('technical_block', np.PERSON), ('process_recovery', np.PERSON)):
            with self.subTest(kind):
                self.assertEqual(np.classify(record, question('Q-001', kind=kind))['type'], expected)


class Once(Base):
    def test_every_matter_is_announced_once_also_after_a_restart(self):
        for record, _ in IMPORTANT:
            with self.subTest(record['event'], data=record.get('data')):
                self.state = np.load(None)
                self.see(record, record)
                self.assertEqual(len(self.announce()), 1)
                self.see(record)
                self.clock.advance(3 * DAY)
                self.see(record)
                self.assertEqual(self.announce(), [])

    def test_a_restart_before_the_announcement_loses_nothing(self):
        self.see(rec('safe_mode'), rec('plan_complete'))
        self.restart()
        self.assertCountEqual(self.announce(), ['safe_mode', 'plan_complete:2027-01-15T08:00:00Z'])

    def test_a_matter_that_returns_after_its_end_is_announced_again(self):
        for begin, end in (
                (rec('service_wait', agent='a', status='WAITING_QUOTA'), rec('service_available', agent='a')),
                (rec('service_requires_human', agent='a'), rec('service_available', agent='a')),
                (rec('quota_wait', agent='a'), rec('quota_resumed', agent='a')),
                (rec('budget_reached'), rec('budget_set')), (rec('budget_reached'), rec('budget_window')),
                (rec('safe_mode'), rec('safe_mode_cleared')),
                (rec('status', disk='full'), rec('resumed')), (rec('abnormal_stop'), rec('start')),
                (rec('release_ready', version='1'), rec('release_done', version='1'))):
            with self.subTest(begin['event']):
                self.state = np.load(None)
                self.see(begin)
                [key] = self.announce()
                self.see(rec('service_available', agent='b'), rec('resumed', 'T1'), rec('release_done', version='2'))
                self.assertIn(key, self.state['open'])
                self.see(end)
                self.assertEqual(self.state['open'], {})
                self.see(begin)
                self.assertEqual(self.announce(), [key])

    def test_different_matters_have_different_keys(self):
        self.see(rec('service_wait', agent='a', status='WAITING_QUOTA'),
                 rec('service_wait', agent='b', status='WAITING_QUOTA'),
                 rec('blocked', 'T1', question='Q-001'), rec('blocked', 'T2', question='Q-002'),
                 rec('blocked', 'T1', approval='A', stage='start'),
                 rec('blocked', 'T1', approval='A', stage='integrate'))
        self.assertEqual(len(set(self.announce())), 6)

    def test_one_service_problem_is_one_matter_with_its_question(self):
        q = question('Q-001', kind='service', service='a')
        self.see(rec('service_requires_human', agent='a'), rec('question_open', question='Q-001'), questions=[q])
        self.assertEqual(self.announce(), ['service:a'])
        self.see(rec('service_available', agent='a'), questions=[q])
        self.look(questions=[q], services={'a': {'status': 'AVAILABLE'}})
        self.assertEqual(self.announce(), [])                  # its question still waits
        self.look(questions=[{**q, 'status': 'answered'}])
        self.assertEqual(self.state['open'], {})

    def test_a_question_reported_by_two_events_is_one_matter(self):
        self.see(rec('quarantine', 'T1', question='Q-001'), rec('question_open', question='Q-001'))
        self.assertEqual(self.announce(), ['question:Q-001'])

    def test_a_crash_already_announced_is_not_announced_at_the_next_start(self):
        self.see(rec('abnormal_stop'))
        self.assertEqual(self.announce(), ['stopped'])
        self.see(rec('stale_lock'), rec('start'))
        self.assertEqual(self.announce(), [])

    def test_a_look_at_the_project_finds_and_ends_matters(self):
        self.look(questions=[question('Q-001'), question('Q-002', status='answered')])
        self.assertEqual(self.announce(), ['question:Q-001'])
        self.see(rec('service_requires_human', agent='a'), rec('service_wait', agent='b', status='WAITING_QUOTA'),
                 rec('blocked', 'T1', approval='A', stage='start'), rec('safe_mode'), rec('status', disk='full'),
                 rec('budget_reached'))
        self.look()                                            # nothing was looked at: nothing ends
        self.look(questions=[question('Q-001')], approvals=[('T1', 'A', 'start')],
                  services={'a': {'status': 'REQUIRES_HUMAN'}, 'b': {'status': 'WAITING_NETWORK'}},
                  service={'safe_mode': {'reason': 'x'}, 'disk_low': {'message': 'x'}, 'budget_notified': 'x'})
        self.assertEqual(len(self.state['open']), 7)
        self.look(questions=[question('Q-001', status='withdrawn')], approvals=[],
                  services={'a': {'status': 'DISABLED'}, 'b': {'status': 'AVAILABLE'}}, service={})
        self.assertEqual(self.state['open'], {})

    def test_what_ended_before_the_announcement_is_not_announced(self):
        self.see(rec('safe_mode'), rec('safe_mode_cleared'))
        self.assertEqual(self.announce(), [])
        self.assertEqual(len(self.summary()['resolved']), 1)

    def test_a_late_record_does_not_reopen_an_answered_question(self):
        self.see(rec('blocked', 'T1', question='Q-001'), questions=[question('Q-001', status='answered')])
        self.assertEqual(self.announce(), [])

    def test_questions_announced_by_the_previous_version_are_not_announced_again(self):
        self.state = np.load(None, notified={'q:Q-001': '2027-01-14T08:00:00Z', 'svc:a:Q-002': 'x', 'complete:3': 'x'})
        self.restart()
        self.look(questions=[question('Q-001'), question('Q-002', service='a'), question('Q-003')])
        self.assertEqual(self.announce(), ['question:Q-003'])

    def test_a_damaged_state_is_read_as_far_as_possible(self):
        self.see(rec('safe_mode'))
        for damaged in ([], 'x', {}, {'open': [], 'recent': 3, 'facts': None, 'told': 1, 'last_summary': 5}):
            self.assertEqual(np.load(damaged), np.load(None))
        self.state['open']['bad'] = {'key': 'bad'}
        self.assertEqual(list(np.load(self.state)['open']), ['safe_mode'])

    def test_a_given_state_is_not_changed(self):
        self.see(rec('safe_mode'), rec('plan_complete'))
        before = copy.deepcopy(self.state)
        now = self.clock.now()
        np.observe(self.state, rec('safe_mode_cleared'), now)
        np.reconcile(self.state, now, service={}, questions=[question('Q-001')])
        np.mark_announced(self.state, ['safe_mode'], now)
        np.pending(self.state)[0]['announced'] = 'x'
        np.daily_summary(self.state, 'p', now)
        self.assertEqual(np.resolve(self.state, 'safe_mode', now)['open'], {})
        self.assertEqual(self.state, before)


class Summary(Base):
    def test_new_and_ended_in_full_announced_and_open_only_as_a_count(self):
        self.see(rec('blocked', 'T1', question='Q-001'), rec('blocked', 'T2', question='Q-002'), rec('safe_mode'))
        self.announce()
        self.see(rec('safe_mode_cleared'), rec('blocked', 'T3', question='Q-003'))
        data = self.summary()
        self.assertEqual([m['question'] for m in data['new']], ['Q-003'])
        self.assertEqual([m['message'] for m in data['resolved']], ['Work is paused for safety.'])
        self.assertEqual(data['still_open'], 2)
        self.assertNotIn('Q-001', json.dumps(data))
        self.assertNotIn('Q-002', json.dumps(data))
        self.assertEqual(self.announce(), [])                  # the summary has announced Q-003
        self.clock.advance(DAY)
        data = self.summary()
        self.assertEqual((data['new'], data['resolved'], data['still_open']), ([], [], 3))

    def test_at_most_one_each_day(self):
        self.see(rec('safe_mode'))
        self.assertEqual(self.summary()['day'], '2027-01-15')
        self.restart()
        self.see(rec('budget_reached'))
        self.clock.advance(15 * 3600)
        self.assertIsNone(self.summary())
        self.clock.advance(3600)
        data = self.summary()
        self.assertEqual((data['day'], len(data['new'])), ('2027-01-16', 1))
        self.clock.advance(-3600)                              # the clock is put back over midnight
        self.assertIsNone(self.summary())
        self.assertIsNone(self.summary(day='2027-01-16'))
        self.assertIsNotNone(self.summary(day='2027-01-17'))

    def test_a_day_far_in_the_future_does_not_silence_the_summary(self):
        self.see(rec('safe_mode'))
        self.summary(day='2040-01-01')
        self.assertEqual(self.summary()['day'], '2027-01-15')

    def test_nothing_to_say_does_not_use_the_day(self):
        self.assertIsNone(self.summary())
        self.see(rec('plan_complete'))
        self.assertEqual(len(self.summary()['resolved']), 1)
        self.assertEqual(self.announce(), [])                  # a milestone already told by the summary

    def test_ended_matters_are_limited_and_the_others_counted(self):
        with mock.patch.object(np, 'RECENT_LIMIT', 5):
            for _ in range(8):
                self.see(rec('safe_mode'), rec('safe_mode_cleared'))
        data = self.summary()
        self.assertEqual((len(data['resolved']), data['resolved_omitted']), (5, 3))

    def test_the_age_of_the_oldest_question_is_in_the_summary(self):
        self.see(rec('safe_mode'))
        data = self.summary(questions=[question('Q-001')])
        self.assertEqual(data['oldest_question'],
                         {'question': 'Q-001', 'since': '2027-01-15T07:00:00Z', 'age_seconds': 3600})


class OldestQuestion(Base):
    def test_age(self):
        now = self.clock.now()
        items = [question('Q-001', '2027-01-01T00:00:00Z', 'answered'),
                 question('Q-002', '2027-01-02T00:00:00Z', 'withdrawn'), question('Q-003', iso(now - 90)),
                 question('Q-004', iso(now - 7200)), question('Q-005', iso(now - 60)),
                 question('Q-006', 'yesterday'), question('Q-007', None)]
        self.assertEqual(np.oldest_question(items, now),
                         {'question': 'Q-004', 'since': iso(now - 7200), 'age_seconds': 7200})
        self.clock.advance(100)
        self.assertEqual(np.oldest_question(items, self.clock.now())['age_seconds'], 7300)

    def test_other_time_zones_are_compared_as_instants(self):
        items = [question('Q-001', '2027-01-15T07:30:00Z'), question('Q-002', '2027-01-15T09:00:00+02:00'),
                 question('Q-003', '2027-01-15T07:45:00')]
        self.assertEqual(np.oldest_question(items, self.clock.now()),
                         {'question': 'Q-002', 'since': '2027-01-15T07:00:00Z', 'age_seconds': 3600})

    def test_none_and_clock_put_back(self):
        now = self.clock.now()
        for items in (None, [], [question('Q-001', status='answered')], [question('Q-001', 'x')]):
            self.assertIsNone(np.oldest_question(items, now))
        self.assertEqual(np.oldest_question([question('Q-001', iso(now + 50))], now)['age_seconds'], 0)


class HookData(Base):
    SECRET = 'sk-ant-' + 'abcdefgh12345678'

    def test_format(self):
        self.see(rec('blocked', 'T1', question='Q-001'), questions=[question('Q-001')])
        [matter] = np.pending(self.state)
        data = np.hook_data(matter, 'p', self.clock.now())
        self.assertRegex(data.pop('id'), r'^[0-9a-f]{16}$')
        self.assertEqual(data, {
            'schema': 1, 'event': 'decision_required', 'type': 'decision_required', 'ts': '2027-01-15T08:00:00Z',
            'project': 'p', 'message': 'Your answer is needed.', 'command': 'ork questions',
            'since': '2027-01-15T07:00:00Z', 'resolved': None, 'task': 'T1', 'agent': None, 'question': 'Q-001',
            'name': None, 'stage': None})

    def test_no_secret_from_texts_or_names(self):
        s = self.SECRET
        q = question('Q-001', task=f'T {s}', problem=s, summary=s, context=s, alternatives=[s], technical=s)
        records = [dict(r, message=s, data={**(r.get('data') or {}), 'summary': s, 'detail': s, 'choices': [s]})
                   for r, _ in IMPORTANT]
        records += [rec('service_requires_human', agent=s), rec('milestone', milestone=f'token={s}'),
                    rec('release_ready', version=f'https://user:{s}@host/v1'),
                    rec('milestone', milestone='password: hunter2hunter2'),
                    rec('milestone', milestone='sk-ant-\u200babcdefgh12345678'),
                    rec('blocked', f'T-{s}', approval=s, stage=s)]
        self.see(*records, questions=[q])
        sent = [np.hook_data(m, f'p {s}', self.clock.now()) for m in np.pending(self.state)]
        self.assertGreater(len(sent), 15)
        self.see(rec('safe_mode_cleared'))
        data, _ = np.daily_summary(self.state, s, self.clock.now(), questions=[{**q, 'id': s}])
        self.assertTrue(data['new'] and data['resolved'])
        for text in (json.dumps(sent), json.dumps(data)):
            for hidden in ('abcdefgh12345678', 'hunter2', 'free text'):
                self.assertNotIn(hidden, text)

    def test_names_are_one_short_line(self):
        self.see(rec('milestone', milestone='a\nb\x1b[31m' + 'c' * 500))
        name = np.hook_data(np.pending(self.state)[0], 'p', self.clock.now())['name']
        self.assertTrue(name.startswith('a bc') and name.isprintable() and len(name) <= 100, name)


if __name__ == '__main__':
    unittest.main()
