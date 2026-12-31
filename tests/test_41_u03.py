"""U03: safe point, drain and its records. Only data: no file, process or clock."""
import copy
import json
import unittest

from orchestrator.core import safepoint as sp


def idle(**sections):
    return {'jobs': [], 'processes': [], 'clones': [], 'integrations': [], **sections}


JOB = {'task': 'T1', 'step': 'review'}
PROC = {'marker': 'ab12.json', 'owner': 'T2', 'cwd': None, 'reason': 'pid=77'}
CLONE = {'path': '_integration/app__main', 'busy': True, 'used_by': 'T3'}
MERGE = {'task': 'T4', 'branch': 'main'}


class SafePoint(unittest.TestCase):
    def test_idle_is_reached(self):
        free = idle(clones=[{'path': 'c', 'busy': False}])
        self.assertEqual(sp.global_safe_point({'a': idle(), 'b': free}), {'reached': True, 'blockers': []})

    def test_each_obstacle_alone_prevents_it_and_is_named(self):
        for section, entry, kind, name, detail in (
                ('jobs', JOB, sp.STEP, 'T1', 'review'),
                ('processes', PROC, sp.PROCESS, 'ab12.json', 'pid=77'),
                ('clones', CLONE, sp.CLONE, '_integration/app__main', 'T3'),
                ('integrations', MERGE, sp.INTEGRATION, 'T4', 'main')):
            with self.subTest(section):
                got = sp.global_safe_point({'p': idle(**{section: [entry]})})
                self.assertFalse(got['reached'])
                [b] = got['blockers']
                self.assertEqual((b['project'], b['kind'], b['name']), ('p', kind, name))
                self.assertIn(detail, b['detail'])

    def test_every_obstacle_of_every_project_is_listed(self):
        got = sp.global_safe_point({
            'b': idle(jobs=[JOB, {'task': 'T9', 'step': 'develop'}], integrations=[MERGE]),
            'a': idle(processes=[PROC], clones=[CLONE]), 'c': idle()})
        self.assertEqual([(b['project'], b['name']) for b in got['blockers']],
                         [('a', 'ab12.json'), ('a', '_integration/app__main'), ('b', 'T1'), ('b', 'T9'), ('b', 'T4')])

    def test_unknown_is_not_a_go_ahead(self):
        for projects in (None, {'p': None}, {'p': {}}, {'p': idle(jobs=None)}, {'p': idle(jobs=['T1'])},
                         {'p': idle(jobs=[{}])}, {'p': idle(processes=[{}])}, {'p': idle(integrations=[{}])},
                         {'p': idle(clones=[{'path': 'c'}])}, {'p': idle(clones=[{'path': 'c', 'busy': None}])}):
            with self.subTest(projects=projects):
                got = sp.global_safe_point(projects)
                self.assertFalse(got['reached'])
                self.assertTrue(got['blockers'])
        for section in sp.SECTIONS:
            snapshot = idle()
            del snapshot[section]
            self.assertEqual([b['name'] for b in sp.blockers(snapshot)], [section])

    def test_the_snapshot_is_not_changed(self):
        snapshot = idle(jobs=[JOB], clones=[CLONE])
        before = copy.deepcopy(snapshot)
        sp.acknowledge(sp.request_drain('u1', 1), snapshot, 'p', 2)
        self.assertEqual(snapshot, before)


class Drain(unittest.TestCase):
    def setUp(self):
        self.request = sp.request_drain('u1', 10)

    def safe(self, request=None, project='p'):
        return sp.acknowledge(request or self.request, idle(), project, 11)

    def installing(self):
        return sp.begin_install(self.request, {'p': self.safe()}, ['p'], 12)

    def test_drain_holds_starts_and_waits_for_the_running_step(self):
        self.assertTrue(sp.starts_allowed(None))
        self.assertFalse(sp.starts_allowed(self.request))
        ack = sp.acknowledge(self.request, idle(jobs=[JOB]), 'p', 11)
        self.assertEqual((ack['state'], ack['blockers'][0]['name']), (sp.DRAINING, 'T1'))
        self.assertIsNone(sp.ack_refusal(self.request, ack, 'p'))
        with self.assertRaisesRegex(sp.DrainError, 'p: safe point not reached'):
            sp.begin_install(self.request, {'p': ack}, ['p'], 12)
        self.assertEqual(self.safe()['state'], sp.SAFE)

    def test_cancel_restores_normal_starts(self):
        cancelled = sp.cancel(self.request, 12)
        self.assertTrue(sp.starts_allowed(cancelled))
        ack = sp.acknowledge(cancelled, idle(jobs=[JOB]), 'p', 13)
        self.assertEqual((ack['state'], ack['blockers']), (sp.RESUMED, []))
        self.assertIsNone(sp.ack_refusal(cancelled, ack, 'p'))
        self.assertEqual(sp.cancel(cancelled, 14), cancelled)
        with self.assertRaises(sp.DrainError):
            sp.begin_install(cancelled, {'p': self.safe()}, ['p'], 14)

    def test_no_cancel_once_the_installation_began(self):
        installing = self.installing()
        self.assertFalse(sp.starts_allowed(installing))
        with self.assertRaises(sp.DrainError):
            sp.cancel(installing, 13)
        done = sp.finish(installing, 14)
        self.assertTrue(sp.starts_allowed(done))
        with self.assertRaises(sp.DrainError):
            sp.cancel(done, 15)
        with self.assertRaises(sp.DrainError):
            sp.finish(self.request, 15)

    def test_ack_of_another_update_is_refused(self):
        old = self.safe()
        new = sp.request_drain('u2', 20, previous=sp.cancel(self.request, 12))
        self.assertIn('another update (u1)', sp.ack_refusal(new, old, 'p'))
        with self.assertRaisesRegex(sp.DrainError, 'another update'):
            sp.begin_install(new, {'p': old}, ['p'], 21)

    def test_an_update_id_is_used_once_and_one_update_at_a_time(self):
        with self.assertRaises(sp.DrainError):
            sp.request_drain('u1', 20, previous=sp.cancel(self.request, 12))
        with self.assertRaises(sp.DrainError):
            sp.request_drain('u2', 20, previous=self.request)
        for bad in ('', ' ', None, 3):
            with self.assertRaises(sp.DrainError):
                sp.request_drain(bad, 20)

    def test_every_project_must_answer_for_itself(self):
        with self.assertRaisesRegex(sp.DrainError, 'q: no answer yet'):
            sp.begin_install(self.request, {'p': self.safe()}, ['p', 'q'], 12)
        with self.assertRaisesRegex(sp.DrainError, 'q: the answer is of another project'):
            sp.begin_install(self.request, {'p': self.safe(), 'q': self.safe()}, ['p', 'q'], 12)
        acks = {name: self.safe(project=name) for name in 'pq'}
        self.assertEqual(sp.begin_install(self.request, acks, ['p', 'q'], 12)['action'], sp.INSTALL)

    def test_answer_of_an_earlier_phase_is_refused(self):
        cancelled = sp.cancel(self.request, 12)
        self.assertIn('earlier phase', sp.ack_refusal(cancelled, self.safe(), 'p'))
        resumed = sp.acknowledge(cancelled, idle(), 'p', 13)
        self.assertIn('earlier phase', sp.ack_refusal(self.request, resumed, 'p'))

    def test_damaged_records(self):
        for bad in ({}, [], 'x', {**self.request, 'schema': 2}, {**self.request, 'schema': True},
                    {**self.request, 'action': 'OTHER'}, {**self.request, 'update': ''}, self.safe()):
            with self.subTest(request=bad):
                self.assertFalse(sp.starts_allowed(bad))
                self.assertTrue(sp.ack_refusal(bad, self.safe(), 'p'))
                with self.assertRaises(sp.DrainError):
                    sp.acknowledge(bad, idle(), 'p', 1)
        ack = self.safe()
        for bad in (None, {}, [], self.request, {**ack, 'schema': 2}, {**ack, 'state': 'OK'}, {**ack, 'blockers': None},
                    {**ack, 'blockers': [{'name': 'T1'}]}, {**ack, 'state': sp.DRAINING}):
            with self.subTest(ack=bad):
                self.assertTrue(sp.ack_refusal(self.request, bad, 'p'))

    def test_records_survive_json(self):
        ack = sp.acknowledge(self.request, idle(jobs=[JOB], clones=[CLONE]), 'p', 11)
        for record in (self.request, ack):
            self.assertEqual(json.loads(json.dumps(record)), record)
        self.assertEqual(self.request, {'schema': 1, 'kind': 'drain_request', 'update': 'u1', 'action': 'DRAIN', 'at': 10})
        self.assertEqual(set(ack), {'schema', 'kind', 'update', 'project', 'state', 'blockers', 'at'})


if __name__ == '__main__':
    unittest.main()
