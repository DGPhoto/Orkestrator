"""V60: release 4.0.0-rc2 and its hotfix rc2.1. The version that a person sees, the changelog and the release notes.

The tests read the files of the repository and write nothing in it; every program and folder is simulated, except this
Python for ``python -m orchestrator``.
"""
import re
import subprocess
import sys
import unittest
from pathlib import Path

from test_v03_support import V03Case  # noqa: I001  (sets up the test environment first)

import orchestrator
from orchestrator.ui import commands
from supervisor_runtime.releases import version_key

ROOT = Path(__file__).resolve().parents[1]
VERSION = '4.0.0-rc2.1'
RC2 = '4.0.0-rc2'


def read(name):
    return (ROOT / name).read_text(encoding='utf-8')


def section(text, title):
    """The text under a heading of the second level, up to the next one."""
    found = re.search(rf'^## {re.escape(title)}(?!\S)[^\n]*\n(.*?)(?=^## |\Z)', text, re.M | re.S)
    return ' '.join(found.group(1).split()) if found else ''


class Version(V03Case):
    def test_version_shown_by_ork(self):
        for argv in (('version',), ('--version',)):
            with self.subTest(argv):
                self.out.seek(0)
                self.out.truncate()
                self.assertEqual(self.orch_default(*argv), 0)
                self.assertIn(f'Orkestrator {VERSION} (Python', self.text)

    def test_version_of_the_package(self):
        self.assertEqual(orchestrator.__version__, VERSION)
        for argv in (('ork', 'version'), ('ork', '--version'), ('--version',)):
            with self.subTest(argv):
                done = subprocess.run([sys.executable, '-B', '-m', 'orchestrator', *argv], cwd=ROOT, capture_output=True,
                                      text=True, timeout=60)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn(VERSION, done.stdout)

    def test_the_updater_sees_it_after_rc1_and_before_the_release(self):
        ordered = [version_key(f'engine/{v}') for v in ('4.0.0-rc1', RC2, orchestrator.__version__, '4.0.0')]
        self.assertEqual(ordered, sorted(set(ordered)))


class Changelog(unittest.TestCase):
    def setUp(self):
        self.text = read('CHANGELOG.md')
        self.rc2 = section(self.text, RC2)
        self.rc1 = section(self.text, '4.0.0-rc1')

    def test_this_version_comes_first_and_the_earlier_ones_stay(self):
        self.assertEqual(re.findall(r'^## (\S+)', self.text, re.M)[:4],
                         [VERSION, RC2, '4.0.0-rc1', '3.0.0-rc8'])

    def test_what_is_new(self):
        for words in ('ork projects', 'The menu stays on its project', 'ork progress', 'ETA', '--watch', 'ork report',
                      'Markdown or HTML', 'ork --resume', 'ork history', 'ork agents', '--warn-at 50,75 --stop-at 90',
                      'Quota balancing', 'Second review by another AI', 'Modes of work', '`coder` is now `author`',
                      '"source": {"branch"', 'ork task deliver', 'ork email setup', 'orchestrator.planner'):
            self.assertIn(words, self.rc2)

    def test_functions_added_after_rc1_are_not_under_rc1(self):
        self.assertIn('Updating from 3.x', self.rc1)
        for words in ('is now `author`', 'ork task deliver', 'ork progress', 'ork projects'):
            self.assertNotIn(words, self.rc1)

    def test_linked_documents_exist(self):
        links = re.findall(r'\]\((docs/[^)#]+)\)', self.rc2)
        self.assertGreater(len(links), 10)
        self.assertEqual([link for link in links if not (ROOT / link).is_file()], [])


class ReleaseNotes(unittest.TestCase):
    LIMITS = 'Known limitations and planned work'

    def setUp(self):
        self.text = read('docs/V4-RELEASE-NOTES.md')

    def test_they_are_about_rc2(self):
        self.assertTrue(self.text.startswith('# Orkestrator 4.0 rc2'))
        self.assertIn(f'Version `{VERSION}`', self.text)
        self.assertNotIn('Coming in 4.0 rc2', self.text)
        self.assertIn('ork progress', section(self.text, 'What is new in rc2'))

    def test_update_from_rc1_and_the_way_back(self):
        update = section(self.text, 'Updating from 4.0 rc1')
        for words in ('the rc1 installation stays', '--target', 'Going back to rc1', 'write `coder` instead of `author`',
                      '--update-channel preview'):
            self.assertIn(words, update)

    def test_known_limitations_have_every_theme(self):
        limits = section(self.text, self.LIMITS)
        for theme in ('Windows and macOS', 'Checks', 'Sessions and approvals', 'Progress and reports', 'Several projects',
                      'Quota', 'Second review', 'Modes of work', 'Work from a branch', 'Emails', 'Questions of version 3',
                      'Installation', 'Guides', 'Tests of Orkestrator itself'):
            self.assertIn(f'**{theme}.**', limits)
        self.assertIn('`docs/roadmap/4.1/`', limits)
        self.assertIn('separate branch', limits)


class NothingInvented(unittest.TestCase):
    def test_every_command_and_option_named_exists(self):
        parser = commands.parser()
        choices = next(a for a in parser._actions if isinstance(getattr(a, 'choices', None), dict)).choices
        changelog, notes = read('CHANGELOG.md'), read('docs/V4-RELEASE-NOTES.md')
        text = ' '.join([section(changelog, VERSION), section(changelog, RC2), *notes.split()])
        named = re.findall(r'`ork ([a-z][a-z-]*)([^`]*)`', text)
        self.assertGreater(len(named), 15)
        for name, rest in named:
            with self.subTest(command=name + rest):
                self.assertIn(name, commands.COMMANDS)
                shown = choices[name].format_help()
                for option in re.findall(r'--[a-z-]+', rest):
                    self.assertIn(option, shown)


if __name__ == '__main__':
    unittest.main()
