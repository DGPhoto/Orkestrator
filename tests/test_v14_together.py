"""V14: two real engines (with simulated assistants) at the same time, the move of a project out of the program folder,
the port of the checks, the update and the installation with several projects."""
import errno
import io
import json
import os
import sys
import threading
import unittest
from datetime import timezone
from pathlib import Path
from unittest.mock import patch

from helpers import Env, git  # noqa: I001  (sets up the test environment first)
import test_v11_parent as parents
from test_v07_support import V07Case
from test_v07_support import installer
from orchestrator.core import controlauth, multiproject, validation
from orchestrator.core.gitops import git_config_fingerprint
from orchestrator.core.service import InstanceBusy, Service
from orchestrator.core.util import INSTALL_MANIFEST, INSTALL_USERS, ProcessLock, is_locked, read_json, write_json
from orchestrator.ui import commands, projects, updates
from supervisor_runtime.updates import pointer_record


class Engines(Env):
    """Projects with their files in a folder of the person, and Orkestrator's files in another one."""

    def setUp(self):
        quick = patch.object(os, 'fsync', lambda fd: None)      # no sudden power loss here: do not wait for the disk
        quick.start()
        self.addCleanup(quick.stop)
        super().setUp()
        self.root = self.root.resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.engine = self.root / 'engine'
        self.engine.mkdir()
        self.out = io.StringIO()
        self.set_scenario({'code': [{'write': {'src/a.txt': 'A'}, 'status': 'DONE'}] * 4,
                           'review': [{'verdict': 'APPROVED'}] * 4})

    def system(self, **over):
        return commands.System(**{**dict(
            platform=sys.platform, env={'XDG_CONFIG_HOME': str(self.root / 'config'), 'APPDATA': str(self.root / 'roaming')},
            home_dir=self.home, stdout=self.out, stderr=self.out, stdin=io.StringIO(), engine=self.engine,
            now=self.clock.now, sleep=self.clock.advance, tz=timezone.utc, cwd=self.root), **over})

    def ork(self, *args):
        self.out.seek(0)
        self.out.truncate()
        return commands.main(list(args), self.system())

    def make(self, name, parent):
        files = self.root / 'files' / name
        (files / 'src').mkdir(parents=True)
        (files / 'base.txt').write_text(name, encoding='utf-8')
        instance = parent / name
        instance.mkdir(parents=True)
        data = self.project(repositories={'app': {'integration_branches': {'main': {}}}},
                            storage={'mode': 'local', 'project_dir': str(files), 'scan_seconds': 0})
        data['project'] = {'id': name, 'name': name}
        write_json(instance / 'project.json', data)
        write_json(instance / 'plan.json', {'schema_version': 1, 'tasks': [self.task('T1', ['src/*'], branch='main')]})
        return instance, files

    def begin(self, instance, approve=True):
        svc = Service(instance, clock=self.clock, inline=True, echo=False)
        svc.start('op' if approve else None)
        self.addCleanup(svc.release)
        return svc

    def finish(self, *services):
        for _ in range(40):
            if all((s.store.task('T1') or {}).get('status') == 'DONE' for s in services):
                break
            for s in services:
                s.tick()
            self.clock.advance(1)
        for s in services:
            self.assertEqual(s.store.task('T1')['status'], 'DONE', s.store.task('T1'))


class TwoEngines(Engines):
    def test_each_completes_its_task_without_touching_the_other(self):
        ctx = self.system()
        made = {n: self.make(n, projects.new_instance_dir(ctx, n).parent) for n in ('one', 'two')}
        services = [self.begin(instance) for instance, _ in made.values()]
        for instance, _ in made.values():
            self.assertTrue(is_locked(instance / 'instance.lock'))
            with self.assertRaises(InstanceBusy):
                Service(instance, clock=self.clock, inline=True, echo=False).start(None)
            projects.remember(ctx, instance)
        self.assertEqual(self.ork('status', '--all'), 0, self.out.getvalue())
        self.assertIn('Projects: 2, 2 running', self.out.getvalue())
        self.finish(*services)
        for _ in range(3):
            for s in services:
                s.tick()
        for name, (instance, files) in made.items():
            other = 'two' if name == 'one' else 'one'
            self.assertEqual((files / 'src' / 'a.txt').read_text(encoding='utf-8'), 'A')
            self.assertEqual((files / 'base.txt').read_text(encoding='utf-8'), name)
            for path in (instance / 'logs' / 'activity.log', instance / 'state' / 'service.json'):
                text = path.read_text(encoding='utf-8')
                self.assertNotIn(str(made[other][0]), text)
            self.assertIn('Task T1 finished and merged.', (instance / 'logs' / 'activity.log').read_text(encoding='utf-8'))
        self.assertEqual(self.ork('log', '--all', '--no-follow', '--lines', '200'), 0)
        for name in made:
            self.assertRegex(self.out.getvalue(), rf'(?m)^\[{name}\] .*Task T1 finished and merged\.')
        # Stopping one leaves the other at work.
        services[0].shutdown()
        self.assertFalse(is_locked(made['one'][0] / 'instance.lock'))
        self.assertTrue(is_locked(made['two'][0] / 'instance.lock'))
        services[1].tick()
        services[1].shutdown()


class Move(Engines):
    """A project of a version before V14, stopped in the middle of a task."""

    def setUp(self):
        super().setUp()
        self.old, self.files = self.make('mine', self.engine / 'instances')
        svc = self.begin(self.old)
        for _ in range(40):
            svc.tick()
            self.clock.advance(1)
            if svc.store.task('T1')['step'] in ('review', 'validate'):
                break
        self.assertNotEqual(svc.store.task('T1')['status'], 'DONE')
        self.assertTrue((self.old / 'worktrees' / 'T1' / 'repo').is_dir())
        self.head = svc.store.task('T1')['expected_head']
        svc.shutdown()
        self.key = controlauth.control_key(self.old)
        self.new = projects.new_instance_dir(self.system(), 'mine')

    def check(self):
        """The project works from its new place, from where it was."""
        self.assertFalse(self.old.exists())
        self.assertEqual(controlauth.control_key(self.new, create=False), self.key)
        config = (self.new / 'worktrees' / 'T1' / 'repo' / '.git' / 'config').read_text(encoding='utf-8')
        self.assertNotIn(str(self.old), config)
        self.assertEqual([(n, p) for n, p in projects.known(self.system())], [('mine', self.new)])
        svc = self.begin(self.new, approve=False)
        self.assertEqual(svc.store.task('T1')['expected_head'], self.head)
        self.finish(svc)
        for _ in range(3):
            svc.tick()
        self.assertEqual((self.files / 'src' / 'a.txt').read_text(encoding='utf-8'), 'A')
        self.assertEqual([q for q in read_json(self.new / 'questions' / 'questions.json', {'items': []})['items']
                          if q['status'] == 'open'], [])
        svc.shutdown()

    def test_only_after_a_yes(self):
        self.assertEqual(self.ork('projects'), 0)
        self.assertIn('ork projects --move', self.out.getvalue())
        self.assertEqual(self.ork('projects', '--move'), 1)
        self.assertIn('Add --yes', self.out.getvalue())
        self.assertTrue((self.old / 'project.json').is_file())
        self.assertEqual(self.ork('projects', '--move', '--yes'), 0, self.out.getvalue())
        self.check()

    def test_to_another_disk(self):
        real = os.rename

        def rename(a, b):
            if Path(a) == self.old:
                raise OSError(errno.EXDEV, 'another disk')
            return real(a, b)
        with patch.object(projects.os, 'rename', rename):
            self.assertEqual(self.ork('projects', '--move', 'mine', '--yes'), 0, self.out.getvalue())
        self.check()

    def test_a_copy_that_is_not_equal_keeps_the_original(self):
        def rename(a, b):
            raise OSError(errno.EXDEV, 'another disk')
        trees = iter([{'a': '1'}, {'a': '2'}])
        with patch.object(projects.os, 'rename', rename), patch.object(projects, '_tree', lambda f: next(trees)):
            self.assertEqual(self.ork('projects', '--move', '--yes'), 1)
        self.assertIn('the original was kept', self.out.getvalue())
        self.assertTrue((self.old / 'project.json').is_file())
        self.assertFalse(self.new.exists())
        self.assertEqual(list(self.new.parent.iterdir()), [])
        self.assertEqual(self.ork('projects', '--move', '--yes'), 0, self.out.getvalue())
        self.check()

    def test_interrupted_after_each_step_it_is_finished_by_the_next_command(self):
        for name in ('settle', 'write_json', 'home.set_default_instance'):
            with self.subTest(step=name):
                case = Move('test_only_after_a_yes')
                self.addCleanup(case.doCleanups)
                case.setUp()
                ctx = case.system()
                ctx.settings.parent.mkdir(parents=True, exist_ok=True)
                ctx.settings.write_text(json.dumps({'default_instance': str(case.old)}), encoding='utf-8')
                with patch(f'orchestrator.ui.projects.{name}', side_effect=KeyboardInterrupt), \
                        self.assertRaises(KeyboardInterrupt):
                    projects.move_instance(ctx, case.old, case.new)
                self.assertTrue((case.new / 'project.json').is_file())
                self.assertEqual(case.ork('projects'), 0, case.out.getvalue())
                self.assertEqual(json.loads(ctx.settings.read_text(encoding='utf-8'))['default_instance'], str(case.new))
                case.check()

    def test_interrupted_before_it_began_a_new_project_with_that_name_does_not_replace_it(self):
        ctx = self.system()
        with patch.object(projects.os, 'rename', side_effect=KeyboardInterrupt), \
                patch.object(projects, '_moves', lambda registry: {}), self.assertRaises(KeyboardInterrupt):
            projects.move_instance(ctx, self.old, self.new)
        projects.update(ctx, lambda registry: registry.extra.__setitem__('moving', {str(self.old): str(self.new)}))
        self.make('other', self.new.parent)
        os.rename(self.new.parent / 'other', self.new)          # another project, created before the next command
        before = (self.new / 'project.json').read_bytes()
        self.assertEqual(self.ork('projects'), 0, self.out.getvalue())
        self.assertTrue((self.old / 'state' / 'tasks' / 'T1.json').is_file())
        self.assertEqual((self.new / 'project.json').read_bytes(), before)

    def test_a_copy_interrupted_before_the_original_was_removed(self):
        ctx, real = self.system(), os.rename

        def rename(a, b):
            if Path(a) == self.old:
                raise OSError(errno.EXDEV, 'another disk')
            return real(a, b)
        with patch.object(projects.os, 'rename', rename), \
                patch.object(projects, 'settle', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            projects.move_instance(ctx, self.old, self.new)
        self.assertTrue((self.old / 'project.json').is_file())
        self.assertEqual(self.ork('projects'), 0, self.out.getvalue())
        self.assertEqual(list(self.new.glob('copied-from*')), [])
        self.check()

    def test_a_running_project_is_not_moved(self):
        lock = ProcessLock(self.old / 'instance.lock')
        self.assertTrue(lock.try_acquire())
        self.assertEqual(self.ork('projects', '--move', '--yes'), 1)
        lock.release()
        self.assertIn('It is running', self.out.getvalue())
        self.assertTrue((self.old / 'project.json').is_file())
        self.assertFalse(self.new.exists())

    def test_settings_of_git_changed_by_others_are_still_found(self):
        repo = self.old / 'worktrees' / 'T1' / 'repo'
        git(repo, 'config', 'core.hooksPath', 'evil')
        self.assertEqual(self.ork('projects', '--move', '--yes'), 0, self.out.getvalue())
        moved = self.new / 'worktrees' / 'T1' / 'repo'
        recorded = read_json(self.new / 'state' / 'tasks' / 'T1.json')['git_config_fp']
        self.assertNotEqual(recorded, git_config_fingerprint(moved))
        git(moved, 'config', '--unset', 'core.hooksPath')
        self.assertEqual(recorded, git_config_fingerprint(moved), 'only the change of the other person is refused')


class Port(unittest.TestCase):
    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {'ORCH_KEY_DIR': tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def test_the_second_project_waits_for_its_turn(self):
        first = validation.port_lock(8123)
        waits = []

        def sleep(seconds):
            waits.append(seconds)
            first.release()
        second = validation.port_lock(8123, sleep=sleep)
        self.assertEqual(len(waits), 1)
        other = validation.port_lock(8124, sleep=lambda s: self.fail('another port does not wait'))
        second.release()
        other.release()

    def test_a_stop_ends_the_wait(self):
        first = validation.port_lock(8123)
        self.addCleanup(first.release)
        cancel = threading.Event()
        cancel.set()
        step = {'name': 'web', 'command': ['never-started'], 'port': 8123, 'url': 'http://127.0.0.1:8123'}
        self.assertEqual(validation.http_smoke(step, '.', '.', {}, cancel)['tail'], 'cancelled')


class Update(parents.World):
    """The projects are outside the program folder: only the uses of the installation and the list name them."""
    listed = False

    def instance(self, name):
        return self.base.parent / 'data' / name

    def make_parent(self, name):
        parent = super().make_parent(name)
        source = parent.others.__self__
        if self.listed:
            source.registry = self.base.parent / 'projects.json'
            data = read_json(source.registry, {'version': 1, 'last_used': None, 'projects': {}})
            data['projects'][name] = {'instance': str(self.instance(name)), 'project_dir': None, 'last_used': None}
            write_json(source.registry, data)
        else:
            write_json(self.base / INSTALL_USERS / f'{name}.json', {'pid': os.getpid(), 'instance': str(self.instance(name))})
        return parent

    def test_only_between_two_steps_of_both_and_both_start_again(self):
        self.work = {'alpha': ['a1', 'a2'], 'beta': ['b1', 'b2']}
        self.turn(4)
        self.publish('4.0.0', 1)
        self.turn(20)
        self.engines['alpha'].step = None
        self.turn(200)
        self.assertIsNone(pointer_record(self.root), 'changed while beta was in the middle of a step')
        self.engines['beta'].step = None
        self.until(lambda: self.versions() == {'alpha': '4.0.0', 'beta': '4.0.0'})
        self.until(lambda: all('Updated to 4.0.0.' in self.log(n) for n in self.names))
        self.assertIn(('alpha', 'a2', '4.0.0'), self.steps)
        self.assertIn(('beta', 'b2', '4.0.0'), self.steps)


class UpdateFromTheList(Update):
    listed = True


class ListedProjects(unittest.TestCase):
    def test_a_project_of_another_installation_does_not_hold_this_one(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        entries = {}
        for name in ('mine', 'foreign', 'still'):
            write_json(root / name / 'project.json', {})
            entries[name] = {'instance': str(root / name), 'project_dir': None, 'last_used': None}
        for name in ('mine', 'foreign'):
            lock = ProcessLock(root / name / 'instance.lock')
            self.assertTrue(lock.try_acquire())
            self.addCleanup(lock.release)
        write_json(root / 'projects.json', {'version': 1, 'last_used': None, 'projects': entries})
        base = root / 'engine'
        write_json(base / INSTALL_MANIFEST, {})
        write_json(base / INSTALL_USERS / 'u.json', {'pid': 1, 'instance': str(root / 'mine')})
        found = updates.project_folders(base, {}, root / 'none.json', lambda pid: True, registry=root / 'projects.json')
        self.assertEqual([p.name for p in found], ['mine', 'still'])
        write_json(base / INSTALL_USERS / 'u.json', {})             # a use that says nothing: in doubt, all of them
        found = updates.project_folders(base, {}, root / 'none.json', lambda pid: True, registry=root / 'projects.json')
        self.assertEqual({p.name for p in found}, {'mine', 'foreign', 'still'})
        self.assertTrue(multiproject.active_projects(found))


class Installation(V07Case):
    def setUp(self):
        super().setUp()
        self.first = self.make_project(self.root / 'data' / 'first')
        self.second = self.make_project(self.root / 'data' / 'second')
        ctx = self.computer()
        path = projects.registry_file(ctx)
        write_json(path, {'version': 1, 'last_used': 'first', 'projects': {
            p.name: {'instance': str(p), 'project_dir': None, 'last_used': None} for p in (self.first, self.second)}})
        self.words = ('--target', str(self.target), '--yes', '--no-path', '--no-shortcuts', '--no-third-party')
        self.assertEqual(self.install(*self.words), 0, self.text)

    def test_refused_with_the_names_of_all_the_running_projects(self):
        locks = [ProcessLock(p / 'instance.lock') for p in (self.first, self.second)]
        for lock in locks:
            self.assertTrue(lock.try_acquire())
        for words in (self.words, ('--uninstall', *self.words)):
            self.assertEqual(self.install(*words), installer.EXIT_BUSY)
            self.assertIn(str(self.first), self.text)
            self.assertIn(str(self.second), self.text)
        locks[0].release()
        self.assertEqual(self.install(*self.words), installer.EXIT_BUSY)
        self.assertNotIn(str(self.first), self.text)
        locks[1].release()
        self.assertEqual(self.install(*self.words), 0, self.text)

    def test_the_projects_are_never_touched(self):
        def content():
            return {p.relative_to(self.root): p.read_bytes() for p in (self.root / 'data').rglob('*')
                    if p.is_file() and p.suffix != '.lock'}
        before = content()
        self.assertEqual(self.install(*self.words), 0, self.text)
        self.assertEqual(self.install('--uninstall', *self.words), 0, self.text)
        self.assertEqual(content(), before)

    def test_it_says_how_to_move_the_projects_inside(self):
        self.make_project(self.target / 'instances' / 'old')
        self.assertEqual(self.install(*self.words), 0, self.text)
        self.assertIn('projects --move', self.text)
        self.assertTrue((self.target / 'instances' / 'old' / 'project.json').is_file())


del Env     # its own tests must not run here

if __name__ == '__main__':
    unittest.main()
