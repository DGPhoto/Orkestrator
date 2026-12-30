"""F02: an empty wizard project can start from an operator's queued plan."""
from contextlib import redirect_stdout
from unittest.mock import patch

from test_v03_support import ROOT, FakeProc, V03Case
from orchestrator import cli
from orchestrator.core import service
from orchestrator.core.util import FakeClock, read_json, write_json
from orchestrator.ui import commands, menu


class QueuedFirstPlan(V03Case):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.disk = self.instance / 'plan.json'
        self.state = self.instance / 'state'
        self.inbox = self.instance / 'control' / 'inbox'
        self.processed = self.instance / 'control' / 'processed'
        self.plan = read_json(ROOT / 'examples' / 'generic' / 'plan.json')
        write_json(self.disk, {'schema_version': 1, 'tasks': []})
        for mock in (patch('time.time', self.clock.now), patch('time.monotonic', self.clock.monotonic),
                     patch.object(service, 'Clock', return_value=self.clock)):
            mock.start()
            self.addCleanup(mock.stop)

    def queue(self, plan=None, who='human', **extra):
        rid = cli.post(self.instance, 'plan-apply', who,
                       {'plan': plan or self.plan, 'reason': 'Begin work', **extra})
        return self.inbox / f'{rid}.json'

    def start_project(self):
        """Run one engine turn in process, with external work disabled."""
        def first_turn(engine):
            try:
                engine.disk_free = lambda path: None
                with patch.object(engine, 'dispatch'), patch.object(engine.quota, 'check'):
                    engine.tick()
                return 0
            finally:
                engine.pipeline.git_logs.close()
                engine.release()

        def launch(argv, **kwargs):
            self.assertEqual(argv[5], 'supervise')
            with patch.object(service.Service, 'run_forever', first_turn), redirect_stdout(self.out):
                code = cli.main([*argv[3:5], 'start', *argv[6:]])
            return FakeProc(code=code)

        self.clock.advance(1)
        return self.ork('start', '--no-log-window', popen=launch, boot=1)

    def assert_installed_once(self, request):
        self.assertFalse(request.exists())
        record = read_json(self.processed / request.name)
        self.assertTrue(record['result']['ok'], record)
        self.assertEqual(record['request']['args']['plan'], self.plan)
        self.assertEqual(read_json(self.state / 'plan/current.json'), self.plan)
        self.assertEqual(read_json(self.state / 'service.json')['plan']['rev'], 1)
        revisions = list((self.state / 'plan/revisions').glob('*.json'))
        self.assertEqual(len(revisions), 1)
        self.assertEqual(read_json(revisions[0])['reason'], 'Begin work')

    def test_empty_wizard_plan_and_second_start(self):
        original = self.disk.read_bytes()
        request = self.queue()
        self.assertEqual(self.start_project(), 0, self.text)
        self.assertNotIn(commands.NO_TASKS, self.text)
        self.assertIn('running in the background', self.text)
        self.assert_installed_once(request)
        receipt = (self.processed / request.name).read_bytes()
        self.write_state('tasks/A1.json', {'id': 'A1', 'status': 'DONE', 'report': 'kept'})
        self.assertEqual(self.start_project(), 0, self.text)
        self.assert_installed_once(request)
        self.assertEqual((self.processed / request.name).read_bytes(), receipt)
        self.assertEqual(self.disk.read_bytes(), original)
        self.assertEqual(read_json(self.state / 'tasks/A1.json')['report'], 'kept')

    def test_failure_during_initialization_keeps_all_requests_for_retry(self):
        pause = cli.post(self.instance, 'pause', 'human', {})
        request = self.queue()
        before = {p.name: p.read_bytes() for p in self.inbox.glob('*.json')}
        with patch.object(service.Service, 'recover_tasks', side_effect=OSError('disk unavailable')):
            self.assertEqual(self.start_project(), 1, self.text)
        self.assertEqual({p.name: p.read_bytes() for p in self.inbox.glob('*.json')}, before)
        self.assertFalse((self.state / 'plan/current.json').exists())
        self.assertEqual(self.start_project(), 0, self.text)
        self.assert_installed_once(request)
        self.assertTrue(cli.processed_result(self.instance, pause)['ok'])
        self.assertTrue(read_json(self.state / 'service.json')['paused'])

    def test_failure_after_install_before_receipt_does_not_repeat_install(self):
        request = self.queue()
        before = request.read_bytes()
        with patch.object(service.Service, 'release_agents', side_effect=OSError('disk unavailable')):
            self.assertEqual(self.start_project(), 1, self.text)
        self.assertEqual(request.read_bytes(), before)
        self.assertFalse((self.processed / request.name).exists())
        self.assertEqual(read_json(self.state / 'service.json')['plan']['rev'], 1)
        self.assertEqual(self.start_project(), 0, self.text)
        self.assert_installed_once(request)

    def test_legacy_request_name_and_subsequent_plan_follow_queue_order(self):
        first = self.queue()
        legacy = first.rename(self.inbox / '20260101T000000000000Z-first.json')
        second_plan = read_json(ROOT / 'examples' / 'generic' / 'plan.json')
        second_plan['tasks'][0]['title'] = 'Updated'
        second = self.queue(second_plan, expected_sha=cli.plan_hash(self.plan))
        self.assertEqual(self.start_project(), 0, self.text)
        self.assertTrue((self.processed / legacy.name).exists(), self.text)
        self.assertTrue(cli.processed_result(self.instance, second.stem)['ok'])
        self.assertEqual(read_json(self.state / 'plan/current.json'), second_plan)
        self.assertEqual(read_json(self.state / 'service.json')['plan']['rev'], 2)
        self.assertEqual(self.start_project(), 0, self.text)
        self.assertEqual(read_json(self.state / 'service.json')['plan']['rev'], 2)

    def test_interrupted_journal_and_no_local_plan(self):
        self.disk.unlink()
        request = self.queue()
        with patch.object(service.Service, '_complete_plan_journal', side_effect=OSError('disk unavailable')):
            self.assertEqual(self.start_project(), 1, self.text)
        self.assertTrue(request.exists())
        self.assertTrue((self.state / 'plan/journal.json').exists())
        self.assertEqual(self.start_project(), 0, self.text)
        self.assert_installed_once(request)
        self.assertFalse((self.state / 'plan/journal.json').exists())
        self.assertFalse(self.disk.exists())

    def test_same_plan_also_on_disk_only_installed_once(self):
        write_json(self.disk, self.plan)
        request = self.queue()
        self.assertEqual(self.start_project(), 0, self.text)
        self.assert_installed_once(request)

    def test_changed_roles_are_checked_before_installing(self):
        project = self.instance / 'project.json'
        cfg = read_json(project)
        people = {'human': {'roles': ['operator']}, 'planner': {'roles': ['operator']}}
        cfg['governance'] = {'humans': people}
        write_json(project, cfg)
        request = self.queue(who='planner')
        before = request.read_bytes()
        people['planner']['roles'] = ['reader']
        write_json(project, cfg)
        self.assertEqual(self.start_project(), 1, self.text)
        self.assertEqual(request.read_bytes(), before)
        self.assertFalse((self.state / 'plan/current.json').exists())
        people['planner']['roles'] = ['operator']
        write_json(project, cfg)
        self.assertEqual(self.start_project(), 0, self.text)
        self.assert_installed_once(request)
        self.assertEqual(read_json(self.state / 'service.json')['plan']['by'], 'planner')

    def test_tampered_request_cannot_supply_tasks(self):
        request = self.queue()
        original = request.read_bytes()
        changed = read_json(request)
        changed['args']['plan']['tasks'][0]['title'] = 'Changed after signing'
        write_json(request, changed)
        self.assertEqual(self.ork('start', '--no-log-window'), 0)
        self.assertIn(commands.NO_TASKS, self.text)
        self.assertFalse(self.popen_calls)
        self.assertEqual(read_json(request), changed)
        request.write_bytes(original)
        self.assertEqual(self.start_project(), 0, self.text)
        self.assert_installed_once(request)

    def test_expected_revision_does_not_match_an_empty_project(self):
        request = self.queue(expected_sha='missing')
        before = request.read_bytes()
        self.assertEqual(self.start_project(), 1, self.text)
        self.assertEqual(request.read_bytes(), before)
        self.assertFalse((self.state / 'plan/current.json').exists())
        self.assertFalse((self.processed / request.name).exists())

    def test_corrected_plan_after_refused_start_keeps_both_original_requests(self):
        bad = self.queue({'schema_version': 1, 'tasks': [{'id': 'A1'}]})
        original = bad.read_bytes()
        self.assertEqual(self.start_project(), 1, self.text)
        self.assertEqual(bad.read_bytes(), original)
        self.assertFalse((self.processed / bad.name).exists())
        rejected = read_json(bad)
        good = self.queue()
        self.assertEqual(self.start_project(), 0, self.text)
        self.assert_installed_once(good)
        record = read_json(self.processed / bad.name)
        self.assertEqual(record['request'], rejected)
        self.assertFalse(record['result']['ok'])
        self.assertIn('required field', record['result']['error'])
        self.assertFalse(bad.exists())
        self.assertEqual(self.start_project(), 0, self.text)
        self.assert_installed_once(good)
        self.assertEqual(read_json(self.processed / bad.name), record)

    def test_empty_and_malformed_requests_do_not_hide_a_valid_plan(self):
        empty = self.queue({'schema_version': 1, 'tasks': []})
        malformed = self.queue({'schema_version': 1, 'tasks': [None]})
        good = self.queue()
        self.assertEqual(commands.tasks_to_approve(self.instance), 1)
        self.assertEqual(self.start_project(), 0, self.text)
        self.assertNotIn(commands.NO_TASKS, self.text)
        self.assert_installed_once(good)
        for request in (empty, malformed):
            self.assertFalse(cli.processed_result(self.instance, request.stem)['ok'])
            self.assertFalse(request.exists())
        self.assertIn('invalid format', cli.processed_result(self.instance, malformed.stem)['error'])

    def test_journal_failure_does_not_skip_to_the_next_plan(self):
        bad = self.queue({'schema_version': 1, 'tasks': []})
        first = self.queue()
        updated = read_json(ROOT / 'examples' / 'generic' / 'plan.json')
        updated['tasks'][0]['title'] = 'Updated'
        second = self.queue(updated)  # Also eligible for revision one if the first install were skipped.
        before = {p.name: p.read_bytes() for p in self.inbox.glob('*.json')}
        with patch.object(service.Service, '_complete_plan_journal', side_effect=ValueError('bad record')) as complete:
            self.assertEqual(self.start_project(), 1, self.text)
        complete.assert_called_once()
        self.assertEqual({p.name: p.read_bytes() for p in self.inbox.glob('*.json')}, before)
        self.assertFalse(list(self.processed.glob('*.json')))
        self.assertEqual(read_json(self.state / 'plan/journal.json')['new_sha'], cli.plan_hash(self.plan))
        self.assertEqual(self.start_project(), 0, self.text)
        self.assertFalse(cli.processed_result(self.instance, bad.stem)['ok'])
        self.assertEqual(cli.processed_result(self.instance, first.stem)['message'], 'revision 1')
        self.assertEqual(cli.processed_result(self.instance, second.stem)['message'], 'revision 2')
        self.assertEqual(read_json(self.state / 'plan/current.json'), updated)

    def test_only_empty_request_explains_how_to_send_a_correction(self):
        empty = self.queue({'schema_version': 1, 'tasks': []})
        original = empty.read_bytes()
        self.assertEqual(self.start_project(), 1, self.text)
        self.assertEqual(empty.read_bytes(), original)
        self.assertFalse((self.processed / empty.name).exists())
        message = commands.start_refusal(self.text.splitlines())
        self.assertIn('plan apply', message)
        self.assertIn('ork start', message)

    def test_approval_before_plan_cannot_start_a_future_task(self):
        project = self.instance / 'project.json'
        write_json(project, {**read_json(project), 'autonomy': 'supervised'})
        approval = {'id': 'START', 'task': 'A1', 'stage': 'start'}
        early = cli.post(self.instance, 'approve', 'human', approval)
        request = self.queue()
        self.assertEqual(self.start_project(), 0, self.text)
        self.assert_installed_once(request)
        self.assertFalse(cli.processed_result(self.instance, early)['ok'])
        self.assertEqual(read_json(self.state / 'approvals.json', {}), {})
        pending, = menu.pending_approvals(self.instance)
        self.assertEqual((pending['task'], pending['id'], pending['rev']), ('A1', 'START', 1))
        later = cli.post(self.instance, 'approve', 'human', approval)
        self.assertEqual(self.start_project(), 0, self.text)
        self.assertTrue(cli.processed_result(self.instance, later)['ok'])
        self.assertEqual(menu.pending_approvals(self.instance), [])

    def test_interrupted_install_does_not_retarget_earlier_commands_on_retry(self):
        project = self.instance / 'project.json'
        write_json(project, {**read_json(project), 'autonomy': 'supervised'})
        stale = self.queue(expected_sha=cli.plan_hash(self.plan))
        early = cli.post(self.instance, 'approve', 'human', {'id': 'START', 'task': 'A1'})
        scope = cli.post(self.instance, 'scope-add', 'human',
                         {'task': 'A1', 'paths': ['extra/*'], 'reason': 'More files'})
        pause = cli.post(self.instance, 'pause', 'human', {})
        good = self.queue()
        before = {p.name: p.read_bytes() for p in self.inbox.glob('*.json')}
        with patch.object(service.Service, 'release_agents', side_effect=OSError('disk unavailable')):
            self.assertEqual(self.start_project(), 1, self.text)
        self.assertEqual({p.name: p.read_bytes() for p in self.inbox.glob('*.json')}, before)
        self.assertFalse(list(self.processed.glob('*.json')))
        self.assertEqual(read_json(self.state / 'service.json')['plan']['rev'], 1)
        self.assertEqual(self.start_project(), 0, self.text)
        self.assert_installed_once(good)
        for rid in (stale.stem, early, scope):
            self.assertFalse(cli.processed_result(self.instance, rid)['ok'])
        self.assertIn('expected', cli.processed_result(self.instance, stale.stem)['error'])
        self.assertEqual(read_json(self.state / 'approvals.json', {}), {})
        self.assertTrue(cli.processed_result(self.instance, pause)['ok'])
        self.assertTrue(read_json(self.state / 'service.json')['paused'])

    def test_old_marker_after_crash_protects_first_revision_from_earlier_scope_change(self):
        scope = cli.post(self.instance, 'scope-add', 'human',
                         {'task': 'A1', 'paths': ['extra/*'], 'reason': 'More files'})
        request = self.queue()
        with patch.object(service.Service, 'release_agents', side_effect=OSError('disk unavailable')):
            self.assertEqual(self.start_project(), 1, self.text)
        saved = read_json(self.state / 'service.json')
        saved['first_plan_request'] = {'name': request.name, 'sig': read_json(request)['sig']}
        write_json(self.state / 'service.json', saved)
        later = cli.post(self.instance, 'priority-set', 'human',
                         {'task': 'A1', 'priority': 'P2', 'reason': 'Change order'})
        self.assertEqual(self.start_project(), 0, self.text)
        self.assertFalse(cli.processed_result(self.instance, scope)['ok'])
        self.assertEqual(cli.processed_result(self.instance, request.stem)['message'], 'revision 1')
        self.assertEqual(cli.processed_result(self.instance, later)['message'], 'revision 2')
        task, = read_json(self.state / 'plan/current.json')['tasks']
        self.assertEqual(task['allowed_paths'], self.plan['tasks'][0]['allowed_paths'])
        self.assertEqual(task['priority'], 'P2')

    def test_damaged_request_after_install_cannot_revive_an_earlier_approval(self):
        project = self.instance / 'project.json'
        write_json(project, {**read_json(project), 'autonomy': 'supervised'})
        early = cli.post(self.instance, 'approve', 'human', {'id': 'START', 'task': 'A1'})
        request = self.queue()
        with patch.object(service.Service, 'release_agents', side_effect=OSError('disk unavailable')):
            self.assertEqual(self.start_project(), 1, self.text)
        changed = read_json(request)
        changed['args']['reason'] = 'Changed after signing'
        write_json(request, changed)
        self.assertEqual(self.start_project(), 0, self.text)
        self.assertFalse(cli.processed_result(self.instance, request.stem)['ok'])
        self.assertFalse(cli.processed_result(self.instance, early)['ok'])
        self.assertEqual(read_json(self.state / 'approvals.json', {}), {})
        self.assertEqual(read_json(self.state / 'service.json')['plan']['rev'], 1)
        pending, = menu.pending_approvals(self.instance)
        self.assertEqual((pending['task'], pending['id']), ('A1', 'START'))

    def test_plan_arriving_during_lock_acquisition_is_seen(self):
        acquire = service.Service.acquire

        def acquire_and_queue(engine):
            acquire(engine)
            self.queue()

        def stop_before_control(engine):
            engine.pipeline.git_logs.close()
            engine.release()
            return 0

        with patch.object(service.Service, 'acquire', acquire_and_queue), \
                patch.object(service.Service, 'run_forever', stop_before_control), \
                redirect_stdout(self.out):
            code = cli.main(['--instance', str(self.instance), 'start', '--approve-plan'])
        self.assertEqual(code, 0, self.text)
        request, = self.inbox.glob('*.json')
        self.assertEqual(self.start_project(), 0, self.text)
        self.assert_installed_once(request)

    def test_apply_file_while_stopped_and_show_ready_task(self):
        source = self.root / 'incoming.json'
        write_json(source, self.plan)
        with patch.object(commands, 'System', return_value=self.system()), redirect_stdout(self.out):
            code = cli.main(['--instance', str(self.instance), 'plan', 'apply', str(source),
                             '--reason', 'Begin work'])
        self.assertEqual(code, 0, self.text)
        self.assertIn('queued', self.text)
        source.unlink()
        request, = self.inbox.glob('*.json')
        self.assertEqual(self.ork('status', boot=1, read_limits=lambda *args: {}), 0)
        self.assertIn('Tasks: 1 ready for the first start', self.text)
        self.assertEqual(self.start_project(), 0, self.text)
        self.assert_installed_once(request)

    def test_new_request_for_the_same_content_is_distinct_after_a_crash(self):
        first = self.queue()
        with patch.object(service.Service, 'release_agents', side_effect=OSError('disk unavailable')):
            self.assertEqual(self.start_project(), 1, self.text)
        second = self.queue(expected_sha=cli.plan_hash(self.plan))
        self.assertEqual(self.start_project(), 0, self.text)
        self.assertEqual(cli.processed_result(self.instance, first.stem)['message'], 'revision 1')
        self.assertEqual(cli.processed_result(self.instance, second.stem)['message'], 'revision 2')
        self.assertEqual(read_json(self.state / 'plan/current.json'), self.plan)
        self.assertEqual(read_json(self.state / 'service.json')['plan']['rev'], 2)
