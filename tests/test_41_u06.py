"""U06: the trial of a new engine ends with a proof, or with the return to the previous version."""
import unittest

from supervisor_runtime import parent, trial
from supervisor_runtime.trial import (AI_SERVICE, CONFIRM, CONTINUE, NETWORK, OPERATOR, RETURN, TASK, ended, health,
                                      start, work)

NEW, OLD = '4.1.0', '4.0.0'
T0 = 1000.0


def ok(at, project='one', version=NEW):
    return health(T0 + at, project, True, version=version)


def begin(at=0, project='one', version=NEW):
    return start(T0 + at, project, True, version=version)


def blocked(at, cause, project='one'):
    return health(T0 + at, project, False, cause=cause)


def beats(first, last, project='one', version=NEW):
    return [ok(at, project, version) for at in range(first, last + 1, 10)]


def judge(now, *signals, projects=('one',), **more):
    return trial.evaluate(NEW, signals, projects=projects, started_at=T0, clock=lambda: T0 + now, **more)


class Base(unittest.TestCase):
    def check(self, verdict, decision, *texts):
        self.assertEqual(verdict.decision, decision, verdict)
        self.assertTrue(verdict.reason)
        shown = ' | '.join(e.text for e in verdict.evidence)
        for text in texts:
            self.assertIn(text, shown)


class Confirm(Base):
    def test_healthy_long_enough(self):
        self.check(judge(55, begin(), *beats(5, 55)), CONTINUE, 'healthy for 50 of 60 seconds')
        self.check(judge(65, begin(), *beats(5, 65)), CONFIRM, 'the engine started',
                   'healthy signals of the version on trial for 60 seconds')

    def test_times_are_those_already_in_use(self):
        self.assertEqual(trial.HEALTHY_SECONDS, parent.SOAK_SECONDS)
        self.assertEqual(trial.SILENCE_SECONDS, parent.PROBATION_SECONDS)

    def test_every_project_at_work_is_needed(self):
        both = [begin(), begin(0, 'two'), *beats(0, 70)]
        self.check(judge(70, *both, projects=('one', 'two')), CONTINUE, 'no recent healthy signal')
        self.check(judge(70, *both, *beats(0, 70, 'two'), projects=('one', 'two')), CONFIRM)

    def test_order_of_the_signals_does_not_matter(self):
        signals = [begin(), *beats(5, 65)]
        self.assertEqual(judge(65, *signals), judge(65, *reversed(signals)))

    def test_a_usage_limit_does_not_hide_a_healthy_engine(self):
        self.check(judge(70, begin(), *beats(0, 20), blocked(30, AI_SERVICE), *beats(40, 70)), CONFIRM)


class NoProof(Base):
    def test_no_signal_never_confirms(self):
        for now in (0, 60, 179, 180, 10 ** 6):
            self.assertNotEqual(judge(now).decision, CONFIRM)
            self.check(judge(now, projects=()), CONTINUE)

    def test_time_start_and_work_are_not_a_proof(self):
        signals = [begin(), *(work(T0 + at, 'one', detail='step') for at in range(10, 180, 10))]
        self.check(judge(179, *signals), CONTINUE, 'work completed: step')
        self.check(judge(180, *signals), RETURN, 'no healthy signal for 180 seconds')

    def test_one_healthy_signal_and_time(self):
        self.check(judge(170, begin(), ok(5)), CONTINUE, 'healthy for 0 of 60 seconds')

    def test_signals_far_apart_do_not_add_up(self):
        self.check(judge(500, begin(), ok(10), blocked(20, NETWORK), ok(500)), CONTINUE, 'healthy for 0 of 60')

    def test_signals_that_are_not_of_this_trial(self):
        cases = (('another version', [begin(), *beats(0, 170, version=OLD)]),
                 ('version unknown', [begin(), *beats(0, 170, version=None)]),
                 ('before the trial', [begin(), *beats(-100, -10)]),
                 ('in the future', [begin(), *beats(190, 300)]),
                 ('never started', beats(0, 170)))
        for name, signals in cases:
            with self.subTest(name):
                self.check(judge(170, *signals), CONTINUE)
                self.check(judge(180, *signals), RETURN)

    def test_a_pause_begins_the_proof_again(self):
        self.check(judge(80, begin(), *beats(0, 40), blocked(50, OPERATOR), *beats(60, 80)), CONTINUE,
                   'healthy for 20 of 60')


class Return(Base):
    def test_failed_start(self):
        verdict = judge(1, start(T0 + 1, 'one', False, detail='no module\nnamed x'))
        self.check(verdict, RETURN, 'the start failed: no module named x')
        self.assertEqual((verdict.evidence[0].project, verdict.evidence[0].at), ('one', T0 + 1))

    def test_wrong_version_started(self):
        self.check(judge(1, begin(version=OLD)), RETURN, 'version 4.1.0 expected, 4.0.0 started')

    def test_repeated_crash(self):
        signals = [begin(), ended(T0 + 5, 'one', 1), begin(15), ended(T0 + 20, 'one', -11)]
        self.check(judge(15, *signals[:3]), CONTINUE, 'exit 1')
        self.check(judge(20, *signals), RETURN, 'exit 1', 'exit -11')

    def test_crash_in_two_projects(self):
        signals = [begin(), begin(0, 'two'), ended(T0 + 5, 'one', 1), ended(T0 + 6, 'two', 0)]
        verdict = judge(6, *signals, projects=('one', 'two'))
        self.check(verdict, RETURN)
        self.assertEqual([e.project for e in verdict.evidence], ['one', 'two'])

    def test_after_a_crash_it_must_last_longer_than_before(self):
        signals = [begin(), ended(T0 + 55, 'one', 1), begin(60)]
        self.check(judge(170, *signals, *beats(60, 170)), CONTINUE, 'healthy for 110 of 115 seconds')
        self.check(judge(180, *signals, *beats(60, 180)), CONFIRM, 'exit 1')

    def test_crash_without_a_new_start(self):
        self.check(judge(200, begin(), ok(10), ended(T0 + 15, 'one', 1)), RETURN, 'exit 1', 'no healthy signal')

    def test_missing_health(self):
        self.check(judge(179, begin()), CONTINUE)
        self.check(judge(180), RETURN, 'no healthy signal for 180 seconds')
        self.check(judge(180, begin()), RETURN, 'the engine started', 'no healthy signal for 180 seconds')
        self.check(judge(220, begin(), *beats(0, 40)), RETURN, 'no healthy signal for 180 seconds')

    def test_one_silent_project_is_enough(self):
        verdict = judge(180, begin(), begin(0, 'two'), *beats(0, 180), projects=('one', 'two'))
        self.check(verdict, RETURN)
        self.assertEqual(verdict.evidence[-1].project, 'two')

    def test_fault_found_by_the_health_check(self):
        fault = health(T0 + 90, 'one', False, detail='the lock belongs to another process')
        self.check(judge(90, begin(), *beats(0, 80), fault), RETURN, 'the lock belongs to another process')


class CauseElsewhere(Base):
    CAUSES = ((AI_SERVICE, 'AI service limit'), (NETWORK, 'network failure'), (TASK, 'blocked task'),
              (OPERATOR, 'stopped or paused by the operator'))

    def test_never_returns_and_never_confirms(self):
        for cause, text in self.CAUSES:
            exits = []
            for at in range(0, 100, 10):
                exits += [begin(at), ended(T0 + at + 5, 'one', 1, cause=cause)]
            cases = (('start', [start(T0 + 1, 'one', False, cause=cause)]),
                     ('health', [begin(), blocked(5, cause)]), ('exits', exits))
            for name, signals in cases:
                for now in (100, 180, 10 ** 6):
                    with self.subTest(cause=cause, signal=name, now=now):
                        self.check(judge(now, *signals), CONTINUE, text)

    def test_a_proof_before_a_long_block_is_not_enough(self):
        self.check(judge(5000, begin(), *beats(0, 70), blocked(75, AI_SERVICE)), CONTINUE)

    def test_silence_counts_again_after_the_block(self):
        for end in (ok(1000), begin(1000), work(T0 + 1000, 'one')):
            with self.subTest(end.kind):
                signals = [begin(), blocked(5, AI_SERVICE), end]
                self.check(judge(1179, *signals), CONTINUE)
                self.check(judge(1180, *signals), RETURN, 'no healthy signal for 180 seconds')

    def test_a_block_does_not_excuse_an_engine_fault(self):
        crashes = [ended(T0 + 6, 'one', 1), begin(10), ended(T0 + 12, 'one', 1)]
        self.check(judge(12, begin(), blocked(5, NETWORK), *crashes), RETURN)

    def test_the_time_of_a_block_is_not_silence_after_a_crash(self):
        for cause, _ in self.CAUSES:
            with self.subTest(cause):
                signals = [begin(), blocked(5, cause), ended(T0 + 600, 'one', 1)]
                self.check(judge(599, *signals[:2]), CONTINUE)
                self.check(judge(600, *signals), CONTINUE, 'exit 1')
                self.check(judge(779, *signals), CONTINUE)
                self.check(judge(780, *signals), RETURN, 'exit 1', 'no healthy signal for 180 seconds')
                self.check(judge(610, *signals, begin(605), ended(T0 + 610, 'one', 2)), RETURN, 'exit 1', 'exit 2')

    def test_a_crash_without_a_block_does_not_restart_the_silence(self):
        signals = [begin(), ended(T0 + 170, 'one', 1)]
        self.check(judge(179, *signals), CONTINUE)
        self.check(judge(180, *signals), RETURN, 'no healthy signal for 180 seconds')


class Input(unittest.TestCase):
    def test_invalid_values_are_refused(self):
        calls = (lambda: health(T0, 'one', False, cause='quotta'), lambda: health(float('nan'), 'one', True),
                 lambda: health(None, 'one', True), lambda: start(T0, 'one', None),
                 lambda: judge(1, healthy_seconds=0), lambda: judge(float('nan')),
                 lambda: judge(1, projects='one'),
                 lambda: trial.evaluate('', [], projects=[], started_at=T0, clock=lambda: T0))
        for number, call in enumerate(calls):
            with self.subTest(number), self.assertRaises(ValueError):
                call()


if __name__ == '__main__':
    unittest.main()
