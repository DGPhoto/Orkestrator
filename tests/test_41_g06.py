"""G06: the label of a review says "independent" only if the records prove that the model was another one."""
import unittest

from orchestrator.core.review_label import INDEPENDENT, SAME_MODEL, TEXT, UNKNOWN, review_label


def rec(model=None, agent='a', session=None):
    return {'agent': agent, 'model': model, 'session_id': session}


class ReviewLabel(unittest.TestCase):
    def check(self, expected, authors, reviewer):
        self.assertEqual(review_label(authors, reviewer), expected, (authors, reviewer))

    def pair(self, expected, one, other):
        self.check(expected, [rec(one, 'a')], rec(other, 'b'))
        self.check(expected, [rec(other, 'a')], rec(one, 'b'))

    def test_different_models_are_independent(self):
        for one, other in (('alpha-2', 'beta-5'), ('alpha-2', 'alpha-3'), ('alpha-2', 'alpha-2-mini'),
                           ('alpha', 'beta'), ('alpha:7b', 'alpha:14b')):
            self.pair(INDEPENDENT, one, other)

    def test_one_agent_name_with_two_models_is_independent(self):
        self.check(INDEPENDENT, [rec('alpha-2', 'same')], rec('beta-5', 'same'))

    def test_same_model_under_two_agent_names(self):
        self.check(SAME_MODEL, [rec('alpha-2', 'writer', 's1')], rec('alpha-2', 'checker', 's2'))
        self.check(SAME_MODEL, rec('alpha-2', 'writer'), rec('alpha-2', 'checker'))

    def test_two_spellings_of_one_model(self):
        for other in ('Vendor-X-4-1', ' vendor-x-4.1 ', 'vendor/vendor-x-4-1', 'vendor-x-4-1[1m]', 'vendor-x-4-1-20250805',
                      'vendor-x-4-1@20250805', 'vendor-x-4-1-2025-08-05', 'vendor-x-4-1-latest',
                      'us.vendor.vendor-x-4-1-20250805-v1:0'):
            self.pair(SAME_MODEL, 'vendor-x-4-1', other)

    def test_a_short_name_that_can_be_the_same_model_is_not_evidence(self):
        for short in ('x', 'vendor-x', 'x-4-1'):
            self.pair(UNKNOWN, short, 'vendor-x-4-1')
        self.pair(INDEPENDENT, 'y', 'vendor-x-4-1')

    def test_any_matching_author_prevents_independence(self):
        reviewer = rec('alpha-2', 'r')
        for authors in ([rec('beta-5'), rec('alpha-2')], [rec('alpha-2'), rec('beta-5')],
                        [rec('beta-5'), rec('gamma-1'), rec('alpha-2')], [rec(None), rec('alpha-2')]):
            self.check(SAME_MODEL, authors, reviewer)
        self.check(INDEPENDENT, [rec('beta-5'), rec('gamma-1')], reviewer)

    def test_one_unknown_author_prevents_independence(self):
        for missing in (rec(None), {'agent': 'old'}, {}, None):
            self.check(UNKNOWN, [rec('beta-5'), missing], rec('alpha-2'))

    def test_incomplete_or_damaged_records(self):
        good = rec('alpha-2')
        for bad in (None, {}, 'alpha-2', 7, {'agent': 'b'}, rec(None), rec(''), rec('  '), rec('default'), rec('AUTO'),
                    rec('/'), rec(5), rec(['beta-5'])):
            self.check(UNKNOWN, [good], bad)
            self.check(UNKNOWN, [bad], good)
            self.check(UNKNOWN, [bad], bad)
        for authors in (None, [], (), {}, 'alpha-2', 7):
            self.check(UNKNOWN, authors, good)

    def test_review_in_the_session_of_the_author_is_not_separate(self):
        for model in ('alpha-2', 'beta-5'):
            self.check(UNKNOWN, [rec('gamma-1'), rec(model, session='s1')], rec('alpha-2', session='s1'))

    def test_every_label_has_its_own_words(self):
        self.assertEqual(set(TEXT), {INDEPENDENT, SAME_MODEL, UNKNOWN})
        self.assertEqual(len(set(TEXT.values())), 3)


if __name__ == '__main__':
    unittest.main()
