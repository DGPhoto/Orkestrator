"""M07: limits declared by an agent. Only data: no agent, clock or file of the user."""
import subprocess
import sys
import unittest
from pathlib import Path

from orchestrator.core import agent_limits as al
from orchestrator.core.config import AGENT_DEFAULTS
from orchestrator.planner import estimates

FULL = {'context_tokens': 32000, 'tools': True, 'edit_files': True, 'read_only_review': True}


def agent(**changes):
    return {**FULL, **changes}


def without(field):
    return {k: v for k, v in FULL.items() if k != field}


class Declaration(unittest.TestCase):
    def test_valid_partial_and_absent(self):
        for declared in (None, {}, FULL, {'tools': False}, dict.fromkeys(FULL)):
            with self.subTest(declared):
                self.assertEqual(al.problems(declared), [])

    def test_each_wrong_value_is_named(self):
        cases = [('context_tokens', v) for v in (0, -1, 1.5, True, '32000', float('inf'))]
        cases += [(f, v) for f in ('tools', 'edit_files', 'read_only_review') for v in (0, 1, 'yes', [])]
        for field, value in cases:
            with self.subTest(field=field, value=value):
                [text] = al.problems(agent(**{field: value}), 'agents.small.declared')
                self.assertTrue(text.startswith(f'agents.small.declared.{field}: '), text)

    def test_wrong_group_and_unknown_names(self):
        for declared in ([], 'x', 3, False):
            self.assertEqual(len(al.problems(declared)), 1)
        # The contents of the other two "capabilities" are not a declaration.
        for name in ('skills', 'mcp', 'code', 'context_token'):
            [text] = al.problems(agent(**{name: []}))
            self.assertIn(name, text)
        self.assertEqual(len(al.problems({1: 0, 'a': 0})), 2)

    def test_an_invalid_declaration_is_not_trusted(self):
        for declared in (agent(edit_files='no'), agent(context_tokens='1'), []):
            got = al.evaluate(declared, 'author', 1, 100)
            self.assertEqual(got.status, al.UNKNOWN)
            self.assertIn('not valid', got.reason)


class Suitability(unittest.TestCase):
    def test_size_limit_follows_the_unit_of_the_planner(self):
        # 2 points stand for 2 * 16 KiB of files = 8192 tokens; 4000 bytes of mandate = 1000 tokens
        self.assertEqual(estimates.BYTES_PER_POINT, 16 * 1024)
        self.assertEqual(al.needed_tokens(2, 4000), 9192)
        for role in ('author', 'reviewer'):
            self.assertEqual(al.evaluate(agent(context_tokens=9192), role, 2, 4000).status, al.SUITABLE)
            got = al.evaluate(agent(context_tokens=9191), role, 2, 4000)
            self.assertEqual(got.status, al.UNSUITABLE)
            self.assertFalse(got.allowed)
            for part in ('too large', '9192', '9191'):
                self.assertIn(part, got.reason)

    def test_weight_calculated_by_the_planner_is_accepted(self):
        task = {'allowed_paths': ['a.py', 'src/*'], 'acceptance_criteria': ['one', 'two']}
        weight, _ = estimates.weight(task, 'x' * 600, ['a.py'], {'a.py': 8192}, [])
        self.assertEqual(weight, 3.25)
        self.assertEqual(al.evaluate(agent(context_tokens=13312), 'author', weight, 0).status, al.SUITABLE)
        self.assertEqual(al.evaluate(agent(context_tokens=13311), 'author', weight, 0).status, al.UNSUITABLE)

    def test_author_must_edit_and_reviewer_must_be_read_only(self):
        for role, needed, other in (('author', 'edit_files', 'read_only_review'),
                                    ('coder', 'edit_files', 'read_only_review'),
                                    ('reviewer', 'read_only_review', 'edit_files')):
            with self.subTest(role):
                got = al.evaluate(agent(**{needed: False}), role, 1, 100)
                self.assertEqual(got.status, al.UNSUITABLE)
                self.assertIn('read-only' if role == 'reviewer' else 'edit files', got.reason)
                # certain also when nothing else is known
                self.assertEqual(al.evaluate({needed: False}, role).status, al.UNSUITABLE)
                self.assertEqual(al.evaluate(without(needed), role, 1, 100).status, al.UNKNOWN)
                # the ability of the other role does not matter
                for declared in (agent(**{other: False}), without(other)):
                    self.assertEqual(al.evaluate(declared, role, 1, 100).status, al.SUITABLE)

    def test_all_the_obstacles_are_given(self):
        got = al.evaluate(agent(edit_files=False, context_tokens=10), 'author', 5, 100)
        self.assertIn('edit files', got.reason)
        self.assertIn('too large', got.reason)

    def test_tools_and_context_missing_are_unknown(self):
        for declared, word in ((agent(tools=False), 'cannot use tools'), (without('tools'), 'tools'),
                               (without('context_tokens'), 'context'), (agent(context_tokens=None), 'context')):
            with self.subTest(declared):
                got = al.evaluate(declared, 'author', 1, 100)
                self.assertEqual(got.status, al.UNKNOWN)
                self.assertIn(word, got.reason)
                self.assertTrue(got.allowed)

    def test_unknown_measures(self):
        for bad in (None, 0, -1, True, '3', float('nan'), float('inf')):
            with self.subTest(weight=bad):
                got = al.evaluate(FULL, 'author', bad, 100)
                self.assertEqual(got.status, al.UNKNOWN)
                self.assertIn('weight', got.reason)
        for bad in (None, -1, 1.5, True, '3'):
            with self.subTest(size=bad):
                got = al.evaluate(FULL, 'author', 1, bad)
                self.assertEqual(got.status, al.UNKNOWN)
                self.assertIn('mandate', got.reason)
        # one part that is already too large is enough
        for weight, size in ((None, 200000), (50, None)):
            got = al.evaluate(FULL, 'author', weight, size)
            self.assertEqual(got.status, al.UNSUITABLE)
            self.assertIn('at least', got.reason)
        self.assertEqual(al.evaluate(FULL, 'author', sys.float_info.max, 0).status, al.UNSUITABLE)

    def test_role_not_known(self):
        with self.assertRaises(ValueError):
            al.evaluate(FULL, 'operator', 1, 1)


class WithoutDeclaration(unittest.TestCase):
    def test_never_excluded(self):
        for declared in (None, {}, dict.fromkeys(FULL), AGENT_DEFAULTS.get(al.FIELD)):
            for role in ('author', 'coder', 'reviewer'):
                got = al.evaluate(declared, role, 1e9, 10 ** 12)
                self.assertEqual(got, (al.UNKNOWN, 'the agent declares no limits'))
                self.assertTrue(got.allowed)

    def test_can_be_imported_by_the_settings(self):
        # M11 uses it from the core: loading the Planner at import time would make a circular import.
        code = ('import sys, orchestrator.core.agent_limits as a; '
                'assert not [m for m in sys.modules if m.startswith("orchestrator.planner")]; '
                'assert a.needed_tokens(1, 0) == 4096')
        done = subprocess.run([sys.executable, '-B', '-c', code], cwd=Path(__file__).resolve().parents[1],
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == '__main__':
    unittest.main()
