"""Hidden task paths, from JSON validation to file and conflict checks."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from orchestrator.core.gitops import Git, IntegrityError, Perimeter
from orchestrator.core.plan import (PlanError, patterns_overlap, plan_hash, plan_text,
                                    validate_plan, with_scope_added)
from orchestrator.core.service import Service


def plan_for(*paths):
    task = dict(id='T1', title='Settings', description='Update settings.', objective='Ready',
                stream='work', priority='normal', repository='app', integration_branch='dev',
                allowed_paths=list(paths), acceptance_criteria=['Checks pass'])
    return {'schema_version': 1, 'tasks': [task]}


class HiddenPaths(unittest.TestCase):
    def test_explicit_names_round_trip_and_match_only_the_named_files(self):
        names = ['.gitignore', '.config/settings.json', '.dockerignore', '.editorconfig',
                 '.github/workflows/check.yml', 'src/.hidden', '..notes', 'a..b']
        plan = json.loads(plan_text(plan_for(*names)))
        self.assertEqual(validate_plan(plan), ([], []))
        scope = Perimeter({}, plan['tasks'][0]['allowed_paths'])
        for name in names:
            with self.subTest(name=name):
                self.assertTrue(scope.allowed(name))
                self.assertTrue(patterns_overlap(name, name))
        for other in ('gitignore', 'other.gitignore', 'src/.gitignore', '.config/other.json'):
            with self.subTest(other=other):
                self.assertFalse(scope.allowed(other))
                self.assertFalse(any(patterns_overlap(other, name) for name in names))

    def test_extend_saved_rc2_scope_without_changing_original_or_globs(self):
        old = plan_for('*.gitignore', 'src/*')
        saved = plan_hash(old)
        new = with_scope_added(old, 'T1', ['.config/*.json'])
        self.assertEqual(plan_hash(old), saved)
        self.assertEqual(validate_plan(old), ([], []))
        self.assertEqual(validate_plan(new, previous=old), ([], []))
        scope = Perimeter({}, new['tasks'][0]['allowed_paths'])
        for name in ('.gitignore', 'src/.hidden', '.config/settings.json'):
            self.assertTrue(scope.allowed(name))
        self.assertFalse(scope.allowed('.config/settings.txt'))
        self.assertTrue(patterns_overlap('.config/*.json', '.config/settings.json'))
        self.assertFalse(patterns_overlap('.config/*.json', 'config/settings.json'))

    def test_only_tasks_sharing_a_hidden_path_conflict(self):
        plan = plan_for('.gitignore', '.config/settings.json')
        plan['tasks'].extend([
            dict(plan_for('src/.gitignore', 'config/*')['tasks'][0], id='T2'),
            dict(plan_for('.config/*')['tasks'][0], id='T3'),
        ])
        errors, warnings = validate_plan(plan)
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn('T1 and T3', warnings[0])
        self.assertIn('.config/settings.json', warnings[0])

    def test_invalid_components_never_match_even_a_broad_pattern(self):
        for path in (None, '', '.', '..', './x', '../x', 'src/./x', 'src/.', 'src/..', '.config/../x',
                     'src/', 'src//x', '/x', '//host/share', 'C:/x', 'C:x', r'src\x', 'src/x:y',
                     'a\0b', '.git', '.git/config', 'src/.GiT/HEAD', '.config/.git/*'):
            with self.subTest(path=path):
                self.assertTrue(validate_plan(plan_for(path))[0])
                self.assertFalse(patterns_overlap('*', path))
                self.assertFalse(patterns_overlap(path, '*'))
                with self.assertRaises(PlanError):
                    with_scope_added(plan_for('src/*'), 'T1', [path])

    def test_repository_rules_still_apply_to_hidden_paths(self):
        repo = {'integration_branches': {'dev': {}}, 'root_files_allowed': ['.gitignore'],
                'forbidden': {'parts': ['.internal'], 'prefixes': ['.config/private/'],
                              'part_prefixes': ['.local'], 'suffixes': ['.blocked']}}
        config = SimpleNamespace(repo=lambda rid: repo, data={'validation': {'steps': [{'name': 'check'}]}})
        plan = plan_for('.gitignore', '.config/*', '*', '*.gitignore')
        self.assertEqual(validate_plan(plan, config), ([], []))
        scope = Perimeter(repo, plan['tasks'][0]['allowed_paths'])
        self.assertTrue(scope.allowed('.gitignore'))
        self.assertTrue(scope.allowed('.config/public'))
        for name in ('.editorconfig', '.internal/*', '.config/private/a', '.local-data/x',
                     '.local*', '*.blocked', '.config/x.blocked', '.GIT/HEAD'):
            with self.subTest(name=name):
                self.assertTrue(validate_plan(plan_for(name), config)[0])
                self.assertFalse(scope.allowed(name))

    def test_hidden_glob_cannot_escape_through_parent_or_link(self):
        plan = plan_for('.config/*')
        self.assertEqual(validate_plan(plan), ([], []))
        scope = Perimeter({}, plan['tasks'][0]['allowed_paths'])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / 'repo'
            root.mkdir()
            git = Git(tmp, {})
            with patch.object(git, 'working_changes', return_value=([], ['.config/file'])):
                self.assertEqual(git.changed(root, scope), (['.config/file'], []))
            with patch.object(git, 'working_changes', return_value=([], ['.config/../../outside'])):
                with self.assertRaises(IntegrityError):
                    git.changed(root, scope)
            # Simulate a linked parent even on systems without permission to create links.
            resolve = Path.resolve
            with patch.object(Path, 'resolve', lambda p: root.parent if p == root / '.config' else resolve(p)), \
                    patch.object(git, 'working_changes', return_value=([], ['.config/file'])):
                with self.assertRaises(IntegrityError):
                    git.changed(root, scope)


class RootFileRules(unittest.TestCase):
    def setUp(self):
        self.repo = {'integration_branches': {'dev': {}}, 'root_files_allowed': ['.gitignore'],
                     'forbidden': {'parts': ['.internal'], 'prefixes': ['src/private/']}}
        self.config = SimpleNamespace(repo=lambda rid: self.repo,
                                      data={'validation': {'steps': [{'name': 'check'}]}})

    def test_folder_pairs_allow_contents_but_not_same_named_root_files(self):
        paths = ['src', 'src/*', '.config/*', '.config', '.gitignore']
        self.assertEqual(validate_plan(plan_for(*paths), self.config), ([], []))
        scope = Perimeter(self.repo, paths)
        for name in ('src/module.py', '.config/settings.json', '.gitignore'):
            self.assertTrue(scope.allowed(name), name)
        for name in ('src', '.config', 'src/private/file', '.config/.internal/file'):
            self.assertFalse(scope.allowed(name), name)

    def test_folder_exception_requires_its_own_pattern_and_respects_forbidden_paths(self):
        for paths in (['README.md'], ['src', 'src2/*'], ['.config', '*'], ['.internal', '.internal/*']):
            with self.subTest(paths=paths):
                errors, _ = validate_plan(plan_for(*paths), self.config)
                self.assertTrue(any(repr(paths[0]) in error for error in errors), errors)

    def test_installed_rc2_menu_plan_passes_startup_verification_unchanged(self):
        saved = plan_for('src', 'src/*')
        meta = {'rev': 1, 'sha': plan_hash(saved)}
        disk = json.loads(plan_text(saved))
        records = {'plan/current.json': disk,
                   'plan/revisions/0001.json': {'new_rev': 1, 'new_sha': meta['sha'], 'plan': saved}}
        store = SimpleNamespace(get=records.get, service=lambda: {'plan': meta})
        service = SimpleNamespace(svc={'plan': meta}, plan=saved, config=self.config, store=store)
        Service.verify_installed_plan(service)
        self.assertEqual(plan_hash(disk), meta['sha'])
