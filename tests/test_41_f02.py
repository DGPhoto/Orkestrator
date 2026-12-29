"""F02: an empty wizard project can start from an operator's queued plan."""
from contextlib import redirect_stdout
from unittest.mock import patch

from test_v03_support import ROOT, FakeProc, V03Case
from orchestrator import cli
from orchestrator.core import service
from orchestrator.core.util import FakeClock, read_json, write_json
from orchestrator.ui import commands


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
