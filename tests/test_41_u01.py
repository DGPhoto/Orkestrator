"""U01: the journal of one engine update always gives one next action, also after a crash or damage."""
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from supervisor_runtime import update_journal as uj  # noqa: E402

OLD = {'tag': 'engine/1.0.0', 'sha': 'a' * 40}
NEW = {'tag': 'engine/1.1.0', 'sha': 'b' * 40}
PROOF = {'checked': ['one', 'two'], 'note': 'perché'}

# Written here in full, not taken from the module: a change of the rules must be seen.
ALLOWED = {
    'requested': {'draining', 'refused'},
    'draining': {'safe_point_reached', 'refused'},
    'safe_point_reached': {'installing', 'draining', 'refused'},
    'installing': {'trial', 'returned_to_previous'},
    'trial': {'confirmed', 'returned_to_previous'},
    'confirmed': set(),
    'returned_to_previous': set(),
    'refused': set(),
}
ACTION = {
    'requested': 'drain',
    'draining': 'wait_for_safe_point',
    'safe_point_reached': 'check_safe_point',
    'installing': 'install',
    'trial': 'continue_trial',
    'confirmed': 'use_new_version',
    'returned_to_previous': 'use_old_version',
    'refused': 'use_old_version',
}
MAIN = ['requested', 'draining', 'safe_point_reached', 'installing', 'trial']
ROUTE = {phase: MAIN[:i + 1] for i, phase in enumerate(MAIN)}
ROUTE.update({'confirmed': MAIN + ['confirmed'], 'returned_to_previous': MAIN + ['returned_to_previous'],
              'refused': ['requested', 'refused']})


class Crash(BaseException):
    """The computer stops: no handler of the program may catch it."""


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve()
        self.now = 1000

    def journal(self, name='update.json'):
        ids = iter('update-%d' % n for n in range(1, 100))
        return uj.UpdateJournal(self.folder / name, clock=lambda: self.now, new_id=lambda: next(ids))

    def step(self, journal, phase):
        self.now += 1
        if phase == 'requested':
            return journal.request(OLD, NEW, reason='why requested', evidence=PROOF)
        return journal.advance(phase, reason='why ' + phase, evidence=PROOF)

    def at(self, phase, name='update.json'):
        journal = self.journal(name)
        for step in ROUTE[phase]:
            self.step(journal, step)
        return journal


class Transitions(Case):
    def test_the_phases(self):
        self.assertEqual(set(uj.PHASES), set(ALLOWED))

    def test_every_pair_of_phases(self):
        for start, allowed in ALLOWED.items():
            for target in [*ALLOWED, 'unknown', None]:
                if target == 'requested':
                    continue                        # see Requests
                with self.subTest(start=start, target=target):
                    journal = self.at(start, '%s-%s.json' % (start, target))
                    before = journal.path.read_bytes()
                    if target in allowed:
                        self.assertEqual(self.step(journal, target).phase, target)
                        self.assertEqual(self.journal(journal.path.name).read().action, ACTION[target])
                    else:
                        with self.assertRaises(uj.IllegalTransition):
                            journal.advance(target, reason='x', evidence=PROOF)
                        self.assertEqual(journal.path.read_bytes(), before)

    def test_no_phase_goes_back_to_requested_with_advance(self):
        for start in ALLOWED:
            journal = self.at(start, start + '.json')
            with self.subTest(start), self.assertRaises(uj.IllegalTransition):
                journal.advance('requested', reason='x', evidence=PROOF)

    def test_nothing_advances_without_a_request(self):
        for target in ALLOWED:
            with self.subTest(target), self.assertRaises(uj.IllegalTransition):
                self.journal().advance(target, reason='x', evidence=PROOF)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_each_transition_keeps_time_versions_reason_and_evidence(self):
        journal = self.at('confirmed')
        saved = json.loads(journal.path.read_text(encoding='utf-8'))
        self.assertEqual((saved['schema'], saved['update_id']), (1, 'update-1'))
        self.assertEqual(saved['transitions'], [
            {'phase': phase, 'time': 1001 + i, 'old_version': OLD, 'new_version': NEW,
             'reason': 'why ' + phase, 'evidence': PROOF} for i, phase in enumerate(ROUTE['confirmed'])])

    def test_what_cannot_be_recorded_changes_nothing(self):
        journal = self.at('draining')
        before = journal.path.read_bytes()
        for reason, evidence in ((' ', PROOF), (None, PROOF), ('x', {}), ('x', None), ('x', ['a']),
                                 ('x', {'a': object()}), ('x', {'a': float('nan')}), ('x', {'a': '\udc80'})):
            with self.subTest(reason=reason, evidence=repr(evidence)), self.assertRaises(uj.JournalError):
                journal.advance('safe_point_reached', reason=reason, evidence=evidence)
        self.assertEqual(journal.path.read_bytes(), before)
        self.assertEqual([p.name for p in self.folder.iterdir()], [journal.path.name])


class Requests(Case):
    def test_only_a_finished_update_makes_room_for_another(self):
        for start, allowed in ALLOWED.items():
            with self.subTest(start):
                journal = self.at(start, start + '.json')
                before = journal.path.read_bytes()
                if allowed:
                    with self.assertRaises(uj.IllegalTransition):
                        self.step(journal, 'requested')
                    self.assertEqual(journal.path.read_bytes(), before)
                    self.assertFalse(journal.last_path.exists())
                else:
                    self.assertEqual(self.step(journal, 'requested').action, 'drain')
                    self.assertEqual(journal.read().record['update_id'], 'update-2')
                    self.assertEqual(journal.last_path.read_bytes(), before)    # its evidence is not lost

    def test_the_versions_must_be_clear(self):
        journal = self.journal()
        for old, new in ((OLD, OLD), (None, NEW), ({'tag': ''}, NEW), (OLD, {'tag': 'engine/1.1.0'}),
                         (OLD, {**NEW, 'sha': 'main'}), (OLD, None)):
            with self.subTest(old=old, new=new), self.assertRaises(uj.JournalError):
                journal.request(old, new, reason='x', evidence=PROOF)
        self.assertEqual(list(self.folder.iterdir()), [])


class Crashes(Case):
    def crash(self, journal, phase, when):
        """Stop at the exchange of the file (before or after it), or in the middle of the temporary file."""
        real = os.replace

        def replace(src, dst):
            if Path(dst) != journal.path:
                return real(src, dst)
            if when == 'half':
                Path(src).write_text('{"schema": 1, "trans', encoding='utf-8')
            if when == 'after':
                real(src, dst)
            raise Crash

        with patch('supervisor_runtime.local.os.replace', replace), self.assertRaises(Crash):
            self.step(journal, phase)

    def test_before_and_after_each_save(self):
        for start, allowed in [(None, {'requested'}), *ALLOWED.items()]:
            for target in allowed or {'requested'}:
                for when in ('half', 'before', 'after'):
                    with self.subTest(start=start, target=target, when=when):
                        name = '%s-%s-%s.json' % (start, target, when)
                        journal = self.at(start, name) if start else self.journal(name)
                        self.crash(journal, target, when)
                        seen = self.journal(name).read()         # a new supervisor
                        self.assertTrue(seen.readable)
                        if when == 'after':
                            self.assertEqual((seen.phase, seen.action), (target, ACTION[target]))
                        else:
                            self.assertEqual((seen.phase, seen.action), (start, ACTION.get(start, 'nothing')))
                            self.assertEqual(self.step(self.journal(name), target).action, ACTION[target])

    def test_crash_around_the_copy_of_the_finished_update(self):
        for when in ('before', 'after'):
            with self.subTest(when):
                journal = self.at('confirmed', when + '.json')
                before = journal.path.read_bytes()
                real = os.replace

                def replace(src, dst):
                    if when == 'after':
                        real(src, dst)
                    raise Crash

                with patch('supervisor_runtime.local.os.replace', replace), self.assertRaises(Crash):
                    self.step(journal, 'requested')
                self.assertEqual(journal.path.read_bytes(), before)
                self.assertEqual(self.step(journal, 'requested').action, 'drain')

    def test_a_disk_error_leaves_the_earlier_phase(self):
        journal = self.at('safe_point_reached')
        with patch('supervisor_runtime.local.os.fsync', side_effect=OSError(28, 'No space left on device')), \
                self.assertRaises(OSError):
            self.step(journal, 'installing')
        self.assertEqual(journal.read().action, 'check_safe_point')


class Damage(Case):
    def no_update(self, journal):
        before = journal.path.read_bytes() if journal.path.is_file() else None
        seen = journal.read()
        self.assertEqual((seen.action, seen.readable, seen.phase, seen.record), ('no_update', False, None, None))
        self.assertIn('No engine update will be installed', seen.reason)
        self.assertIn(str(journal.path), seen.reason)
        for phase in ALLOWED:                       # nothing can go on, least of all an installation
            with self.assertRaises(uj.JournalUnreadable):
                self.step(journal, phase)
        if before is not None:
            self.assertEqual(journal.path.read_bytes(), before, 'the damaged file is kept')
        return seen.reason

    def test_every_truncation(self):
        journal = self.at('installing')
        whole = journal.path.read_bytes().rstrip()
        for size in range(len(whole)):
            journal.path.write_bytes(whole[:size])
            self.assertEqual(journal.read().action, 'no_update', size)
        self.no_update(journal)

    def test_text_that_is_not_a_journal(self):
        journal = self.journal()
        for data in (b'', b'\0' * 200, b'\xff\xfe\xfa', b'null', b'[]', b'{}', b'"installing"', b'[' * 200000):
            with self.subTest(data[:20]):
                journal.path.write_bytes(data)
                self.assertIn('is damaged', self.no_update(journal))

    def test_json_that_tells_an_impossible_story(self):
        journal = self.at('installing')
        good = json.loads(journal.path.read_text(encoding='utf-8'))

        def last(**changes):
            return lambda r: r['transitions'][-1].update(changes)

        changes = {
            'newer format': lambda r: r.update(schema=2),
            'format as true': lambda r: r.update(schema=True),
            'no identifier': lambda r: r.pop('update_id'),
            'empty': lambda r: r.update(transitions=[]),
            'step lost': lambda r: r['transitions'].pop(1),
            'beginning lost': lambda r: r['transitions'].pop(0),
            'not a record': lambda r: r['transitions'].append('trial'),
            'unknown phase': last(phase='ready'),
            'phase of another type': last(phase=['installing']),
            'no time': last(time=None),
            'time not finite': last(time=float('inf')),
            'no reason': last(reason=''),
            'no evidence': last(evidence=None),
            'other new version': last(new_version={**NEW, 'sha': 'c' * 40}),
            'other old version': last(old_version={'tag': 'engine/0.9.0'}),
        }
        for name, change in changes.items():
            with self.subTest(name):
                record = copy.deepcopy(good)
                change(record)
                journal.path.write_text(json.dumps(record), encoding='utf-8')
                self.assertIn('is damaged', self.no_update(journal))

    def test_a_file_that_cannot_be_read_now(self):
        journal = self.at('installing')
        with patch.object(Path, 'read_text', side_effect=PermissionError(13, 'Permission denied')):
            seen = journal.read()
            with self.assertRaises(uj.JournalUnreadable):
                self.step(journal, 'trial')
        self.assertEqual(seen.action, 'no_update')
        self.assertIn('cannot be read (Permission denied)', seen.reason)
        self.assertEqual(journal.read().action, 'install')     # a passing problem loses nothing

    def test_a_folder_in_its_place(self):
        journal = self.journal()
        journal.path.mkdir()
        self.no_update(journal)

    def test_unknown_fields_are_kept(self):
        journal = self.at('installing')
        record = json.loads(journal.path.read_text(encoding='utf-8'))
        record['later'] = 'x'
        journal.path.write_text(json.dumps(record), encoding='utf-8')
        self.assertEqual(self.step(journal, 'trial').record['later'], 'x')


class Independence(Case):
    def test_it_works_without_any_engine(self):
        shutil.copytree(ROOT / 'supervisor_runtime', self.folder / 'supervisor_runtime',
                        ignore=shutil.ignore_patterns('__pycache__'))
        code = ('import sys; sys.path.insert(0, sys.argv[1])\n'
                'from supervisor_runtime.update_journal import UpdateJournal\n'
                'print(UpdateJournal(sys.argv[2]).read().action)\n'
                'print([m for m in sys.modules if m.split(".")[0] == "orchestrator"])\n')
        done = subprocess.run([sys.executable, '-I', '-B', '-c', code, str(self.folder), str(self.folder / 'none.json')],
                              cwd=self.folder, capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout.split()), (0, ['nothing', '[]']), done.stderr)


if __name__ == '__main__':
    unittest.main()
