"""A03. Synthetic plans and the same structured events written by the engine."""
import copy
import json
import tempfile
import unittest
from datetime import timezone
from pathlib import Path
from unittest.mock import patch

from orchestrator.core import progress_report, telemetry
from orchestrator.core.eventlog import EventLog
from orchestrator.core.service import Service
from orchestrator.core.util import FakeClock, iso


def task(tid, *deps):
    return {'id': tid, 'depends_on': list(deps)}


def event(ts, tid, name, **data):
    return {'ts': ts, 'task': tid, 'event': name, 'data': data}


def added(ts, *ids):
    return event(ts, None, 'plan_installed', delta={'added': list(ids)})


class Measurements(unittest.TestCase):
    def test_parallel_branches_join_once_in_any_plan_order(self):
        plan = [task('D', 'B', 'C'), task('C', 'A'), task('A'), task('B', 'A'), task('E')]
        events = [added(0, 'A', 'B', 'C', 'D', 'E')]
        for tid, start, end in [('A', 1, 5), ('B', 5, 10), ('C', 9, 17), ('D', 19, 21), ('E', 2, 20)]:
            events += [event(start, tid, 'step_start', step='integrate'), event(end, tid, 'integrated')]
        events.sort(key=lambda e: e['ts'])
        before = copy.deepcopy((plan, events))
        for order in (plan, plan[::-1]):
            result = telemetry.measure(order, events)
            self.assertTrue(result['complete'])
            self.assertEqual(result['critical_path'], ['A', 'C', 'D'])
            self.assertEqual(result['duration_seconds'], 21)
            self.assertEqual(result['seconds'], {'queue': 7, 'integration': 14})
            self.assertEqual(result['median_seconds'], 5)
            self.assertEqual(result['p90_seconds'], 20)
        self.assertEqual((plan, events), before)

    def test_weighted_path_ties_and_late_release(self):
        plan = [task('C', 'B', 'A'), task('B'), task('A'), task('D')]
        events = [added(0, 'A', 'B', 'C'), added(20, 'D')]
        for tid, start, end in [('B', 0, 4), ('A', 0, 4), ('C', 4, 6), ('D', 20, 25)]:
            events += [event(start, tid, 'step_start', step='integrate'), event(end, tid, 'integrated')]
        events.sort(key=lambda e: e['ts'])
        report = telemetry.measure(plan, events)
        self.assertEqual(report['critical_path'], ['A', 'C'])
        self.assertEqual(report['duration_seconds'], 6)

    def test_waits_repeated_work_and_delivery_quality(self):
        events = [added(0, 'A')]
        def at(ts, name, **data):
            events.append(event(ts, 'A', name, **data))
        at(1, 'selected')
        at(2, 'step_start', step='develop')
        at(3, 'develop_start')
        at(6, 'service_wait', status='WAITING_QUOTA', next_attempt=9999)
        at(11, 'resumed')
        at(12, 'step_start', step='develop')
        at(13, 'develop_start')
        at(14, 'blocked', question='Q')
        at(21, 'answer')
        at(21, 'requeued')
        at(22, 'step_start', step='develop')
        at(23, 'develop_start')
        at(27, 'develop_done')
        for start in (28, 44):
            at(start, 'step_start', step='publish')
            at(start + 1, 'validation_start')
            at(start + 5, 'validation_ok')
            at(start + 6, 'published')
            at(start + 7, 'step_start', step='review')
            at(start + 8, 'review_start')
            at(start + 10, 'gate', verdict='APPROVED')
            at(start + 12, 'step_start', step='integrate')
            at(start + 15, 'refresh' if start == 28 else 'integrated')
        at(60, 'step_start', step='audit')
        at(64, 'audit_done', verdict='CHANGES_REQUIRED')
        report = telemetry.measure([task('A')], events)
        self.assertTrue(report['complete'])
        self.assertEqual(report['duration_seconds'], 59)
        self.assertEqual(report['seconds'], dict(development=8, review=4, validation=8, integration=6,
                                                publishing=4, setup=5, operator=7, quota=5, queue=12))
        self.assertEqual(report['base_changes'], 1)
        self.assertEqual(report['base_repeat_seconds'], 6)
        self.assertEqual(report['repeats'], dict(development=2, publishing=1, validation=1, review=1, integration=1))
        self.assertEqual(report['repeat_seconds'], 16)
        self.assertEqual(report['manual_interventions'], 1)
        self.assertEqual(report['audit_changes_requested'], 1)
        self.assertIsNone(report['post_integration_defects'])
        at(65, 'post_integration_defect')
        self.assertEqual(telemetry.measure([task('A')], events)['post_integration_defects'], 1)

    def test_only_the_first_recheck_after_refresh_is_due_to_the_update(self):
        events = [added(0, 'A')]
        for start in (0, 10, 20):
            events += [event(start, 'A', 'step_start', step='publish'),
                       event(start + 1, 'A', 'validation_start')]
            if start == 10:
                events += [event(13, 'A', 'validation_failed'),
                           event(14, 'A', 'step_start', step='develop'),
                           event(15, 'A', 'develop_start'), event(19, 'A', 'develop_done')]
                continue
            events += [event(start + 3, 'A', 'validation_ok'), event(start + 4, 'A', 'published'),
                       event(start + 5, 'A', 'step_start', step='review'),
                       event(start + 6, 'A', 'review_start'), event(start + 8, 'A', 'gate', verdict='APPROVED'),
                       event(start + 9, 'A', 'step_start', step='integrate'),
                       event(start + 10, 'A', 'refresh' if start == 0 else 'integrated')]
        report = telemetry.measure([task('A')], events)
        self.assertTrue(report['complete'])
        self.assertEqual(report['repeats']['validation'], 2)
        self.assertEqual(report['base_repeat_seconds'], 2)

    def test_answer_without_block_leaves_the_unknown_wait_unattributed(self):
        events = [added(0, 'A'), event(1, 'A', 'step_start', step='review'),
                  event(2, 'A', 'review_start'), event(4, 'A', 'gate', verdict='STOP'),
                  event(9, 'A', 'answer'), event(10, 'A', 'requeued'),
                  event(11, 'A', 'step_start', step='develop'), event(12, 'A', 'develop_start'),
                  event(14, 'A', 'develop_done'), event(15, 'A', 'step_start', step='integrate'),
                  event(16, 'A', 'integrated')]
        for replay in (False, True):
            with self.subTest(replay=replay):
                records = events[:5] + ([event(10, 'A', 'answer')] if replay else []) + events[5:]
                report = telemetry.measure([task('A')], records)
                self.assertFalse(report['complete'])
                self.assertIn('unmatched_boundary', report['tasks'][0]['issues'])
                self.assertEqual(report['manual_interventions'], 1)
                self.assertEqual(report['duration_seconds'], 16)
                self.assertEqual(report['unattributed_seconds'], 5)
                self.assertEqual(report['seconds'], dict(queue=4, setup=2, review=2, development=2, integration=1))

    def test_refresh_repeats_both_reviews_of_the_updated_candidate(self):
        def checks(start, sha, *, skip=False, verdict='APPROVED'):
            records = [event(start, 'A', 'step_start', step='publish'),
                       event(start + 1, 'A', 'validation_start'), event(start + 5, 'A', 'validation_ok'),
                       event(start + 6, 'A', 'published'), event(start + 7, 'A', 'step_start', step='review'),
                       event(start + 8, 'A', 'review_start'), event(start + 10, 'A', 'gate', sha=sha, verdict=verdict),
                       event(start + 11, 'A', 'step_start', step='review')]
            if skip:
                return records + [event(start + 12, 'A', 'second_review_skipped')]
            return records + [event(start + 12, 'A', 'review_start', second=True),
                              event(start + 15, 'A', 'gate', sha=sha, second=True, verdict='APPROVED')]

        for skip_before, skip_after, fix, expected, review_time in (
                (False, False, False, 9, 10), (True, False, False, 6, 7),
                (False, True, False, 6, 7), (False, False, True, 9, 15)):
            with self.subTest(skip_before=skip_before, skip_after=skip_after, fix=fix):
                events = [added(0, 'A'), *checks(0, 'original', skip=skip_before),
                          event(16, 'A', 'step_start', step='integrate'), event(17, 'A', 'refresh'),
                          *checks(18, 'updated', skip=skip_after, verdict='CHANGES_REQUIRED' if fix else 'APPROVED')]
                if fix:
                    events += [event(34, 'A', 'step_start', step='develop'), event(35, 'A', 'develop_done'),
                               *checks(36, 'corrected')]
                events += [event(52, 'A', 'step_start', step='integrate'), event(53, 'A', 'integrated')]
                report = telemetry.measure([task('A')], events)
                self.assertTrue(report['complete'])
                self.assertEqual(report['base_repeat_seconds'], expected)
                self.assertEqual(report['seconds']['review'], review_time)

    def test_whole_second_approval_matches_fractional_release_and_announcement(self):
        events = [added(10.25, 'A'), event(10.5, 'A', 'blocked', approval='first', stage='start'),
                  event(11, 'A', 'step_start', step='integrate'), event(12, 'A', 'integrated')]
        key = json.dumps([1, 'A', 'first', 'start'])
        report = telemetry.measure([task('A')], events, recorded={key: {'at': iso(10)}})
        self.assertTrue(report['complete'])
        self.assertEqual(report['manual_interventions'], 1)
        self.assertEqual(report['seconds']['queue'], 0.75)
        self.assertEqual(report['seconds'].get('operator', 0), 0)
        earlier = telemetry.measure([task('A')], events, recorded={key: {'at': iso(9)}})
        self.assertIn('missing_approval', earlier['tasks'][0]['issues'])
        self.assertEqual(earlier['manual_interventions'], 0)

    def test_second_review_needs_matching_candidate_evidence(self):
        events = [added(0, 'A')]
        for start, sha in ((0, 'original'), (10, 'updated')):
            events += [event(start, 'A', 'step_start', step='review'),
                       event(start + 2, 'A', 'gate', sha=sha, verdict='APPROVED'),
                       event(start + 3, 'A', 'step_start', step='review'),
                       event(start + 6, 'A', 'gate', sha=sha if start == 0 else 'other',
                             second=True, verdict='APPROVED'),
                       event(start + 7, 'A', 'step_start', step='integrate'),
                       event(start + 8, 'A', 'refresh' if start == 0 else 'integrated')]
        report = telemetry.measure([task('A')], events)
        self.assertFalse(report['complete'])
        self.assertIn('unmatched_second_review', report['tasks'][0]['issues'])
        self.assertEqual(report['base_repeat_seconds'], 2)
        self.assertEqual(report['seconds']['review'], 10)

    def test_concurrent_approvals_only_delay_a_ready_task_once(self):
        plan = [task('A'), task('B', 'A')]
        events = [added(1, 'A', 'B'), event(2, 'A', 'step_start', step='integrate'),
                  event(3, 'B', 'blocked', approval='first', stage='start'),
                  event(4, 'B', 'blocked', approval='second', stage='start'),
                  event(6, 'A', 'integrated'), event(11, 'B', 'step_start', step='integrate'),
                  event(15, 'B', 'integrated')]
        approvals = {json.dumps([1, 'B', key, 'start']): {'at': iso(ts)}
                     for key, ts in [('old', 0), ('first', 8), ('second', 10)]}
        report = telemetry.measure(plan, events, recorded=approvals)
        self.assertTrue(report['complete'])
        self.assertEqual(report['seconds'], dict(operator=4, queue=2, integration=8))
        self.assertEqual(report['manual_interventions_per_delivery'], 1)
        incomplete = telemetry.measure(plan, events, recorded={})
        self.assertFalse(incomplete['complete'])
        self.assertNotIn('operator', incomplete['seconds'])
        self.assertEqual(incomplete['unattributed_seconds'], 5)

    def test_missing_phase_boundaries_leave_a_gap_with_known_endpoints(self):
        events = [added(0, 'A'), event(3, 'A', 'step_start', step='develop'),
                  event(4, 'A', 'develop_start'), event(8, 'A', 'step_start', step='integrate'),
                  event(10, 'A', 'integrated')]
        report = telemetry.measure([task('A')], events)
        self.assertFalse(report['complete'])
        self.assertEqual(report['duration_seconds'], 10)
        self.assertEqual(report['seconds'], dict(queue=3, setup=1, integration=2))
        self.assertEqual(report['unattributed_seconds'], 4)

    def test_reused_id_and_plan_changes(self):
        events = [added(0, 'A'), event(1, 'A', 'step_start', step='develop'),
                  event(2, None, 'plan_installed', delta={'removed': ['A']}), added(5, 'A'),
                  event(6, 'A', 'step_start', step='integrate'),
                  event(8, None, 'plan_installed', delta={'changed': {'A': ['priority']}}),
                  event(9, 'A', 'integrated')]
        report = telemetry.measure([task('A')], events)
        self.assertTrue(report['complete'])
        self.assertEqual(report['duration_seconds'], 4)
        events[-2]['data']['delta']['changed']['A'] = ['depends_on']
        report = telemetry.measure([task('A')], events)
        self.assertFalse(report['complete'])
        self.assertIsNone(report['duration_seconds'])
        self.assertIn('plan_changed', report['tasks'][0]['issues'])

    def test_missing_dependency_is_not_a_zero_cost_predecessor(self):
        plan = [task('X', 'absent'), task('Y', 'Z'), task('Z', 'Y'), task('A'), task('B', 'A')]
        events = [added(0, 'X', 'Y', 'Z', 'A', 'B'), event(1, 'A', 'step_start', step='integrate'),
                  event(3, 'A', 'integrated'), event(4, 'B', 'step_start', step='develop'),
                  event(20, 'X', 'integrated')]
        report = telemetry.measure(plan, events)
        self.assertFalse(report['complete'])
        self.assertEqual(report['critical_path'], ['A'])
        self.assertEqual(report['duration_seconds'], 3)
        for row in report['tasks']:
            if row['id'] != 'A':
                self.assertIsNone(row['duration_seconds'])
                self.assertTrue(row['issues'])

    def test_open_invalid_and_backwards_observations(self):
        for events in ([], [event(1, 'A', 'step_start', step='develop')],
                       [event(2, 'A', 'step_start', step='integrate'), event(1, 'A', 'integrated')],
                       [event('bad', 'A', 'integrated')], [event(float('nan'), 'A', 'integrated')],
                       [event(3, [], 'gate'), event(4, 'A', [], step=[]), None]):
            with self.subTest(events=events):
                report = telemetry.measure([task('A')], [added(0, 'A'), *events])
                self.assertFalse(report['complete'])
                self.assertIsNone(report['duration_seconds'])
                self.assertEqual(report['critical_path'], [])
                json.dumps(report, allow_nan=False)

    def test_missing_release_duplicate_merge_and_equal_timestamps(self):
        body = [event(1, 'A', 'step_start', step='integrate'), event(1, 'A', 'integrated')]
        for records in (body, [added(0, 'A'), *body, event(2, 'A', 'integrated')]):
            report = telemetry.measure([task('A')], records)
            self.assertFalse(report['complete'])
            for key in ('duration_seconds', 'median_seconds', 'p90_seconds', 'manual_interventions_per_delivery'):
                self.assertIsNone(report[key])
        report = telemetry.measure([task('A')], [added(1, 'A'), *body])
        self.assertTrue(report['complete'])
        self.assertEqual(report['duration_seconds'], 0)

    def test_service_wait_counts_only_until_observed_resume(self):
        events = [added(0, 'A'), event(1, 'A', 'step_start', step='acquire'),
                  event(3, 'A', 'service_wait', status='TEMPORARILY_UNAVAILABLE', next_attempt=999),
                  event(6, 'A', 'resumed'), event(7, 'A', 'step_start', step='acquire'),
                  event(9, 'A', 'resumed'), event(10, 'A', 'step_start', step='integrate'),
                  event(11, 'A', 'integrated')]
        report = telemetry.measure([task('A')], events)
        self.assertTrue(report['complete'])
        self.assertEqual(report['seconds'], dict(acquisition=4, service=3, queue=3, integration=1))
        self.assertEqual(report['repeat_seconds'], 2)

    def test_skipped_second_review_is_not_repeated_agent_work(self):
        events = [added(0, 'A'), event(1, 'A', 'step_start', step='review'),
                  event(2, 'A', 'review_start'), event(4, 'A', 'gate', verdict='APPROVED'),
                  event(5, 'A', 'step_start', step='review'), event(6, 'A', 'second_review_skipped'),
                  event(7, 'A', 'step_start', step='integrate'), event(9, 'A', 'integrated')]
        report = telemetry.measure([task('A')], events)
        self.assertTrue(report['complete'])
        self.assertEqual(report['seconds']['review'], 2)
        self.assertEqual(report['repeat_seconds'], 0)
        self.assertNotIn('review', report['repeats'])

    def test_no_invented_end_after_restart_or_wrong_step(self):
        events = [added(0, 'A'), event(1, 'A', 'step_start', step='develop'),
                  event(2, 'A', 'develop_start'), event(100, None, 'start'),
                  event(101, 'A', 'develop_done'), event(102, 'A', 'step_start', step='integrate'),
                  event(103, 'A', 'integrated')]
        report = telemetry.measure([task('A')], events)
        self.assertFalse(report['complete'])
        self.assertNotIn('development', report['seconds'])
        self.assertEqual(report['seconds']['integration'], 1)
        self.assertLess(sum(report['seconds'].values()), 103)


class Integration(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.clock = FakeClock(100)
        for module in ('history', 'eventlog'):
            mock = patch(f'orchestrator.core.{module}._secret_values', return_value=[])
            mock.start()
            self.addCleanup(mock.stop)
        self.write('project.json', {})
        self.write('state/plan/current.json', {'tasks': [task('A')]})

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding='utf-8')

    def collect(self, **kw):
        return progress_report.collect(self.root, self.clock, timezone.utc, changed_files=None,
                                       home=self.root / 'home', **kw)

    def test_real_log_rotation_fractional_seconds_and_read_only_report(self):
        log = EventLog(self.root / 'logs', clock=self.clock, echo=False, activity_tz=timezone.utc, max_bytes=1)
        self.addCleanup(log.flush)
        log.info('PLAN', 'installed', event='plan_installed', delta={'added': ['A']})
        self.clock.advance(0.25)
        row = log.info('SCHEDULER', 'start', task='A', event='step_start', step='integrate')
        self.clock.advance(1.5)
        log.info('TASK', 'done', task='A', event='integrated')
        log.flush()
        self.assertEqual(row['ts'], iso(100))
        self.write('state/tasks/A.json', {'status': 'DONE', 'done_at': iso(self.clock.now())})
        self.write('state/service.json', {'counters': {'cost_usd': 2.5}})
        def snapshot():
            return {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        before = snapshot()
        model = self.collect()
        self.assertEqual(model['telemetry']['seconds'], {'queue': 0.25, 'integration': 1.5})
        for render in (progress_report.render_terminal, progress_report.render_html, progress_report.render_markdown):
            self.assertIn('Critical path', render(model))
            self.assertIn('1.75 s', render(model))
            self.assertIn('USD 2.50', render(model))
        self.assertEqual(snapshot(), before)
        with patch.object(progress_report._Reader, 'events', side_effect=AssertionError):
            self.assertNotIn('telemetry', self.collect(times=False))

    def test_legacy_log_and_partial_line_keep_task_order_and_state(self):
        self.write('state/plan/current.json', {'priorities': ['P1', 'P2'], 'tasks': [
            task('C', 'B'), dict(task('B'), priority='P2'), dict(task('A'), priority='P1')]})
        self.write('state/tasks/A.json', {'status': 'DONE', 'done_at': iso(15)})
        old = self.collect(times=False)
        records = [added(iso(1), 'A', 'B', 'C'), event(iso(4), 'A', 'step_start', step='integrate'),
                   event(iso(15), 'A', 'integrated')]
        (self.root / 'logs').mkdir()
        (self.root / 'logs/events.jsonl').write_text('\n'.join(map(json.dumps, records)) + '\n{', encoding='utf-8')
        new = self.collect()
        self.assertFalse(new['telemetry']['complete'])
        self.assertEqual(new['telemetry']['duration_seconds'], 14)
        self.assertIn('incomplete', progress_report.render_markdown(new))
        for key in ('next_up', 'progress', 'waiting'):
            self.assertEqual(old[key], new[key])
        self.assertEqual([t['id'] for t in new['next_up']], ['B'])

    def test_old_state_without_log_and_damaged_history_are_explicit(self):
        self.write('state/tasks/A.json', {'status': 'DONE', 'done_at': iso(15)})
        model = self.collect()
        self.assertIsNone(model['telemetry']['duration_seconds'])
        self.assertIn('Critical path unavailable', progress_report.render_markdown(model))
        records = [added(1, 'A'), event(15, 'A', 'integrated')]
        (self.root / 'logs').mkdir()
        log = self.root / 'logs/events.jsonl'
        log.write_text('\n'.join(map(json.dumps, records)), encoding='utf-8')
        model = self.collect()
        self.assertEqual(model['telemetry']['unattributed_seconds'], 14)
        self.assertIn('no recorded activity details 14 s', progress_report.render_html(model))
        records.insert(1, event(3, 'A', 'step_start', step='integrate'))
        log.write_text('\n'.join(map(json.dumps, records)) + '\n[]\n', encoding='utf-8')
        model = self.collect()
        self.assertFalse(model['telemetry']['complete'])
        self.assertEqual(model['telemetry']['tasks'][0]['issues'], [])
        self.assertTrue(any('activity history' in problem for problem in model['problems']))

    def test_first_step_in_progress_is_not_a_damaged_delivery(self):
        self.write('state/tasks/A.json', {'status': 'DEVELOPING', 'started': True, 'step': 'develop',
                                          'job': {'step': 'develop', 'started': 2}})
        records = [added(1, 'A'), event(2, 'A', 'step_start', step='develop'),
                   event(3, 'A', 'develop_start')]
        (self.root / 'logs').mkdir()
        (self.root / 'logs/events.jsonl').write_text('\n'.join(map(json.dumps, records)), encoding='utf-8')
        model = self.collect()
        self.assertIsNone(model['telemetry']['duration_seconds'])
        for render in (progress_report.render_terminal, progress_report.render_html, progress_report.render_markdown):
            text = render(model)
            self.assertIn('first merge', text)
            self.assertNotIn('Timing records are incomplete', text)

    def test_recording_and_reporting_do_not_change_real_selection(self):
        self.write('project.json', {
            'schema_version': 1, 'project': {'id': 'example'},
            'repositories': {'repo': {'url': str(self.root / 'unused'), 'integration_branches': {'dev': {}}}},
            'agents': {'writer': {'command': ['unused-writer']}, 'reader': {'command': ['unused-reader']}},
            'roles': {'author': 'writer', 'reviewer': 'reader'}})
        plan = [dict(t, repository='repo', integration_branch='dev', approval_required=[],
                     priority='P2' if t['id'] == 'A' else 'P1') for t in (task('A'), task('B'), task('C', 'A'))]
        self.write('state/plan/current.json', {'priorities': ['P1', 'P2'], 'tasks': plan})
        service = Service(self.root, self.clock, inline=True, echo=False)
        self.addCleanup(service.log.flush)
        service.log.activity_tz = timezone.utc

        def choices():
            return [(tid, step, hold.kind if hold else None)
                    for tid, _, _, step, hold in service.selection({}, probe=False)]

        before = choices()
        self.assertEqual(before, [('B', 'develop', None), ('C', 'develop', 'dep'), ('A', 'develop', None)])
        service.log.info('PLAN', 'installed', event='plan_installed', delta={'added': ['A', 'B', 'C']})
        service.log.info('SCHEDULER', 'start', task='A', event='step_start', step='integrate')
        self.clock.advance(5)
        service.log.info('TASK', 'merged', task='A', event='integrated')
        self.assertEqual(self.collect()['telemetry']['critical_path'], ['A'])
        self.assertEqual(choices(), before)
        self.assertEqual(service.store.tasks(), {})
