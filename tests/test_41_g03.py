"""G03: an answer given after a development session began is never silently lost.

The questions are the real ones, saved in a temporary folder. ``restart`` reads everything again from the disk."""
import copy
import json
import tempfile
import unittest
from pathlib import Path

from helpers import Env
from orchestrator.core import late_answers as la
from orchestrator.core.pipeline import DEFAULT_CODER_TEMPLATE, render
from orchestrator.core.questions import Questions, resolve
from orchestrator.core.state import (BLOCKED_HUMAN, DONE, READY, STEP_DEVELOP, STEP_INTEGRATE, STEP_PUBLISH,
                                     STEP_REVIEW, SUSPENDED, new_task_state)
from orchestrator.core.util import FakeClock, iso

USE_BLUE = 'Use the blue logo.\nNever the red one.'


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.clock = Path(tmp.name), FakeClock()
        self.questions = Questions(self.dir, self.clock, 'project')
        self.t = new_task_state('T1')
        self.t['started'] = True

    def items(self):
        return self.questions.items()

    def restart(self):
        """The state as it comes back from the disk."""
        self.t = json.loads(json.dumps(self.t))
        self.questions = Questions(self.dir, self.clock, 'project')

    def ask(self, problem='Which logo?', kind='decision', task='T1', **more):
        self.clock.advance(5)
        return self.questions.ask(task=task, recipient='human', problem=problem, kind=kind, topic=kind, **more)[0]

    def reply(self, q, text):
        self.clock.advance(5)
        self.questions.answer(q['id'], 'human', resolve(q, text)[0])
        return q['id']

    def answer(self, text=USE_BLUE, problem='Which logo?', **more):
        return self.reply(self.ask(problem, **more), text)

    def begin(self):
        self.clock.advance(5)
        return la.begin_session(self.t, self.items(), iso(self.clock.now()))

    def session(self, kind='ok', then=STEP_PUBLISH):
        """A whole development session; afterwards the task is at the step ``then``."""
        s = self.begin()
        la.session_ended(self.t, s.id, kind)
        self.t['step'] = then
        return s

    def decide(self, step=None, **more):
        """The decision, which must be the same after a restart and must change nothing."""
        before = copy.deepcopy(self.t)
        first = la.decide(self.t, self.items(), step, **more)
        self.assertEqual(self.t, before)
        self.restart()
        self.assertEqual(la.decide(self.t, self.items(), step, **more), first)
        return first

    def ids(self, decision):
        return [a.id for a in decision.answers]

    def ask_person(self, choice):
        """The question of the ASK decision, asked and answered as the engine does."""
        d = self.decide()
        self.assertEqual(d.action, la.ASK)
        return self.reply(self.ask(d.problem, la.KIND), choice)


class Validation(Case):
    def test_answer_during_validation_goes_back_with_its_text_in_the_mandate(self):
        self.session()
        qid = self.answer()
        d = self.decide()
        self.assertEqual((d.action, self.ids(d), d.after_git), (la.DEVELOP, [qid], False))
        self.t['step'] = STEP_DEVELOP
        text = self.begin().text
        for part in ('Which logo?', 'Use the blue logo.', 'Never the red one.', qid):
            self.assertIn(part, text)
        self.assertIn('Use the blue logo.', render(DEFAULT_CODER_TEMPLATE, {'notices': text}))

    def test_answer_that_came_while_the_author_was_working(self):
        s = self.begin()
        qid = self.answer()
        self.assertEqual(la.session_ended(self.t, s.id, 'ok'), [])
        self.t['step'] = STEP_PUBLISH
        self.assertEqual(self.ids(self.decide()), [qid])

    def test_same_second_as_the_session_start(self):
        s = la.begin_session(self.t, self.items(), iso(self.clock.now()))
        q = self.questions.ask(task='T1', recipient='human', problem='P', topic='decision')[0]
        self.questions.answer(q['id'], 'human', 'Now')
        la.session_ended(self.t, s.id, 'ok')
        self.assertEqual(self.decide(STEP_PUBLISH).action, la.DEVELOP)

    def test_several_answers_all_complete(self):
        self.session()
        long = 'x' * 5000 + 'END'
        ids = [self.answer(f'{long}{n}', f'Question number {n}') for n in range(25)]
        d = self.decide()
        self.assertEqual(self.ids(d), ids)
        text = la.mandate_text(d.answers)
        self.assertTrue(all(f'END{n}' in text for n in range(25)))

    def test_interrupted_commit_is_completed_first(self):
        self.session()
        self.answer()
        self.t['publish_journal'] = {'prev': 'a', 'paths': []}
        d = self.decide()
        self.assertEqual((d.action, d.after_git), (la.DEVELOP, True))

    def test_failed_checks_waiting_for_a_diagnosis_are_not_finished_work(self):
        self.session(then=STEP_REVIEW)
        self.answer()
        self.t['validation_progress'] = {'diagnosis_pending': True}
        self.assertEqual(self.decide().action, la.DEVELOP)

    def test_words_typed_instead_of_a_choice_but_not_the_choice(self):
        self.session()
        self.answer('1', 'The checks changed files', kind='checks_changed_files')   # Try again.
        self.answer('3', 'A step failed', kind='check_setup_failed')                # Pause all work.
        self.assertEqual(self.decide(), la.Decision(la.NONE))
        qid = self.answer('The generated file must be committed', 'Changed again', kind='checks_changed_files')
        self.assertEqual(self.ids(self.decide()), [qid])


class FinishedWork(Case):
    def test_review_and_integration_ask_the_person(self):
        for step in (STEP_REVIEW, STEP_INTEGRATE):
            with self.subTest(step):
                self.session(then=step)
                qid = self.answer(problem=f'About {step}')
                d = self.decide()
                self.assertEqual((d.action, self.ids(d)), (la.ASK, [qid]))
                q = self.ask(d.problem, la.KIND)
                self.assertEqual(len(q['alternatives']), 2)
                self.assertIn('Use the blue logo.', q['context'])
                self.assertIn('has not read', q['problem'])
                self.reply(q, '1')
                self.t['step'] = STEP_DEVELOP
                self.session()

    def test_a_stop_after_the_question_was_saved_does_not_ask_twice(self):
        self.session(then=STEP_REVIEW)
        self.answer()
        first = self.ask(self.decide().problem, la.KIND)
        self.restart()      # before the task was saved as waiting
        self.assertEqual(self.ask(self.decide().problem, la.KIND)['id'], first['id'])

    def test_send_back(self):
        self.session(then=STEP_INTEGRATE)
        qid = self.answer()
        self.ask_person('1')
        d = self.decide()   # not applied yet
        self.assertEqual((d.action, self.ids(d)), (la.DEVELOP, [qid]))
        self.t['integration_journal'] = {'base': 'a'}
        self.assertTrue(self.decide().after_git)
        self.t.pop('integration_journal')
        self.t['step'] = STEP_DEVELOP
        self.assertIn('blue logo', self.session().text)
        self.assertEqual(self.decide(STEP_INTEGRATE).action, la.NONE)

    def test_keep_the_work(self):
        self.session(then=STEP_REVIEW)
        qid = self.answer()
        self.ask_person('2')
        for step in (STEP_REVIEW, STEP_INTEGRATE, STEP_PUBLISH):
            self.assertEqual(self.decide(step), la.Decision(la.NONE))
        # Another answer is another choice, about that answer only.
        other = self.answer('Also the footer', 'And the footer?')
        d = self.decide(STEP_REVIEW)
        self.assertEqual((d.action, self.ids(d)), (la.ASK, [other]))
        # The review asked for corrections: now nothing is lost by telling the author everything.
        self.t['step'] = STEP_DEVELOP
        self.assertEqual([a.id for a in self.begin().answers], [qid, other])

    def test_other_words_are_not_a_choice_and_are_not_lost(self):
        self.session(then=STEP_REVIEW)
        qid = self.answer()
        words = self.ask_person('Only on the first page')
        d = self.decide()
        self.assertEqual((d.action, self.ids(d)), (la.ASK, [qid, words]))
        self.assertIn('Only on the first page', d.problem)

    def test_waits_for_an_interrupted_merge_and_for_another_question(self):
        self.session(then=STEP_INTEGRATE)
        self.answer()
        self.t['integration_journal'] = {'base': 'a'}
        self.assertEqual(self.decide().action, la.WAIT)
        self.t.pop('integration_journal')
        for status in (BLOCKED_HUMAN, SUSPENDED):
            self.t['status'] = status
            self.assertEqual(self.decide().action, la.WAIT)

    def test_merged_meanwhile_is_reported_once(self):
        self.session(then=STEP_INTEGRATE)
        qid = self.answer()
        self.t.update(status=DONE, step=None)
        d = self.decide()
        self.assertEqual((d.action, self.ids(d)), (la.MERGED, [qid]))
        la.told(self.t, d.answers)
        self.assertEqual(self.decide(), la.Decision(la.NONE))


class Delivery(Case):
    def test_delivered_once(self):
        self.session()
        qid = self.answer()
        self.t['step'] = STEP_DEVELOP
        s = self.begin()
        self.restart()
        self.assertEqual(la.session_ended(self.t, s.id, 'ok'), [qid])
        self.assertEqual(la.session_ended(self.t, s.id, 'ok'), [])
        for step in (STEP_DEVELOP, STEP_PUBLISH, STEP_REVIEW, STEP_INTEGRATE):
            self.assertEqual(self.decide(step), la.Decision(la.NONE))
        self.assertEqual(self.begin().text, '')

    def test_not_delivered_when_the_session_did_not_receive_it(self):
        self.session()
        qid = self.answer()
        self.t['step'] = STEP_DEVELOP
        for kind in ('cancelled', 'quota', 'rate_limit', 'transient', 'auth', 'credit', 'error', 'missing'):
            with self.subTest(kind):
                s = self.begin()
                self.assertEqual([a.id for a in s.answers], [qid])
                self.assertEqual(la.session_ended(self.t, s.id, kind), [])
                self.assertEqual(self.ids(self.decide()), [qid])
        crashed = self.begin()
        self.restart()      # the engine stopped before the outcome was saved
        again = self.begin()
        self.assertEqual(again.text, crashed.text)
        self.assertEqual(la.session_ended(self.t, crashed.id, 'ok'), [])
        self.assertEqual(la.session_ended(self.t, again.id, 'timeout'), [qid])


class Unaffected(Case):
    def test_no_late_answers(self):
        self.assertEqual(self.decide(), la.Decision(la.NONE))
        self.t['started'] = False
        qid = self.answer()                     # before the first session: it is in its mandate
        self.assertEqual([a.id for a in self.session().answers], [qid])
        self.ask('Still open')
        self.answer(task='T2', problem='Of another task')
        self.questions.withdraw(self.ask('Not needed')['id'], 'solved')
        for step in (STEP_PUBLISH, STEP_REVIEW, STEP_INTEGRATE):
            self.assertEqual(self.decide(step), la.Decision(la.NONE))

    def test_commands_to_the_engine_are_not_for_the_author(self):
        self.session(then=STEP_INTEGRATE)
        self.answer('1', 'Approvals needed', kind='approval')
        self.answer('1', 'Usage limit', kind='quota_limit', blocked=['T1'])
        self.answer('1', 'Branch changed', kind='quarantine', blocked=['T1'], quarantine='app:dev')
        self.answer('I have signed in', 'Not signed in', kind='service', task=None, blocked=['T1'])
        self.assertEqual(self.decide(), la.Decision(la.NONE))

    def test_a_question_that_holds_more_tasks_counts_for_each(self):
        self.session()
        qid = self.answer(task=None, blocked=['T0', 'T1'])
        self.assertEqual(self.ids(self.decide()), [qid])

    def test_outside_work_has_no_author(self):
        self.session()
        self.answer()
        self.t['delivery'] = {'sha': 'a', 'branch': 'b', 'at': 'c'}
        self.assertEqual(self.decide(), la.Decision(la.NONE))


class EarlierVersion(Case):
    """A state saved by 4.0 does not say what its sessions received."""

    def held(self, resume):
        qid = self.answer()
        self.t.update(step=resume, last_block={'question': qid, 'resume_step': resume})
        return qid

    def test_with_the_time_of_the_last_session(self):
        self.answer(problem='Old question')
        self.clock.advance(5)
        started = self.clock.now()
        qid = self.answer()
        for value in (started, iso(started)):
            d = self.decide(STEP_PUBLISH, last_started=value)
            self.assertEqual((d.action, self.ids(d)), (la.DEVELOP, [qid]))
        # The old one is settled by the first record, also after a restart and without the time.
        s = la.begin_session(self.t, self.items(), iso(self.clock.now()), started)
        self.assertEqual([a.id for a in s.answers], [qid])
        self.restart()
        self.assertEqual([a.id for a in self.begin().answers], [qid])

    def test_without_it_the_last_question_of_the_task_counts(self):
        self.answer(problem='Old question')
        qid = self.held(STEP_PUBLISH)
        self.assertEqual(self.ids(self.decide()), [qid])
        self.held(STEP_DEVELOP)     # the task went on with a session that got the answer
        self.assertEqual(self.decide(STEP_PUBLISH), la.Decision(la.NONE))

    def test_completed_tasks_are_left_alone(self):
        self.held(STEP_INTEGRATE)
        self.t.update(status=DONE, step=None)
        self.assertEqual(self.decide(), la.Decision(la.NONE))
        self.t[la.FIELD] = 'damaged'
        self.assertEqual(self.decide(), la.Decision(la.NONE))


class WithTheService(Env):
    """The two choices already work with the commands of the engine: only the question has to be asked."""

    def choose(self, number):
        svc = self.service()
        t = new_task_state('T1')
        t.update(started=True, step=STEP_REVIEW, candidate='c' * 40, validation_ok=True)
        s = la.begin_session(t, [], iso(self.clock.now()))
        la.session_ended(t, s.id, 'ok')
        first = svc.questions.ask(task='T1', recipient='human', problem='Which logo?', topic='decision')[0]
        svc.questions.answer(first['id'], 'human', USE_BLUE)
        d = la.decide(t, svc.questions.items())
        self.assertEqual(d.action, la.ASK)
        svc.block(t, 'human', d.problem, {'kind': la.KIND})
        self.assertEqual(la.decide(t, svc.questions.items()).action, la.WAIT)
        r = svc.cmd_answer('op', {'question': t['blocked']['question'], 'text': number})
        self.assertTrue(r['ok'], r)
        return svc.store.task('T1'), svc.questions.items()

    def test_send_back(self):
        t, items = self.choose('1')
        self.assertEqual((t['status'], t['step'], t['candidate']), (READY, STEP_DEVELOP, None))
        self.assertIn('blue logo', la.begin_session(t, items, iso(self.clock.now())).text)

    def test_keep(self):
        t, items = self.choose('2')
        self.assertEqual((t['status'], t['step'], t['candidate']), (READY, STEP_REVIEW, 'c' * 40))
        self.assertEqual(la.decide(t, items), la.Decision(la.NONE))


if __name__ == '__main__':
    unittest.main()
