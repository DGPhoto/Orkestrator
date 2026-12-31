"""G07: a fixed worker reserve for reviews, fixes and recovery."""
import itertools
import unittest

import helpers  # noqa: F401  (puts the project on the path)
from orchestrator.core.worker_reserve import (DEVELOPMENT, FIX, KINDS, RECOVERY, REVIEW, decide,
                                              effective_reserve)

PRIORITY = (FIX, REVIEW, RECOVERY)


class Reserve(unittest.TestCase):
    def held(self, words, kind=DEVELOPMENT, **state):
        got = decide(kind, **state)
        self.assertFalse(got.may_start, (kind, state))
        self.assertIn(words, got.reason)

    def starts(self, kind=DEVELOPMENT, **state):
        got = decide(kind, **state)
        self.assertTrue(got.may_start, (kind, state, got.reason))
        self.assertEqual(got.reason, '')

    def test_new_development_never_takes_a_reserved_worker(self):
        for total in range(2, 6):
            for reserve in range(1, total + 2):
                allowed = max(1, total - reserve)
                for busy in range(allowed):
                    self.starts(total=total, reserve=reserve, running=[DEVELOPMENT] * busy)
                self.held('reserved for reviews, fixes and recovery', total=total, reserve=reserve,
                          running=[DEVELOPMENT] * allowed)

    def test_the_other_work_can_use_every_worker(self):
        for kind, total in itertools.product(PRIORITY, range(1, 5)):
            for reserve in range(1, total + 1):
                for busy in range(total):
                    self.starts(kind, total=total, reserve=reserve, running=[kind] * busy)
                self.held('all busy', kind, total=total, reserve=reserve, running=[kind] * total)

    def test_the_reserved_worker_is_used_beside_development(self):
        for kind in PRIORITY:
            self.starts(kind, total=3, reserve=1, running=[DEVELOPMENT] * 2)

    def test_priority_work_uses_the_reserve_first(self):
        self.starts(total=3, reserve=1, running=[FIX, DEVELOPMENT])
        self.starts(total=3, reserve=1, running=[FIX, REVIEW])
        self.held('all busy', total=3, reserve=1, running=[FIX, REVIEW, RECOVERY])

    def test_one_worker_gives_precedence_only(self):
        for reserve in (1, 5):
            state = dict(total=1, reserve=reserve)
            self.starts(**state)
            self.starts(waiting=[DEVELOPMENT, FIX], **state)
            for kind in (REVIEW, RECOVERY):
                self.held(f'waiting {kind} work goes first', waiting=[kind], **state)
                self.starts(kind, waiting=[DEVELOPMENT, REVIEW, RECOVERY], **state)
            self.held('review and recovery', waiting=[RECOVERY, REVIEW], **state)
            self.held('1 worker in total', running=[DEVELOPMENT], **state)

    def test_no_configuration_stalls(self):
        """One step at a time, every queue ends; on one worker reviews and recovery come before development."""
        for total, reserve in itertools.product((1, 2, 3), range(5)):
            for queue in itertools.product(KINDS, repeat=3):
                left, done = list(queue), []
                while left:
                    able = [i for i, kind in enumerate(left)
                            if decide(kind, total=total, reserve=reserve, waiting=left[:i] + left[i + 1:]).may_start]
                    self.assertTrue(able, (total, reserve, left))
                    done.append(left.pop(able[0]))
                if total == 1 and reserve and DEVELOPMENT in done:
                    self.assertFalse({REVIEW, RECOVERY} & set(done[done.index(DEVELOPMENT):]), done)

    def test_low_quota_holds_development_and_not_the_rest(self):
        for total in (1, 2, 4):
            self.held('quota is low', total=total, reserve=1, quota_low=True)
            for kind in PRIORITY:
                self.starts(kind, total=total, reserve=1, quota_low=True)
            self.starts(total=total, reserve=1, quota_low=False)

    def test_zero_reserve_is_the_rule_of_today(self):
        """Today only development steps, corrections included, count against workers.development."""
        for total, size in itertools.product((1, 2, 3), range(5)):
            for running in itertools.combinations_with_replacement(KINDS, size):
                slots = sum(kind != REVIEW for kind in running)
                for kind, low in itertools.product(KINDS, (False, True)):
                    got = decide(kind, total=total, reserve=0, running=running, waiting=KINDS, quota_low=low)
                    self.assertEqual(got.may_start, kind == REVIEW or slots < total, (kind, total, running))
        self.held('waits for a free development slot (limit: 1)', total=1, reserve=0, running=[DEVELOPMENT])

    def test_one_worker_always_stays_open_to_development(self):
        cases = ((1, 0), (1, 1), (2, 2), (4, 1), (4, 9))
        self.assertEqual([effective_reserve(*case) for case in cases], [0, 0, 1, 1, 3])

    def test_wrong_values_are_refused(self):
        good = dict(total=2, reserve=1)
        for wrong in (dict(total=0), dict(total=True), dict(total='2'), dict(reserve=-1), dict(reserve=1.5),
                      dict(reserve=False), dict(running=['tests']), dict(waiting=['tests']), dict(quota_low=None)):
            with self.subTest(wrong), self.assertRaises(ValueError):
                decide(DEVELOPMENT, **{**good, **wrong})
        with self.assertRaises(ValueError):
            decide('tests', **good)


if __name__ == '__main__':
    unittest.main()
