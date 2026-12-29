"""V51: modes. Coding gives the prompts of the earlier versions; Writing and the modes of a person are checked before
use; a project keeps the version it accepted; the engine and its safety rules do not depend on the mode."""
import copy
import hashlib
import json
import os
import shutil
import sys
import threading
import tracemalloc
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import ROOT, Env, git, read_json, write_json  # noqa: I001  (sets up the test environment first)
from test_v03_support import FakeProc, V03Case
from test_v04_menu import Keys
from test_v06_wizard import WizardCase
from orchestrator import adapters, ui
from orchestrator.core import modes
from orchestrator.core.config import ConfigError, load_config
from orchestrator.core.eventlog import read_events
from orchestrator.core.pipeline import DEFAULT_CODER_TEMPLATE, DEFAULT_REVIEWER_TEMPLATE, render
from orchestrator.core.plan import plan_hash, validate_plan
from orchestrator.core.service import Job
from orchestrator.core.questions import OPEN
from orchestrator.core.state import BLOCKED_TECHNICAL, DONE
from orchestrator.ui import commands, menu, wizard

CODING_1_0 = {'name': 'coding', 'version': '1.0'}
CODING_1_1 = {'name': 'coding', 'version': '1.1'}
WRITING = {'name': 'writing', 'version': '1.0'}
MINE = {'name': 'my-writing', 'version': '1.0'}
# SHA-256 of the instructions in 4.0.0-rc1, taken before the modes existed: engine (1.0) and project wizard (1.1).
RC1 = {'1.0': {'author': '0fac22c4f833d5265a76fc2858e2824277e4ef9abf8510b2eef795ef90928805',
               'reviewer': '4d1a9559f26ea2c73134d166f7d9d53a8cb0306bbe89d72b452bb334a98e92aa'},
       '1.1': {'author': '76a10e05d9f137529cd1befcfe7c43a5c1a3d9c33a4b12af66da3231decaf4a4',
               'reviewer': '4c857c777674408a3b2be75df5705ccb47124704b5b2923b4ed0e7e3b3bedd5c'}}


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


class ModeEnv(Env):
    def setUp(self):
        super().setUp()
        self.installation = self.root / 'installation' / 'modes'
        patcher = patch.object(modes, 'INSTALLATION', self.installation)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.path = self.instance / 'project.json'

    def copy_mode(self, place=None, source='writing-1.0', folder='mine', name='my-writing', **changes):
        """A copy of an included mode, changed as a person would do."""
        target = (place or self.instance / 'modes') / folder
        shutil.copytree(modes.INCLUDED / source, target)
        data = read_json(target / 'mode.json')
        data.update(name=name, **changes)
        write_json(target / 'mode.json', data)
        return target

    def use(self, mode=None, change=None):
        data = self.project()
        if mode:
            data['mode'] = mode
        if change:
            change(data)
        write_json(self.path, data)

    def own_files(self, data):
        """The instructions of a project made with the wizard of rc1."""
        folder = self.instance / 'templates'
        folder.mkdir(exist_ok=True)
        author = wizard.CODER_TEMPLATE.removesuffix(modes.AUTHOR_TEST_RULE)     # rc1 did not write this rule
        (folder / 'author.md').write_text(author, encoding='utf-8')
        (folder / 'reviewer.md').write_text(wizard.REVIEWER_TEMPLATE, encoding='utf-8')
        data['agents']['alpha']['instructions'] = {'code': 'templates/author.md'}
        data['agents']['beta']['instructions'] = {'review': 'templates/reviewer.md'}

    def events(self, name):
        return [e for e in read_events(self.instance / 'logs') if e['event'] == name]

    def problem(self, value=MINE):
        with self.assertRaises(modes.ModeProblem) as ctx:
            modes.find(value, self.instance)
        return str(ctx.exception)


class Coding(ModeEnv):
    def prompts_for(self, mode, change=None):
        """Complete prompts and fingerprint for the same task and the same state."""
        self.use(mode, change)
        svc = self.service()
        task = svc.task('T1')
        t = {'id': 'T1', 'base': 'b' * 40, 'candidate': 'c' * 40, 'agent_status': 'DONE', 'report': 'earlier review',
             'validation': [{'name': 'check', 'exit': 1, 'tail': 'failed line'}],
             'decisions': [{'question': 'Q', 'answer': 'A', 'by': 'op', 'at': 'now'}],
             'coder_report': {'sha': 'c' * 40, 'text': 'my report'}}
        p = svc.pipeline
        author = render(p.template(svc.config.agents['alpha'], 'code', DEFAULT_CODER_TEMPLATE),
                        p.values(task, t, {'notices': 'a notice'}))
        out = (author, p.review_prompt(task, t, svc.config.agents['beta']), p.mandate(task))
        svc.release()
        return out

    def test_the_texts_are_the_ones_of_rc1(self):
        for version, expected in RC1.items():
            mode = modes.load(modes.INCLUDED / f'coding-{version}')
            for role, sha in expected.items():
                self.assertIn(sha, modes.CODING_TEXTS[role])
                self.assertEqual(digest(mode.texts[role]), sha, (version, role))
                self.assertEqual(mode.template(role, 'codex'), mode.texts[role], 'nothing is added')
        for folder in modes.INCLUDED.glob('coding-*'):      # a new version must be added to the list too
            for role, text in modes.load(folder).texts.items():
                self.assertTrue(modes.standard(role, text), (folder.name, role))
        self.assertEqual(digest(DEFAULT_CODER_TEMPLATE), RC1['1.0']['author'])
        self.assertEqual(digest(DEFAULT_REVIEWER_TEMPLATE), RC1['1.0']['reviewer'])
        # Since rc2.1 the wizard adds one rule after the text of the mode, which stays the one of rc1.
        self.assertTrue(wizard.CODER_TEMPLATE.endswith(modes.AUTHOR_TEST_RULE))
        self.assertEqual(digest(wizard.CODER_TEMPLATE.removesuffix(modes.AUTHOR_TEST_RULE)), RC1['1.1']['author'])
        self.assertEqual(digest(wizard.REVIEWER_TEMPLATE), RC1['1.1']['reviewer'])

    def test_same_prompts_without_a_mode_and_with_coding(self):
        engine = self.prompts_for(None)
        self.assertIn("Sei l'agente sviluppatore", engine[0])
        self.assertIn('a notice', engine[0])
        self.assertEqual(self.prompts_for(CODING_1_0), engine)
        project = self.prompts_for(None, self.own_files)
        self.assertIn('You are the developer', project[0])
        self.assertEqual(self.prompts_for(CODING_1_1, self.own_files), project)
        self.assertEqual(self.prompts_for(CODING_1_1), project, 'also without the files')

    def test_instructions_changed_by_the_person_are_kept(self):
        def change(data):
            self.own_files(data)
            (self.instance / 'templates' / 'author.md').write_text('MY OWN {{title}}', encoding='utf-8')
        self.assertEqual(self.prompts_for(CODING_1_1, change)[0], 'MY OWN Task T1')
        self.assertIn('follows the instructions of the project', self.events('mode_note')[0]['message'])

    def test_coding_is_the_first_and_newest_is_proposed(self):
        found, problems = modes.available(self.instance)
        self.assertEqual(([m.label for m in found], problems), (['Coding 1.1', 'Writing 1.0'], []))


class Writing(ModeEnv):
    def test_from_the_start_to_the_end(self):
        self.use(WRITING)
        svc = self.service()
        self.run_ticks(svc, 10)
        t = self.tstate(svc, 'T1')
        self.assertEqual(t['status'], DONE)
        self.assertEqual([r['name'] for r in t['validation']], ['check'], 'the checks are the ones of the project')
        [author], [reviewer] = self.prompts('code'), self.prompts('review')
        self.assertIn('You are the writer of the project Demo generica', author)
        self.assertIn('You are the copy editor', reviewer)
        for text in ('src/*', modes.AUTHOR_RULES, 'STATUS: DONE', 'Mandato T1', 'test verdi'):
            self.assertIn(text, author)
        for text in (t['candidate'], modes.REVIEWER_RULES, 'CHANGES REQUIRED', '"verdict"'):
            self.assertIn(text, reviewer)
        for prompt in (author, reviewer):
            self.assertNotRegex(prompt, r'\{\{|(?i:\bcode\b|unit test|change a test)')
        svc.log.flush()
        activity = (self.instance / 'logs' / 'activity.log').read_text(encoding='utf-8')
        self.assertIn('Chapter T1 finished and merged.', activity)
        self.assertNotIn('Task T1', activity)

    def test_words_in_the_status(self):
        self.use(WRITING)
        self.service().save_svc()
        words = commands.mode_words(self.instance)
        self.assertEqual((words['tasks'], words['shown']),
                         ('chapters', 'Writing 1.0 (author: writer, reviewer: copy editor)'))
        log = self.instance / 'logs' / 'activity.log'
        with open(log, 'a', encoding='utf-8') as f:
            f.write('2026-01-01 10:00:00 +00:00  ERROR     Chapter T1 — This step failed.\n')
        self.assertIn('Chapter T1', commands.last_error(self.instance))
        write_json(self.instance / 'state' / 'tasks' / 'T1.json', {'id': 'T1', 'status': 'DONE'})
        self.assertIsNone(commands.last_error(self.instance), 'the error of a finished chapter is over')


class Checked(ModeEnv):
    def edit(self, folder, change):
        data = read_json(folder / 'mode.json')
        change(data)
        write_json(folder / 'mode.json', data)

    def test_a_copy_is_used(self):
        for place in (self.instance / 'modes', self.installation):
            folder = self.copy_mode(place)
            self.assertEqual(modes.find(MINE, self.instance).source, folder)
            shutil.rmtree(folder)

    def test_everything_wrong_is_said_at_once(self):
        folder = self.copy_mode()

        def change(data):
            del data['roles']['reviewer']
            data['validation'] = ['true']
            data['roles']['author']['instructions'] = 'writer.md'
        self.edit(folder, change)
        text = self.problem()
        for part in ('the role "reviewer" is missing', '"validation" is not part of a mode',
                     'author: the file writer.md is missing', str(folder)):
            self.assertIn(part, text)

    def test_single_problems(self):
        def role(**values):
            return lambda d: d['roles']['author'].update(values)
        cases = [
            (lambda d: d.update(steps=['develop']), '"steps" is not part of a mode'),
            (lambda d: d['roles'].update(tester={}), '"tester" is not part of a mode'),
            (lambda d: d.update(roles=[]), '"roles" is missing'),
            (lambda d: d.update(format=2), '"format" must be 1'),
            (lambda d: d.pop('description'), '"description" is missing'),
            (lambda d: d.update(words={'task': 'a\nb'}), 'must be a short word'),
            (role(instructions='../secret.md'), 'must be the name of a text file in the same folder'),
            (role(instructions=['x']), 'must be the name of a text file in the same folder'),
            (role(allowed_paths=['*']), '"allowed_paths" is not part of a mode'),
            (role(skills={'other': {}}), '"other" is not part of a mode. Allowed here: claude, codex'),
            (role(skills={'claude': {'mcp': ['https://x?key=1']}}), 'must be a list of names'),
            (role(skills={'claude': {'skills': ['{{title}}']}}), 'must be a list of names'),
        ]
        for change, expected in cases:
            with self.subTest(expected):
                folder = self.copy_mode()
                self.edit(folder, change)
                self.assertIn(expected, self.problem())
                shutil.rmtree(folder)

    def test_files_that_cannot_be_read(self):
        for content, expected in ((b'Write {{titel}}', '{{titel}} is not a known placeholder for the author. '
                                                       'Did you mean {{title}}?'),
                                  (b'{{ title }}', 'Did you mean {{title}}?'),
                                  (b'{{author_report}}', 'is not a known placeholder for the author'),
                                  (b' \n', 'author.md is empty'), (b'caff\xe8', 'not saved as UTF-8'),
                                  (b'x' * (modes.MAX_BYTES + 1), 'too long')):
            with self.subTest(expected):
                folder = self.copy_mode()
                (folder / 'author.md').write_bytes(content)
                self.assertIn(expected, self.problem())
                shutil.rmtree(folder)
        folder = self.copy_mode()
        (folder / 'mode.json').write_text('{"name": "my-writing",\n"version" "1.0"}', encoding='utf-8')
        text = self.problem()
        self.assertIn('was not found', text)
        self.assertIn('mode.json is not written correctly (line 2)', text)

    def test_a_malformed_mode_does_not_hide_the_others(self):
        self.copy_mode(self.installation)
        bad = self.copy_mode(self.installation, folder='bad')
        original = read_json(bad / 'mode.json')
        for key in original:
            for value in ([], {}, None, 7, [[]], {'x': []}):
                if key == 'words' and value == {}:
                    continue        # no words of its own: correct
                with self.subTest(key=key, value=value):
                    write_json(bad / 'mode.json', {**original, key: value})
                    found, problems = modes.available(self.instance)
                    self.assertEqual([m.name for m in found], ['coding', 'my-writing', 'writing'])
                    self.assertEqual(len(problems), 1)
        write_json(bad / 'mode.json', {**original, 'name': []})
        self.assertIn('"name" is missing or not valid', modes.available(self.instance)[1][0])
        self.use(WRITING)
        self.assertEqual(self.service().mode.name, 'writing', 'the project does not use the malformed one')

    def test_a_huge_file_is_not_loaded(self):
        for name in ('author.md', 'mode.json'):
            folder = self.copy_mode()
            with open(folder / name, 'r+b') as f:
                f.truncate(50_000_000)
            tracemalloc.start()
            try:
                problems = modes.available(self.instance)[1]
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertIn(f'the file {name} is too long', problems[0])
            self.assertLess(peak, 10_000_000)
            shutil.rmtree(folder)

    def test_a_folder_in_place_of_a_file(self):
        for name in ('author.md', 'mode.json'):
            folder = self.copy_mode()
            (folder / name).unlink()
            (folder / name).mkdir()
            [text] = modes.available(self.instance)[1]
            self.assertIn(f'{name} is not an ordinary file', text)
            shutil.rmtree(folder)

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'Windows has no named pipes in a folder')
    def test_a_pipe_is_refused_without_waiting(self):
        for name in ('author.md', 'mode.json'):
            folder = self.copy_mode()
            (folder / name).unlink()
            os.mkfifo(folder / name)
            out = []
            # In another thread: with the defect the test fails instead of waiting for ever.
            reader = threading.Thread(target=lambda: out.append(modes.available(self.instance)), daemon=True)
            reader.start()
            reader.join(30)
            self.assertTrue(out, f'{name}: still waiting for the pipe')
            found, [text] = out[0]
            self.assertEqual([m.name for m in found], ['coding', 'writing'])
            self.assertIn(f'{name} is not an ordinary file', text)
            shutil.rmtree(folder)

    def test_windows_text_files(self):
        folder = self.copy_mode()
        (folder / 'author.md').write_bytes(b'\xef\xbb\xbfWrite.\r\nWell.\r\n')
        self.assertEqual(modes.find(MINE, self.instance).texts['author'], 'Write.\nWell.\n')

    def test_names_and_versions(self):
        self.assertIn('Versions found: 1.0', self.problem({'name': 'writing', 'version': '9.0'}))
        for value in ('coding', {'name': 'coding'}, {'name': '../x', 'version': '1.0'}, {'name': 'coding', 'version': 1}):
            self.assertIn('must have a name and a version', self.problem(value))
        first = self.copy_mode()
        self.copy_mode(folder='second')
        self.assertIn('Two folders have the mode', self.problem())
        shutil.rmtree(first)
        shutil.rmtree(self.instance / 'modes' / 'second')
        self.copy_mode(name='coding', version='7.0')
        self.assertIn('belongs to a mode of Orkestrator', self.problem({'name': 'coding', 'version': '7.0'}))

    def test_a_copy_still_to_be_renamed_does_not_hide_the_included_mode(self):
        for place in (self.instance / 'modes', self.installation):
            with self.subTest(place=place.parent.name):
                folder = self.copy_mode(place, name='writing')
                (folder / 'author.md').write_text('Half written.', encoding='utf-8')
                self.assertEqual(modes.find(WRITING, self.instance).source, modes.INCLUDED / 'writing-1.0')
                found, [text] = modes.available(self.instance)
                self.assertEqual([m.name for m in found], ['coding', 'writing'])
                self.assertIn('choose another "name" for your copy', text)
                shutil.rmtree(folder)
        folder = self.copy_mode(self.installation, name='writing')
        self.use(WRITING)
        svc = self.service()
        self.assertEqual(svc.mode.label, 'Writing 1.0')
        [note] = [e['message'] for e in self.events('mode_note')]
        self.assertIn(f'The mode in {folder} is not used', note)

    def test_placeholders_are_the_ones_the_engine_fills_in(self):
        svc = self.service()
        values = set(svc.pipeline.values(svc.task('T1'), {}))
        self.assertEqual(values, modes.COMMON)

    def test_the_rules_cannot_be_removed(self):
        folder = self.copy_mode()
        for name in ('author.md', 'reviewer.md'):
            (folder / name).write_text('Do as you like.', encoding='utf-8')
        self.use(MINE)
        self.set_scenario({'code': [{'write': {'src/a.txt': 'A', 'outside.txt': 'X'}, 'status': 'DONE'}],
                           'review': [{'verdict': 'APPROVED'}]})
        svc = self.service()
        self.run_ticks(svc, 10)
        self.assertEqual(self.tstate(svc, 'T1')['status'], DONE)
        for text in ('Do as you like.', 'only these files and folders: src/*', modes.AUTHOR_RULES, 'STATUS: STOP', 'Mandato T1'):
            self.assertIn(text, self.prompts('code')[0])
        for text in ('Do as you like.', modes.REVIEWER_RULES, 'git diff', '"verdict"', 'Mandato T1'):
            self.assertIn(text, self.prompts('review')[0])
        self.assertTrue(self.events('discarded') or self.tstate(svc, 'T1')['discarded'], 'the file outside was undone')

    def test_skills_for_each_assistant(self):
        folder = self.copy_mode()
        self.edit(folder, lambda d: d['roles']['author'].update(skills={
            'claude': {'skills': ['proofreading'], 'mcp': ['dictionary']}, 'codex': {'mcp': ['library']}}))
        mode = modes.find(MINE, self.instance)
        self.assertTrue(mode.template('author', 'claude-code').endswith('Skills: proofreading\nMCP servers: dictionary\n'))
        codex = mode.template('author', 'codex')
        self.assertIn('MCP servers: library', codex)
        self.assertNotIn('proofreading', codex)
        self.assertNotIn(modes.SKILLS_INTRO, mode.template('author', 'command') + mode.template('reviewer', 'codex'))


class OwnInstructions(ModeEnv):
    """The project has instructions of its own, next to a mode that can be used."""

    def files(self):
        self.use(WRITING, self.own_files)
        return self.instance / 'templates' / 'author.md'

    def in_time(self, action):
        out = []
        # In another thread: with the defect the test fails instead of waiting for ever.
        worker = threading.Thread(target=lambda: out.append(action()), daemon=True)
        worker.start()
        worker.join(30)
        self.assertTrue(out, 'still waiting')
        return out[0]

    def start_and_block(self):
        def run():
            svc = self.service()
            svc.tick()
            svc.reap()
            return svc
        svc = self.in_time(run)
        self.assertEqual(self.tstate(svc, 'T1')['status'], BLOCKED_TECHNICAL)
        [question] = svc.questions.items(OPEN)
        self.assertIn('author.md', json.dumps(question))
        return question

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'Windows has no named pipes in a folder')
    def test_a_pipe_does_not_stop_the_engine(self):
        path = self.files()
        path.unlink()
        os.mkfifo(path)
        self.assertIn('is not an ordinary file', json.dumps(self.start_and_block()))

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'Windows has no named pipes in a folder')
    def test_a_pipe_in_the_new_settings_is_refused(self):
        svc = self.service()
        path = self.files()
        path.unlink()
        os.mkfifo(path)
        with patch.object(svc, 'dispatch'):
            self.in_time(lambda: svc.tick() or True)
        self.assertIsNone(svc.mode, 'the earlier settings stay in use')
        self.assertIn('is not an ordinary file', self.events('config_reload_rejected')[0]['message'])

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'Windows has no named pipes in a folder')
    def test_a_pipe_as_description_of_a_task(self):
        os.mkfifo(self.instance / 'T1.md')
        plan = self.plan()
        plan['tasks'][0]['description_file'] = 'T1.md'
        write_json(self.instance / 'plan.json', plan)

        def run():
            svc = self.service()
            svc.tick()
            svc.reap()
            return svc
        svc = self.in_time(run)
        self.assertEqual(self.tstate(svc, 'T1')['status'], BLOCKED_TECHNICAL)

    def test_a_huge_file_is_not_loaded(self):
        path = self.files()
        with open(path, 'r+b') as f:
            f.truncate(80_000_000)
        tracemalloc.start()
        try:
            question = self.start_and_block()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertIn('is too long', json.dumps(question))
        self.assertLess(peak, 30_000_000)

    def test_a_file_that_is_not_utf8(self):
        self.files().write_bytes(b'caff\xe8')
        self.assertIn('not saved as UTF-8', json.dumps(self.start_and_block()))

    def test_the_skills_of_the_mode_are_kept(self):
        folder = self.copy_mode()
        data = read_json(folder / 'mode.json')
        for role in ('author', 'reviewer'):
            data['roles'][role]['skills'] = {kind: {'skills': [f'{role}-{kind}']} for kind in ('claude', 'codex')}
        write_json(folder / 'mode.json', data)

        def own(d):
            self.own_files(d)
            for role in ('author', 'reviewer'):
                (self.instance / 'templates' / f'{role}.md').write_text(f'MY {role}', encoding='utf-8')
            d['agents']['alpha']['adapter'], d['agents']['beta']['adapter'] = 'kind-a', 'kind-b'
        with patch.dict(adapters.REGISTRY, dict.fromkeys(('kind-a', 'kind-b'), adapters.Adapter)), \
                patch.dict(adapters.ASSISTANTS, {'kind-a': 'claude', 'kind-b': 'codex'}):
            self.use(MINE, own)
            svc = self.service()
            before = svc.pipeline.mandate(svc.task('T1'))
            svc.tick()
            svc.reap()
            self.run_ticks(svc, 6)
            [author], [reviewer] = self.prompts('code'), self.prompts('review')
            for prompt, role, own_skill in ((author, 'author', 'author-claude'), (reviewer, 'reviewer', 'reviewer-codex')):
                self.assertIn(f'MY {role}', prompt)
                self.assertIn(f'Skills: {own_skill}\n', prompt)
                self.assertEqual(prompt.count('Skills: '), 1)
                self.assertNotIn('Writing', prompt)
            svc.release()
            # The skills are part of what is asked: another version with other skills means new checks.
            for role in ('author', 'reviewer'):
                data['roles'][role]['skills']['claude' if role == 'author' else 'codex'] = {'skills': ['other']}
                shutil.copytree(folder, self.instance / 'modes' / role)
                version = {'author': '1.1', 'reviewer': '1.2'}[role]
                write_json(self.instance / 'modes' / role / 'mode.json', {**data, 'version': version})
                self.use({**MINE, 'version': version}, own)
                svc = self.service(approve=False)
                after = svc.pipeline.mandate(svc.task('T1'))
                svc.release()
                self.assertNotEqual(after, before)
                before = after


class Refused(ModeEnv):
    def test_settings_and_plan(self):
        folder = self.copy_mode()
        (folder / 'reviewer.md').unlink()
        self.use(MINE)
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.instance)
        self.assertEqual(ctx.exception.fields, ['mode'])
        shown = commands.settings_problem(ctx.exception)
        self.assertIn('reviewer: the file reviewer.md is missing', shown)
        with self.assertRaises(ConfigError):
            self.service()
        self.assertFalse((self.instance / 'state' / 'modes').exists())
        self.use()
        plan = {**self.plan(), 'mode': MINE}
        errors, _ = validate_plan(plan, load_config(self.instance))
        self.assertEqual(len(errors), 1)
        self.assertIn('reviewer: the file reviewer.md is missing', commands.plan_errors(errors))

    def test_null_is_not_the_default(self):
        self.use(None, lambda d: d.update(mode=None))
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.instance)
        self.assertIn('must have a name and a version', commands.settings_problem(ctx.exception))
        self.use(WRITING)
        for config in (None, load_config(self.instance)):
            errors, _ = validate_plan({**self.plan(), 'mode': None}, config)
            self.assertEqual(len(errors), 1)
            self.assertIn('must have a name and a version', errors[0])

    def test_while_the_engine_runs_and_corrected_without_touching_the_settings(self):
        svc = self.service()
        self.use(MINE)
        with patch.object(svc, 'dispatch'):
            self.run_ticks(svc, 3)
            self.assertIsNone(svc.mode)
            [event] = self.events('config_reload_rejected')
            self.assertIn('The mode "my-writing" version 1.0 was not found', event['data']['summary'])
            self.copy_mode()
            svc.tick()
        self.assertEqual(svc.mode.name, 'my-writing')

    def test_schemas(self):
        for name in ('plan', 'project'):
            schema = read_json(ROOT / 'schemas' / f'{name}.schema.json')['properties']['mode']
            self.assertEqual(schema['required'], ['name', 'version'])


class Pinned(ModeEnv):
    def notes(self):
        return [e['message'] for e in self.events('mode_note')]

    def test_changes_wait_for_the_operator(self):
        folder = self.copy_mode()
        self.use(MINE)
        svc = self.service()
        before = svc.pipeline.mandate(svc.task('T1'))
        svc.release()
        (folder / 'author.md').write_text('Another text.', encoding='utf-8')
        newer = self.copy_mode(folder='newer', version='1.1')
        (newer / 'author.md').write_text('Text of 1.1.', encoding='utf-8')
        svc = self.service(approve=False)
        self.assertEqual(svc.pipeline.mandate(svc.task('T1')), before)
        self.assertIn('changed after this project started to use it', self.notes()[0])
        self.assertIn('A newer version of the mode Writing is available: 1.1', self.notes()[1])
        svc.release()
        shutil.rmtree(folder)
        svc = self.service(approve=False)
        self.assertEqual(svc.pipeline.mandate(svc.task('T1')), before, 'the folder is not needed any more')
        self.use({**MINE, 'version': '1.1'})    # the person accepts it
        with patch.object(svc, 'dispatch'):
            svc.tick()
        self.assertIn('Text of 1.1.', svc.mode.template('author'))
        self.assertNotEqual(svc.pipeline.mandate(svc.task('T1')), before)

    def test_damaged_copy(self):
        self.use(WRITING)
        self.service().release()
        path = self.instance / 'state' / 'modes' / 'writing-1.0.json'
        saved = read_json(path)
        saved['texts']['author'] = 'changed'
        for content in (json.dumps(saved), '{', '[]', '[' * 200_000, '{"mode": ' * 100_000):
            path.write_text(content, encoding='utf-8')
            self.assertIn('is damaged', self.problem(WRITING))

    def accepted_copy(self):
        self.use(WRITING)
        self.service().release()
        return self.instance / 'state' / 'modes' / 'writing-1.0.json'

    def test_a_huge_copy_is_not_loaded(self):
        path = self.accepted_copy()
        with open(path, 'r+b') as f:
            f.truncate(80_000_000)
        tracemalloc.start()
        try:
            text = self.problem(WRITING)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertIn('is damaged', text)
        self.assertLess(peak, 20_000_000)

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'Windows has no named pipes in a folder')
    def test_a_pipe_in_place_of_the_copy_does_not_wait(self):
        path = self.accepted_copy()
        path.unlink()
        os.mkfifo(path)
        out = []
        reader = threading.Thread(target=lambda: out.append(self.problem(WRITING)), daemon=True)
        reader.start()
        reader.join(30)
        self.assertTrue(out, 'still waiting for the pipe')
        self.assertIn('is damaged', out[0])

    def test_the_longest_mode_can_be_read_again(self):
        folder = self.copy_mode()
        for name in ('author.md', 'reviewer.md'):
            (folder / name).write_bytes(b'\x01' * modes.MAX_BYTES)       # six characters each in the copy
        mode = modes.find(MINE, self.instance)
        modes.accept(self.instance / 'state', mode)
        shutil.rmtree(folder)
        self.assertEqual(modes.find(MINE, self.instance).sha, mode.sha)

    def test_the_plan_chooses(self):
        self.use(CODING_1_1)
        plan = {**self.plan(), 'mode': WRITING}
        write_json(self.instance / 'plan.json', plan)
        svc = self.service()
        self.assertEqual(svc.mode.name, 'writing')
        self.assertTrue((self.instance / 'state' / 'modes' / 'writing-1.0.json').is_file())
        svc.release()
        svc = self.service(approve=False)
        self.assertEqual(svc.mode.name, 'writing')

    def test_a_deleted_copy_is_written_again(self):
        self.accepted_copy().unlink()
        self.service(approve=False)
        self.assertTrue((self.instance / 'state' / 'modes' / 'writing-1.0.json').is_file())


class Resume(ModeEnv):
    def half_way(self, mode):
        self.use(mode)
        svc = self.service()
        self.run_ticks(svc, 2)
        svc.reap()
        t = self.tstate(svc, 'T1')
        self.assertEqual(t['step'], 'review')
        svc.shutdown()
        return t

    def end(self):
        svc = self.service(approve=False)
        self.run_ticks(svc, 8)
        t = self.tstate(svc, 'T1')
        self.assertEqual(t['status'], DONE)
        return t, len(self.prompts('code')), len(self.prompts('review'))

    def test_half_way_through_the_review(self):
        folder = self.copy_mode()
        before = self.half_way(MINE)
        shutil.rmtree(folder)
        t, code, review = self.end()
        self.assertEqual((t['candidate'], code, review), (before['candidate'], 1, 1))
        self.assertIn('You are the copy editor', self.prompts('review')[0])

    def test_a_project_of_rc1_that_chooses_coding(self):
        before = self.half_way(None)
        self.use(CODING_1_0)
        t, code, review = self.end()
        self.assertEqual((t['candidate'], t['gate_mandate'], code, review),
                         (before['candidate'], before['validation_mandate'], 1, 1))


class Crash(BaseException):
    """The engine dies: nothing is saved after this point."""


class HalfWay(ModeEnv):
    """The mode does not change while a task is started and not merged yet: T1 always ends with the mode it started
    with, once and without being asked again; T2, paused until then, starts with the new one."""
    POINTS = ('reply', 'publish', 'review', 'approval', 'merge', 'push')

    def plan(self):
        data = super().plan()
        return {**data, 'tasks': [*data['tasks'], self.task('T2', ['src/*'], deps=['T1'], status='suspended')]}

    def settings(self, mode):
        self.use(mode, lambda d: d.update(autonomy=self.autonomy))

    def approve(self, svc, tid='T1'):
        self.assertTrue(self.control(svc, 'approve', id='INTEGRATE', task=tid, stage='integrate')['ok'])

    def reach(self, point, mode=CODING_1_0):
        """T1 stopped at ``point``, with the engine at rest or, for the merge, dead."""
        first = {'write': {'src/a.txt': 'A'}, 'status': 'DONE'}
        if point == 'reply':
            first.update(status=None, text='nothing clear')
        self.set_scenario({'code': [first, {'write': {'src/b.txt': 'B'}, 'status': 'DONE'}],
                           'review': [{'verdict': 'APPROVED'}],
                           'recover_code': [{'status': 'DONE', 'text': 'nothing clear'}]})
        self.autonomy = 'balanced' if point == 'approval' else 'autonomous'
        self.settings(mode)
        svc = self.service()
        self.run_ticks(svc, {'reply': 1, 'publish': 1, 'review': 2, 'approval': 5}.get(point, 3))
        svc.reap()
        if point in ('merge', 'push'):
            self.die_in_the_merge(svc, after_push=point == 'push')
        t = self.tstate(svc, 'T1')
        self.assertEqual(t['step'], {'reply': 'develop', 'approval': 'integrate', 'merge': 'integrate',
                                     'push': 'integrate'}.get(point, point))
        self.assertEqual('protocol_recovery' in t, point == 'reply')
        self.assertEqual('integration_journal' in t, point in ('merge', 'push'))
        return svc

    def die_in_the_merge(self, svc, after_push):
        save = svc.save_task

        def dies(*args):
            raise Crash

        def dies_with_the_record(t):
            save(t)
            if t.get('integration_journal'):
                raise Crash
        where = patch.object(svc.store, 'save_integration', dies) if after_push \
            else patch.object(svc, 'save_task', dies_with_the_record)
        with where, self.assertRaises(Crash):
            svc.tick()
        svc.release()

    def each_point(self, check, points=POINTS):
        for point in points:
            with self.subTest(point):
                check(point)
            self.doCleanups()
            self.setUp()

    def refusals(self):
        return [e['message'] for e in self.events('mode_note') if 'cannot be changed' in e['message']]

    def apply(self, svc, **changes):
        plan = {**copy.deepcopy(svc.plan), **changes}
        return svc.cmd_plan_change('op', 'plan-apply', {'plan': plan, 'reason': 'writing',
                                                        'expected_sha': plan_hash(svc.plan)})

    def finish_first(self, svc, point):
        """T1 to its end, with nothing done twice."""
        before = self.tstate(svc, 'T1')
        if point == 'approval':
            self.approve(svc)
        for _ in range(10):
            if self.tstate(svc, 'T1')['status'] == DONE:
                break
            svc.tick()
            svc.reap()
        t = self.tstate(svc, 'T1')
        self.assertEqual(t['status'], DONE)
        if before['candidate']:
            self.assertEqual(t['integrated_sha'], before['candidate'])
        self.assertEqual((len(self.prompts('code')), len(self.prompts('review'))), (1, 1))
        self.assertNotIn('copy editor', self.prompts('review')[0])
        self.assertEqual(svc.questions.items(OPEN), [])

    def second(self, svc, author, reviewer):
        self.assertTrue(svc.cmd_plan_change('op', 'task-reactivate', {'task': 'T2', 'reason': 'go on'})['ok'])
        self.run_ticks(svc, 8)
        self.assertEqual(self.tstate(svc, 'T2')['status'], DONE)
        self.assertEqual((len(self.prompts('code')), len(self.prompts('review'))), (2, 2))
        self.assertIn(author, self.prompts('code')[1])
        self.assertIn(reviewer, self.prompts('review')[1])

    def settings_wait(self, point, restart):
        svc = self.reach(point)
        if restart and point not in ('merge', 'push'):
            svc.shutdown()
        self.settings(WRITING)
        if restart:
            svc = self.service(approve=False)
        else:
            with patch.object(svc, 'dispatch'):
                self.run_ticks(svc, 3)
        [text] = self.refusals()
        self.assertIn('Finish the running tasks first (T1) and pause the ones not started yet', text)
        self.assertIn('goes on with coding 1.0', text)
        self.assertIn(text, (self.instance / 'logs' / 'activity.log').read_text(encoding='utf-8'))
        self.assertEqual((svc.mode.name, svc.svc['mode']['name']), ('coding', 'coding'))
        self.finish_first(svc, point)
        svc.tick()
        self.assertEqual((svc.mode.name, svc.store.service()['mode']['name']), ('writing', 'writing'))
        self.assertEqual(len(self.refusals()), 1)
        if point == 'review':
            self.second(svc, 'You are the writer', 'You are the copy editor')

    def test_settings_changed_while_it_runs(self):
        self.each_point(lambda point: self.settings_wait(point, False), ('reply', 'publish', 'review', 'approval'))

    def test_settings_changed_while_stopped(self):
        self.each_point(lambda point: self.settings_wait(point, True))

    def plan_refused(self, point):
        svc = self.reach(point)
        if point in ('merge', 'push'):
            svc = self.service(approve=False)
        before, sha = self.tstate(svc, 'T1'), svc.svc['plan']
        result = self.apply(svc, mode=WRITING)
        self.assertFalse(result['ok'])
        self.assertIn('Finish the running tasks first (T1)', result['error'])
        self.assertEqual(commands.refusal(result['error']), result['error'], 'the person can read it')
        self.assertEqual((self.tstate(svc, 'T1'), svc.svc['plan'], svc.mode.name), (before, sha, 'coding'))
        self.finish_first(svc, point)
        self.assertTrue(self.apply(svc, mode=WRITING)['ok'])
        self.assertEqual(svc.mode.name, 'writing')
        if point == 'review':
            self.second(svc, 'You are the writer', 'You are the copy editor')

    def test_plan_refused(self):
        self.each_point(self.plan_refused)

    def test_refused_while_the_step_runs(self):
        svc = self.service()
        svc.jobs = {'T1': Job('T1', 'develop', svc.task('T1'), {}, 0, threading.Event())}
        try:
            result = self.apply(svc, mode=WRITING)
        finally:
            svc.jobs = {}
        self.assertFalse(result['ok'])
        self.assertIsNone(svc.mode)
        self.assertTrue(self.apply(svc, mode=WRITING)['ok'], 'nothing has started')

    def test_other_changes_of_the_plan_are_accepted_while_the_settings_wait(self):
        svc = self.reach('review')
        self.settings(WRITING)
        with patch.object(svc, 'dispatch'):
            svc.tick()
        tasks = copy.deepcopy(svc.plan['tasks'])
        tasks[1]['priority'] = 'P0'
        self.assertTrue(self.apply(svc, tasks=tasks)['ok'])
        self.assertEqual(svc.mode.name, 'coding')
        self.assertTrue(self.apply(svc, mode=CODING_1_0)['ok'], 'the mode in use is not a change')

    def test_a_choice_withdrawn_in_time_changes_nothing(self):
        svc = self.reach('review')
        with patch.object(svc, 'dispatch'):
            for mode in (WRITING, CODING_1_0):
                self.settings(mode)
                svc.tick()
                self.assertEqual(svc.mode.name, 'coding')
        self.finish_first(svc, 'review')
        self.second(svc, "Sei l'agente sviluppatore", 'SHA esatto')
        self.assertEqual(svc.mode.name, 'coding')

    def test_state_of_rc1(self):
        svc = self.reach('review', mode=None)
        self.assertNotIn('mode', svc.svc)
        svc.shutdown()
        self.settings(WRITING)
        svc = self.service(approve=False)
        self.assertIsNone(svc.mode)
        self.assertIn('goes on with the instructions it had', self.refusals()[0])
        self.finish_first(svc, 'review')
        svc.tick()
        self.assertEqual(svc.mode.name, 'writing')

    def test_a_state_that_cannot_be_read_counts_as_started(self):
        svc = self.reach('review')
        svc.shutdown()
        path = svc.store.task_path('T1')
        saved = path.read_bytes()
        path.write_text('{', encoding='utf-8')
        self.settings(WRITING)
        svc = self.service(approve=False)
        self.assertEqual(svc.mode.name, 'coding')
        path.write_bytes(saved)


class SwappedRoles(ModeEnv):
    """As in V12, the author now in charge reviews the work of the present reviewer: with its own skills."""

    def setUp(self):
        super().setUp()
        for registry, values in ((adapters.REGISTRY, dict.fromkeys(('kind-a', 'kind-b'), adapters.Adapter)),
                                 (adapters.ASSISTANTS, {'kind-a': 'claude', 'kind-b': 'codex'})):
            patcher = patch.dict(registry, values)
            patcher.start()
            self.addCleanup(patcher.stop)
        folder = self.copy_mode()
        data = read_json(folder / 'mode.json')
        data['roles']['reviewer']['skills'] = {'claude': {'skills': ['only-claude']}, 'codex': {'skills': ['only-codex']}}
        write_json(folder / 'mode.json', data)

    def settings(self, swapped=False):
        def change(data):
            data['agents']['alpha']['adapter'], data['agents']['beta']['adapter'] = 'kind-a', 'kind-b'
            if swapped:
                data['roles'] = {'coder': 'beta', 'reviewer': 'alpha'}
        self.use(MINE, change)

    def test_the_skills_are_the_ones_of_who_reviews(self):
        self.set_scenario({'code': [{'write': {'src/a.txt': 'A'}, 'status': 'DONE'},
                                    {'write': {'src/a.txt': 'B'}, 'status': 'DONE'}],
                           'review': [{'verdict': 'CHANGES_REQUIRED'}, {'verdict': 'APPROVED'}]})
        self.settings()
        svc = self.service()
        svc.tick()      # alpha writes
        self.settings(swapped=True)
        self.run_ticks(svc, 8)
        t = self.tstate(svc, 'T1')
        self.assertEqual(t['status'], DONE)
        self.assertEqual([e['agent'] for e in self.events('review_start')], ['beta', 'alpha'])
        first, second = self.prompts('review')
        for prompt, own, other in ((first, 'only-codex', 'only-claude'), (second, 'only-claude', 'only-codex')):
            self.assertIn('You are the copy editor', prompt)
            self.assertIn(own, prompt)
            self.assertNotIn(other, prompt)
        self.assertEqual(t['gate_mandate'], svc.pipeline.mandate(svc.task('T1'), t))

    def test_checks_stay_valid_when_the_same_assistant_reviews(self):
        self.settings()
        svc = self.service()
        self.run_ticks(svc, 2)      # written by alpha and checked; beta is about to review
        svc.reap()
        before = self.tstate(svc, 'T1')
        self.assertEqual(before['step'], 'review')
        self.settings(swapped=True)     # beta still reviews, now because alpha wrote it
        self.run_ticks(svc, 4)
        t = self.tstate(svc, 'T1')
        self.assertEqual((t['status'], len(self.prompts('code')), len(self.events('validation_start'))), (DONE, 1, 1))
        self.assertEqual(t['gate_mandate'], before['validation_mandate'])
        self.assertIn('only-codex', self.prompts('review')[0])


class StartCommand(V03Case):
    """``ork start`` says what to correct in the mode of the plan."""

    def setUp(self):
        super().setUp()
        patcher = patch.object(modes, 'INSTALLATION', self.root / 'installation' / 'modes')
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_plan(self, mode):
        write_json(self.instance / 'plan.json', {'schema_version': 1, 'mode': mode, 'tasks': [{'id': 'T1'}]})

    def broken(self):
        folder = self.instance / 'modes' / 'mine'
        shutil.copytree(modes.INCLUDED / 'writing-1.0', folder)
        write_json(folder / 'mode.json', {**read_json(folder / 'mode.json'), 'name': 'my-writing'})
        (folder / 'reviewer.md').unlink()

    def refused(self, *texts):
        self.assertEqual(self.ork('start', '--no-log-window'), 1)
        self.assertEqual(self.popen_calls, [], 'nothing is started')
        for text in texts:
            self.assertIn(text, self.text)

    def test_mode_of_the_plan(self):
        self.broken()
        self.write_plan(MINE)
        self.refused('plan.json', 'reviewer: the file reviewer.md is missing')
        self.write_plan(None)
        self.refused('plan.json', 'must have a name and a version')
        self.write_plan(WRITING)
        self.ork('start', '--no-log-window')
        self.assertEqual(len(self.popen_calls), 1)

    def test_broken_while_it_starts(self):
        self.write_plan(WRITING)
        self.proc = FakeProc(code=1)

        def popen(argv, **kw):
            self.broken()
            self.write_plan(MINE)
            return self.proc
        self.assertEqual(self.ork('start', '--no-log-window', popen=popen), 1)
        self.assertIn('could not start', self.text)
        self.assertIn('reviewer: the file reviewer.md is missing', self.text)

    def test_damaged_copy_of_the_installed_plan(self):
        self.write_state('service.json', {'plan': {'rev': 1, 'sha': 'x'}})
        self.write_state('plan/current.json', {'schema_version': 1, 'mode': WRITING, 'tasks': [{'id': 'T1'}]})
        self.write_state('modes/writing-1.0.json', {})
        self.refused('is damaged or cannot be read', 'writing-1.0.json')


class DamagedInstallation(WizardCase):
    """A file of an included mode is missing: only what needs it stops."""

    def setUp(self):
        super().setUp()
        self.included = self.root / 'included'
        shutil.copytree(modes.INCLUDED, self.included)
        for name, value in (('INCLUDED', self.included), ('INSTALLATION', self.root / 'installation')):
            patcher = patch.object(modes, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # The next command loads the wizard again, as a new process does: nothing read earlier may hide the damage.
        getattr(modes.coding, 'cache_clear', lambda: None)()
        loaded = sys.modules.pop('orchestrator.ui.wizard')

        def restore():
            sys.modules['orchestrator.ui.wizard'] = ui.wizard = loaded
        self.addCleanup(restore)

    def test_the_commands_work(self):
        for version in ('1.1', '1.0'):
            (self.included / f'coding-{version}' / 'author.md').unlink()
            data = read_json(self.instance / 'project.json')
            write_json(self.instance / 'project.json', {**data, 'mode': WRITING})
            for command in ('status', 'stop', 'questions', 'version', 'help'):
                with self.subTest(command=command, version=version):
                    sys.modules.pop('orchestrator.ui.wizard', None)
                    self.assertEqual(self.ork(command), 0, self.text)

    def test_texts_of_coding_are_still_known(self):
        text = (self.included / 'coding-1.1' / 'author.md').read_text(encoding='utf-8')
        (self.included / 'coding-1.1' / 'author.md').unlink()
        self.assertTrue(modes.standard('author', text), 'the mode chosen is still followed')
        self.assertFalse(modes.standard('author', text + 'x'))

    def test_new_project(self):
        (self.included / 'coding-1.1' / 'author.md').unlink()
        self.assertEqual(self.new('--name', 'My app', '--storage', 'local', '--yes'), 0, self.text)
        self.assertIn('the file author.md is missing', self.text)
        self.assertEqual(self.project().data['mode'], CODING_1_0)
        self.assertEqual((self.engine_instances / 'my-app' / 'templates' / 'author.md').read_text(encoding='utf-8'),
                         DEFAULT_CODER_TEMPLATE + modes.AUTHOR_TEST_RULE)
        (self.included / 'coding-1.0' / 'author.md').unlink()
        self.assertEqual(self.new('--name', 'Other', '--storage', 'local', '--yes'), 2)
        self.assertIn('There is no mode "coding" that can be used. Choose one of: writing', self.text)


class NewProject(WizardCase):
    ARGS = ('--name', 'My app', '--storage', 'local', '--yes')

    def setUp(self):
        super().setUp()
        self.installation = self.root / 'installation' / 'modes'
        patcher = patch.object(modes, 'INSTALLATION', self.installation)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_coding_is_the_default(self):
        self.assertEqual(self.new(*self.ARGS), 0, self.text)
        cfg = self.assert_complete(self.engine_instances / 'my-app')
        self.assertEqual(cfg.data['mode'], CODING_1_1)
        self.assertIn('Kind of work: Coding 1.1\n', self.text)

    def test_option(self):
        self.assertEqual(self.new(*self.ARGS, '--mode', 'writing'), 0, self.text)
        cfg = self.project()
        self.assertEqual(cfg.mode.label, 'Writing 1.0')
        self.assertIn('Does the work: ', self.text)
        self.assertNotIn('the code', self.text)
        self.assertEqual(self.orch_default('menu', stdin=Keys('7', '', '0')), 0)
        self.assertIn('Kind of work: Writing 1.0', self.text)
        self.assertIn('AI assistant that does the work: ', self.text)
        self.assertNotIn('the code', self.text)
        self.assertFalse((self.engine_instances / 'my-app' / 'templates').exists())
        self.assertEqual([a['instructions'] for a in cfg.agents.values()], [{}, {}])
        self.assertEqual(self.new('--name', 'Other', *self.ARGS[2:], '--mode', 'poems'), 2)
        self.assertIn('Choose one of: coding, writing', self.text)
        self.assertFalse((self.engine_instances / 'other').exists())

    def test_last_question(self):
        keys = Keys('My app', '2', '', 'y', '', '', '', '', '', 'mode', '2', 'y')
        self.assertEqual(self.orch_default('new-project', stdin=keys), 0, self.text)
        self.assertEqual(self.project().data['mode'], WRITING)
        self.assertIn('type mode at the next question', self.text)
        self.assertIn('Checks the work: ', self.text.partition('Kind of work: Writing')[2])
        self.assertIn('Kind of work: Writing 1.0 (author: writer, reviewer: copy editor)', self.text)

    def test_a_version_can_be_chosen(self):
        self.assertEqual(self.new(*self.ARGS, '--mode', 'coding:1.0'), 0, self.text)
        self.assertEqual(self.project().data['mode'], CODING_1_0)
        self.assertEqual((self.engine_instances / 'my-app' / 'templates' / 'author.md').read_text(encoding='utf-8'),
                         DEFAULT_CODER_TEMPLATE + modes.AUTHOR_TEST_RULE)
        for wanted in ('coding:9.0', 'coding:'):
            self.assertEqual(self.new('--name', 'Other', *self.ARGS[2:], '--mode', wanted), 2)
            self.assertIn('Choose one of: coding:1.1, coding:1.0.', self.text)

    def test_a_version_can_be_chosen_at_the_last_question(self):
        for version in ('1.0', '1.1'):
            shutil.copytree(modes.INCLUDED / 'writing-1.0', self.installation / version)
            data = read_json(self.installation / version / 'mode.json')
            write_json(self.installation / version / 'mode.json', {**data, 'name': 'mine', 'title': 'Mine', 'version': version})
        # Coding 1.0, then Mine: the newest is proposed, the earlier one is chosen.
        keys = Keys('My app', '2', '', 'y', '', '', '', '', '', 'mode', '1', '2', 'mode', '2', '2', 'y')
        self.assertEqual(self.orch_default('new-project', stdin=keys), 0, self.text)
        self.assertIn('Kind of work: Coding 1.0', self.text)
        self.assertRegex(self.text, r'1\) Mine 1\.1: .* \(default\)')
        self.assertEqual(self.project().data['mode'], {'name': 'mine', 'version': '1.0'})

    def test_a_copy_still_to_be_renamed(self):
        shutil.copytree(modes.INCLUDED / 'writing-1.0', self.installation / 'copy')
        self.assertEqual(self.new(*self.ARGS, '--mode', 'writing'), 0, self.text)
        self.assertIn('choose another "name" for your copy', self.text)
        self.assertEqual(self.project().mode.source, modes.INCLUDED / 'writing-1.0')

    def test_modes_of_the_installation(self):
        for folder, name in (('good', 'my-writing'), ('bad', 'broken')):
            shutil.copytree(modes.INCLUDED / 'writing-1.0', self.installation / folder)
            data = read_json(self.installation / folder / 'mode.json')
            write_json(self.installation / folder / 'mode.json', {**data, 'name': name})
        Path(self.installation / 'bad' / 'author.md').unlink()
        self.assertEqual(self.new(*self.ARGS, '--mode', 'my-writing'), 0, self.text)
        self.assertEqual(self.project().mode.name, 'my-writing')
        self.assertIn('author: the file author.md is missing', self.text)
        self.assertEqual(self.new('--name', 'Other', *self.ARGS[2:], '--mode', 'broken'), 2)

    def test_a_malformed_name_does_not_stop_the_wizard(self):
        for folder, name in (('list', []), ('group', {})):
            shutil.copytree(modes.INCLUDED / 'writing-1.0', self.installation / folder)
            data = read_json(self.installation / folder / 'mode.json')
            write_json(self.installation / folder / 'mode.json', {**data, 'name': name})
        self.assertEqual(self.new(*self.ARGS), 0, self.text)
        self.assertEqual(self.project().data['mode'], CODING_1_1)
        self.assertIn('"name" is missing or not valid', self.text)
