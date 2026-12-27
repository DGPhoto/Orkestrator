"""V14: the list of the projects, the choice of the project for a command, --all, --resume and the menu."""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from test_v04_menu import Keys, MenuCase, Terminal, interrupt  # noqa: I001  (sets up the test environment first)
from orchestrator.core import history
from orchestrator.core import projects as core
from orchestrator.core.util import ProcessLock
from orchestrator.ui import commands, home, project_files, projects, term

LINE = '2026-12-21 15:04:0{} +01:00  OK        {}'


class Case(MenuCase):
    """Two projects, alpha and beta, whose files are in two folders of the person."""

    def setUp(self):
        super().setUp()
        self.alpha, self.beta = self.make('alpha'), self.make('beta')

    def make(self, name, parent=None):
        folder = (parent or self.root / 'data') / name
        folder.mkdir(parents=True)
        files = self.root / 'files' / name
        (files / 'src').mkdir(parents=True, exist_ok=True)
        data = json.loads((self.instance / 'project.json').read_text(encoding='utf-8'))
        data['repositories'] = {'app': {'integration_branches': {'main': {}}}}
        data['storage'] = {'mode': 'local', 'project_dir': str(files)}
        (folder / 'project.json').write_text(json.dumps(data), encoding='utf-8')
        return folder

    def register(self, *folders):
        for folder in folders:
            self.clock.t += 1
            self.assertTrue(projects.remember(self.system(), folder))

    def registry(self):
        return json.loads(projects.registry_file(self.system()).read_text(encoding='utf-8'))

    def used(self, *args, **over):
        """The project that ``ork status`` uses, or the text of the refusal."""
        code = self.orch_default('status', *args, **over)
        found = [x for x in self.text.splitlines() if x.startswith('Project: ')]
        return Path(found[0].split('(', 1)[1].rstrip(')')).name if code == 0 else self.text

    def run_engine(self, folder):
        lock = ProcessLock(folder / 'instance.lock')
        self.assertTrue(lock.try_acquire())
        self.addCleanup(lock.release)
        return lock

    def state(self, folder, name, data):
        path = folder / 'state' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding='utf-8')

    def questions(self, folder, count):
        (folder / 'questions').mkdir(exist_ok=True)
        (folder / 'questions' / 'questions.json').write_text(json.dumps({'items': [
            {'id': f'Q-{n:03d}', 'status': 'open', 'problem': 'Go?', 'recipient': 'human'} for n in range(count)]}),
            encoding='utf-8')

    def activity(self, folder, *lines):
        (folder / 'logs').mkdir(exist_ok=True)
        with open(folder / 'logs' / 'activity.log', 'a', encoding='utf-8') as f:
            f.writelines(line + '\n' for line in lines)

    def default(self, folder):
        path = self.system().settings
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'default_instance': str(folder), 'colour': 'blue'}), encoding='utf-8')


class Choice(Case):
    def test_by_name(self):
        self.register(self.alpha, self.beta)
        self.assertEqual(self.used(), 'beta')                       # the last used one
        self.assertEqual(self.used('--project', 'ALPHA'), 'alpha')
        self.assertEqual(commands.main(['--project', 'alpha', 'questions'], self.system()), 0)
        self.assertIn('There is no project called "gamma". Known projects: alpha, beta.', self.used('--project', 'gamma'))

    def test_by_the_name_shown_on_the_screen(self):
        self.state(self.alpha, 'service.json', {'project_name': 'My first app'})
        self.register(self.alpha, self.beta)
        self.assertEqual(self.used('--project', 'my first APP'), 'alpha')

    def test_name_and_folder_together_are_refused(self):
        self.register(self.alpha)
        self.assertIn('not both', self.used('--project', 'alpha', '--instance', str(self.beta)))

    def test_order(self):
        self.register(self.alpha, self.beta)
        inside = self.root / 'files' / 'alpha' / 'src'
        self.assertEqual(self.used(cwd=inside), 'alpha')            # before the last used one
        self.assertEqual(self.used(cwd=self.alpha), 'alpha')
        self.env['ORCH_INSTANCE'] = str(self.beta)
        self.assertEqual(self.used(cwd=inside), 'beta')
        self.assertEqual(self.used('--project', 'alpha'), 'alpha')
        self.assertEqual(self.used('--instance', str(self.alpha)), 'alpha')

    def test_not_clear_is_an_error_in_a_script_and_a_question_in_a_terminal(self):
        self.register(self.alpha, self.beta)
        data = self.registry()
        data['last_used'] = None
        projects.registry_file(self.system()).write_text(json.dumps(data), encoding='utf-8')
        said = self.used()
        self.assertIn('Several projects are registered', said)
        self.assertIn('--project NAME, with one of: beta, alpha', said)
        self.out = Terminal()
        self.assertEqual(self.used(stdin=Terminal('2\n'), stdout=self.out), 'alpha')

    def test_without_projects(self):
        self.assertIn('No project is selected. Create one with: ork new-project', self.used())

    def test_a_named_folder_never_needs_the_list(self):
        path = projects.registry_file(self.system())
        path.parent.mkdir(parents=True)
        path.write_text('{"version": 99, "projects": {}}', encoding='utf-8')
        self.assertEqual(self.used('--instance', str(self.alpha)), 'alpha')
        self.assertIn('newer version', self.used())
        self.assertEqual(path.read_text(encoding='utf-8'), '{"version": 99, "projects": {}}')


class FromEarlierVersions(Case):
    def test_default_project_of_v03(self):
        self.default(self.alpha)
        self.assertEqual(self.used(), 'alpha')
        self.assertFalse(projects.registry_file(self.system()).exists())    # a look writes nothing
        self.register(self.beta)
        self.assertEqual(set(self.registry()['projects']), {'alpha', 'beta'})
        self.assertEqual(self.registry()['projects']['alpha']['project_dir'], str(self.root / 'files' / 'alpha'))
        # settings.json stays as it was: an earlier version still works.
        self.assertEqual(home.load_settings(self.system().settings), {'default_instance': str(self.alpha), 'colour': 'blue'})
        self.assertEqual(self.used(), 'beta')

    def test_a_default_changed_by_an_earlier_version_is_the_last_used(self):
        self.default(self.alpha)
        self.register(self.beta)
        gamma = self.make('gamma')
        self.default(gamma)
        self.assertEqual(self.used(), 'gamma')

    def test_projects_in_the_program_folder_and_in_the_index_of_v10(self):
        self.make('old', self.root / 'engine' / 'instances')
        settings = self.system().settings
        settings.parent.mkdir(parents=True)
        settings.with_name('sessions.json').write_text(json.dumps({'instances': [str(self.beta), 7]}), encoding='utf-8')
        self.assertEqual([n for n, _ in projects.known(self.system())], ['beta', 'old'])

    def test_a_damaged_list_is_kept_and_the_last_copy_used(self):
        self.register(self.alpha, self.beta)
        path = projects.registry_file(self.system())
        path.write_text('{', encoding='utf-8')
        self.assertEqual(self.used('--project', 'alpha'), 'alpha')
        self.assertIn('was damaged', self.text)
        [kept] = path.parent.glob('*.damaged-*')
        self.assertEqual(kept.read_text(encoding='utf-8'), '{')


class TheList(Case):
    def test_one_line_for_each(self):
        self.register(self.alpha, self.beta)
        self.state(self.alpha, 'plan/current.json', {'tasks': [{'id': 'T1'}, {'id': 'T2'}]})
        self.state(self.alpha, 'tasks/T1.json', {'status': 'DONE'})
        self.questions(self.alpha, 2)
        self.run_engine(self.beta)
        self.assertEqual(self.orch_default('projects'), 0, self.text)
        self.assertIn('alpha: stopped - tasks 1/2 done - 2 question(s) waiting for you', self.text)
        self.assertRegex(self.text, r'beta: running .*no questions \(last used\)')
        self.assertIn(str(self.root / 'files' / 'alpha'), self.text)

    def test_remove_forgets_the_project_and_never_its_files(self):
        inside = self.make('old', self.root / 'engine' / 'instances')
        self.register(inside, self.alpha)
        self.assertEqual(self.orch_default('projects', '--remove', 'old'), 1)
        self.assertIn('Add --yes', self.text)
        self.assertIn('old', self.registry()['projects'])
        self.assertEqual(self.orch_default('projects', '--remove', 'old', '--yes'), 0, self.text)
        self.assertTrue((inside / 'project.json').is_file())
        self.assertTrue((self.root / 'files' / 'old' / 'src').is_dir())
        self.assertEqual([n for n, _ in projects.known(self.system())], ['alpha'])
        self.assertEqual([n for n, _ in projects.everywhere(self.system())], ['alpha'])
        self.register(inside)                                       # used again: back in the list
        self.assertEqual([n for n, _ in projects.known(self.system())], ['alpha', 'old'])

    def test_a_running_project_is_not_removed(self):
        self.register(self.alpha)
        self.run_engine(self.alpha)
        self.assertEqual(self.orch_default('projects', '--remove', 'alpha', '--yes'), 1)
        self.assertIn('ork stop --project alpha', self.text)
        self.assertIn('alpha', self.registry()['projects'])

    def test_a_folder_that_disappeared(self):
        self.register(self.alpha, self.beta)
        self.beta.rename(self.root / 'elsewhere')
        self.assertEqual(self.orch_default('projects'), 0)
        self.assertIn('beta: its folder was not found', self.text)

    def test_the_folder_of_all_the_projects_cannot_be_one_project(self):
        where = projects.new_instance_dir(self.system(), 'x').parent
        self.assertIn('all your projects', project_files.reserved_place(where, self.system()))
        self.assertIsNone(project_files.reserved_place(where / 'x', self.system()))


class NewPlace(Case):
    def test_outside_the_program_on_every_system(self):
        for platform, env, end in (
                ('linux', {'XDG_DATA_HOME': str(self.root / 'xdg')}, self.root / 'xdg' / 'orkestrator' / 'projects' / 'a'),
                ('linux', {}, self.home / '.local' / 'share' / 'orkestrator' / 'projects' / 'a'),
                ('darwin', {}, self.home / 'Library' / 'Application Support' / 'Orkestrator' / 'projects' / 'a')):
            with self.subTest(platform=platform, env=env), patch.object(projects, 'family', lambda p: p):
                self.assertEqual(projects.new_instance_dir(self.system(platform=platform, env=env), 'a'), end)

    def test_the_wizard_uses_it_and_makes_it_the_last_used(self):
        self.register(self.alpha)
        self.which_map = {'codex': '/bin/codex', 'claude': '/bin/claude', 'git': '/bin/git'}
        code = self.orch_default('new-project', '--name', 'My app', '--storage', 'local', '--project-dir',
                                 str(self.root / 'files' / 'app'), '--yes', detect_drive=lambda: [])
        self.assertEqual(code, 0, self.text)
        place = projects.new_instance_dir(self.system(), 'my-app')
        self.assertTrue((place / 'project.json').is_file())
        self.assertFalse((self.root / 'engine' / 'instances').exists())
        self.assertEqual(self.registry()['last_used'], 'my-app')
        self.assertEqual(self.registry()['projects']['my-app']['project_dir'], str(self.root / 'files' / 'app'))


class Together(Case):
    def setUp(self):
        super().setUp()
        self.register(self.alpha, self.beta)

    def test_status(self):
        self.run_engine(self.alpha)
        self.run_engine(self.beta)
        self.questions(self.beta, 1)
        self.state(self.alpha, 'services.json', {'claude': {'status': 'WAITING_QUOTA'}})
        self.assertEqual(self.orch_default('status', '--all'), 0, self.text)
        self.assertIn('Projects: 2, 2 running', self.text)
        self.assertRegex(self.text, r'(?m)^alpha: running')
        self.assertRegex(self.text, r'(?m)^beta: running.*1 question\(s\) waiting for you')
        self.assertIn('[alpha] AI claude: subscription limit reached', self.text)
        self.assertIn('are shared by all your projects', self.text)
        self.assertEqual(self.orch_default('status', '--project', 'alpha'), 0)
        self.assertIn('are shared by all your projects', self.text)     # also when only another one is running

    def test_log(self):
        self.activity(self.alpha, LINE.format(1, 'one'), LINE.format(3, 'three'))
        self.activity(self.beta, LINE.format(2, 'two'))
        self.assertEqual(self.orch_default('log', '--all', '--no-follow'), 0, self.text)
        self.assertEqual([(x.split()[0], x.split()[-1]) for x in self.text.splitlines()],
                         [('[alpha]', 'one'), ('[beta]', 'two'), ('[alpha]', 'three')])

    def test_log_goes_on_with_the_new_lines_of_both(self):
        self.activity(self.alpha, LINE.format(1, 'one'))
        steps = [lambda: (self.activity(self.beta, LINE.format(5, 'later')),
                          self.activity(self.alpha, LINE.format(4, 'before'))), interrupt]
        self.clock.hooks.append(lambda: steps.pop(0)())
        self.assertEqual(self.orch_default('log', '--all'), 0, self.text)
        self.assertLess(self.text.index('[alpha] 2026-12-21 15:04:04'), self.text.index('[beta] 2026-12-21 15:04:05'))
        self.assertEqual(self.text.count(' one'), 1)

    def test_stop(self):
        locks = [self.run_engine(self.alpha), self.run_engine(self.beta)]
        self.clock.hooks.append(lambda: locks and locks.pop().release())
        self.assertEqual(self.orch_default('stop', '--all'), 0, self.text)
        for name, folder in (('alpha', self.alpha), ('beta', self.beta)):
            self.assertIn(f'[{name}] Orkestrator stopped.', self.text)
            [request] = (folder / 'control' / 'inbox').glob('*.json')
            self.assertEqual(json.loads(request.read_text(encoding='utf-8'))['cmd'], 'stop')

    def test_a_project_that_cannot_be_asked_does_not_keep_the_other_running(self):
        locks = [self.run_engine(self.beta)]
        self.run_engine(self.alpha)
        (self.alpha / 'control').write_text('a file in the way', encoding='utf-8')
        self.clock.hooks.append(lambda: locks and locks.pop().release())
        self.assertEqual(self.orch_default('stop', '--all'), 1)
        self.assertIn('[alpha] It could not be asked to stop', self.text)
        self.assertIn('[beta] Orkestrator stopped.', self.text)

    def test_all_and_one_are_refused(self):
        for command in ('status', 'log', 'stop'):
            self.assertEqual(self.orch_default(command, '--all', '--project', 'alpha'), 2, command)
            self.assertIn('--all means every project', self.text)


class Resume(Case):
    def setUp(self):
        super().setUp()
        for folder in (self.alpha, self.beta):
            self.state(folder, 'service.json', {'status': 'STOPPED', 'plan': {'rev': 1, 'sha': 'x'}})

    def begin(self, name, *options):
        self.assertEqual(self.orch_default('start', '--instance', str(getattr(self, name)), *options), 0, self.text)

    def started(self):
        return [Path(argv[argv.index('--instance') + 1]).name for argv, _ in self.popen_calls]

    def later(self):
        self.popen_calls.clear()
        self.clock.t += 3600

    def test_every_project_that_was_working_with_its_own_options(self):
        self.begin('alpha', '--authors', '2')
        self.begin('beta', '--authors', '3')
        self.later()
        self.assertEqual(self.orch_default('--resume'), 0, self.text)
        self.assertEqual(self.started(), ['alpha', 'beta'])
        self.assertIn('2 projects were working', self.text)
        self.assertEqual([history.last_session(p)['options']['authors'] for p in (self.alpha, self.beta)], [2, 3])

    def test_only_one_by_name_or_by_folder(self):
        for words, over in ((('--resume', '--project', 'alpha'), {}),
                            (('--resume',), {'cwd': self.root / 'files' / 'alpha'})):
            self.begin('alpha')
            self.begin('beta')
            self.later()
            self.assertEqual(self.orch_default(*words, **over), 0, self.text)
            self.assertEqual(self.started(), ['alpha'])
            self.later()

    def stop(self, *words):
        locks = [self.run_engine(self.alpha), self.run_engine(self.beta)]
        self.clock.hooks.append(lambda: locks and locks.pop().release())
        self.assertEqual(self.orch_default('stop', *words), 0, self.text)
        while locks:
            locks.pop().release()
        self.clock.hooks.clear()
        self.later()

    def test_after_stop_all_everything_continues(self):
        self.begin('alpha')
        self.begin('beta')
        self.stop('--all')
        self.assertEqual(self.orch_default('--resume'), 0, self.text)
        self.assertEqual(self.started(), ['alpha', 'beta'])

    def test_a_project_stopped_on_its_own_stays_stopped(self):
        self.begin('alpha')
        self.begin('beta')
        self.stop('--project', 'beta')
        self.assertEqual(self.orch_default('--resume'), 0, self.text)
        self.assertEqual(self.started(), ['alpha'])

    def test_one_that_cannot_start_does_not_keep_the_other_stopped(self):
        self.begin('alpha')
        self.begin('beta')
        self.later()
        (self.alpha / 'project.json').write_text('{', encoding='utf-8')
        self.assertEqual(self.orch_default('--resume'), 2)
        self.assertEqual(self.started(), ['beta'])


class TheMenu(Case):
    def menu(self, *keys, **over):
        return self.orch_default('menu', stdin=Keys(*keys), **over)

    def test_switch_changes_the_project_of_the_menu(self):
        self.register(self.alpha, self.beta)
        self.assertEqual(self.menu('s', '1', '3', '0', cwd=self.root / 'files' / 'beta'), 0, self.text)
        self.assertIn('S) Switch project', self.text)
        self.assertIn('menu - project: beta', self.text)
        after = self.text.split('This menu now works on the project "alpha"')[1]
        self.assertIn('menu - project: alpha', after)
        self.assertIn(f'({self.alpha})', after)
        self.assertEqual(self.registry()['last_used'], 'alpha')

    def test_nothing_to_switch_to_with_one_project(self):
        self.register(self.alpha)
        self.menu('0')
        self.assertNotIn('Switch project', self.text)

    def test_questions_of_all_the_projects_when_more_than_one_works(self):
        self.register(self.alpha, self.beta)
        self.questions(self.alpha, 2)
        self.questions(self.beta, 1)
        self.run_engine(self.alpha)
        self.menu('0')
        self.assertNotIn('in all your projects', self.text)
        self.run_engine(self.beta)
        self.menu('0')
        self.assertIn('Questions waiting in all your projects: 3 (alpha: 2, beta: 1)', self.text)


class Window(unittest.TestCase):
    def test_the_title_names_the_project(self):
        window = Terminal()
        with patch.object(term.sys, 'platform', 'linux'), patch.dict(term.os.environ, {'TERM': 'xterm'}):
            self.assertTrue(term.set_title('Orkestrator log - al\x07pha', window))
        self.assertEqual(window.getvalue(), '\033]0;Orkestrator log - alpha\007')

    def test_every_log_asks_for_its_title(self):
        case = Case()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.register(case.alpha, case.beta)
        with patch.object(projects, 'window_title') as title:
            case.orch_default('log', '--no-follow', '--project', 'alpha')
            case.orch_default('log', '--no-follow', '--all')
        self.assertEqual([c.args[1] for c in title.call_args_list], ['alpha', 'all projects'])

    def test_the_names_of_the_files_are_those_of_the_registry(self):
        self.assertEqual(core.REGISTRY_FILE, 'projects.json')


if __name__ == '__main__':
    unittest.main()
