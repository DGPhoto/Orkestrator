"""F17: a suite divided into parts must select every test file of the project."""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import Env
from orchestrator.core.config import ConfigError, ProjectConfig
from orchestrator.core.validation import run_validation, validation_ok
from orchestrator.core.validation_progress import record_failure

ROOT = Path(__file__).resolve().parent.parent
PASSING = 'import unittest\n\n\nclass T(unittest.TestCase):\n    def test_it(self):\n        pass\n'
FAILING = PASSING.replace('pass\n', 'self.fail("no")\n')
CANNOT = 'it cannot be checked that the parts run every test file'


def part(name, *words):
    return {'name': name, 'command': [sys.executable, *words]}


def discover(name, pattern, folder='tests'):
    return part(name, '-B', '-m', 'unittest', 'discover', '-s', folder, '-p', pattern)


def suite(*parts, **more):
    return {'name': 'suite', 'type': 'test_suite', 'tests': list(parts), **more}


class Folder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve() / 'repo'
        self.logs = self.repo.parent / 'logs' / 'validation' / 'T1'
        self.repo.mkdir()

    def write(self, *names, text=PASSING):
        for name in names:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding='utf-8')

    def validate(self, *steps, **more):
        results, steps = run_validation({'steps': list(steps)}, self.repo, self.logs, {}, **more)
        return results[-1], validation_ok(results, steps)

    def log(self, result):
        return Path(result['log']).read_text(encoding='utf-8')


class RealParts(Folder):
    """The parts really run, with the unittest of this Python."""

    def test_a_file_in_no_part_fails_with_its_name(self):
        self.write('tests/test_alpha.py', 'tests/test_41_new.py', 'tests/test_view.py')
        parts = [discover('a-l', 'test_[a-l]*.py'), discover('v', 'test_v*.py')]
        result, ok = self.validate(suite(*parts))
        self.assertFalse(ok)
        self.assertEqual(result['exit'], 1)
        for text in (result['tail'], self.log(result)):
            self.assertIn('tests/test_41_new.py', text)
            self.assertNotIn('test_alpha', text)
            self.assertIn('add a part', text)
            self.assertIn('widen the pattern', text)
        self.assertEqual(result['test_results'], [])        # it fails before hours of tests
        # The correction that the message suggests.
        result, ok = self.validate(suite(*parts, discover('others', 'test_[!a-z]*.py')))
        self.assertTrue(ok, result)
        self.assertNotIn('warning', result)
        self.assertNotIn(CANNOT, self.log(result))

    def test_a_file_in_two_parts_warns(self):
        self.write('tests/test_alpha.py', 'tests/test_beta.py')
        result, ok = self.validate(suite(discover('all', 'test_*.py'), discover('b', 'test_b*.py')))
        self.assertTrue(ok, result)
        self.assertIn('tests/test_beta.py (all, b)', result['warning'])
        self.assertNotIn('alpha', result['warning'])
        self.assertEqual(self.log(result).count('WARNING'), 1)

    def test_unreadable_commands_are_logged_once(self):
        self.write('tests/test_alpha.py', 'tests/test_beta.py')
        unread = [part('one', '-c', 'pass'), part('two', '-c', 'pass')]
        live = self.logs.parent.parent / 'tests-live.log'
        for parts in (unread, [discover('a', 'test_a*.py'), *unread]):
            with self.subTest(len(parts)):
                live.unlink(missing_ok=True)
                # Also with a first run of the tests that failed before.
                result, ok = self.validate(suite(*parts), failed_first={'step': 'suite', 'tests': ['one']})
                self.assertTrue(ok, result)
                text = live.read_text(encoding='utf-8')
                self.assertEqual(text.count(CANNOT), 1)
                self.assertRegex(text, r'one \(program .*; two \(program ')
        self.assertIn('No other part selects: tests/test_beta.py.', text)

    def test_the_program_agrees_with_unittest(self):
        """Every file that the engine counts as selected is run by unittest, and no other."""
        self.write('tests/test_a.py', 'tests/test-b.py', 'tests/plain/test_c.py', 'tests/pack/__init__.py',
                   'tests/pack/test_d.py', text='raise SystemExit("ran " + __file__)\n')
        self.write('tests/pack/__init__.py', text='')
        for pattern, expected in (('test_a.py', True), ('test-b.py', False), ('test_c.py', False), ('test_d.py', True)):
            with self.subTest(pattern):
                done = subprocess.run(discover('x', pattern)['command'], cwd=self.repo, capture_output=True, text=True,
                                      timeout=60)
                self.assertEqual('ran ' in done.stderr, expected, done.stderr)
        result, _ = self.validate(suite(discover('all', 'test*.py')))
        self.assertIn('Not selected: tests/plain/test_c.py, tests/test-b.py\n', result['tail'])

    def test_a_corrected_split_is_progress(self):
        self.write('tests/test_a.py', 'tests/test_b.py')
        self.write('tests/test_c.py', text=FAILING)
        step = suite(discover('part', 'test_[c-z]*.py'))
        state = {'base': 'x', 'counters': {}}
        counts = []
        for name in ('test_a.py', 'test_b.py', None):
            results, _ = run_validation({'steps': [step]}, self.repo, self.logs, {})
            counts.append(record_failure(state, results, 'mandate')[0])
            if name:
                (self.repo / 'tests' / name).unlink()
        self.assertEqual(counts, [1, 0, 0])


# Stands in for pytest, which may not be installed: like it, exit code 5 when no test is found.
PYTEST = """import pathlib, sys
ignored = [pathlib.Path(a[9:]) for a in sys.argv if a.startswith('--ignore=')]
found = []
for a in sys.argv[1:]:
    if not a.startswith('-'):
        p = pathlib.Path(a)
        found += [f for f in (p.glob('test_*.py') if p.is_dir() else [p]) if f not in ignored]
sys.exit(0 if any('def test_' in f.read_text() for f in found) else 5)
"""


class EmptyParts(Folder):
    """The parts really run. A part without files is not a failure; a part whose files have no tests is."""
    NOTE = 'part others: no test file yet'

    def setUp(self):
        super().setUp()
        self.write('pytest.py', text=PYTEST)

    def pytest(self, name, *words):
        return part(name, '-m', 'pytest', *words)

    def test_the_documented_examples_with_an_empty_last_part(self):
        for name, files in (('V41-F17.md', ('parser', 'integration')),
                            ('RC8-TEST-SUITES.md', ('parser', 'integration', 'catalog'))):
            self.write(*(f'tests/test_{x}.py' for x in files))
            text = (ROOT / 'docs' / name).read_text(encoding='utf-8')
            for example in re.findall(r'```json\n(.*?)```', text, re.S):
                step = json.loads(example)['validation']['steps'][0]
                for case in step['tests']:
                    self.assertEqual(case['command'][0], 'python')
                    case['command'][0] = sys.executable
                with self.subTest(name, first=step['tests'][0]['name']):
                    result, ok = self.validate(step)
                    self.assertTrue(ok, result)
                    self.assertEqual(result['failed_tests'], [])
                    self.assertEqual(self.log(result).count(self.NOTE), 1)
                    self.assertEqual(self.log(result).count('no test file yet'), 1)

    def test_a_file_without_tests_still_fails(self):
        self.write('tests/test_a.py')
        self.write('tests/test_41_new.py', text='')
        step = suite(self.pytest('a', 'tests/test_a.py'),
                     self.pytest('others', 'tests', '--ignore=tests/test_a.py'))
        result, ok = self.validate(step)
        self.assertFalse(ok)
        self.assertEqual(result['failed_tests'], ['others'])
        self.assertNotIn(self.NOTE, self.log(result))
        # The file goes away: the part that failed before runs first, and is now empty.
        (self.repo / 'tests/test_41_new.py').unlink()
        result, ok = self.validate(step, failed_first={'step': 'suite', 'tests': ['others']})
        self.assertTrue(ok, result)

    @unittest.skipIf(sys.version_info < (3, 12), 'unittest accepts a file without tests before Python 3.12')
    def test_a_file_without_tests_still_fails_with_unittest(self):
        self.write('tests/test_a.py')
        self.write('tests/test_41_new.py', text='')
        result, ok = self.validate(suite(discover('a', 'test_a*.py'), discover('others', 'test_[!a-z]*.py')))
        self.assertFalse(ok)
        self.assertEqual(result['failed_tests'], ['others'])

    def test_other_failures_are_not_excused(self):
        self.write('tests/test_a.py')
        a = self.pytest('a', 'tests/test_a.py')
        empty = self.pytest('others', 'tests', '--ignore=tests/test_a.py')
        for name, last, program in (('not readable', part('others', '-c', 'raise SystemExit(5)'), PYTEST),
                                    ('another code', empty, PYTEST.replace('else 5', 'else 4'))):
            with self.subTest(name):
                self.write('pytest.py', text=program)
                result, ok = self.validate(suite(a, last))
                self.assertFalse(ok)
                self.assertEqual(result['failed_tests'], ['others'])
                self.assertNotIn(self.NOTE, self.log(result))

    def test_a_suite_without_any_file_fails(self):
        (self.repo / 'tests').mkdir()
        result, ok = self.validate(suite(self.pytest('one', 'tests'), self.pytest('others', 'tests')))
        self.assertFalse(ok)
        self.assertEqual(result['failed_tests'], ['one', 'others'])


class Reading(Folder):
    """What the engine reads in the commands. No part is run."""

    def coverage(self, *parts, others=(), **more):
        """(missing files or None, log, warning): None means that the suite may run."""
        with patch('orchestrator.core.testsuite._execute', return_value=[]):
            step = suite(*({'name': f'p{n}', 'command': c.split()} for n, c in enumerate(parts)), **more)
            others = [{'name': f'o{n}', 'command': c.split()} for n, c in enumerate(others)]
            results, _ = run_validation({'steps': [step, *others]}, self.repo, self.logs, {})
        text = self.log(results[0])
        gap = re.findall(r'(?m)^- (.*)$', text) if 'not selected by any part' in text else None
        return gap, text, results[0].get('warning')

    def test_forms_of_unittest(self):
        self.write('tests/test_a.py', 'tests/test_b.py')
        for command, gap in (
                ('python3 -m unittest discover -s tests', None),
                ('py -3 -B -W error -m unittest discover -v tests test_*.py', None),
                (r'C:\Python\python.exe -m unittest discover -stests -ptest_*.py', None),
                ('python -m unittest discover --start-directory=tests --pattern test_a*', ['tests/test_b.py']),
                ('python -m unittest tests.test_a tests/test_b.py', None),
                ('python -m unittest -v tests.test_a', ['tests/test_b.py']),
                ('python -m unittest', ['tests/test_a.py', 'tests/test_b.py'])):    # tests is not a package
            with self.subTest(command):
                found, text, _ = self.coverage(command)
                self.assertEqual(found, gap)
                self.assertNotIn(CANNOT, text)

    def test_commands_that_cannot_be_read(self):
        self.write('tests/test_a.py', 'tests/test_b.py')
        for command in ('npm test', 'bash run.sh', 'python run.py', 'python', 'python -m', 'python -m nose',
                        'python -m unittest discover -s tests -k one', 'python -m unittest tests.test_a.T',
                        'python -m unittest discover -s missing', 'python -m unittest discover -s ..',
                        'pytest -k one', 'pytest -m slow', 'pytest tests/test_a.py::T', 'pytest --unknown', 'pytest gone'):
            with self.subTest(command):
                found, text, _ = self.coverage(command, 'python -m unittest discover -s tests -p test_a.py')
                self.assertIsNone(found)
                self.assertEqual(text.count(CANNOT), 1)
                self.assertIn('No other part selects: tests/test_b.py.', text)

    def test_forms_of_pytest(self):
        self.write('tests/test_a.py', 'tests/deep/b_test.py', 'tests/build/test_c.py', 'tests/check.py')
        a, b, c = 'tests/test_a.py', 'tests/deep/b_test.py', 'tests/build/test_c.py'
        for command, gap in (
                ('pytest', [c]), ('python -m pytest -q tests -x', [c]), ('pytest tests/build tests', None),
                ('pytest tests/test_a.py -vv tests/check.py', [c, b]),
                ('pytest . tests/build --ignore=tests/deep', [b]),
                ('pytest . tests/build --ignore-glob *_test.py', [b]), ('pytest tests/deep', [c, a])):
            with self.subTest(command):
                found, text, _ = self.coverage(command)
                self.assertEqual(found, gap)
                self.assertNotIn(CANNOT, text)

    def test_settings_of_pytest(self):
        self.write('tests/test_a.py', 'tests/check_b.py', 'more/test_c.py')
        for name, text, gap in (
                ('pytest.ini', '[pytest]\ntestpaths = tests\n', ['more/test_c.py']),
                ('tox.ini', '[pytest]\naddopts = -q --ignore=more\n', ['more/test_c.py']),
                ('setup.cfg', '[tool:pytest]\npython_files = test_*.py check_*.py\ntestpaths = more\n',
                 ['tests/check_b.py', 'tests/test_a.py'])):
            with self.subTest(name):
                self.write(name, text=text)
                self.assertEqual(self.coverage('pytest')[0], gap)
                (self.repo / name).unlink()
        for name, text in (('pytest.ini', '[pytest]\naddopts = -m fast\n'), ('conftest.py', 'collect_ignore = ["x"]\n')):
            with self.subTest(name):
                self.write(name, text=text)
                self.assertIn(CANNOT, self.coverage('pytest tests')[1])
                (self.repo / name).unlink()

    @unittest.skipIf(sys.version_info < (3, 11), 'pyproject.toml is read from Python 3.11')
    def test_settings_of_pytest_in_pyproject(self):
        self.write('tests/test_a.py', 'more/test_c.py')
        self.write('pyproject.toml', text='[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
        self.assertEqual(self.coverage('pytest')[0], ['more/test_c.py'])

    def test_other_names_of_test_files(self):
        self.write('tests/check_a.py', 'tests/check_z.py', 'tests/one_test.py', 'tests/helper.py')
        found, _, _ = self.coverage('python -m unittest discover -s tests -p check_[a-l]*.py',
                                    'python -m unittest discover -s tests -p [a-l]*_test.py')
        self.assertEqual(found, ['tests/check_z.py', 'tests/one_test.py'])

    def test_files_of_other_checks_and_ignored_files(self):
        self.write('tests/test_a.py', 'web/test_b.py', 'examples/x/test_c.py')
        command = 'python -m unittest discover -s tests'
        self.assertEqual(self.coverage(command)[0], ['examples/x/test_c.py', 'web/test_b.py'])
        found, _, warning = self.coverage(command, others=['python -m unittest discover -s web'],
                                          ignored_tests=['examples/*'])
        self.assertIsNone(found)
        self.assertIsNone(warning)

    def test_environments_are_not_the_project(self):
        self.write('tests/test_a.py', 'env/lib/test_b.py', 'env/pyvenv.cfg', 'node_modules/m/test_c.py')
        self.assertIsNone(self.coverage('python -m unittest discover -s tests')[0])

    @unittest.skipUnless(shutil.which('git'), 'git is not installed')
    def test_files_that_git_ignores(self):
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True, capture_output=True, timeout=60)
        self.write('.gitignore', text='out/\n')
        self.write('tests/test_a.py', 'out/test_b.py', 'new/test_\u00e8.py')
        self.assertEqual(self.coverage('python -m unittest discover -s tests')[0], ['new/test_\u00e8.py'])

    def test_many_files_stay_readable(self):
        self.write(*(f'tests/test_{n:02}.py' for n in range(30)))
        with patch('orchestrator.core.testsuite._execute', return_value=[]):
            result, _ = self.validate(suite(discover('a', 'test_a*.py')))
        self.assertIn('and 20 more', result['tail'])
        self.assertLess(len(result['tail']), 1500)          # what the event of the failure keeps
        self.assertIn('- tests/test_29.py', self.log(result))


class Settings(Env):
    def test_ignored_tests(self):
        for value, good in ((['examples/*'], True), ([], True), ('examples', False), ([1], False), ([''], False)):
            cfg = self.project()
            cfg['validation']['steps'] = [suite(discover('all', 'test*.py'), ignored_tests=value)]
            with self.subTest(value):
                if good:
                    ProjectConfig(cfg, self.instance)
                else:
                    with self.assertRaisesRegex(ConfigError, 'ignored_tests'):
                        ProjectConfig(cfg, self.instance)


class Documents(Folder):
    def test_the_examples_are_complete_also_with_new_files(self):
        examples = []
        for name, count in (('V41-F17.md', 2), ('RC8-TEST-SUITES.md', 1)):
            found = re.findall(r'```json\n(.*?)```', (ROOT / 'docs' / name).read_text(encoding='utf-8'), re.S)
            self.assertEqual(len(found), count, name)
            examples += found
        self.write('tests/test_parser.py', 'tests/test_catalog.py', 'tests/test_integration.py', 'tests/test_new.py',
                   'tests/test_41_new.py')
        for example in examples:
            step = json.loads(example)['validation']['steps'][0]
            with self.subTest(step['tests'][0]['name']), \
                    patch('orchestrator.core.testsuite._execute', return_value=[]):
                result, _ = self.validate(step)
                self.assertNotIn('not selected', result['tail'])
                self.assertNotIn('warning', result)
                self.assertNotIn(CANNOT, self.log(result))
                # The last part is the one that makes it complete.
                result, _ = self.validate({**step, 'tests': step['tests'][:-1]})
                self.assertIn('tests/test_41_new.py', result['tail'])

    def test_the_wizard_says_why_a_last_part_is_needed(self):
        text = (ROOT / 'orchestrator' / 'ui' / 'wizard.py').read_text(encoding='utf-8')
        self.assertIn('a test file in no part makes the check fail', text)


if __name__ == '__main__':
    unittest.main()
