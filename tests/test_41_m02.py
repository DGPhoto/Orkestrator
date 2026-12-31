"""M02 (D23): one menu window, one project. The first question, the binding of the window, its title and header."""
import dataclasses
import json
import os
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch

from test_v14_projects import Case  # noqa: I001  (sets up the test environment first)
from test_v04_menu import Terminal
from orchestrator.core.util import ProcessLock
from orchestrator.ui import commands, projects
from orchestrator.ui import project_binding as pb


def files(folder):
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob('*'))


class BindingCase(Case):
    def setUp(self):
        super().setUp()
        self.identify(self.alpha, 'alpha-id', 'Alpha app')
        self.identify(self.beta, 'beta-id', 'Beta app')
        self.register(self.alpha, self.beta)
        self.ctx = self.system()

    def identify(self, folder, pid, name):
        path = folder / 'project.json'
        data = json.loads(path.read_text(encoding='utf-8'))
        data['project'] = {'id': pid, 'name': name}
        path.write_text(json.dumps(data), encoding='utf-8')

    def entry(self, name):
        [found] = [e for c in pb.load_choices(self.ctx) for e in c.entries if e.name == name]
        return found

    def bind(self, name='Alpha app'):
        return self.entry(name).binding

    def names(self, choice):
        return [e.name for e in choice.entries]

    def assert_lost(self, binding, state, *words):
        """Every view and action is refused before it runs; the message explains and leads to the first question."""
        ran = []
        with self.assertRaises(pb.BindingLost) as lost:
            binding.run(lambda a, ctx: ran.append(a), self.ctx)
        self.assertEqual(ran, [])
        self.assertEqual(lost.exception.check.state, state)
        for word in (f'"{binding.name}"', str(binding.folder), pb.CHOOSE_AGAIN, *words):
            self.assertIn(word, str(lost.exception))
        return lost.exception.check


class FirstQuestion(BindingCase):
    def test_each_choice_lists_only_suitable_projects(self):
        self.run_engine(self.beta)
        choices = pb.load_choices(self.ctx)
        self.assertEqual([c.key for c in choices], [pb.CREATE, pb.LAUNCH, pb.ATTACH])
        self.assertEqual(self.names(choices.create), [])
        self.assertEqual(self.names(choices.launch), ['Alpha app'])
        self.assertEqual(self.names(choices.attach), ['Beta app'])
        self.assertEqual(choices.unclear, ())

    def test_a_supervised_or_starting_project_is_attached_never_launched(self):
        lock = ProcessLock(self.alpha / 'supervisor.lock')
        self.assertTrue(lock.try_acquire())
        self.addCleanup(lock.release)
        self.state(self.beta, 'launcher.json', {'pid': 77, 'epoch': self.clock.t - 1})
        choices = pb.load_choices(self.system(pid_alive=lambda pid: pid == 77))
        self.assertEqual(self.names(choices.launch), [])
        self.assertEqual([(e.name, e.state) for e in choices.attach.entries],
                         [('Alpha app', 'running'), ('Beta app', 'starting')])

    def test_without_projects_only_the_creation_is_available(self):
        shutil.rmtree(self.alpha)
        shutil.rmtree(self.beta)
        choices = pb.load_choices(self.ctx)
        self.assertEqual([c.available for c in choices], [True, False, False])
        self.assertTrue(choices.launch.empty and choices.attach.empty)

    def test_looking_at_the_projects_writes_nothing(self):
        before = files(self.root)
        pb.load_choices(self.ctx)
        self.assertEqual(files(self.root), before)

    def test_a_project_that_cannot_be_examined_is_shown_apart(self):
        real = pb._engine_state

        def state(folder, ctx):
            if folder == self.alpha:
                raise PermissionError(13, 'no')
            return real(folder, ctx)
        with patch.object(pb, '_engine_state', state):
            choices = pb.load_choices(self.ctx)
        self.assertEqual(self.names(choices.launch), ['Beta app'])
        self.assertEqual(self.names(choices.attach), [])
        [entry] = choices.unclear
        self.assertIn('"Alpha app" could not be examined (there is no permission', entry.problem)

    def test_projects_with_the_same_name_can_be_told_apart(self):
        self.identify(self.beta, 'beta-id', 'ALPHA app')
        self.assertEqual(self.names(pb.load_choices(self.ctx).launch), ['Alpha app (alpha)', 'ALPHA app (beta)'])


class Selecting(BindingCase):
    def test_attaching_never_starts_an_engine(self):
        lock = self.run_engine(self.alpha)
        entry = self.entry('Alpha app')
        chosen = pb.attach(self.ctx, entry)
        self.assertEqual((chosen.start, chosen.binding), (False, entry.binding))
        lock.release()                              # it stops between the list and the answer
        with self.assertRaises(commands.Stop) as stop:
            pb.attach(self.ctx, entry)
        self.assertNotIsInstance(stop.exception, pb.BindingLost)
        self.assertIn('Nothing was started', str(stop.exception))
        self.assertEqual((self.popen_calls, self.run_calls, self.window_calls), ([], [], []))

    def test_launching_is_only_for_a_project_still_stopped(self):
        entry = self.entry('Alpha app')
        self.assertTrue(pb.launch(self.ctx, entry).start)
        self.run_engine(self.alpha)                 # started from another window
        with self.assertRaises(commands.Stop) as stop:
            pb.launch(self.ctx, entry)
        self.assertIn('already working', str(stop.exception))
        self.assertEqual(self.popen_calls, [])

    def test_a_project_deleted_after_the_list_is_not_selected(self):
        entry = self.entry('Alpha app')
        shutil.rmtree(self.alpha)
        for choose in (pb.launch, pb.attach):
            with self.assertRaises(pb.BindingLost):
                choose(self.ctx, entry)
        self.assertFalse(self.alpha.exists())       # looking did not make it again

    def test_after_the_creation_the_window_is_on_the_new_project(self):
        self.assertIsNone(pb.created(self.ctx, None))
        gamma = self.make('gamma')                  # not in the list: it could not be saved
        self.identify(gamma, 'gamma-id', 'Gamma app')
        chosen = pb.created(self.ctx, gamma)
        self.assertEqual((chosen.binding.name, chosen.binding.folder, chosen.start), ('Gamma app', gamma, False))
        self.assertEqual(pb.created(self.ctx, self.alpha).binding, self.bind())


class StaysOnItsProject(BindingCase):
    def test_it_cannot_be_changed(self):
        binding = self.bind()
        for field in dataclasses.fields(binding):
            with self.assertRaises(dataclasses.FrozenInstanceError):
                setattr(binding, field.name, None)

    def test_using_another_project_elsewhere_does_not_change_it(self):
        binding = self.bind()
        projects.remember(self.ctx, self.beta, active=True)
        self.default(self.beta)
        self.env['ORCH_INSTANCE'] = str(self.beta)
        self.run_engine(self.beta)
        ctx = self.system(cwd=self.root / 'files' / 'beta')
        # The project of a command without options is the other one now.
        self.assertEqual(commands.find_instance(commands.parser().parse_args(['status']), ctx), self.beta)
        self.assertEqual(binding.require(ctx), self.alpha)
        self.assertEqual(binding.run(commands.cmd_status, ctx), 0)
        self.assertIn('Orkestrator: stopped', self.text)            # beta, the other one, is running
        self.assertEqual([x for x in self.text.splitlines() if x.startswith('Project: ')],
                         [f'Project: alpha ({self.alpha})'])

    def test_a_command_cannot_be_sent_to_another_project(self):
        seen = []

        def command(a, ctx):
            seen.append((a.instance, a.project, a.lines))
            a.instance = str(self.beta)             # what a command changes does not remain
        binding = self.bind()
        for _ in range(2):
            binding.run(command, self.ctx, instance=str(self.beta), project='beta', lines=5)
        self.assertEqual(seen, [(str(self.alpha), None, 5)] * 2)

    def test_the_list_is_not_needed(self):
        binding = self.bind()
        projects.update(self.ctx, lambda registry: registry.remove('alpha'))
        self.assertEqual(binding.check(self.ctx), pb.Check(pb.OK))
        projects.registry_file(self.ctx).write_text('damaged', encoding='utf-8')
        self.assertEqual(binding.require(self.ctx), self.alpha)

    def test_damaged_settings_or_a_new_name_do_not_lose_the_project(self):
        binding = self.bind()
        self.identify(self.alpha, 'alpha-id', 'Another name')
        self.assertEqual(binding.check(self.ctx).state, pb.OK)
        (self.alpha / 'project.json').write_text('not json', encoding='utf-8')
        self.assertEqual(binding.check(self.ctx).state, pb.OK)


class Lost(BindingCase):
    def test_deleted(self):
        binding = self.bind()
        shutil.rmtree(self.alpha)
        self.assertIsNone(self.assert_lost(binding, pb.MISSING, 'moved or deleted').moved_to)
        self.assertFalse(self.alpha.exists())

    def test_moved_by_hand(self):
        binding = self.bind()
        os.rename(self.alpha, self.root / 'elsewhere')
        self.assert_lost(binding, pb.MISSING, 'moved or deleted')

    def test_moved_by_orkestrator_says_where_and_does_not_follow(self):
        binding, new = self.bind(), self.root / 'new place' / 'alpha'
        projects.move_instance(self.ctx, self.alpha, new)
        self.assertEqual(self.assert_lost(binding, pb.MOVED, f'to {new}.').moved_to, new)
        self.assertEqual(binding.folder, self.alpha)
        self.assertEqual(self.bind().folder, new)   # only when the person chooses it again

    def test_moved_to_another_disk_while_the_old_folder_is_still_there(self):
        binding, new = self.bind(), self.root / 'other-disk'
        shutil.copytree(self.alpha, new)

        def change(registry):
            registry.get('alpha').instance = str(new)
        projects.update(self.ctx, change)
        self.assertEqual(binding.check(self.ctx).state, pb.OK)      # the old folder is still in use
        projects.update(self.ctx, lambda registry: registry.extra.update(forgotten=[str(self.alpha)]))
        self.assert_lost(binding, pb.MOVED, str(new))

    def test_another_project_in_the_same_folder(self):
        binding = self.bind()
        self.identify(self.alpha, 'someone-else', 'Alpha app')
        self.assert_lost(binding, pb.REPLACED, 'something else')

    def test_another_folder_with_the_same_identity(self):
        # Projects made from the same example can have the same identity: the folder counts too.
        self.identify(self.beta, 'alpha-id', 'Beta app')
        binding = self.bind()
        if not binding.mark:
            self.skipTest('this disk does not number its folders')
        os.rename(self.alpha, self.root / 'aside')
        os.rename(self.beta, self.alpha)
        self.assert_lost(binding, pb.REPLACED)

    def test_a_move_in_progress_only_asks_to_wait(self):
        binding, moves = self.bind(), dict([(str(self.alpha), str(self.root / 'new'))])
        projects.update(self.ctx, lambda registry: registry.extra.update(moving=moves))
        with self.assertRaises(commands.Stop) as stop:
            binding.require(self.ctx)
        self.assertNotIsInstance(stop.exception, pb.BindingLost)
        self.assertIn('is being moved', str(stop.exception))

    def test_a_folder_that_cannot_be_read_now_does_not_lose_the_project(self):
        binding, real = self.bind(), os.stat

        def stat(path, *args, **kw):
            if path == self.alpha / 'project.json':
                raise PermissionError(13, 'no')
            return real(path, *args, **kw)
        with patch.object(pb.os, 'stat', stat):
            check = binding.check(self.ctx)
        self.assertEqual(check.state, pb.UNAVAILABLE)
        self.assertIn('cannot be read now', check.message)


class TitleAndHeader(BindingCase):
    def test_both_contain_the_name(self):
        binding = self.bind()
        self.assertEqual(binding.title(), 'Orkestrator - Alpha app')
        self.assertEqual(binding.header(), 'Orkestrator menu - project: Alpha app')
        self.assertFalse(binding.show_title(self.ctx))              # not a window
        out = Terminal()
        with patch.object(pb, 'set_title', return_value=True) as title:
            self.assertTrue(binding.show_title(self.system(stdout=out)))
        title.assert_called_once_with('Orkestrator - Alpha app', out)

    def test_the_name_cannot_control_the_terminal_and_is_never_empty(self):
        self.identify(self.alpha, 'alpha-id', 'Al\x1b]0;x\x07pha\n app ' + 'z' * 200)
        self.identify(self.beta, 'beta-id', ' \x07 ')
        long, empty = pb.load_choices(self.ctx).launch.entries
        self.assertEqual(empty.name, 'beta')                        # its folder
        self.assertTrue(long.name.isprintable())
        self.assertTrue(long.name.startswith('Al]0;xpha app z'), long.name)
        self.assertEqual(len(long.name), pb.NAME_SHOWN)

    def test_the_name_given_by_the_engine_comes_first(self):
        self.state(self.alpha, 'service.json', {'project_name': 'In use'})
        self.assertIn('In use', self.names(pb.load_choices(self.ctx).launch))


if __name__ == '__main__':
    unittest.main()
