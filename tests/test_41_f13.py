"""Short file citations in Planner analysis, using disposable plans and inventories."""
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from orchestrator.core.config import ProjectConfig
from orchestrator.core.gitops import Perimeter
from orchestrator.planner import analysis
from orchestrator.planner.split import NoGroups, _goals


class ShortFileNames(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for guard in (patch.object(Path, 'home', return_value=self.root / 'home'),
                      patch('subprocess.Popen', side_effect=AssertionError('unexpected command'))):
            guard.start()
            self.addCleanup(guard.stop)

    def report(self, text, paths, *, config=None, **fields):
        task = dict(id='A', title='Change files', objective='Ready', description=text,
                    priority='normal', stream='work', repository='app', integration_branch='dev',
                    allowed_paths=paths, acceptance_criteria=['Checks pass'], **fields)
        plan = dict(schema_version=1, tasks=[task])
        before = deepcopy(plan)
        report = analysis.analyze(plan, self.root, config)
        self.assertEqual(report['errors'], [])
        self.assertEqual(plan, before)
        self.output = analysis.render(report)
        return report['tasks'][0]

    def test_field_example_combines_inline_and_external_descriptions(self):
        (self.root / 'tasks').mkdir()
        (self.root / 'tasks/work.md').write_text(
            'Edit `__init__.py` and transcriber/cli.py. Read BRIEF.md.', encoding='utf-8')
        paths = ['transcriber/cli.py', 'transcriber/__init__.py']
        row = self.report('Edit cli.py.', paths, description_file='tasks/work.md',
                          references=['tasks/BRIEF.md'])
        self.assertEqual(row['cited_files'], sorted(paths))
        self.assertEqual(row['cited_count'], 2)
        self.assertEqual(row['allowed_count'], 2)
        self.assertEqual(row['outside_scope'], [])
        self.assertIn('Read-only references  tasks/BRIEF.md', self.output)
        self.assertNotIn('outside the allowed paths', self.output.lower())
        self.assertFalse(Perimeter({}, row['allowed_paths']).allowed('tasks/BRIEF.md'))

    def test_literal_names_include_planned_files_and_deduplicate_before_weighting(self):
        paths = ['src/Makefile', 'src/two words.custom', 'src/unit.py', 'src/unit.py']
        row = self.report('Edit Makefile, "two words.custom", unit.py and src/unit.py.', paths)
        full = self.report('Edit src/Makefile, "src/two words.custom" and src/unit.py.', paths)
        self.assertEqual(row['cited_files'], sorted(set(paths)))
        self.assertEqual(row['weight'], full['weight'])
        self.assertEqual(row['outside_scope'], [])

    def test_ambiguity_is_explicit_and_independent_of_order_or_inventory(self):
        paths = ['z/cli.py', 'a/cli.py', '*']
        folder = self.root / 'worktrees/_integration/app__dev/a'
        folder.mkdir(parents=True)
        (folder / 'cli.py').touch()
        for order in (paths, paths[::-1]):
            row = self.report('Edit cli.py and a/cli.py.', order)
            self.assertEqual(row['cited_files'], ['a/cli.py', 'cli.py'])
            self.assertEqual(row['outside_scope'], ['cli.py'])
            self.assertIn('Ambiguous file name', self.output)
            self.assertIn('a/cli.py, z/cli.py', self.output)

    def test_paths_with_folders_and_explicit_root_are_never_short_names(self):
        row = self.report('Edit cli.py, ./cli.py, other/cli.py, CLI.py and unrelated.py.',
                          ['src/cli.py'])
        self.assertEqual(row['cited_files'], ['CLI.py', 'cli.py', 'other/cli.py', 'src/cli.py', 'unrelated.py'])
        self.assertEqual(row['outside_scope'], ['CLI.py', 'cli.py', 'other/cli.py', 'unrelated.py'])

    def test_explicit_root_and_full_paths_disambiguate_including_unusual_extensions(self):
        paths = ['cli.py', 'src/cli.py', 'src/schema.custom']
        row = self.report('Edit ./cli.py, src/cli.py, schema.custom and other/schema.custom.', paths)
        self.assertEqual(row['cited_files'], sorted(paths + ['other/schema.custom']))
        self.assertEqual(row['outside_scope'], ['other/schema.custom'])
        self.assertNotIn('Ambiguous', self.output)

    def test_globs_and_inventory_do_not_supply_short_names(self):
        folder = self.root / 'worktrees/_integration/app__dev/lib'
        folder.mkdir(parents=True)
        (folder / 'other.py').touch()
        row = self.report('Edit cli.py, other.py and lib/other.py.', ['src/cli.py', 'lib/*', '*/other.py'])
        self.assertEqual(row['cited_files'], ['lib/other.py', 'other.py', 'src/cli.py'])
        self.assertEqual(row['outside_scope'], ['other.py'])

    def test_planned_files_in_prose_do_not_turn_folder_mentions_into_files(self):
        paths = ['src/cli.py', 'schema.custom']
        row = self.report('In `src/`, edit cli.py. Update schema.custom. See docs/examples/. '
                          'Ignore on/off and `https://example.invalid/cli.py`.', paths)
        self.assertEqual(row['cited_files'], sorted(paths))
        self.assertEqual(row['outside_scope'], [])

    def test_windows_drive_paths_do_not_match_a_short_name_or_a_wildcard(self):
        bad = ['C:cli.py', 'C:/cli.py', r'C:\cli.py', r'\\share\folder\cli.py']
        row = self.report('Edit ' + ', '.join(bad) + ' and cli.py.', ['src/cli.py', '*'])
        self.assertEqual(row['outside_scope'], sorted(bad))
        self.assertEqual(row['cited_files'], ['src/cli.py'])

    def test_traversal_and_absolute_paths_stay_outside_even_with_a_glob(self):
        bad = ['../cli.py', 'src/../cli.py', r'..\cli.py', '/cli.py', r'C:\src\cli.py']
        text = 'Edit cli.py, ' + ', '.join(f'`{name}`' for name in bad) + '. See https://example.invalid/x.py'
        row = self.report(text, ['src/cli.py', '*'])
        self.assertEqual(row['outside_scope'], sorted(bad))
        self.assertEqual(row['cited_files'], ['src/cli.py'])

    def test_unquoted_parent_path_is_reported_and_only_skips_its_own_split(self):
        text = 'Read ../notes.txt, inspect src/.. and edit src/cli.py.'
        row = self.report(text, ['src/cli.py', 'docs/notes.txt'])
        self.assertEqual(row['cited_files'], ['src/cli.py'])
        self.assertEqual(row['outside_scope'], ['../notes.txt', 'src/..'])
        # NoGroups skips this task. Any error from _mandate would stop the check of the others.
        self.assertEqual(analysis._mandate(self.root, {'description': text}), (text, True))
        with self.assertRaises(NoGroups):
            _goals({'acceptance_criteria': ['Checks pass']}, row, text, None)

    def test_only_invalid_paths_do_not_claim_that_no_files_were_named(self):
        row = self.report('Edit ../cli.py.', ['src/cli.py'])
        self.assertEqual((row['cited_files'], row['cited_count']), ([], None))
        self.assertEqual(row['outside_scope'], ['../cli.py'])
        self.assertNotIn('No file names found', self.output)

    def test_exact_allowed_path_wins_over_nested_files_with_the_same_name(self):
        for root, nested in (('README.md', 'docs/README.md'), ('package.json', 'web/package.json'),
                             ('__init__.py', 'pkg/__init__.py')):
            with self.subTest(root=root):
                row = self.report(f'Update {root} and {nested}.', [nested, root])
                self.assertEqual(row['cited_files'], sorted([root, nested]))
                self.assertEqual(row['outside_scope'], [])
                self.assertNotIn('Ambiguous', self.output)
        row = self.report('Update README.md.', ['README.md'], references=['docs/README.md'])
        self.assertEqual((row['cited_files'], row['outside_scope']), (['README.md'], []))
        self.assertNotIn('cited_references', row)

    def test_exact_reference_stays_read_only_when_a_nested_file_is_allowed(self):
        row = self.report('Read README.md.', ['docs/README.md'], references=['README.md'])
        self.assertEqual((row['cited_files'], row['outside_scope']), ([], []))
        self.assertEqual(row['cited_references'], ['README.md'])

    def test_routes_tags_and_escapes_are_not_files(self):
        for sample in ('/api/users', '`/api/users`', '`/api/users/`', '`GET /api/users`', '</div>', '`</div>`',
                       r'\d+', r'`\d+`', r'\n', r'`\n`', r'`\\d+\\.\\d+`', r'cli\.py', r'`\.py`', 'a:b'):
            with self.subTest(sample=sample):
                row = self.report(f'Handle {sample} in src/server.py and cli.py.', ['src/server.py', 'src/cli.py'])
                self.assertEqual(row['cited_files'], ['src/cli.py', 'src/server.py'])
                self.assertEqual(row['outside_scope'], [])

    def test_routes_and_escapes_do_not_prevent_a_split(self):
        text = r'Add GET /api/users in src/server.py. Split on `\n` in src/parser.py.'
        row = self.report(text, ['src/server.py', 'src/parser.py'])
        task = {'objective': 'Ready', 'acceptance_criteria': ['src/server.py responds.', 'src/parser.py splits lines.']}
        goals = _goals(task, row, text, None)
        self.assertEqual(sorted(goal['allowed_paths'] for goal in goals), [['src/parser.py'], ['src/server.py']])

    def test_paths_leaving_the_repository_are_reported_with_or_without_quotes(self):
        for name in ('../cli.py', '../private', 'src/..', '/cli.py', '/src/Makefile', r'C:\cli.py', r'C:\private',
                     'C:cli.py', r'..\cli.py', r'\src\cli.py', r'\\share\folder'):
            for text in (f'Edit {name} now.', f'Edit `{name}` now.'):
                with self.subTest(text=text):
                    row = self.report(text, ['src/cli.py', 'src/Makefile', '*'])
                    self.assertEqual((row['cited_files'], row['outside_scope']), ([], [name]))
        row = self.report('Run `cd ../private`.', ['src/cli.py', '*'])
        self.assertEqual(row['outside_scope'], ['cd ../private'])

    def test_quoted_line_numbers_do_not_change_the_path(self):
        row = self.report('Fix `src/cli.py:12`, `src/cli.py:12:4` and `/cli.py:3`.', ['src/cli.py'])
        self.assertEqual((row['cited_files'], row['outside_scope']), (['src/cli.py'], ['/cli.py']))

    def test_repository_rules_still_apply_to_the_resolved_path(self):
        config = ProjectConfig({
            'project': {'id': 'example'},
            'repositories': {'app': {'url': str(self.root / 'repo'), 'integration_branches': {'dev': {}},
                                     'forbidden': {'prefixes': ['private/']}}},
            'roles': {'author': 'writer', 'reviewer': 'reader'},
            'agents': {'writer': {'command': ['fake']}, 'reader': {'command': ['fake']}},
            'validation': {'steps': [{'name': 'check', 'command': ['fake']}]}
        }, self.root)
        # Plan checks refuse a forbidden allowed path, so only a reference can resolve to one.
        row = self.report('Read cli.py and edit version.py.', ['src/version.py'], config=config,
                          references=['private/cli.py'])
        self.assertEqual(row['cited_files'], ['private/cli.py', 'src/version.py'])
        self.assertEqual(row['outside_scope'], ['private/cli.py'])
        self.assertNotIn('cited_references', row)
        self.assertEqual(row['allowed_count'], 1)
        with self.assertRaisesRegex(AssertionError, "path not allowed by the project 'private/cli.py'"):
            self.report('Edit cli.py.', ['private/cli.py'], config=config)

    def test_short_names_resolve_to_hidden_files_and_folders(self):
        paths = ['.github/workflows/ci.yml', 'web/.gitignore']
        row = self.report('Edit ci.yml and .gitignore.', paths)
        self.assertEqual((row['cited_files'], row['outside_scope']), (paths, []))

    def test_reference_cannot_disambiguate_or_hide_an_unlisted_path(self):
        row = self.report('See BRIEF.md, other/BRIEF.md and extra.md.', ['docs/BRIEF.md'],
                          references=['tasks/BRIEF.md', '../extra.md', 'docs/*.md'])
        self.assertIn('Ambiguous file name', self.output)
        self.assertEqual(row['outside_scope'], ['BRIEF.md', 'extra.md', 'other/BRIEF.md'])

    def test_only_declared_references_are_read_only_and_duplicates_count_once(self):
        row = self.report('Read BRIEF.md and tasks/BRIEF.md. Edit cli.py and other.py.',
                          ['src/cli.py'], references=['tasks/BRIEF.md', 'tasks/BRIEF.md', 'src/cli.py'])
        self.assertEqual(row['cited_files'], ['other.py', 'src/cli.py'])
        self.assertEqual(row['cited_references'], ['tasks/BRIEF.md'])
        self.assertEqual(row['outside_scope'], ['other.py'])
