"""V54 (M3): questions.json of an earlier version is copied before the first rewrite, and its questions keep their fields."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import Env  # noqa: I001  (sets up the test environment first)
from orchestrator.core import questions as q_mod
from orchestrator.core.questions import Questions, upgrade
from orchestrator.core.util import FakeClock, read_json

OLD = {'id': 'Q-001', 'created': '2026-12-21T08:05:00Z', 'project': 'demo', 'task': 'T2', 'recipient': 'human',
       'category': 'technical', 'kind': 'agent_stop', 'problem': 'Quale formato?', 'context': 'Rapporto',
       'alternatives': ['CSV', 'JSON'], 'recommendation': 'CSV', 'consequences': 'T2 resta fermo; il lavoro è conservato.',
       'blocked_tasks': ['T2'], 'phase': 'develop', 'branch': None, 'sha': None, 'status': 'open', 'answer': None,
       'answered_by': None, 'answered_at': None, 'decision': None, 'fingerprint': 'f'}


def content(problem='Quale formato?'):
    # Not the layout of write_json: a copy made by reading and writing the JSON again would differ.
    return json.dumps({'items': [{**OLD, 'problem': problem}], 'next': 2}, indent=1).encode('utf-8') + b'\r\n'


class Copy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.instance = Path(tmp.name)
        self.folder = self.instance / 'questions'
        self.folder.mkdir()
        self.path = self.folder / 'questions.json'
        self.first = self.folder / 'questions-earlier-version.json'
        self.second = self.folder / 'questions-earlier-version-2.json'

    def load(self):
        return Questions(self.instance, FakeClock(), 'demo')

    def names(self):
        return sorted(p.name for p in self.folder.iterdir())

    def test_exact_copy_before_the_rewrite(self):
        self.path.write_bytes(content())
        qs = self.load()
        self.assertEqual(self.names(), ['questions.json'])  # reading writes nothing
        with patch.object(q_mod, 'write_json', side_effect=OSError('stopped here')):
            with self.assertRaises(OSError):
                qs.save()
        self.assertEqual(self.first.read_bytes(), content())  # already there when the rewrite begins
        self.assertEqual(self.path.read_bytes(), content())
        self.load().save()  # the next start: same copy, no second one
        self.assertEqual(self.names(), [self.first.name, 'questions.json'])
        self.assertNotEqual(self.path.read_bytes(), content())

    def test_any_first_save_makes_the_copy(self):
        self.path.write_bytes(content())
        self.load().answer('Q-001', 'op', 'CSV')
        self.assertEqual(self.first.read_bytes(), content())

    def test_copy_that_cannot_be_written_leaves_the_original(self):
        self.path.write_bytes(content())
        qs = self.load()
        with patch.object(q_mod.os, 'replace', side_effect=OSError(28, 'No space left on device')), \
                patch.object(q_mod, 'write_json') as rewrite:
            with self.assertRaises(OSError):
                qs.save()
        rewrite.assert_not_called()
        self.assertEqual(self.names(), ['questions.json'])
        self.assertEqual(self.path.read_bytes(), content())
        self.assertTrue(qs.upgraded)  # tried again at the next save
        qs.save()
        self.assertEqual(self.first.read_bytes(), content())

    def test_an_earlier_copy_is_never_replaced(self):
        for problem in ('Uno?', 'Due?'):  # update, return to the earlier version, update again
            self.path.write_bytes(content(problem))
            self.load().save()
        self.assertEqual((self.first.read_bytes(), self.second.read_bytes()), (content('Uno?'), content('Due?')))

    def test_no_copy_without_questions_to_rewrite(self):
        qs = self.load()
        qs.ask(task='T1', recipient='human', problem='x', kind='technical_block')
        self.load().save()
        self.assertEqual(self.names(), ['questions.json'])


    def file_item(self):
        return read_json(self.path)['items'][0]

    def test_the_earlier_version_finds_its_fields_as_before(self):
        self.path.write_bytes(content())
        self.load().save()
        saved = self.file_item()
        self.assertEqual({k: v for k, v in saved.items() if k != 'english'}, OLD)
        for q in (self.load().get('Q-001'), upgrade(saved)):  # the engine, and the commands that read the file
            self.assertIn('needs a decision from you', q['problem'])
            self.assertEqual(q['technical']['problem'], OLD['problem'])
            self.assertEqual(len(q['actions']), len(q['alternatives']))
            self.assertNotIn('english', q)

    def test_later_saves_keep_both_texts(self):
        self.path.write_bytes(content())
        self.load().save()
        qs = self.load()
        self.assertFalse(qs.upgraded)  # nothing to rewrite at the next start
        before = qs.get('Q-001')['problem']
        qs.ask(task='T1', recipient='human', problem='x', kind='technical_block')
        self.load().answer('Q-001', 'op', 'CSV')
        saved = self.file_item()
        self.assertEqual((saved['status'], saved['answer']), ('answered', 'CSV'))
        for field in ('problem', 'context', 'alternatives', 'recommendation', 'consequences'):
            self.assertEqual(saved[field], OLD[field])
        self.assertEqual(self.load().get('Q-001')['problem'], before)
        self.assertNotIn('english', read_json(self.path)['items'][1])  # asked by this version
        self.assertEqual(self.names(), [self.first.name, 'questions.json'])

    def test_answer_given_in_the_earlier_version_is_kept(self):
        self.path.write_bytes(content())
        self.load().save()
        data = read_json(self.path)  # the earlier version changes its fields and leaves the others
        data['items'][0].update(status='answered', answer='JSON', decision='JSON', answered_by='op')
        self.path.write_text(json.dumps(data), encoding='utf-8')
        qs = self.load()
        self.assertEqual((qs.get('Q-001')['status'], qs.get('Q-001')['answer']), ('answered', 'JSON'))
        self.assertEqual(qs.items('open'), [])


class FirstStart(Env):
    def test_first_start_of_the_engine_keeps_the_copy(self):
        folder = self.instance / 'questions'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'questions.json').write_bytes(content())
        self.service()
        self.assertEqual((folder / 'questions-earlier-version.json').read_bytes(), content())
        [saved] = read_json(folder / 'questions.json')['items']
        self.assertEqual(saved.pop('english')['technical']['problem'], OLD['problem'])
        self.assertEqual(saved, OLD)


if __name__ == '__main__':
    unittest.main()
