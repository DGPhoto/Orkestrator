"""R03: the Python shipped with Orkestrator is used only when it is complete, unchanged and for this computer.

The bundle is fake: its interpreter is a text file and is never run.
"""
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from supervisor_runtime import bundled_python as bp

PYTHON = 'bin/python3.12'
FILES = {PYTHON: b'fake interpreter', 'lib/python3.12/os.py': b'# os\n', 'LICENSE.txt': b'license\n'}


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Bundle(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / 'python è qui'
        for rel, data in FILES.items():
            self.put(rel, data)
        (self.root / PYTHON).chmod(0o755)
        self.data = {'format': 1, 'python': '3.12.8', 'system': 'linux', 'processor': 'x86_64',
                     'origin': {'url': 'https://example.invalid/python.tar.gz', 'sha256': 'a' * 64},
                     'interpreter': PYTHON, 'files': {rel: sha(data) for rel, data in FILES.items()}}
        self.write()

    def put(self, rel, data):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def write(self, **changes):
        self.data.update(changes)
        self.put(bp.MANIFEST, json.dumps(self.data).encode())

    def check(self, **more):
        return bp.check(self.root, **{'system': 'Linux', 'processor': 'x86_64', **more})

    def refused(self, reason, words='', **more):
        result = self.check(**more)
        self.assertEqual(result.reason, reason, result.message)
        self.assertFalse(result.ok)
        self.assertIsNone(result.interpreter)
        self.assertIn(words, result.message)
        self.assertTrue(result.message)

    def link(self, path, target, folder=False):
        try:
            path.symlink_to(target, target_is_directory=folder)
        except (OSError, NotImplementedError):
            self.skipTest('links cannot be created here')

    # A valid bundle

    def test_valid_bundle_gives_its_interpreter(self):
        result = self.check()
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.interpreter, self.root / 'bin' / 'python3.12')
        self.assertTrue(result.interpreter.is_absolute())
        self.assertIsNone(result.reason)
        self.assertEqual((result.manifest.python, result.manifest.origin_url, result.manifest.origin_sha256),
                         ('3.12.8', 'https://example.invalid/python.tar.gz', 'a' * 64))
        self.assertEqual(result.manifest_sha256, sha((self.root / bp.MANIFEST).read_bytes()))

    def test_names_of_systems_and_processors(self):
        for system, processor, given in (('windows', 'x86_64', ('Windows', 'AMD64')),
                                         ('macos', 'arm64', ('Darwin', 'arm64')),
                                         ('linux', 'arm64', ('Linux', 'aarch64'))):
            with self.subTest(system=system, processor=processor):
                self.write(system=system, processor=processor)
                self.assertTrue(self.check(system=given[0], processor=given[1]).ok)

    def test_this_computer_is_the_default(self):
        self.write(system='windows', processor='arm64')
        with patch.object(bp, 'platform', SimpleNamespace(system=lambda: 'Windows', machine=lambda: 'ARM64')):
            self.assertTrue(bp.check(self.root).ok)
        with patch.object(bp, 'platform', SimpleNamespace(system=lambda: 'Linux', machine=lambda: 'x86_64')):
            self.assertEqual(bp.check(self.root).reason, bp.OTHER_SYSTEM)

    def test_check_only_reads(self):
        def snapshot():
            return {str(p): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                    for p in self.base.rglob('*')}
        before, env = snapshot(), dict(os.environ)
        with patch.object(subprocess, 'Popen', side_effect=AssertionError('started a program')), \
                patch.object(urllib.request, 'urlopen', side_effect=AssertionError('used the network')):
            self.assertTrue(self.check().ok)
            self.refused(bp.OTHER_SYSTEM, system='Windows')
        self.assertEqual(snapshot(), before)
        self.assertEqual(dict(os.environ), env)

    # Refusals

    def test_reasons_are_distinct(self):
        reasons = (bp.ABSENT, bp.INVALID, bp.OUTSIDE, bp.OTHER_SYSTEM, bp.ALTERED, bp.UNREADABLE)
        self.assertEqual(len(set(reasons)), 6)

    def test_absent(self):
        empty = self.base / 'empty'
        empty.mkdir()
        for folder in (self.base / 'none', empty):
            with self.subTest(folder=folder.name):
                self.assertEqual(bp.check(folder).reason, bp.ABSENT)

    def test_other_system_or_processor(self):
        self.refused(bp.OTHER_SYSTEM, 'for linux x86_64, this computer is windows x86_64', system='Windows')
        self.refused(bp.OTHER_SYSTEM, 'this computer is linux arm64', processor='aarch64')

    def test_changed_file(self):
        self.put('lib/python3.12/os.py', b'# OS\n')
        self.refused(bp.ALTERED, 'os.py')

    def test_changed_interpreter(self):
        self.put(PYTHON, b'other')
        self.refused(bp.ALTERED, PYTHON)

    def test_missing_file(self):
        (self.root / 'LICENSE.txt').unlink()
        self.refused(bp.ALTERED, 'LICENSE.txt')

    def test_added_file(self):
        self.put('lib/python3.12/sitecustomize.py', b'')
        self.refused(bp.ALTERED, 'sitecustomize.py')

    def test_folder_in_place_of_a_file(self):
        (self.root / 'LICENSE.txt').unlink()
        (self.root / 'LICENSE.txt').mkdir()
        self.refused(bp.ALTERED, 'LICENSE.txt')

    def test_missing_manifest(self):
        (self.root / bp.MANIFEST).unlink()
        self.refused(bp.ALTERED, bp.MANIFEST)

    def test_manifest_rewritten_with_the_files(self):
        trusted = self.check().manifest_sha256
        self.assertTrue(self.check(manifest_sha256=trusted).ok)
        self.put(PYTHON, b'other')
        self.write(files={**self.data['files'], PYTHON: sha(b'other')})
        self.assertTrue(self.check().ok)  # without the trusted digest it cannot be noticed
        self.refused(bp.ALTERED, 'not the expected one', manifest_sha256=trusted)

    @unittest.skipUnless(os.name == 'posix', 'Windows has no permission to execute')
    def test_interpreter_without_permission_to_execute(self):
        (self.root / PYTHON).chmod(0o644)
        self.refused(bp.ALTERED, 'not executable')

    def test_paths_outside(self):
        (self.base / 'evil').write_bytes(b'evil')
        for path in ('../evil', 'bin/../../evil', '/bin/sh', 'C:/python.exe', 'C:python.exe', '..\\evil',
                     '\\\\host\\share\\python.exe', '.. /evil', './evil', 'bin//python', 'a\x00b', 'python.exe:x'):
            with self.subTest(path=path, where='files'):
                self.write(interpreter=PYTHON, files={PYTHON: sha(FILES[PYTHON]), path: sha(b'evil')})
                self.refused(bp.OUTSIDE)
            with self.subTest(path=path, where='interpreter'):
                self.write(interpreter=path)
                self.refused(bp.OUTSIDE)

    def test_linked_file(self):
        outside = self.base / 'outside'
        outside.write_bytes(FILES[PYTHON])  # same content: the hash alone would accept it
        outside.chmod(0o755)
        (self.root / PYTHON).unlink()
        self.link(self.root / PYTHON, outside)
        self.refused(bp.OUTSIDE, PYTHON)

    def test_linked_folder(self):
        (self.root / 'lib').rename(self.base / 'lib')
        self.link(self.root / 'lib', self.base / 'lib', folder=True)
        self.refused(bp.OUTSIDE, 'lib')

    def test_linked_manifest(self):
        (self.root / bp.MANIFEST).rename(self.base / 'manifest')
        self.link(self.root / bp.MANIFEST, self.base / 'manifest')
        self.refused(bp.OUTSIDE, 'manifest')

    def test_invalid_manifest(self):
        for raw in (b'', b'{', b'[]', b'\xff', b'null', b'[' * 200000):
            with self.subTest(raw=raw[:5]):
                self.put(bp.MANIFEST, raw)
                self.refused(bp.INVALID)
        good = dict(self.data)
        for change in ({'format': 2}, {'format': True}, {'python': '3.12'}, {'python': 3}, {'system': ''},
                       {'processor': None}, {'origin': 'https://example.invalid'}, {'origin': {'url': 'x'}},
                       {'interpreter': None}, {'interpreter': 'bin/other'}, {'files': {}}, {'files': [PYTHON]},
                       {'files': {PYTHON: 'abc'}}, {'files': {PYTHON: None}},
                       {'files': {**good['files'], bp.MANIFEST: 'a' * 64}}):
            with self.subTest(change=change):
                self.write(**{**good, **change})
                self.refused(bp.INVALID)

    def test_unreadable(self):
        with patch.object(bp, '_sha256', side_effect=PermissionError(13, 'Permission denied')):
            self.refused(bp.UNREADABLE, 'Permission denied')


if __name__ == '__main__':
    unittest.main()
