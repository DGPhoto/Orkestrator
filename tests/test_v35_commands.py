"""V35: the assistants that share a job, in the commands, the menu and the project wizard. No real AI program is started."""
import json
import unittest

from orchestrator.core.config import load_config, with_session_options
from orchestrator.ui import commands, progress
from test_v04_menu import Keys
from test_v06_wizard import WizardCase
from test_v15_commands import AgentsCase

SENTENCE = 'The author is "claude-author": it has the most weekly quota left for the time until its reset.'
RECORD = {'chosen': {'author': {'agent': 'claude-author', 'task': 'T1', 'text': SENTENCE, 'at': 1}}}


class Settings(AgentsCase):
    def set(self, *words, code=0):
        self.assertEqual(self.ork('settings', *words), code, self.text)
        return self.data

    def test_the_pool_and_the_balancing(self):
        data = self.set('--coders-pool', 'codex,claude', '--balancing', 'on')
        self.assertEqual(data['roles'], {'author': ['codex', 'claude-author'], 'reviewer': 'claude'})
        self.assertIn('acceptEdits', data['agents']['claude-author']['command'], 'the reviewer cannot write')
        self.assertEqual(data['quota'], {'balancing': 'on'})
        self.assertTrue(load_config(self.instance).balancing)
        self.assertIn('codex, claude-author', self.text)
        self.assertIn('most weekly quota to spare', self.text)
        self.assertIn('When "claude-author" writes and "claude" checks, both use Claude', self.text)
        data = self.set('--balancing', 'off')
        self.assertNotIn('quota', data, 'as a project that never had it')
        self.assertIn('Only the first assistant of each role works', self.text)
        self.assertEqual(self.set('--authors-pool', 'codex')['roles'], {'author': 'codex', 'reviewer': 'claude'})

    def test_reviewers_and_the_order(self):
        data = self.set('--reviewers-pool', 'claude,codex')
        self.assertEqual(data['roles']['reviewer'], ['claude', 'codex-reviewer'])
        self.assertEqual(self.set('--reviewer', 'codex-reviewer')['roles']['reviewer'], ['codex-reviewer', 'claude'])
        self.assertEqual(self.set('--reviewers-pool', 'claude', '--authors-pool', 'claude-author,codex',
                                  code=2)['roles']['reviewer'], ['codex-reviewer', 'claude'], 'unknown name: nothing saved')

    def test_other_settings_keep_it(self):
        self.set('--authors-pool', 'codex,claude', '--balancing', 'on')
        data = self.set('--authors', '2', '--stop-at', '80')
        self.assertEqual([data['agents'][aid]['max_sessions'] for aid in data['roles']['author']], [2, 2])
        self.assertEqual(data['quota'], {'balancing': 'on', 'stop_at_percent': 80})
        self.assertEqual(self.set('--warn-at', 'off', '--stop-at', 'off')['quota'], {'balancing': 'on'})
        session = with_session_options(data, {'options': {'authors': 3}})
        self.assertEqual([session['agents'][aid]['max_sessions'] for aid in data['roles']['author']], [3, 3])

    def test_a_reserve_that_shares_the_work_is_no_longer_a_reserve(self):
        self.assertEqual(self.ork('agents', 'set', '--author-fallback', 'claude'), 0, self.text)
        self.assertEqual(self.set('--authors-pool', 'codex,claude-author')['roles'],
                         {'author': ['codex', 'claude-author'], 'reviewer': 'claude'})
        self.assertEqual(self.ork('agents', 'set', '--author-fallback', 'claude-author'), 2)
        self.assertIn('already shares the work', self.text)

    def test_what_is_refused_changes_nothing(self):
        data = self.data
        data['agents']['both'] = dict(data['agents']['codex'])
        data['roles']['reviewer'] = 'both'
        self.path.write_text(json.dumps(data), encoding='utf-8')
        before = self.path.read_bytes()
        for words, text in ((('--authors-pool', 'codex,codex'), 'written twice'), (('--authors-pool', ','), 'write one or more'),
                            (('--authors-pool', 'codex,nobody'), 'There is no AI assistant "nobody"'),
                            (('--authors-pool', 'codex,both'), 'be the only one that checks it')):
            with self.subTest(words=words):
                self.set(*words, code=2)
                self.assertIn(text, self.text)
                self.assertEqual(self.path.read_bytes(), before)

    def test_on_with_one_assistant_says_that_nothing_changes(self):
        self.set('--balancing', 'on')
        self.assertIn('changes nothing yet', self.text)

    def test_the_settings_show_it_only_when_it_is_there(self):
        self.set()
        self.assertNotIn('Balancing', self.text)
        self.set('--authors-pool', 'codex,claude', '--balancing', 'on')
        self.set()
        self.assertIn('Several assistants for one job (writes the work: codex, claude-author). Balancing by quota: on',
                      self.text)


class Views(AgentsCase):
    def test_status_progress_and_agents_say_why(self):
        self.assertEqual(self.ork('settings', '--authors-pool', 'codex,claude', '--balancing', 'on'), 0, self.text)
        for words in (('status',), ('progress',), ('agents',)):
            with self.subTest(words=words):
                self.write_state('service.json', {})
                self.assertEqual(self.ork(*words), 0, self.text)
                self.write_state('service.json', {'balancing': RECORD})
                self.assertEqual(self.ork(*words), 0, self.text)
                self.assertEqual(self.text.count(f'T1: {SENTENCE}'), 1)
                self.write_state('service.json', {'balancing': {'chosen': 7}})
                self.assertEqual(self.ork(*words), 0, self.text)

    def test_progress_of_several_projects_and_in_a_low_window(self):
        self.write_state('service.json', {'balancing': RECORD})
        ctx = self.system()
        self.assertIn(f'AI choice, {commands.project_name(self.instance)}, T1: The author is',
                      progress.screen(ctx, [self.instance], True))
        for height in (4, 5, 12):
            self.assertLessEqual(len(progress.screen(ctx, [self.instance], False, 60, height).splitlines()), height)

    def test_status_stays_short(self):
        self.write_state('service.json', {'balancing': RECORD})
        self.write_state('services.json', {f's{n}': {'status': 'REQUIRES_HUMAN'} for n in range(5)})
        self.assertEqual(self.ork('status'), 0)
        self.assertLessEqual(len(self.out.getvalue().splitlines()), commands.STATUS_LINES)


class InTheMenu(AgentsCase):
    def test_the_question_about_the_quota_needs_two_assistants(self):
        self.assertEqual(self.session('A', '8', '2', 'codex', 'y', '0'), 0)
        self.assertNotIn('How must they work?', self.text)
        self.assertNotIn('Turn the balancing', self.text)
        self.assertEqual(self.session('A', '8', '2', 'codex,claude', '2', 'y', '0'), 0)
        self.assertIn('How must they work?', self.text)
        self.assertEqual(self.data['roles']['author'], ['codex', 'claude-author'], self.text)
        self.assertEqual(self.data['quota'], {'balancing': 'on'})
        self.assertEqual(self.session('A', '8', '4', '0'), 0)
        self.assertNotIn('quota', self.data)

    def test_enter_leaves_it_off(self):
        self.assertEqual(self.session('A', '8', '2', 'codex,claude', '', 'y', '0'), 0)
        self.assertEqual(self.data['roles']['author'], ['codex', 'claude-author'], self.text)
        self.assertNotIn('quota', self.data)


class NewProject(WizardCase):
    ARGS = ('--storage', 'local', '--yes')
    ASKED = 'Should each new step go to the assistant'

    def test_from_the_options(self):
        self.assertEqual(self.new('--name', 'My app', *self.ARGS, '--coders-pool', 'codex,claude', '--balancing', 'on',
                                  '--authors', '2'), 0, self.text)
        cfg = self.project()
        self.assertEqual(cfg.pools, {'author': ('codex', 'claude-author'), 'reviewer': ('claude',)})
        self.assertTrue(cfg.balancing)
        self.assertEqual(cfg.agents['claude-author']['max_sessions'], 2)
        self.assertEqual(cfg.quota_settings().stop_at_percent, 90)
        self.assertIn('Balancing by quota: on', self.text)

    def test_off_without_the_option_and_no_trace_without_a_pool(self):
        self.assertEqual(self.new('--name', 'My app', *self.ARGS, '--authors-pool', 'codex,claude'), 0, self.text)
        self.assertFalse(self.project().balancing)
        self.assertEqual(self.new('--name', 'Other', *self.ARGS), 0, self.text)
        raw = json.loads((self.engine_instances / 'other' / 'project.json').read_text(encoding='utf-8'))
        self.assertEqual(raw['roles'], {'author': 'codex', 'reviewer': 'claude'})
        self.assertNotIn('balancing', raw['quota'])

    def test_the_optional_question(self):
        rest = ('My app', '2', '', 'y', '', '')     # name, this computer, its folder, create it, author, reviewer
        end = ('', '', '', '', '', 'n')             # authors, autonomy, check, updates, confirm, no task
        self.assertEqual(self.new('--authors-pool', 'codex,claude', stdin=Keys(*rest, 'y', *end)), 0, self.text)
        self.assertIn(self.ASKED, self.text)
        self.assertTrue(self.project().balancing, self.text)

    def test_no_question_with_one_assistant_for_each_role(self):
        self.assertEqual(self.new(stdin=Keys('My app', '2', '', 'y', '', '', '', '', '', '', '', 'n')), 0, self.text)
        self.assertNotIn(self.ASKED, self.text)
        self.assertFalse(self.project().balancing)

    def test_wrong_options_create_nothing(self):
        for words, text in ((('--balancing', 'on'), 'at least two assistants'),
                            (('--authors-pool', 'codex,robot'), 'There is no AI assistant "robot"'),
                            (('--authors-pool', 'codex,claude', '--author-fallback', 'claude'), 'already shares the work')):
            with self.subTest(words=words):
                self.assertEqual(self.new('--name', 'My app', *self.ARGS, *words), 2, self.text)
                self.assertIn(text, self.text)
                self.assertFalse((self.engine_instances / 'my-app').exists())


if __name__ == '__main__':
    unittest.main()
