"""M21: versions of the project instructions. Only temporary folders and given times."""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path

from orchestrator.core import instruction_versions as iv
from orchestrator.core.state import Store, new_task_state

NOW = 1_800_000_000.0
AT = '2027-01-15T08:00:00Z'


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / 'state'
        self.clone = self.root / 'work' / 'T1'
        self.clone.mkdir(parents=True)

    def write(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode('utf-8'))
        return path

    def link(self, path, target):
        try:
            os.symlink(target, path)
        except (OSError, NotImplementedError):
            self.skipTest('links are not available here')


class Version(Case):
    def test_same_content_same_version(self):
        a = iv.version_of({'a.md': 'one\ntwo\n', 'dir/b.md': 'x'})
        self.assertEqual(a, iv.version_of({'dir\\b.md': 'x', 'a.md': 'one\r\ntwo\r\n'}))
        # The form that is hashed is fixed: the version must not change between releases or computers.
        self.assertEqual(a, hashlib.sha256(rb'{"a.md":"one\ntwo\n","dir/b.md":"x"}').hexdigest())

    def test_every_difference_counts(self):
        versions = [iv.version_of(t) for t in (
            {'a': 'x'}, {'a': 'y'}, {'b': 'x'}, {'a': 'x', 'b': ''}, {'a': 'x', 'b': None}, {'a': 'x '}, {'a': 'xb'})]
        self.assertEqual(len(set(versions)), len(versions))

    def test_place_and_time_of_the_files_do_not_count(self):
        one = self.write(self.root / 'one' / 'code.md', 'text\n')
        two = self.write(self.root / 'two' / 'other.md', 'text\r\n')
        os.utime(two, (1, 1))
        self.assertEqual(iv.version_of(iv.read_files({'code.md': one})), iv.version_of(iv.read_files({'code.md': two})))

    def test_names_that_depend_on_the_computer_are_refused(self):
        for name in ('/etc/a.md', 'C:\\a.md', 'C:a.md', '\\\\host\\share\\a.md', '../a.md', '', '.'):
            with self.subTest(name), self.assertRaises(iv.InstructionsError):
                iv.version_of({name: 'x'})
        with self.assertRaises(iv.InstructionsError):
            iv.version_of({'d/a.md': 'x', 'd\\a.md': 'y'})


class Sessions(Case):
    def test_running_session_keeps_its_version_and_the_next_gets_the_new_one(self):
        path = self.write(self.root / 'code.md', 'old')
        first = iv.begin(self.state, 'author', iv.read_files({'code.md': path}), NOW)
        self.assertEqual(first.record, {'version': iv.version_of({'code.md': 'old'}), 'at': AT, 'role': 'author'})
        self.write(path, 'new')
        self.assertEqual(first.texts['code.md'], 'old')
        # After a restart only the saved record is left.
        again = iv.resume(self.state, json.loads(json.dumps(first.record)))
        self.assertEqual((again.record, dict(again.texts)), (first.record, {'code.md': 'old'}))
        second = iv.begin(self.state, 'author', iv.read_files({'code.md': path}), NOW + 60)
        self.assertEqual(second.texts['code.md'], 'new')
        self.assertNotEqual(second.record['version'], first.record['version'])
        self.assertEqual(iv.resume(self.state, first.record).texts['code.md'], 'old')

    def test_running_session_survives_the_removal_of_the_file(self):
        path = self.write(self.root / 'code.md', 'old')
        first = iv.begin(self.state, 'author', iv.read_files({'code.md': path}), NOW)
        path.unlink()
        self.assertEqual(iv.resume(self.state, first.record).texts['code.md'], 'old')
        with self.assertRaises(FileNotFoundError):
            iv.read_files({'code.md': path})

    def test_texts_of_a_session_cannot_be_changed(self):
        given = {'code.md': 'old'}
        session = iv.begin(self.state, 'author', given, NOW)
        given['code.md'] = 'new'
        self.assertEqual(session.texts['code.md'], 'old')
        with self.assertRaises(TypeError):
            session.texts['code.md'] = 'new'

    def test_changed_or_missing_copy_is_never_used(self):
        session = iv.begin(self.state, 'author', {'code.md': 'old'}, NOW)
        [copy] = (self.state / iv.FOLDER).iterdir()
        damaged = [json.dumps(x) for x in ({'texts': {'code.md': 'evil'}}, {'texts': {'code.md': 3}}, {'texts': []}, [])]
        for content in (*damaged, 'not JSON', None):
            with self.subTest(content):
                if content is None:
                    copy.unlink()
                else:
                    self.write(copy, content)
                with self.assertRaises(iv.InstructionsError):
                    iv.resume(self.state, session.record)
                iv.begin(self.state, 'author', {'code.md': 'old'}, NOW)     # the content is known: copy put right
                self.assertEqual(iv.resume(self.state, session.record).texts['code.md'], 'old')

    def test_record_that_is_not_a_version_is_refused(self):
        for record in (None, {}, {'version': '../../x', 'at': AT, 'role': 'author'}):
            with self.subTest(record), self.assertRaises(iv.InstructionsError):
                iv.resume(self.state, record)
        with self.assertRaisesRegex(iv.InstructionsError, 'Not a version'):
            iv.load(self.state, '../../x')

    def test_session_without_instructions_or_role_is_refused(self):
        for role, texts in (('author', {}), ('', {'a': 'x'}), (None, {'a': 'x'})):
            with self.subTest(role), self.assertRaises(iv.InstructionsError):
                iv.begin(self.state, role, texts, NOW)


class Authorisation(Case):
    KEPT = {'AGENTS.md': 'old'}

    def compare(self, project, names=('AGENTS.md',)):
        return iv.compare(self.KEPT, project, iv.read_clone(self.clone, names))

    def test_change_in_the_project_is_authorised(self):
        self.write(self.clone / 'AGENTS.md', 'old')
        self.assertEqual(self.compare({'AGENTS.md': 'new'}), (['AGENTS.md'], []))
        self.write(self.clone / 'AGENTS.md', 'new')         # received with an update of the working copy
        self.assertEqual(self.compare({'AGENTS.md': 'new'}), (['AGENTS.md'], []))

    def test_change_of_an_agent_is_not(self):
        self.write(self.clone / 'AGENTS.md', 'mine')
        self.assertEqual(self.compare(self.KEPT), ([], ['AGENTS.md']))
        # Also while a person changes the same file.
        self.assertEqual(self.compare({'AGENTS.md': 'new'}), (['AGENTS.md'], ['AGENTS.md']))

    def test_removed_and_added_files_are_changes_of_an_agent(self):
        self.write(self.clone / 'sub' / 'AGENTS.md', 'mine')
        self.assertEqual(self.compare(self.KEPT, ('AGENTS.md', 'sub/AGENTS.md', 'none.md')),
                         ([], ['AGENTS.md', 'sub/AGENTS.md']))

    def test_unreadable_content_is_a_change_and_not_an_error(self):
        path = self.clone / 'AGENTS.md'
        path.mkdir()
        self.assertEqual(self.compare(self.KEPT).unauthorised, ['AGENTS.md'])
        path.rmdir()
        path.write_bytes(b'\xff\xfe\x00')
        self.assertEqual(self.compare(self.KEPT).unauthorised, ['AGENTS.md'])

    def test_line_endings_of_the_working_copy_are_not_a_change(self):
        self.write(self.clone / 'AGENTS.md', 'a\r\nb\r\n')
        text = {'AGENTS.md': 'a\nb\n'}
        self.assertEqual(iv.compare(text, text, iv.read_clone(self.clone, ['AGENTS.md'])), ([], []))

    def test_link_out_of_the_working_copy_is_a_change(self):
        self.link(self.clone / 'AGENTS.md', self.write(self.root / 'outside.md', 'old'))
        self.assertEqual(self.compare(self.KEPT).unauthorised, ['AGENTS.md'])

    def test_link_inside_the_working_copy_is_read(self):
        self.write(self.clone / 'other.md', 'old')
        self.link(self.clone / 'AGENTS.md', 'other.md')
        self.assertEqual(self.compare(self.KEPT).unauthorised, [])

    def test_session_cannot_start_from_a_working_copy(self):
        self.write(self.clone / 'AGENTS.md', 'mine')
        (self.root / 'x').mkdir()
        for path in (self.clone / 'AGENTS.md', self.root / 'x' / '..' / 'work' / 'T1' / 'AGENTS.md'):
            with self.subTest(path), self.assertRaises(iv.InstructionsError):
                iv.read_files({'AGENTS.md': path}, clones=[self.root / 'work'])

    def test_session_cannot_start_from_a_link_to_a_working_copy(self):
        self.link(self.root / 'code.md', self.write(self.clone / 'AGENTS.md', 'mine'))
        with self.assertRaises(iv.InstructionsError):
            iv.read_files({'code.md': self.root / 'code.md'}, clones=[self.clone])


class TaskState(Case):
    def test_older_task_is_readable_and_takes_the_first_record(self):
        store = Store(self.root)
        old = new_task_state('T1')
        old.pop(iv.KEY, None)                               # as an earlier version saved it
        store.save_task(old)
        t = store.task('T1')
        self.assertEqual((iv.records(t), iv.last(t, 'author')), ([], None))
        record = iv.begin(store.state_dir, 'author', {'code.md': 'x'}, NOW).record
        t[iv.KEY] = iv.with_record(t, record)
        store.save_task(t)
        self.assertEqual(iv.last(store.task('T1'), 'author'), record)
        self.assertIsNone(iv.last(store.task('T1'), 'reviewer'))

    def test_damaged_values_count_as_not_recorded(self):
        good = {'version': 'a' * 64, 'at': AT, 'role': 'author'}
        for value in (None, 'x', 3, {}, [None, 'x', {}, dict(good, version='x'), dict(good, at=None)]):
            with self.subTest(value):
                self.assertEqual(iv.records({iv.KEY: value}), [])
        self.assertEqual(iv.records({iv.KEY: [None, good]}), [good])
        self.assertEqual(iv.records(None), [])

    def test_history_grows_only_when_the_version_of_the_role_changes(self):
        def record(version, role, at=AT):
            return {'version': version * 64, 'at': at, 'role': role}
        t = {}
        for r in (record('a', 'author'), record('b', 'reviewer'), record('a', 'author', 'later'), record('c', 'author'),
                  record('a', 'author')):
            t[iv.KEY] = iv.with_record(t, r)
        self.assertEqual([(r['version'][0], r['role']) for r in t[iv.KEY]],
                         [('a', 'author'), ('b', 'reviewer'), ('c', 'author'), ('a', 'author')])
        self.assertEqual(t[iv.KEY][0]['at'], AT)
        with self.assertRaises(iv.InstructionsError):
            iv.with_record(t, {'version': 'x'})


if __name__ == '__main__':
    unittest.main()
