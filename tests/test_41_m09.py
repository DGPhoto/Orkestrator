"""M09: the guides and the example for local agents. The example is read by the real configuration code; no program
of an agent is started."""
import re
import tempfile
import unittest
from pathlib import Path

from orchestrator.adapters import make_adapter
from orchestrator.adapters.provider_limits import quota_pool
from orchestrator.core.config import load_config
from orchestrator.planner.reviewer import DraftError, _command

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / 'examples' / 'local-agents' / 'project.json'
GUIDES = {'en': ROOT / 'docs' / 'guide' / 'LOCAL-AGENTS-EN.md', 'it': ROOT / 'docs' / 'guide' / 'AGENTI-LOCALI-IT.md'}
SECTIONS = ['models', 'reviewer', 'example', 'limits', 'privacy', 'logs', 'network']
MODES = ('code', 'review', 'recover_code', 'recover_review')


def sections(lang):
    parts = re.split(r'<!-- section: ([\w-]+) -->', GUIDES[lang].read_text(encoding='utf-8'))
    return {name: ' '.join(body.split()) for name, body in zip(parts[1::2], parts[2::2])}


class Example(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'project.json').write_bytes(EXAMPLE.read_bytes())
        self.config = load_config(self.root)
        self.codex = self.config.agents['local-codex']

    def words(self, aid, mode):
        """The command the engine would start, with the additions of the adapter."""
        files = {name: self.root / name for name in ('prompt_file', 'output_file', 'schema_file', 'workdir')}
        files['schema_json'] = '{}'
        return make_adapter(aid, self.config.agents[aid], self.config.data['env']).prepare_command(mode, files)

    def test_one_agent_for_each_adapter_and_independent_review(self):
        self.assertEqual({aid: a['adapter'] for aid, a in self.config.agents.items()},
                         {'local-goose': 'command', 'local-codex': 'codex'})
        self.assertEqual(self.config.role_agent('author'), 'local-goose')
        self.assertEqual(self.config.role_agent('reviewer'), 'local-codex')

    def test_every_codex_command_uses_the_local_model(self):
        for mode in MODES:
            words = self.words('local-codex', mode)
            self.assertIn('--oss', words, mode)
            self.assertEqual(words[words.index('--local-provider') + 1], 'ollama', mode)
            self.assertEqual(words[words.index('--model') + 1], self.codex['model'], mode)
            self.assertEqual(words[words.index('--sandbox') + 1],
                             'workspace-write' if mode == 'code' else 'read-only', mode)
            self.assertEqual(words[-1], '-', mode)
            for option in ('--output-schema', '--output-last-message'):
                self.assertEqual(words.count(option), 1, mode)

    def test_the_guides_are_right_that_recovery_needs_its_own_commands(self):
        for mode in ('recover_code', 'recover_review'):
            del self.codex['commands'][mode]
            self.assertNotIn('--oss', self.words('local-codex', mode))

    def test_every_goose_command_uses_the_local_model(self):
        for mode in ('code', 'recover_code'):
            words = self.words('local-goose', mode)
            self.assertEqual(words[words.index('--provider') + 1], 'ollama', mode)
            self.assertEqual(words[words.index('--model') + 1], self.config.agents['local-goose']['model'], mode)

    def test_no_quota_and_not_the_one_of_a_cloud_subscription(self):
        pools = {quota_pool(aid, a, self.config.data['env']) for aid, a in self.config.agents.items()}
        self.assertEqual(len(pools | {quota_pool('cloud', {'adapter': 'codex'})}), 3)
        for aid, agent in self.config.agents.items():
            self.assertEqual(make_adapter(aid, agent, self.config.data['env']).limits(0), {})
        self.assertIsNone(self.config.quota_settings())

    def test_the_time_limit_of_the_guides_is_the_one_of_the_example(self):
        for agent in self.config.agents.values():
            self.assertEqual(agent['timeout_seconds'], 3600)

    def test_the_planner_refuses_a_local_reviewer(self):
        with self.assertRaises(DraftError):
            _command(self.codex, self.root)


class Guides(unittest.TestCase):
    def assert_says(self, section, **words):
        for lang, wanted in words.items():
            body = sections(lang)[section]
            for text in wanted:
                self.assertIn(text, body, f'{lang}/{section}')

    def test_same_sections(self):
        for lang in GUIDES:
            self.assertEqual(list(sections(lang)), SECTIONS, lang)

    def test_nothing_planned_for_later(self):
        for lang, path in GUIDES.items():
            for words in ('--resume', 'ork progress', 'ork report', 'rc2'):
                self.assertNotIn(words, path.read_text(encoding='utf-8'), lang)

    def test_the_reviewer_of_the_example_is_not_presented_as_strong(self):
        self.assert_says('example', en=('about 20 billion parameters, so use a stronger one',),
                         it=('circa 20 miliardi di parametri, quindi usane uno più forte',))

    def test_model_size_and_hardware(self):
        self.assert_says('models',
                         en=('7–14 billion', 'Only small, well-defined tasks', 'About 30 billion parameters or more',
                             '24 GB of memory or more', 'compatible with the OpenAI interface'),
                         it=('7–14 miliardi', 'Solo task piccoli e ben definiti', 'Da circa 30 miliardi di parametri in su',
                             '24 GB di memoria o più', "compatibile con l'interfaccia OpenAI"))

    def test_reviewer(self):
        self.assert_says('reviewer',
                         en=('We recommend a strong model as reviewer', '**leaves your computer**'),
                         it=('Consigliamo un modello forte come reviewer', '**esce dal tuo computer**'))

    def test_example_is_named_with_its_agents(self):
        words = ('`examples/local-agents/project.json`', '`local-goose`', '`local-codex`', '`recover_code`',
                 '`recover_review`', '`"sessions_dir": ""`')
        self.assert_says('example', en=words, it=words)

    def test_time_limit_quota_and_rules(self):
        self.assert_says('limits',
                         en=('**no usage quota**', '**time limit**', '`timeout_seconds`, 3600 seconds',
                             'no agent approves its own work', 'only its allowed files', 'checks of the project must pass'),
                         it=("**nessuna quota d'uso**", '**tempo massimo**', '`timeout_seconds`, 3600 secondi',
                             'nessun agente approva il proprio lavoro', 'solo i file consentiti',
                             'controlli del progetto devono passare'))

    def test_no_privacy_with_a_cloud_agent(self):
        self.assert_says('privacy',
                         en=('**Only if every configured agent and the model server run on this computer.**',
                             '**If you also use a cloud agent, the code is not private to this computer.**',
                             'Git repository'),
                         it=('**Solo se tutti gli agenti configurati e il server del modello girano su questo computer.**',
                             '**Se usi anche un agente cloud, il codice non resta solo su questo computer.**',
                             'repository Git'))

    def test_logs_and_network(self):
        self.assert_says('logs', en=('logs stay on this computer', 'parts of the code'),
                         it=('log restano su questo computer', 'parti del codice'))
        self.assert_says('network', en=('**only on this computer** (`127.0.0.1`) **or on a trusted network**',),
                         it=('**solo su questo computer** (`127.0.0.1`) **o su una rete fidata**',))


if __name__ == '__main__':
    unittest.main()
