"""H01: exercise the request sent to the author, including projects saved by rc2."""
from unittest.mock import Mock, patch

from test_v03_support import V03Case
from test_v06_wizard import WizardCase
from test_v07_support import installer
from test_v11a_updater import FakeSource

import orchestrator
from orchestrator.core import modes
from orchestrator.core.config import load_config
from orchestrator.core.pipeline import Interrupted, Pipeline
from orchestrator.core.util import read_json, write_json
from orchestrator.ui import updates, wizard
from supervisor_runtime.releases import allowed, select_latest, version_key


RC2_MODES = {
    '1.0': '7558b4ab78472a6af46705443a528fe2c56ffce0792d1666b6fcd16ec29aef3c',
    '1.1': '2d47ca82bf8853fca2a9c06c77379cef260687e63f045236c3fcb451645d6bd6',
}


class AuthorInstructions(WizardCase):
    def setUp(self):
        super().setUp()
        installation = patch.object(modes, 'INSTALLATION', self.root / 'modes')
        installation.start()
        self.addCleanup(installation.stop)

    def request(self, cfg):
        """Capture the actual development request without starting Git or an assistant."""
        ctx = Mock(config=cfg, instance=cfg.root, mode=cfg.mode, role_agent=cfg.role_agent, clock=self.clock)
        pipeline = Pipeline(ctx)
        repo = pipeline.repo_dir('T1')
        repo.mkdir(parents=True, exist_ok=True)
        task = {'id': 'T1', 'title': 'A small change', 'allowed_paths': ['src/*']}
        with patch.object(pipeline, 'check_repo', return_value=(repo, None, 'branch')), \
                patch.object(pipeline, 'changes', return_value=([], [])), \
                patch.object(pipeline, 'run_agent', side_effect=Interrupted) as run:
            with self.assertRaises(Interrupted):
                pipeline.develop(task, {'started': True}, None)
        self.assertEqual(run.call_args.args[1], 'code')
        return run.call_args.args[2]

    def assert_rule(self, prompt):
        text = ' '.join(prompt.lower().split())
        self.assertEqual(text.count('run only targeted tests'), 1)
        for words in ("task's own test files", 'test files for the modules you change',
                      'never run the whole test suite', 'unittest discover', 'pytest', 'without a selection',
                      "project's validation command", 'engine runs the full suite', 'limit each test command to 10 minutes'):
            self.assertIn(words, text)

    def test_new_project(self):
        self.assertEqual(self.new('--name', 'My app', '--storage', 'local', '--yes'), 0, self.text)
        cfg = self.project()
        path = cfg.root / 'templates' / 'author.md'
        author = modes.read_own(path)
        self.assert_rule(author)
        self.assertEqual(author, wizard.AUTHOR_TEMPLATE)
        self.assertEqual(author, wizard.CODER_TEMPLATE)
        self.assertTrue(modes.standard('author', author))
        self.assertEqual(modes.read_own(cfg.root / 'templates' / 'reviewer.md'), cfg.mode.texts['reviewer'])
        self.assert_rule(self.request(cfg))
        path.write_text('Extra instructions\n' + author, encoding='utf-8')
        self.assertFalse(modes.standard('author', modes.read_own(path)))
        prompt = self.request(cfg)
        self.assertIn('Extra instructions', prompt)
        self.assert_rule(prompt)

    def test_rc2_saved_coding_projects(self):
        project = load_config(self.instance)
        (self.instance / 'templates').mkdir()
        for version, sha in RC2_MODES.items():
            with self.subTest(version=version):
                folder = modes.INCLUDED / f'coding-{version}'
                texts = {role: modes.read_own(folder / f'{role}.md') for role in ('author', 'reviewer')}
                saved = self.instance / 'state' / 'modes' / f'coding-{version}.json'
                write_json(saved, {'mode': read_json(folder / 'mode.json'), 'texts': texts, 'sha': sha})
                before = saved.read_bytes()
                path = self.instance / 'project.json'
                data = project.raw
                data['mode'] = {'name': 'coding', 'version': version}
                for role, step in (('author', 'code'), ('reviewer', 'review')):
                    rel = f'templates/{role}.md'
                    (self.instance / rel).write_text(texts[role], encoding='utf-8')
                    data['agents'][project.role_agent(role)]['instructions'] = {step: rel}
                write_json(path, data)
                cfg = load_config(self.instance)
                self.assertEqual(cfg.mode.source, saved)
                self.assertEqual(cfg.mode.sha, sha)
                self.assertFalse([msg for level, msg in modes.notes(cfg.mode, self.instance) if level == 'WARN'])
                self.assert_rule(self.request(cfg))
                self.assertEqual(saved.read_bytes(), before)

    def test_no_mode_or_template(self):
        path = self.instance / 'project.json'
        data = read_json(path)
        data.pop('mode', None)
        data.pop('instructions', None)
        for agent in data['agents'].values():
            agent.pop('instructions', None)
        write_json(path, data)
        self.assert_rule(self.request(load_config(self.instance)))


class Release(V03Case):
    def test_package_version(self):
        self.assertEqual(orchestrator.__version__, '4.0.0-rc2.1')

    def test_preview_order(self):
        versions = ('4.0.0-rc2', '4.0.0-rc2.1', '4.0.0-rc2.2', '4.0.0-rc2.10', '4.0.0-rc3',
                    '4.0.0', '4.1.0-rc1', '4.1.0')
        tags = ['engine/' + version for version in versions]
        self.assertTrue(allowed(tags[1], 'preview'))
        self.assertFalse(allowed(tags[1], 'stable'))
        keys = [version_key(tag) for tag in tags]
        self.assertEqual(keys, sorted(set(keys)))
        records = [{'tag': tag, 'sha': f'{i:040x}'} for i, tag in enumerate(tags, 1)]
        self.assertEqual(select_latest(records[:2], 'preview'), records[1])
        self.assertIsNone(select_latest(records[:2], 'stable'))
        for invalid in ('4.0.0.1', '4.0.0-rc2.', '4.0.0-rc2.1.1', '4.0.0-rc2x1'):
            self.assertFalse(allowed('engine/' + invalid, 'preview'), invalid)

    def test_preview_offers_hotfix_from_rc2(self):
        base = self.root / 'engine'
        (base / 'orchestrator').mkdir(parents=True)
        (base / 'orchestrator' / '__init__.py').write_text("__version__ = '4.0.0-rc2'\n", encoding='utf-8')
        source = FakeSource(updates.runtime(base))
        source.tag('4.0.0-rc2.1', 1)
        policy = updates.Policy(channel='preview')
        updater = updates.make_updater(base, policy, Mock(), source=source, clock=self.clock.now)
        result = updater.look()
        self.assertEqual((result.kind, result.version), ('available', '4.0.0-rc2.1'))

    def test_updater_and_installer_clean_only_release_folders(self):
        base = self.root / 'engine'
        source = FakeSource(updates.runtime(base))
        release = source.engines / ('4.0.0-rc2.1-' + 'a' * 40)
        other = source.engines / ('4.0.0-rc2x1-' + 'a' * 40)
        other.mkdir(parents=True)
        release.mkdir()
        updater = updates.make_updater(base, updates.Policy(), Mock(), source=source, clock=self.clock.now)
        self.assertEqual(updater.prune(), [release.name])
        self.assertTrue(other.is_dir())
        release.mkdir()
        installer.remove_updates(base)
        self.assertFalse(release.exists())
        self.assertTrue(other.is_dir())
