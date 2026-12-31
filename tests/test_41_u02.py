"""U02: a verified checkpoint of the engine state before an engine update."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import __version__
from orchestrator.core import checkpoint as cp
from orchestrator.core.clock import FakeClock
from orchestrator.core.state import Store, new_task_state

SERVICE = {'status': 'IDLE', 'counters': {'merges': 3}, 'paused': False, 'safe_mode': None,
           'plan': {'rev': 2, 'sha': 'ab' * 32}, 'ratio': 0.5, 'max_tokens': 4000}
PLAN = {'schema_version': 1, 'tasks': [{'id': 'T1', 'title': 'Caffè e 日本'}, {'id': 'T2', 'title': 'Two'}]}


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / 'checkpoints' / 'before-update.json'
        # The credentials of the computer that runs the tests must not matter.
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.clock = FakeClock()
        self.tasks = {'T1': new_task_state('T1'), 'T2': dict(new_task_state('T2'), report='line\nline "two"')}

    def create(self, **changes):
        given = {'service': SERVICE, 'tasks': self.tasks, 'plan': PLAN, 'clock': self.clock}
        return cp.create_checkpoint(self.path, **{**given, **changes})

    def refused(self, reason, call=None, part=None):
        with self.assertRaises(cp.CheckpointError) as caught:
            (call or (lambda: cp.read_checkpoint(self.path)))()
        self.assertEqual((caught.exception.reason, caught.exception.part), (reason, part), caught.exception)
        return str(caught.exception)

    def edit(self, change):
        doc = json.loads(self.path.read_text(encoding='utf-8'))
        change(doc)
        self.path.write_text(json.dumps(doc), encoding='utf-8')

    # --- write and read back
    def test_state_read_back_is_identical(self):
        created = self.create()
        found = cp.read_checkpoint(self.path)
        self.assertEqual(found, created)
        for got, given in ((found.service, SERVICE), (found.tasks, self.tasks), (found.plan, PLAN)):
            self.assertEqual(json.dumps(got), json.dumps(given))        # also types and order
        self.assertEqual(found.engine_version, __version__)
        self.assertEqual(found.created, '2027-01-15T08:00:00Z')
        self.assertEqual(cp.verify_checkpoint(self.path),
                         {'engine_version': __version__, 'created': '2027-01-15T08:00:00Z'})

    def test_state_saved_by_the_engine_store(self):
        store = Store(self.root / 'instance')
        for task in self.tasks.values():
            store.save_task(task)
        store.save_service(SERVICE)
        self.create(service=store.service(), tasks=store.tasks())
        found = cp.read_checkpoint(self.path)
        self.assertEqual((found.service, found.tasks), (store.service(), store.tasks()))

    def test_file_has_versions_time_and_a_hash_for_each_part(self):
        self.create()
        doc = json.loads(self.path.read_text(encoding='utf-8'))
        self.assertEqual((doc['format_version'], doc['engine_version'], doc['created']),
                         (1, __version__, '2027-01-15T08:00:00Z'))
        self.assertEqual(set(doc['parts']), {'service', 'tasks', 'plan'})
        self.assertEqual(len({part['sha256'] for part in doc['parts'].values()}), 3)

    def test_state_that_json_would_change_is_refused(self):
        for value in ({1: 'a'}, (1, 2), float('nan'), '\ud800', object()):
            with self.subTest(value=ascii(value)):
                self.refused(cp.INCOMPATIBLE, lambda: self.create(service={'x': value}), 'service')
        self.refused(cp.INCOMPATIBLE, lambda: self.create(plan=None), 'plan')
        self.refused(cp.INCOMPATIBLE, lambda: self.create(tasks={'T1': None}), 'tasks')
        self.assertFalse(self.path.exists())

    # --- refusals
    def test_every_altered_part_is_refused(self):
        changes = {'service': lambda d: d.update(paused=0),             # equal to False in Python, not in JSON
                   'tasks': lambda d: d['T1'].update(status='DONE'),
                   'plan': lambda d: d['tasks'].reverse()}
        for part, change in changes.items():
            with self.subTest(part=part):
                self.create()
                self.edit(lambda doc: change(doc['parts'][part]['data']))
                self.refused(cp.ALTERED, part=part)

    def test_altered_header_is_refused(self):
        for change in (lambda d: d.update(engine_version='9.9'), lambda d: d.update(created='2020-01-01T00:00:00Z'),
                       lambda d: d.pop('created'), lambda d: d.pop('sha256'), lambda d: d.update(more=1)):
            self.create()
            self.edit(change)
            self.refused(cp.ALTERED)

    def test_part_with_text_that_cannot_be_encoded_is_altered(self):
        self.create()
        self.edit(lambda d: d['parts']['service']['data'].update(status='\ud800'))
        self.refused(cp.ALTERED, part='service')

    def test_truncated_file_is_refused_at_every_length(self):
        self.create(tasks={'T1': {'id': 'T1'}}, plan={'text': 'è'})
        whole = self.path.read_bytes().rstrip()
        for size in range(len(whole)):
            self.path.write_bytes(whole[:size])
            self.refused(cp.TRUNCATED)

    def test_unknown_version_is_refused(self):
        for version in (2, 0, '1', True, None):
            with self.subTest(version=version):
                self.create()
                self.edit(lambda d: d.update(format_version=version))
                self.refused(cp.UNKNOWN_VERSION)

    def test_missing_file_other_file_and_unreadable_file(self):
        self.refused(cp.MISSING)
        self.path.parent.mkdir()
        for text in ('{}', '[]', '{"schema_version": 1}'):
            self.path.write_text(text, encoding='utf-8')
            self.refused(cp.NOT_CHECKPOINT)
        with patch.object(cp, 'read_json', side_effect=PermissionError('denied')):
            self.refused(cp.UNREADABLE)

    def test_missing_and_unknown_parts(self):
        for part in cp.PARTS:
            self.create()
            self.edit(lambda d: d['parts'].pop(part))
            self.refused(cp.MISSING_PART, part=part)
        self.create()
        self.edit(lambda d: d.pop('parts'))
        self.refused(cp.MISSING_PART)
        self.create()
        self.edit(lambda d: d['parts'].update(extra={'sha256': '', 'data': {}}))
        self.refused(cp.INCOMPATIBLE, part='extra')

    def test_part_of_the_wrong_kind_with_correct_hashes(self):
        def change(doc):
            doc['parts']['tasks'] = {'data': ['T1'], 'sha256': cp._hash(['T1'])}
            doc['sha256'] = cp._header_hash(doc)
        self.create()
        self.edit(change)
        self.refused(cp.INCOMPATIBLE, part='tasks')

    def test_expected_engine_version(self):
        self.create(engine_version='4.0.0')
        cp.verify_checkpoint(self.path, engine_version='4.0.0')
        self.refused(cp.INCOMPATIBLE, lambda: cp.verify_checkpoint(self.path, engine_version='4.1.0'))

    # --- interrupted writes
    def test_interrupted_write_leaves_the_previous_checkpoint(self):
        before = self.create()
        content = self.path.read_bytes()
        newer = dict(SERVICE, status='RUNNING')
        for target in ('os.fsync', 'os.replace'):
            with self.subTest(target=target, error='killed'):
                with patch('orchestrator.core.util.' + target, side_effect=KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        self.create(service=newer)
                self.assertEqual(self.path.read_bytes(), content)
                self.assertEqual(cp.read_checkpoint(self.path), before)
            with self.subTest(target=target, error='disk'):
                with patch('orchestrator.core.util.' + target, side_effect=OSError(28, 'No space left')):
                    self.refused(cp.NOT_WRITTEN, lambda: self.create(service=newer))
                self.assertEqual(self.path.read_bytes(), content)
        self.assertEqual(self.create(service=newer).service, newer)     # the next one works

    # --- credentials
    def test_credentials_are_never_copied(self):
        self.create()
        content = self.path.read_bytes()
        os.environ['SOME_API_KEY'] = 'plain-words-value'
        token = 'ghp_' + 'a1B2' * 6
        cases = {'known form': {'note': ['ok', f'use {token} now']}, 'assignment': {'note': 'password=hunter22'},
                 'environment value': {'note': 'x plain-words-value x'}, 'field': {'mail_password': 'short'},
                 'field name': {token: 1}, 'address': {'remote': 'https://me:pw@example.invalid/x.git'}}
        for name, value in cases.items():
            with self.subTest(name):
                message = self.refused(cp.CREDENTIALS, lambda: self.create(
                    tasks={'T1': {'id': 'T1', 'data': value}}), 'tasks')
                self.assertIn('tasks.T1.data', message)
                for secret in (token, 'hunter22', 'plain-words-value', 'short', 'me:pw'):
                    self.assertNotIn(secret, message)
        self.assertEqual(self.path.read_bytes(), content)
        self.assertEqual([p.name for p in self.path.parent.iterdir()], [self.path.name])


if __name__ == '__main__':
    unittest.main()
