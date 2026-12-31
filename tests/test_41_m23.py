"""M23: stay on a chosen engine version; newer ones are announced, not installed."""
import json
import unittest
from unittest.mock import patch

from test_v03_support import V03Case  # noqa: I001  (sets up the test environment first)
from test_v04_menu import Keys
from test_v06_wizard import WizardCase
from test_v11_commands import Installed
from test_v11a_updater import Base
from orchestrator.ui import updates
from supervisor_runtime.local import Lock, write
from supervisor_runtime.updates import LOCK_FILE, STATE_FILE, forget_selection, pointer_record


class PinnedUpdater(Base):
    def setUp(self):
        super().setUp()
        self.pin = None

    def make(self, **kw):
        return super().make(**{'current': '4.0.0', 'pinned': lambda: self.pin, **kw})

    def later(self):
        self.now = max(self.now, self.updater.s['next_check'])
        return self.updater.step()

    def test_newer_version_is_announced_once_and_never_prepared(self):
        self.pin = '4.0.0'
        self.source.tag('4.0.1', 1)
        results = self.updater.step()
        self.assertEqual(self.kinds(results), ['held', 'up_to_date'])
        self.assertEqual(results[0].message, 'A new version 4.0.1 is available. It will not be installed, because '
                                             'you chose to stay on version 4.0.0.')
        self.assertEqual((self.source.staged, pointer_record(self.root), self.switches), ([], None, []))
        self.updater = self.make()                      # also after a restart
        self.assertEqual([r.message for r in self.later()], ['', ''])
        self.source.tag('4.0.2', 2)
        self.assertIn('4.0.2 is available', self.later()[0].message)
        self.assertEqual(self.source.staged, [])

    def test_an_update_asked_by_the_person_does_not_pass_it_either(self):
        self.pin = '4.0.0'
        self.source.tag('4.0.1', 1)
        self.updater.request_check()
        self.assertEqual(self.step(), ['held', 'up_to_date'])
        self.assertEqual(self.source.staged, [])

    def test_updates_up_to_the_pin(self):
        self.pin = 'engine/4.0.1'
        for n, version in enumerate(('4.0.1', '4.0.2'), 1):
            self.source.tag(version, n)
        look = self.updater.look()
        self.assertEqual((look.kind, look.version, look.held), ('available', '4.0.1', '4.0.2'))
        self.assertEqual(self.step(), ['held', 'available', 'installing'])
        self.assertEqual(self.step(), ['updated'])
        self.assertEqual(self.kinds(self.later()), ['held', 'up_to_date'])
        self.assertEqual(self.source.staged, ['engine/4.0.1'])
        self.assertEqual(self.updater.look().kind, 'held')

    def test_removing_it_updates_at_the_next_step(self):
        self.pin = '4.0.0'
        self.source.tag('4.0.1', 1)
        self.step()
        self.pin = None
        self.assertEqual(self.step(), ['available', 'installing'], 'not after an hour')
        self.assertEqual(self.step(), ['updated'])
        self.assertEqual(pointer_record(self.root)['tag'], 'engine/4.0.1')

    def test_a_version_already_waiting_is_dropped(self):
        self.source.tag('4.0.1', 1)
        self.p1.busy = True
        self.assertEqual(self.step(), ['available', 'waiting'])
        self.pin, self.p1.busy = '4.0.0', False
        self.assertEqual(self.kinds(self.updater.step(check=False)), [])
        self.assertEqual(self.updater.s['phase'], 'IDLE')
        self.assertEqual(self.step(), ['held', 'up_to_date'])
        self.assertIsNone(pointer_record(self.root))

    def test_a_trial_already_begun_can_still_go_back(self):
        self.source.tag('4.0.1', 1)
        self.assertEqual(self.step(), ['available', 'installing'])
        self.pin, self.verdict = '4.0.1', False
        self.assertEqual(self.step(), ['rolled_back'])
        self.assertIsNone(pointer_record(self.root))
        self.assertEqual(self.kinds(self.later()), ['up_to_date'])

    def test_a_pin_that_cannot_be_read_installs_nothing(self):
        self.source.tag('4.0.1', 1)

        def unreadable():
            raise OSError('in use')
        for pinned in (unreadable, 'latest'):
            self.updater = self.make(pinned=pinned)
            self.assertEqual(self.step(), ['pin_unreadable'])
            self.assertEqual(self.updater.look().kind, 'pin_unreadable')
        self.assertEqual(self.source.staged, [])

    def test_journal_of_the_version_before_and_wrong_values(self):
        for held in ({}, {'held': 5}, {'held': 'x'}):
            write(self.root / STATE_FILE, {'schema': 1, 'phase': 'IDLE', 'next_check': self.now + 60, **held})
            self.assertIsNone(self.make().s['held'])
            self.assertEqual(self.kinds(self.make().step()), [])

    def test_choices_refused_with_the_reason(self):
        self.source.tag('4.0.1', 1)
        self.source.tag('4.0.2-rc1', 2)
        self.source.tag('4.0.3', 3)
        write(self.root / STATE_FILE, {'schema': 1, 'failed': ['engine/4.0.3']})
        saved = []
        for version, words in (('newest', 'is not a version'), ('3.9.0', 'is older than the one in use (4.0.0)'),
                               ('9.9.9', 'not among the versions'), ('4.0.2-rc1', 'not among the versions'),
                               ('4.0.3', 'not among the versions')):
            with self.subTest(version):
                result = self.updater.choose_pin(version, saved.append)
                self.assertEqual((result.kind, result.level), ('pin_refused', 'ERROR'))
                self.assertIn(words, result.message)
        self.source.error = OSError('no route')
        self.assertIn('no internet connection', self.updater.choose_pin('4.0.1', saved.append).message)
        self.assertEqual(saved, [])
        self.assertEqual(self.updater.choose_pin('4.0.0', saved.append).kind, 'pinned', 'the one in use: no network')
        self.source.error = None
        self.assertEqual(self.updater.choose_pin(' 4.0.1 ', saved.append).version, '4.0.1')
        self.assertEqual(saved, ['4.0.0', '4.0.1'])

    def test_not_chosen_while_another_program_installs(self):
        lock = Lock(self.root / LOCK_FILE)
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        self.assertEqual(self.updater.choose_pin('4.0.0', self.fail).kind, 'locked')


class Commands(Installed, V03Case):
    """The present version is 4.0.0-rc1."""

    def setUp(self):
        super().setUp()
        self.set_up_engine()
        self.source.tag('4.0.0', 1)
        self.source.tag('4.0.1', 2)

    def menu(self, *keys):
        self.assertEqual(self.ork('menu', stdin=Keys('7', '2', *keys, '0')), 0, self.text)

    def pin(self):
        return updates.read_policy(self.engine).pinned

    def test_set_announce_and_remove(self):
        self.menu('4', '')
        self.assertIn('You chose to stay on version 4.0.0-rc1: newer versions are not installed', self.text)
        self.assertEqual(self.settings()['pinned_version'], '4.0.0-rc1')
        self.assertEqual(self.settings()['update_channel'], 'stable')
        self.assertEqual(self.orch_default('update', '--check'), 0, self.text)
        self.assertIn('A new version 4.0.1 is available. It will not be installed', self.text)
        for _ in range(2):              # said to the person each time, also if the log has it already
            self.assertEqual(self.orch_default('update'), 0, self.text)
            self.assertIn('A new version 4.0.1 is available. It will not be installed', self.text)
            self.assertNotIn('You have the latest version', self.text)
        self.assertEqual((self.source.staged, self.selected()), ([], None))
        self.assertEqual(self.orch_default('settings'), 0)
        self.assertIn('A new version 4.0.1 is available', self.text)
        self.menu('')
        self.assertIn('Nothing was changed', self.text)
        self.assertEqual(self.pin(), '4.0.0-rc1')
        self.menu('2')
        self.assertIsNone(self.pin())
        self.assertNotIn('pinned_version', self.settings())
        self.assertEqual(self.orch_default('update'), 0, self.text)
        self.assertEqual(self.selected(), 'engine/4.0.1')

    def test_a_newer_published_version(self):
        self.menu('4', '4.0.0')
        self.assertEqual(self.orch_default('update', '--check'), 0)
        self.assertIn('Version 4.0.0 is available.', self.text)
        self.assertIn('A new version 4.0.1 is available. It will not be installed', self.text)
        self.assertEqual(self.orch_default('update'), 0, self.text)
        self.assertEqual(self.selected(), 'engine/4.0.0')

    def test_wrong_choice_changes_nothing(self):
        before = self.settings()
        for version, words in (('9.9.9', 'not among the versions'), ('abc', 'is not a version of Orkestrator'),
                               ('3.0.0', 'does not go back')):
            self.menu('4', version)
            self.assertIn(words, self.text)
            self.assertIn('The version to stay on was not changed.', self.text)
            self.assertEqual(self.settings(), before)
        self.assertIsNone(self.selected())

    def test_other_settings_and_the_installer_keep_it(self):
        updates.change_settings(self.engine, channel=updates.Pin('4.0.0'))
        self.assertEqual(self.orch_default('settings', '--auto-update', 'off', '--update-channel', 'preview'), 0)
        self.assertEqual(self.pin(), '4.0.0')
        forget_selection(updates.runtime(self.engine))
        self.assertEqual(updates.new_settings(self.engine, previous=self.settings())['pinned_version'], '4.0.0')
        write(self.engine / 'supervisor.json', {**self.settings(), 'update_channel': 'nightly'})
        updates.change_settings(self.engine, auto=True)     # damaged elsewhere: made again
        self.assertEqual((self.pin(), updates.read_policy(self.engine).damaged), ('4.0.0', False))

    def test_wrong_value_in_the_file_installs_nothing(self):
        path = self.engine / 'supervisor.json'
        good = self.settings()
        for text in (json.dumps({**good, 'pinned_version': 'latest'}), json.dumps({**good, 'pinned_version': 4}), '{'):
            with self.subTest(text[-20:]):
                path.write_text(text, encoding='utf-8')
                self.assertFalse(updates.read_policy(self.engine).auto)
                self.assertEqual(self.orch_default('update'), 1)
                self.assertIn('they may say to stay on one version', self.text)
                self.assertEqual((self.source.staged, self.selected()), ([], None))
        self.assertEqual(self.orch_default('settings', '--auto-update', 'on'), 0)
        self.assertEqual(self.orch_default('update'), 0, self.text)

    def test_the_updater_of_a_running_project_sees_a_change_at_once(self):
        projects = updates.Projects(self.engine, env={}, settings=self.root / 'none.json')
        updater = updates.make_updater(self.engine, updates.read_policy(self.engine), projects, clock=self.clock.now)
        updates.change_settings(self.engine, channel=updates.Pin('4.0.0-rc1'))
        self.assertEqual([r.kind for r in updater.step()], ['held', 'up_to_date'])
        self.assertEqual(updates.read_policy(self.engine).newer, '4.0.1')
        updates.change_settings(self.engine, channel=updates.Pin())
        self.assertEqual([r.kind for r in updater.step()], ['available', 'installing'])

    def test_error_while_saving(self):
        with patch.object(updates, 'write_json', side_effect=PermissionError(13, 'no')):
            self.ork('menu', stdin=Keys('7', '2', '4', '', '0'))
        self.assertIn('could not be saved', self.text)
        self.assertIsNone(self.pin())


class Wizard(Installed, WizardCase):
    def test_the_first_project_is_asked_only_the_usual_choices(self):
        self.set_up_engine()
        answers = ('One', '2', '', 'y', '', '', '', '', '', '4', '3', '')
        self.assertEqual(self.orch_default('new-project', stdin=Keys(*answers)), 0, self.text)
        self.assertIn('"4" is not in the list. Type a number from 1 to 3.', self.text)
        self.assertEqual((self.settings()['auto_update'], self.settings().get('pinned_version')), (False, None))


# Only the tests of this file: the imported cases run in their own.
del Base, V03Case, WizardCase


if __name__ == '__main__':
    unittest.main()
