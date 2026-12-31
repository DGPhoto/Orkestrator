"""U04: which release may be installed, and which only when a person asks for it."""
import unittest

from supervisor_runtime.eligibility import AUTOMATIC, EXPLICIT, REFUSED, choose_automatic, decide
from supervisor_runtime.releases import CHANNELS

CURRENT = 'engine/4.1.0'
CANDIDATES = ('engine/4.1.1-rc1', 'engine/4.1.1-rc2.3', 'engine/4.2.0-rc0', 'engine/99.0.0-rc9')
DEVELOPMENT = ('engine/4.2.0-dev', 'engine/4.2.0.dev1', 'engine/4.2.0-dev.7', 'engine/4.2.0-alpha1',
               'engine/4.2.0-beta1', 'engine/99.0.0+dev')
MALFORMED = (None, 42, [], {}, b'engine/4.2.0', '', 'engine/', 'main', '4.2.0', 'v4.2.0', 'engine/4.2',
             'engine/4.2.0.1', 'engine/4.2.0-rc', 'engine/4.2.0-final', 'engine/4.2.0-RC1', 'engine/4.2.0+build',
             'engine/4.2.0\n', ' engine/4.2.0', 'refs/tags/engine/4.2.0', 'engine/04.2.0', 'engine/4.2.0-rc01',
             'engine/\u0664.2.0', 'engine/4.2.0-5-gabcdef0')


def record(tag, digit='a'):
    return {'tag': tag, 'sha': digit * 40}


class DecisionTable(unittest.TestCase):
    def check(self, tag, kind, reason, current=CURRENT, failed=()):
        for channel in CHANNELS:
            with self.subTest(tag=tag, current=current, channel=channel, failed=failed):
                decision = decide(tag, current, channel, failed)
                self.assertEqual((decision.kind, decision.reason), (kind, reason))
                self.assertTrue(decision.message.strip())

    def test_newer_stable_is_automatic(self):
        for tag in ('engine/4.1.1', 'engine/4.2.0', 'engine/4.10.0', 'engine/5.0.0'):
            self.check(tag, AUTOMATIC, 'newer_stable')
        self.check('engine/4.1.0', AUTOMATIC, 'newer_stable', current='engine/4.1.0-rc3.2')
        self.check('engine/4.1.0', AUTOMATIC, 'newer_stable', current=None)

    def test_candidate_needs_a_request(self):
        for tag in CANDIDATES:
            for current in (CURRENT, 'engine/4.1.0-rc1', None):
                self.check(tag, EXPLICIT, 'candidate', current=current)

    def test_development_is_refused(self):
        for tag in DEVELOPMENT:
            for current in (CURRENT, None):
                self.check(tag, REFUSED, 'development', current=current)

    def test_older_is_refused(self):
        for tag in ('engine/4.0.9', 'engine/3.99.99', 'engine/4.1.0-rc9'):
            self.check(tag, REFUSED, 'older')
            self.check(tag, REFUSED, 'older', failed=[tag])

    def test_equal_is_refused(self):
        self.check(CURRENT, REFUSED, 'already_installed')
        self.check('engine/4.2.0-rc1', REFUSED, 'already_installed', current='engine/4.2.0-rc1')

    def test_malformed_is_refused(self):
        for tag in MALFORMED:
            for current in (CURRENT, None):
                self.check(tag, REFUSED, 'unknown_form', current=current)

    def test_unknown_version_in_use_is_refused(self):
        for current in ('engine/4.1.0-dev', '4.1.0', '', 7):
            self.check('engine/4.2.0', REFUSED, 'unknown_current', current=current)

    def test_unknown_channel_is_refused(self):
        for channel in ('nightly', '', None):
            decision = decide('engine/4.2.0', CURRENT, channel)
            self.assertEqual((decision.kind, decision.reason), (REFUSED, 'unknown_channel'))
            self.assertTrue(decision.message)

    def test_failed_trial_needs_a_request(self):
        self.check('engine/4.2.0', EXPLICIT, 'failed_trial', failed=['engine/4.1.5', 'engine/4.2.0'])
        self.check('engine/4.2.0', EXPLICIT, 'failed_trial', failed='engine/4.2.0')
        self.check('engine/4.2.0-rc1', EXPLICIT, 'failed_trial', failed=['engine/4.2.0-rc1.0'])
        self.check('engine/4.2.1', AUTOMATIC, 'newer_stable', failed=['engine/4.2.0', None, 'main'])
        self.check('engine/4.2.0', AUTOMATIC, 'newer_stable', failed=None)


class Permission(unittest.TestCase):
    def test_automatic_needs_no_request(self):
        self.assertTrue(decide('engine/4.2.0', CURRENT, 'stable').permits())

    def test_only_the_exact_version_is_a_request(self):
        for tag, failed in (('engine/4.2.0-rc1', ()), ('engine/4.2.0', ['engine/4.2.0'])):
            for channel in CHANNELS:
                decision = decide(tag, CURRENT, channel, failed)
                self.assertTrue(decision.permits(tag))
                self.assertTrue(decision.permits(tag.split('/')[1]))
                for other in (None, True, '', 'latest', 'preview', 'engine/4.2.0-rc2', '4.2', 'engine/4.2.0-rc1.0'):
                    with self.subTest(tag=tag, channel=channel, requested=other):
                        self.assertFalse(decision.permits(other))

    def test_refused_is_not_installed_on_request(self):
        for tag in (*MALFORMED, *DEVELOPMENT, CURRENT, 'engine/4.0.0'):
            with self.subTest(tag=tag):
                self.assertFalse(decide(tag, CURRENT, 'preview').permits(tag))


class AutomaticChoice(unittest.TestCase):
    def test_candidates_and_development_are_never_chosen(self):
        for channel in CHANNELS:
            others = [record(t) for t in (*CANDIDATES, *DEVELOPMENT, *MALFORMED)]
            self.assertIsNone(choose_automatic(others, CURRENT, channel))
            self.assertEqual(choose_automatic([*others, record('engine/4.1.1'), record('engine/4.1.2')],
                                              CURRENT, channel), record('engine/4.1.2'))

    def test_failed_version_is_not_chosen_again(self):
        records = [record('engine/4.1.1'), record('engine/4.2.0')]
        for channel in CHANNELS:
            self.assertEqual(choose_automatic(records, CURRENT, channel), records[1])
            self.assertEqual(choose_automatic(records, CURRENT, channel, ['engine/4.2.0']), records[0])
            self.assertIsNone(choose_automatic(records, CURRENT, channel, [r['tag'] for r in records]))

    def test_nothing_to_choose(self):
        for records in (None, [], [None, 'engine/4.2.0', {}, {'tag': 'engine/4.2.0'}, record('engine/4.2.0', 'z')]):
            self.assertIsNone(choose_automatic(records, CURRENT, 'stable'))


if __name__ == '__main__':
    unittest.main()
