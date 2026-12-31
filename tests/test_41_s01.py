"""S01 (R06, D1): one storage choice for new projects, with Git first."""
import copy
import tempfile
import unittest
from pathlib import Path

import helpers  # noqa: F401  (sets up the test environment first)
from orchestrator.core import storage
from orchestrator.ui import storage_choice as sc


class Person:
    """Answers given in advance; keeps everything that was shown, in order."""

    def __init__(self, picks, answers=()):
        self.picks, self.answers = list(picks), list(answers)
        self.lists, self.shown = [], []

    def ask_choice(self, question, choices, default):
        self.lists.append((choices, default))
        pick = self.picks.pop(0)
        return default if pick is None else pick

    def say(self, text='', level=None):
        self.shown.append(('say', text, level))

    def yes_no(self, question, default=False):
        self.shown.append(('ask', question, default))
        answer = self.answers.pop(0)
        return default if answer is None else answer

    def choose(self, **options):
        return sc.choose(self.ask_choice, self.say, self.yes_no, **options)


class Options(unittest.TestCase):
    def test_order_and_default(self):
        self.assertEqual([o.key for o in sc.offered()], ['github', 'git', 'gdrive', 'local'])
        self.assertEqual(sc.DEFAULT, 'github')

    def test_drive_is_left_out_only_when_not_found(self):
        self.assertEqual([o.key for o in sc.offered(drive_found=False)], ['github', 'git', 'local'])

    def test_local_git_is_stable_and_needs_no_account(self):
        git = sc.option('git')
        self.assertFalse(git.beta)
        self.assertFalse(git.account)
        self.assertIn('stable', git.label)
        self.assertIn('no account needed', git.label)

    def test_only_drive_and_folder_are_beta(self):
        self.assertEqual([o.key for o in sc.OPTIONS if o.beta], ['gdrive', 'local'])
        for item in sc.OPTIONS:
            self.assertEqual('(Beta)' in item.label, item.beta, item.key)

    def test_each_option_has_its_own_description(self):
        self.assertTrue(all(o.description.strip() for o in sc.OPTIONS))
        self.assertEqual(len({o.description for o in sc.OPTIONS}), len(sc.OPTIONS))

    def test_unknown_option(self):
        with self.assertRaises(KeyError):
            sc.option('ftp')


class Kinds(unittest.TestCase):
    def test_mapping(self):
        self.assertEqual({o.key: o.mode for o in sc.OPTIONS},
                         {'github': 'github', 'git': 'github', 'gdrive': 'gdrive', 'local': 'local'})
        self.assertLessEqual({o.mode for o in sc.OPTIONS}, set(storage.MODES))
        self.assertEqual([o.key for o in sc.OPTIONS if o.local_git], ['git'])

    def test_the_engine_accepts_each_kind(self):
        with tempfile.TemporaryDirectory() as tmp:
            for item in sc.OPTIONS:
                with self.subTest(item.key):
                    address = str(Path(tmp) / 'project.git')
                    data = {'storage': {'mode': item.mode}}
                    if item.mode in storage.LOCAL_MODES:
                        data['storage']['project_dir'] = str(Path(tmp) / 'project')
                    else:
                        data['repositories'] = {'app': {'url': address, 'integration_branches': {'main': {}}}}
                    before = copy.deepcopy(data)
                    self.assertEqual(storage.apply_defaults(data, Path(tmp) / 'instance'), [])
                    if item.local_git:      # the repository of the person is used as it is, with no exported folder
                        self.assertEqual(data, before)


class Choosing(unittest.TestCase):
    def test_enter_is_github_without_questions(self):
        person = Person([None])
        self.assertEqual(person.choose().key, 'github')
        choices, default = person.lists[0]
        self.assertEqual(choices, [(o.key, o.label) for o in sc.OPTIONS])
        self.assertEqual(default, 'github')
        self.assertEqual(person.shown, [])

    def test_local_git_needs_no_confirmation(self):
        person = Person(['git'])
        self.assertEqual(person.choose().key, 'git')
        self.assertEqual(person.shown, [])

    def test_beta_explains_then_asks(self):
        for key in ('gdrive', 'local'):
            with self.subTest(key):
                person = Person([key], [True])
                self.assertEqual(person.choose().key, key)
                self.assertEqual([entry[0] for entry in person.shown], ['say', 'ask'])
                self.assertEqual(person.shown[0], ('say', sc.BETA_NOTICE, 'WARN'))
                self.assertIn(sc.option(key).title, person.shown[1][1])

    def test_beta_without_a_yes_goes_back_to_the_list(self):
        for answer in (False, None):        # None: Enter
            with self.subTest(answer):
                person = Person(['local', 'git'], [answer])
                self.assertEqual(person.choose().key, 'git')
                self.assertEqual(len(person.lists), 2)

    def test_each_beta_choice_is_confirmed_again(self):
        person = Person(['local', 'local', None], [False, False])
        self.assertEqual(person.choose().key, 'github')
        self.assertEqual(len(person.shown), 4)

    def test_drive_not_found_is_not_shown(self):
        person = Person([None])
        person.choose(drive_found=False)
        self.assertNotIn('gdrive', [key for key, _ in person.lists[0][0]])

    def test_the_notice_says_what_beta_means(self):
        for words in ('stays supported', 'less proven than Git', 'new features', 'GitHub or a local Git repository'):
            self.assertIn(words, sc.BETA_NOTICE)


if __name__ == '__main__':
    unittest.main()
