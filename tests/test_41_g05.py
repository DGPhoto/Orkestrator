"""G05 (R14): the whole project is a deliberate choice for a new task, never a default.

Everything is in a temporary folder, with the fake computer of V03Case and WizardCase.
"""
import json
import unittest

from test_v06_wizard import WizardCase  # noqa: I001  (sets up the test environment first)
from test_v04_menu import Keys, MenuCase
from orchestrator.core.config import load_config
from orchestrator.core.plan import validate_plan
from orchestrator.ui import commands, task_perimeter

BEFORE = ('Report', 'Print it', 'It prints', '')        # title, description, one point, end of the points
ARGS = ('task', 'add', '--title', 'Report', '--description', 'Print it', '--criteria', 'It prints')


class Case(MenuCase):
    def setUp(self):
        super().setUp()
        self.plan = self.instance / 'plan.json'
        self.plan.write_text(json.dumps(self.example_plan()), encoding='utf-8')
        self.before = self.plan.read_bytes()

    def last(self):
        return json.loads(self.plan.read_text(encoding='utf-8'))['tasks'][-1]

    def assert_unchanged(self):
        self.assertEqual(self.plan.read_bytes(), self.before)
        self.assertFalse((self.instance / 'control' / 'inbox').exists())


class Asked(Case):
    def test_enter_asks_again_and_never_means_everything(self):
        self.assertEqual(self.session('6', *BEFORE, '', '  ', ', ;', 'src/', '', 'y', '0'), 0)
        self.assertEqual(self.text.count('No file or folder was given.'), 3)
        self.assertEqual(self.last()['allowed_paths'], ['src', 'src/*'])
        self.assertNotIn('May change: the whole project', self.text)

    def test_only_enter_until_the_end_saves_nothing(self):
        self.assertEqual(self.ork('task', 'add', stdin=Keys(*BEFORE, *[''] * 5)), 1)
        self.assertIn('Nothing was saved', self.text)
        self.assertNotIn('Save this task?', self.text)
        self.assert_unchanged()

    def test_the_whole_project_has_its_own_words(self):
        for words in ('whole project', 'Whole  Project', '"whole project"'):
            with self.subTest(words):
                self.plan.write_bytes(self.before)
                self.assertEqual(self.ork('task', 'add', stdin=Keys(*BEFORE, words, '', 'y')), 0, self.text)
                self.assertEqual(self.last()['allowed_paths'], ['*'])
                self.assertIn('May change: the whole project', self.text)
        self.assertLess(self.text.index(task_perimeter.WHOLE_HINT), self.text.index('Which files or folders'))

    def test_a_pattern_for_everything_is_not_a_way_around(self):
        everything = ('*', '**', '**/*', './*', '.', './', '*/', '*.*', '?*', '[!x]*', 'src/, *', '*\\*')
        self.assertEqual(self.ork('task', 'add', stdin=Keys(*BEFORE, *everything)), 1)
        self.assertEqual(self.text.count('would allow every file of the project'), len(everything), self.text)
        self.assert_unchanged()

    def test_real_patterns_are_still_accepted(self):
        for typed in ('*.md', 'src/*', 'src/**/*.py', '[ab]*', 'docs/whole project'):
            with self.subTest(typed):
                self.assertEqual(task_perimeter.chosen_paths(typed, ''), task_perimeter.clean_paths(typed))
                self.assertIsNone(task_perimeter.chosen_paths(typed, '')[1])


class WithoutQuestions(Case):
    def test_a_missing_perimeter_is_an_error_that_explains(self):
        for more in ((), ('--paths', ''), ('--paths', ' , '), ('--priority', 'P1', '--yes')):
            with self.subTest(more):
                self.assertEqual(self.ork(*ARGS, *more, stdin=Keys('whole project', 'y')), 2)
                for text in ('--paths src/', '--whole-project', 'Nothing was saved'):
                    self.assertIn(text, self.text)
                self.assert_unchanged()

    def test_an_installed_plan_gets_no_request(self):
        self.install_plan(self.example_plan())
        self.assertEqual(self.ork(*ARGS, stdin=Keys()), 2)
        self.assert_unchanged()

    def test_it_is_named_with_the_other_missing_options(self):
        self.assertEqual(self.ork(*ARGS[:4], stdin=Keys()), 2)
        self.assertIn('--description, --criteria, --paths', self.text)
        self.assertIn('--whole-project', self.text)
        self.assertEqual(self.ork(*ARGS[:4], '--whole-project', stdin=Keys()), 2)
        self.assertNotIn('--paths', self.text)

    def test_the_whole_project_has_its_own_option(self):
        self.assertEqual(self.ork(*ARGS, '--whole-project', stdin=Keys()), 0, self.text)
        self.assertEqual(self.last()['allowed_paths'], ['*'])

    def test_what_is_not_clear_is_refused(self):
        for more, text in ((('--paths', '*'), 'write --whole-project'), (('--paths', 'src/', '.'), '--whole-project'),
                           (('--paths', 'whole project'), '--whole-project'),
                           (('--paths', 'src/', '--whole-project'), 'not both')):
            with self.subTest(more):
                self.assertEqual(self.ork(*ARGS, *more, stdin=Keys()), 2)
                self.assertIn(text, self.text)
                self.assert_unchanged()

    def test_the_option_alone_asks_nothing(self):
        self.assertEqual(self.ork('task', 'add', '--whole-project', stdin=Keys(*BEFORE)), 2)
        self.assertNotIn('Title (', self.text)
        self.assertIsNone(commands.parser().parse_args(['task', 'add']).whole_project)


class RealPaths(Case):
    def files(self, folder, *names):
        for name in names:
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('x', encoding='utf-8')

    def lines(self, cfg):
        return task_perimeter.proposals(cfg, self.instance)

    def in_folder(self):
        """A project whose files are also in a folder of the person."""
        folder = self.root / 'program'
        folder.mkdir()
        path = self.instance / 'project.json'
        data = json.loads(path.read_text(encoding='utf-8'))
        data['storage'] = {'mode': 'github', 'project_dir': str(folder)}
        path.write_text(json.dumps(data), encoding='utf-8')
        return folder, load_config(self.instance)

    def test_the_files_of_the_project_folder_are_shown(self):
        folder, _ = self.in_folder()
        self.files(folder, 'src/app.py', 'README.md', 'docs/a.md', '.env', '.git/config', '~$notes.docx',
                   '__pycache__/a.pyc', 'a,b.txt')
        self.assertEqual(self.session('6', *BEFORE, 'docs/', '', 'y', '0'), 0)
        self.assertIn('Files and folders of the project: docs/, src/, README.md\n', self.text)
        self.assertEqual(self.last()['allowed_paths'], ['docs', 'docs/*'])

    def test_a_name_that_cannot_be_typed_is_not_shown(self):
        folder, cfg = self.in_folder()
        self.files(folder, 'src/app.py', 'b.txt', '[x].txt', 'whole project/a.txt')
        self.assertEqual(self.lines(cfg), ['Files and folders of the project: src/, b.txt'])

    def test_a_long_list_is_cut(self):
        folder, cfg = self.in_folder()
        self.files(folder, *(f'f{n:02d}.txt' for n in range(15)))
        [line] = self.lines(cfg)
        self.assertTrue(line.endswith('f11.txt and 3 more'), line)

    def test_what_the_project_forbids_is_not_proposed(self):
        folder, cfg = self.in_folder()
        self.files(folder, 'src/app.py', 'secret/a.txt', 'b.txt', 'c.txt')
        cfg.data['repositories']['app'].update(forbidden={'parts': ['secret']}, root_files_allowed=['b.txt'])
        self.assertEqual(self.lines(cfg), ['Files and folders of the project: src/, b.txt'])

    def test_the_working_copy_is_used_without_a_project_folder(self):
        cfg = load_config(self.instance)
        self.assertEqual(self.lines(cfg), [])
        self.files(self.instance / 'worktrees' / '_integration' / 'app__develop', 'lib/a.py')
        self.assertEqual(self.lines(cfg), ['Files and folders of the project: lib/'])

    def test_a_folder_that_is_not_there_does_not_stop_the_task(self):
        folder, _ = self.in_folder()
        folder.rmdir()
        self.assertEqual(self.session('6', *BEFORE, 'src/', '', 'y', '0'), 0)
        self.assertEqual(self.last()['allowed_paths'], ['src', 'src/*'])


class FirstTaskOfTheWizard(WizardCase):
    def test_enter_does_not_give_the_whole_project(self):
        # folder on this computer, its place, create it, five suggested answers, create, describe the first task
        steps = ('2', '', 'y', '', '', '', '', '', '', '')
        for name, answers, saved in (('one', ('', ''), []), ('two', ('', 'src/', '', 'y'), [['src', 'src/*']])):
            with self.subTest(name):
                self.assertEqual(self.orch_default('new-project', stdin=Keys(name, *steps, *BEFORE, *answers)), 0,
                                 self.text)
                self.assertIn('No file or folder was given.', self.text)
                plan = json.loads((self.engine_instances / name / 'plan.json').read_text(encoding='utf-8'))
                self.assertEqual([t['allowed_paths'] for t in plan['tasks']], saved)


class TasksAlreadyInAPlan(Case):
    def test_a_task_with_the_whole_project_stays_as_it_is(self):
        plan = self.example_plan()
        plan['tasks'][0]['allowed_paths'] = ['*']
        self.plan.write_text(json.dumps(plan), encoding='utf-8')
        cfg = load_config(self.instance)
        self.assertEqual(validate_plan(plan, cfg, cfg.data['workers']['development'])[0], [])
        self.assertEqual(self.ork(*ARGS, '--paths', 'src/', stdin=Keys()), 0, self.text)
        self.assertEqual(json.loads(self.plan.read_text(encoding='utf-8'))['tasks'][0], plan['tasks'][0])
        self.assertEqual(self.last()['allowed_paths'], ['src', 'src/*'])


if __name__ == '__main__':
    unittest.main()
