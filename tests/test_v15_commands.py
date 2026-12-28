"""V15: ork agents, the limits in ork settings, the menu and the project wizard. No real AI program is started."""
import json
import unittest

from orchestrator.core import history
from orchestrator.core.config import ConfigError, load_config
from orchestrator.ui import commands, menu
from test_v04_menu import Keys, MenuCase, Terminal
from test_v06_wizard import WizardCase

NOW = 1_800_000_000             # Fri Jan 15 2027, 08:00 UTC
RESET = NOW + 4 * 86400 + 3600


class AgentsCase(MenuCase):
    def setUp(self):
        super().setUp()
        self.path = self.instance / 'project.json'
        from orchestrator.ui.wizard import agent_config
        data = json.loads(self.path.read_text(encoding='utf-8'))
        data['agents'] = {'codex': agent_config('codex', 'author', 1, False),
                          'claude': agent_config('claude', 'reviewer', 1, False)}
        data['roles'] = {'author': 'codex', 'reviewer': 'claude'}
        self.path.write_text(json.dumps(data), encoding='utf-8')
        self.which_map = {'codex': '/bin/codex', 'claude': '/bin/claude'}
        self.used, self.asked = {'codex': 42, 'claude': 76}, []

    def read_limits(self, aid, agent, env, now):
        self.asked.append(aid)
        used = self.used.get(aid)
        return {} if used is None else {'settimana': {'used_percent': used, 'resets_at': RESET},
                                        'sessione': {'used_percent': 5, 'resets_at': NOW + 3600}}

    def system(self, **over):
        over.setdefault('read_limits', self.read_limits)
        return super().system(**over)

    @property
    def data(self):
        return json.loads(self.path.read_text(encoding='utf-8'))

    def change(self, **over):
        data = self.data
        data.update(over)
        self.path.write_text(json.dumps(data), encoding='utf-8')


class List(AgentsCase):
    def test_role_program_sign_in_and_quota(self):
        self.change(quota={'warn_at_percent': [50, 75], 'stop_at_percent': 90})
        self.assertEqual(self.ork('agents'), 0, self.text)
        for text in ('codex: writes the work', 'claude: checks the work', 'ChatGPT (Codex), installed, signed in',
                     'Claude (Claude Code), installed', 'week 42% used, resets Tue 09:00',
                     'session 5% used, resets Fri 09:00', 'Limits: warnings at 50%, 75%, no new work from 90%'):
            self.assertIn(text, self.text)
        self.assertEqual(self.asked, ['codex', 'claude'])
        self.assertEqual([c[0][1:] for c in self.run_calls], [['--version'], ['login', 'status'], ['--version']])

    def test_missing_program_and_unknown_quota(self):
        self.which_map = {}
        self.used = {}
        self.assertEqual(self.ork('agents'), 0)
        self.assertIn('not found on this computer', self.text)
        self.assertIn('Quota: not known now', self.text)

    def test_the_last_reading_of_the_engine_when_there_is_no_new_one(self):
        self.used = {}
        self.write_state('service.json', {'quota': {'pools': {'codex': {'windows': {
            'week': {'used_percent': 61, 'resets_at': RESET}}}}}})
        self.assertEqual(self.ork('agents'), 0)
        self.assertIn('week 61% used', self.text)

    def test_a_shared_subscription_is_asked_once(self):
        self.assertEqual(self.ork('agents', 'set', '--author-fallback', 'claude'), 0, self.text)
        self.asked.clear()
        self.assertEqual(self.ork('agents', 'list'), 0)
        self.assertEqual(self.asked, ['codex', 'claude'])
        self.assertIn('claude-author: takes over for the author at the usage limit', self.text)


class Set(AgentsCase):
    def test_swap(self):
        """The reader that only checks gets a new assistant that can write; the change is in the history."""
        self.assertEqual(self.ork('agents', 'set', '--coder', 'claude', '--reviewer', 'codex'), 0, self.text)
        roles = self.data['roles']
        self.assertEqual(roles, {'author': 'claude-author', 'reviewer': 'codex'})
        self.assertIn('acceptEdits', self.data['agents']['claude-author']['command'])
        load_config(self.instance)
        [entry] = history.read_entries(self.instance)[0]
        self.assertEqual(entry['data']['changes'], {'author': ['codex', 'claude-author'], 'reviewer': ['claude', 'codex']})

    def test_the_same_assistant_twice_is_refused(self):
        data = self.data
        data['agents']['one'] = {**data['agents']['codex']}
        self.path.write_text(json.dumps(data), encoding='utf-8')
        before = self.path.read_bytes()
        self.assertEqual(self.ork('agents', 'set', '--author', 'one', '--reviewer', 'one'), 2)
        self.assertIn('must be two different ones', self.text)
        self.assertEqual(self.path.read_bytes(), before)

    def test_the_same_service_for_both_is_a_warning(self):
        self.assertEqual(self.ork('agents', 'set', '--author', 'claude'), 0, self.text)
        self.assertIn('both use Claude: the review is less independent', self.text)
        self.assertEqual(self.ork('agents', 'set', '--author', 'codex'), 0, self.text)
        self.assertNotIn('less independent', self.text)

    def test_fallbacks(self):
        self.assertEqual(self.ork('agents', 'set', '--author-fallback', 'claude', '--reviewer-fallback', 'codex'), 0, self.text)
        cfg = load_config(self.instance)
        self.assertEqual((cfg.data['roles']['author_fallback'], cfg.data['roles']['reviewer_fallback']),
                         ('claude-author', 'codex-reviewer'))
        self.assertIn('While "claude-author" takes over for the author', self.text)
        self.assertIn('only at a limit, and none is set', self.text)
        # Its reserve becomes the author: the author of before is now the reserve.
        self.assertEqual(self.ork('agents', 'set', '--author', 'claude-author'), 0, self.text)
        self.assertEqual(self.data['roles'], {'author': 'claude-author', 'reviewer': 'claude', 'author_fallback': 'codex',
                                              'reviewer_fallback': 'codex-reviewer'})
        self.assertEqual(self.ork('agents', 'set', '--author-fallback', 'none', '--reviewer-fallback', 'none'), 0)
        self.assertEqual(self.data['roles'], {'author': 'claude-author', 'reviewer': 'claude'})

    def test_a_fallback_with_another_job_is_refused(self):
        before = self.path.read_bytes()
        self.assertEqual(self.ork('agents', 'set', '--reviewer-fallback', 'nobody'), 2)
        self.assertIn('There is no AI assistant "nobody"', self.text)
        data = self.data
        data['agents']['one'] = {**data['agents']['codex']}
        data['roles']['author'] = 'one'
        self.path.write_text(json.dumps(data), encoding='utf-8')
        before = self.path.read_bytes()
        self.assertEqual(self.ork('agents', 'set', '--reviewer-fallback', 'one'), 2)
        self.assertIn('already has another job', self.text)
        self.assertEqual(self.path.read_bytes(), before)

    def test_the_earlier_name_of_the_fallback_is_read_and_replaced(self):
        data = self.data
        data['agents']['one'] = {**data['agents']['codex']}
        data['roles']['coder_fallback'] = 'one'
        self.path.write_text(json.dumps(data), encoding='utf-8')
        self.assertEqual(load_config(self.instance).data['roles']['author_fallback'], 'one')
        self.assertEqual(self.ork('agents', 'set', '--reviewer', 'codex', '--author', 'claude'), 0, self.text)
        self.assertEqual(self.data['roles']['author_fallback'], 'one')
        self.assertNotIn('coder_fallback', self.data['roles'])

    def test_wrong_words(self):
        for words, text in ((('set',), 'Write who does what'), (('--author', 'claude'), 'ork agents set'),
                            (('set', '--author', 'none'), 'always needs'), (('list', '--name', 'x'), 'ork agents add')):
            with self.subTest(words=words):
                self.assertEqual(self.ork('agents', *words), 2)
                self.assertIn(text, self.text)


class Add(AgentsCase):
    def test_safe_commands(self):
        self.assertEqual(self.ork('agents', 'add', 'claude', '--role', 'reviewer', '--name', 'second'), 0, self.text)
        agent = self.data['agents']['second']
        self.assertIn('dontAsk', agent['command'])
        self.assertIn('Edit,Write,NotebookEdit', agent['command'])
        self.assertIn('ork agents set --reviewer second', self.text)
        self.assertEqual(self.data['roles'], {'author': 'codex', 'reviewer': 'claude'})
        self.assertEqual(self.ork('agents', 'add', 'claude', '--name', 'second'), 2)
        self.assertIn('already an assistant named', self.text)
        self.assertEqual(self.ork('agents', 'add', 'claude', '--name', 'a b'), 2)

    def test_guided(self):
        self.assertEqual(self.ork('agents', 'add', stdin=Keys('2', '1')), 2)     # nobody is typing
        self.assertIn('Write which program', self.text)
        self.out = Terminal()
        self.assertEqual(self.ork('agents', 'add', stdin=Terminal('2\n1\n')), 0, self.text)
        self.assertIn('claude-author', self.data['agents'])

    def test_program_that_is_not_here(self):
        self.which_map = {}
        self.assertEqual(self.ork('agents', 'add', 'codex'), 1)
        self.assertIn('was not found on this computer', self.text)


class Limits(AgentsCase):
    def test_for_the_project_and_for_one_assistant(self):
        self.assertIsNone(load_config(self.instance).quota_settings())
        self.assertEqual(self.ork('settings', '--warn-at', '50,75', '--stop-at', '90%'), 0, self.text)
        self.assertEqual(self.data['quota'], {'warn_at_percent': [50, 75], 'stop_at_percent': 90})
        self.assertIn('limit on the quota used: 90%', self.text)
        self.assertEqual(self.ork('settings', '--stop-at', '80', '--agent', 'claude'), 0, self.text)
        settings = load_config(self.instance).quota_settings()
        self.assertEqual((settings.stop_at('codex'), settings.stop_at('claude')), (90, 80))
        self.assertEqual(settings.warn_at(['claude']), (50, 75))
        self.assertEqual(self.ork('settings', '--stop-at', 'off', '--agent', 'claude'), 0)
        self.assertIsNone(load_config(self.instance).quota_settings().stop_at('claude'))
        self.assertEqual(self.ork('settings', '--stop-at', 'default', '--agent', 'claude'), 0)
        self.assertEqual(load_config(self.instance).quota_settings().stop_at('claude'), 90)
        self.assertNotIn('quota', self.data['agents']['claude'])
        self.assertEqual(self.ork('settings', '--session-limits', 'on'), 0)
        self.assertEqual(load_config(self.instance).quota_settings().windows, ('session', 'week'))
        self.assertEqual(self.ork('settings'), 0)
        self.assertIn('no new work from 90%', self.text)
        self.assertEqual(self.ork('settings', '--warn-at', 'off', '--stop-at', 'off'), 0)
        self.assertNotIn('quota', self.data)
        self.assertIsNone(load_config(self.instance).quota_settings())
        kinds = [e['kind'] for e in history.read_entries(self.instance)[0]]
        self.assertEqual(kinds, ['settings'] * 6)

    def test_wrong_values_save_nothing(self):
        before = self.path.read_bytes()
        for words in (('--warn-at', 'x'), ('--warn-at', ','), ('--warn-at', '0'), ('--stop-at', '101'), ('--stop-at', 'nan'),
                      ('--stop-at', 'default'), ('--agent', 'claude'), ('--stop-at', '9', '--agent', 'nobody')):
            with self.subTest(words=words):
                self.assertEqual(self.ork('settings', *words), 2)
                self.assertEqual(self.path.read_bytes(), before)

    def test_what_the_engine_refuses(self):
        for over, field in (({'quota': {'stop_at_percent': 200}}, 'quota.stop_at_percent'),
                            ({'quota': {'warn_at_percent': 50}}, 'quota.warn_at_percent'),
                            ({'quota': {'include_session': 'yes'}}, 'quota.include_session'),
                            ({'quota': {'author_fallback': 'x'}}, 'roles.author_fallback'),
                            ({'roles': {'author': 'codex', 'reviewer': 'claude', 'author_fallback': 'claude'}},
                             'roles.author_fallback'),
                            ({'roles': {'author': 'codex', 'reviewer': 'claude', 'reviewer_fallback': 'nobody'}},
                             'roles.reviewer_fallback')):
            with self.subTest(over=over), self.assertRaises(ConfigError) as caught:
                load_config(self.instance, json.dumps({**self.data, **over}).encode())
            self.assertIn(field, str(caught.exception))


class Evidence(AgentsCase):
    def setUp(self):
        super().setUp()
        self.record = {'pools': {'claude': {'label': 'Claude', 'agents': ['claude'], 'warn_at': [50, 75], 'stop_at': 90,
                                            'limited': ['week'],
                                            'windows': {'week': {'used_percent': 76, 'resets_at': RESET}}}}, 'roles': {}}

    def shown(self, text):
        self.write_state('service.json', {'quota': self.record})
        for words in (('status',), ('progress',), ('report', '--out', str(self.root / f'r{len(text)}.md'))):
            with self.subTest(words=words):
                self.assertEqual(self.ork(*words), 0, self.text)
                shown = self.text if words[0] != 'report' else (self.root / f'r{len(text)}.md').read_text(encoding='utf-8')
                self.assertIn(text, ' '.join(shown.replace('\\', '').split()))
        self.assertEqual(self.session('0'), 0)
        self.assertIn(text, self.text)

    def test_a_warning_in_every_view(self):
        self.shown('76% of its weekly quota used, resets Tue 09:00')

    def test_the_limit_in_every_view(self):
        self.record['roles'] = {'reviewer': {'action': 'switch', 'agent': 'claude', 'use_agent': 'spare', 'pool': 'claude',
                                             'until': RESET, 'message': ''}}
        self.shown('the reviewer is now "spare", until the quota resets Tue 09:00')

    def test_nothing_after_the_reset_and_a_damaged_record_is_ignored(self):
        self.clock.t = RESET + 1
        self.write_state('service.json', {'quota': self.record})
        self.assertEqual(self.ork('status'), 0)
        self.assertNotIn('quota used', self.text)
        for damaged in ([], {'pools': 3}, {'pools': {'x': {}}}, {'roles': {'author': None}}):
            self.write_state('service.json', {'quota': damaged})
            self.assertEqual(self.ork('status'), 0, self.text)
            self.assertEqual(self.ork('agents'), 0, self.text)


class InTheMenu(AgentsCase):
    def test_the_entry_shows_the_list(self):
        self.assertEqual(self.session('a', '', '0'), 0, self.text)
        self.assertIn(f'  A) {menu.AGENTS[1]}', self.text)
        self.assertIn('codex: writes the work', self.text)
        self.assertEqual(self.menus_shown(), 2)

    def test_the_two_change_place(self):
        data = self.data
        data['agents']['claude'] = {**data['agents']['codex'], 'command': ['claude', '-p'], 'adapter': 'claude-code'}
        self.path.write_text(json.dumps(data), encoding='utf-8')
        self.assertEqual(self.session('A', '2', '2', 'y', '0'), 0)
        self.assertIn('change place', self.text)
        self.assertEqual(self.data['roles'], {'author': 'claude', 'reviewer': 'codex'})

    def test_fallback_limits_and_new_assistant(self):
        self.assertEqual(self.session('A', '4', '1', 'y', 'A', '6', 'x', '60', '85', 'A', '7', '1', '2', '0'), 0)
        data = self.data
        self.assertEqual(data['roles']['author_fallback'], 'claude-author', self.text)
        self.assertEqual(data['quota'], {'warn_at_percent': [60], 'stop_at_percent': 85})
        self.assertIn('"x" is not a percentage', self.text)
        self.assertIn('codex-reviewer', data['agents'])

    def test_nothing_without_a_yes(self):
        before = self.path.read_bytes()
        self.assertEqual(self.session('A', '4', '1', 'n', 'A', '6', '', '', '0'), 0)
        self.assertEqual(self.path.read_bytes(), before)


class NewProject(WizardCase):
    def setUp(self):
        super().setUp()
        self.args = ('--name', 'My app', '--storage', 'local', '--project-dir', str(self.root / 'app'), '--yes')

    def test_the_usual_limits(self):
        self.assertEqual(self.new(*self.args), 0, self.text)
        cfg = self.project()
        self.assertEqual(cfg.data['quota'], {'warn_at_percent': [50, 75], 'stop_at_percent': 90})
        self.assertIn('warnings at 50%, 75%, no new work from 90%', self.text)

    def test_limits_and_fallbacks_from_the_options(self):
        self.assertEqual(self.new(*self.args, '--warn-at', '40', '--stop-at', 'off', '--author-fallback', 'claude',
                                  '--reviewer-fallback', 'codex'), 0, self.text)
        data = self.project().data
        self.assertEqual(data['quota'], {'warn_at_percent': [40]})
        self.assertEqual(data['roles'], {'author': 'codex', 'reviewer': 'claude', 'author_fallback': 'claude-author',
                                         'reviewer_fallback': 'codex-reviewer'})
        self.assertIn('Takes over for the author at the usage limit', self.text)

    def test_wrong_options_create_nothing(self):
        for words, text in ((('--stop-at', '200'), 'percentage'),
                            (('--author', 'codex', '--author-fallback', 'codex'), 'different program')):
            with self.subTest(words=words):
                self.assertEqual(self.new(*self.args, *words), 2)
                self.assertIn(text, self.text)
                self.assertFalse((self.engine_instances / 'my-app').exists())


class Reader(unittest.TestCase):
    def test_the_reasons_of_the_engine_reach_the_person(self):
        for text in ('This choice is not possible now: no fallback agent is available now: choose another option.',
                     'This choice is not possible now: the new limit must be higher than the quota already used (100%).',
                     'Your answer could not be saved, so the question is still open. Try again in a minute.'):
            self.assertEqual(commands.refusal(text), text)

    def test_the_default_reader_uses_the_adapter_of_the_assistant(self):
        """An assistant of an unknown program has no quota to read: nothing is started."""
        self.assertEqual(commands.System(env={}).read_limits('x', {'command': ['x']}, {}, NOW), {})


if __name__ == '__main__':
    unittest.main()
