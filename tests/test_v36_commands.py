"""V36: the second review in the commands, the menu, the project wizard and the reports. No real AI program is started."""
import unittest
from unittest.mock import patch

from orchestrator import cli
from orchestrator.core.config import load_config
from orchestrator.ui import commands
from orchestrator.ui.activity import describe
from test_v04_menu import Keys
from test_v06_wizard import WizardCase
from test_v15_commands import AgentsCase

SHA, NEW = 'a' * 40, 'b' * 40
HEADER = '# Automatic {}review (x)\n\n- Task: T1\n\n{}\n'


class Case(AgentsCase):
    def set(self, *words, code=0):
        self.out.truncate(0)
        self.out.seek(0)
        self.assertEqual(self.ork('settings', *words), code, self.text)
        return self.data

    def third(self):
        """One more assistant that can review: the same program as the first reviewer."""
        self.assertEqual(self.ork('agents', 'add', 'claude', '--role', 'reviewer', '--name', 'third'), 0, self.text)

    def tasks(self, **states):
        self.install_plan({'schema_version': 1, 'tasks': [{'id': tid, 'title': f'Task {tid}', 'description': 'd'} for tid in states]})
        for tid, state in states.items():
            self.write_state(f'tasks/{tid}.json', {'id': tid, 'started': True, 'status': 'READY', 'step': 'review',
                                                   'counters': {}, 'developed_by': 'codex', 'reviewed_by': 'claude', **state})


class Settings(Case):
    def test_all_the_options(self):
        data = self.set('--second-review', 'when-same-llm', '--second-reviewer', 'claude', '--second-on-quota', 'skip')
        self.assertEqual(data['review'], {'second_mode': 'when_same_llm', 'second_reviewer': 'claude-reviewer',
                                          'second_on_quota': 'skip'})
        self.assertEqual(data['roles'], {'author': 'codex', 'reviewer': 'claude'}, 'the first review is as before')
        self.assertIn('when the author and the first reviewer use the same AI', self.text)
        data = self.set('--second-review', 'sampled', '--second-percent', '40%')
        self.assertEqual((data['review']['second_mode'], data['review']['second_percent']), ('sampled', 40))
        self.assertEqual(load_config(self.instance).second_review, ('sampled', 'claude-reviewer', 40, 'skip'))
        self.set()
        self.assertIn('Second review: for a part of the tasks (40%), by claude-reviewer. At its usage limit: its review is '
                      'skipped', self.text)
        self.assertEqual(self.ork('agents'), 0)
        self.assertIn('claude-reviewer: checks the work a second time', self.text)
        self.set('--second-review', 'off')
        self.assertEqual(self.data['review']['second_mode'], 'off')
        self.set()
        self.assertNotIn('Second review', self.text)

    def test_an_assistant_of_another_ai_is_found(self):
        self.third()
        self.assertEqual(self.set('--second-review', 'always')['review']['second_reviewer'], 'third')

    def test_nobody_else_on_this_computer(self):
        before = self.path.read_bytes()
        self.which_map = {'codex': '/bin/codex'}
        self.set('--second-review', 'always', code=1)
        self.assertIn('none was found on this computer', self.text)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.set('--second-review', 'on_demand')['review'], {'second_mode': 'on_demand'})

    def test_refused_choices_change_nothing(self):
        before = self.path.read_bytes()
        for words, text in ((('--second-reviewer', 'codex', '--second-review', 'always'), 'same AI as the author'),
                            (('--second-reviewer', 'nobody', '--second-review', 'always'), 'There is no AI assistant "nobody"'),
                            (('--second-percent', '0'), 'not a percentage')):
            with self.subTest(words=words):
                self.set(*words, code=2)
                self.assertIn(text, self.text)
                self.assertEqual(self.path.read_bytes(), before)
        self.set('--authors-pool', 'codex', '--second-review', 'always')
        before = self.path.read_bytes()
        self.set('--author', 'claude', code=2)
        self.assertIn('would write the work with the same AI', self.text)
        self.assertEqual(self.path.read_bytes(), before)

    def test_other_settings_keep_it(self):
        review = self.set('--second-review', 'always')['review']
        self.assertEqual(self.set('--authors', '2', '--stop-at', '80')['review'], review)
        self.assertEqual(self.set('--validation', 'make check')['review'], review)


class Menu(Case):
    def test_step_by_step(self):
        self.assertEqual(self.session('A', '9', '4', '150', '30', '2', 'y', '0'), 0, self.text)
        self.assertEqual(self.data['review'], {'second_mode': 'sampled', 'second_reviewer': 'claude-reviewer',
                                               'second_percent': 30, 'second_on_quota': 'skip'}, self.text)
        self.assertIn('is not a percentage from 1 to 100', self.text)
        self.assertEqual(self.session('A', '9', '1', '0'), 0)
        self.assertEqual(self.data['review']['second_mode'], 'off')

    def test_nothing_is_saved_without_a_yes(self):
        before = self.path.read_bytes()
        self.assertEqual(self.session('A', '9', '2', '', 'n', '0'), 0)
        self.assertEqual(self.path.read_bytes(), before)


class Wizard(WizardCase):
    SAME = ('My app', '2', '', 'y', '2', '2', '', '', '', '')      # Claude writes and checks

    def test_asked_only_when_one_ai_does_both_and_another_is_here(self):
        self.assertEqual(self.orch_default('new-project', stdin=Keys(*self.SAME, 'y')), 0, self.text)
        cfg = self.project()
        self.assertEqual((cfg.second_review.mode, cfg.agents[cfg.second_review.agent]['command'][0]), ('when_same_llm', 'codex'))
        self.assertIn('Should ChatGPT (Codex) check it too', self.text)

    def test_no_and_no_answer_leave_it_off(self):
        for n, more in enumerate((('n',), ())):
            with self.subTest(more=more):
                self.assertEqual(self.orch_default('new-project', stdin=Keys(f'App {n}', *self.SAME[1:], *more)), 0, self.text)
                self.assertNotIn('second_mode', self.project(f'app-{n}').data['review'])

    def test_not_asked_with_two_programs_or_with_one(self):
        self.assertEqual(self.orch_default('new-project', stdin=Keys('My app', '2', '', 'y', '', '', '', '', '', '')), 0, self.text)
        self.assertNotIn('before it is merged', self.text)
        self.which_map.pop('claude')
        self.assertEqual(self.orch_default('new-project', stdin=Keys('Other', '2', '', 'y', '', '', '', '', '', '')), 0, self.text)
        self.assertNotIn('before it is merged', self.text)

    def test_options(self):
        self.assertEqual(self.new('--name', 'My app', '--storage', 'local', '--yes', '--second-review', 'always',
                                  '--second-on-quota', 'skip'), 0, self.text)
        cfg = self.project()
        self.assertEqual(cfg.second_review, ('always', 'claude-second-reviewer', 25, 'skip'))
        self.assertNotEqual(cfg.provider('claude-second-reviewer'), cfg.provider(cfg.role_agent('author')))
        self.assertEqual(self.new('--name', 'Two', '--storage', 'local', '--yes', '--second-review', 'always',
                                  '--second-reviewer', 'codex'), 2)
        self.assertEqual(self.new('--name', 'Three', '--storage', 'local', '--yes', '--second-reviewer', 'claude'), 2)
        self.assertIn('go with --second-review', self.text)
        self.assertEqual(self.new('--name', 'Four', '--storage', 'local', '--yes'), 0, self.text)
        self.assertNotIn('second_mode', self.project('four').data['review'])


class ReviewAgain(Case):
    def test_before_and_after_the_merge(self):
        self.third()
        self.tasks(T1={}, T2={'status': 'DONE', 'step': None, 'integrated_sha': SHA})
        self.assertEqual(self.ork('review', 'again', 't1', '--with', 'claude'), 0, self.text)
        self.assertEqual(self.ork('review', 'again', 'T2', '--with', 'claude'), 0, self.text)
        self.assertEqual(self.ork('review', 'again', 'T1'), 0, self.text)
        self.assertEqual([(r['cmd'], r['args']) for r in self.inbox()], [
            ('review-again', {'task': 'T1', 'agent': 'third'}),        # not the first reviewer
            ('review-again', {'task': 'T2', 'agent': 'claude'}),
            ('review-again', {'task': 'T1', 'agent': 'third'})])
        self.assertIn('will be done when it starts', self.text)

    def test_the_second_reviewer_of_the_settings_comes_first(self):
        self.third()
        self.set('--second-review', 'on-demand', '--second-reviewer', 'claude')
        name = self.data['review']['second_reviewer']
        self.tasks(T1={'status': 'DONE', 'step': None, 'integrated_sha': SHA})
        self.assertEqual(self.ork('review', 'again', 'T1'), 0, self.text)
        self.assertEqual(self.inbox()[0]['args']['agent'], name)

    def test_what_cannot_be_done_is_explained(self):
        self.tasks(T1={}, T2={'started': False})
        for words, text in ((('T9',), 'not in the plan'), (('T2',), 'has not started yet'),
                            (('T1',), 'It must be another AI than the author, and not the first reviewer'),
                            (('T1', '--with', 'codex'), '"codex" cannot review this task again')):
            with self.subTest(words=words):
                self.assertEqual(self.ork('review', 'again', *words), 1)
                self.assertIn(text, self.text)
        for words in ((), ('again',)):
            with self.subTest(words=words):
                self.assertNotEqual(self.ork('review', *words), 0)
                self.assertIn('Write the number of the task', self.text)
        self.assertEqual(self.inbox(), [])

    def test_the_engine_command(self):
        with patch.object(cli, 'send', return_value=0) as send:
            cli.main(['--instance', str(self.instance), 'task', 'review-again', 'T1', 'third', '--as', 'human'])
        self.assertEqual(send.call_args.args[1:], ('review-again', 'human', {'task': 'T1', 'agent': 'third'}))


class Views(Case):
    def setUp(self):
        super().setUp()
        base = {'candidate': SHA, 'last_review': SHA, 'agent_status': 'DONE'}
        second = {'sha': SHA, 'agent': 'third', 'first': {'agent': 'claude', 'verdict': 'APPROVED'}}
        self.tasks(
            T1={**base, 'verdict': 'CHANGES_REQUIRED', 'step': 'develop', 'report': HEADER.format('', 'Good <b>work</b>.'),
                'second_review': {**second, 'state': 'done', 'verdict': 'CHANGES_REQUIRED',
                                  'report': HEADER.format('second ', 'The footer is missing.')}},
            T2={**base, 'verdict': 'APPROVED', 'status': 'DONE', 'step': None, 'integrated_sha': SHA, 'report': HEADER.format('', 'Fine.'),
                'second_review': {**second, 'state': 'skipped', 'reason': '"third" is at its usage limit'}},
            T3={**base, 'verdict': 'APPROVED', 'status': 'DONE', 'step': None, 'integrated_sha': SHA, 'report': HEADER.format('', 'Fine.'),
                'audits': [{'n': 1, 'agent': 'third', 'by': 'human', 'at': '2026-01-02T03:04:05Z', 'verdict': 'CHANGES_REQUIRED',
                            'file': str(self.instance / 'reports' / 'gates' / 'T3' / 'x.md')}],
                'audit_request': {'n': 2, 'agent': 'claude', 'waiting': 'waits: claude has reached its usage limit'}},
            T4={**base, 'verdict': 'APPROVED', 'report': HEADER.format('', 'Fine.'),
                'second_review': {**second, 'state': 'pending'}})
        path = self.instance / 'reports' / 'gates' / 'T3' / 'x.md'
        path.parent.mkdir(parents=True)
        path.write_text('# Review after the merge (third)\n\n- Task: T3\n\nThe price is wrong.\n', encoding='utf-8')

    def report(self, kind):
        out = self.root / f'report.{kind}'
        self.assertEqual(self.ork('report', '--format', kind, '--out', str(out)), 0, self.text)
        return out.read_text(encoding='utf-8')

    def test_the_report_shows_both_reviews(self):
        for kind in ('md', 'html'):
            with self.subTest(kind):
                text = self.report(kind).replace('\\', '').replace('&quot;', '"')
                for words in ('Review: approved — Good &lt;b&gt;work&lt;/b&gt;.',
                              'Second review: changes requested (third) — The footer is missing.',
                              'Second review: skipped, "third" is at its usage limit: the first review decided alone',
                              'the merge was not changed — The price is wrong.',
                              'Later review: asked to claude, waits: claude has reached its usage limit',
                              'Second review: still to do (third)'):
                    self.assertIn(words, text)

    def test_progress_and_status(self):
        self.assertEqual(self.ork('progress'), 0, self.text)
        for words in ('second review skipped', 'a later review did not approve it', 'second review to do'):
            self.assertIn(words, self.text)
        self.assertEqual(self.ork('status'), 0)
        self.assertIn('Second review skipped: T2 ("third" is at its usage limit).', self.text)
        self.assertIn('Not approved by a review after the merge: T3', self.text)

    def test_status_stays_short(self):
        self.write_state('services.json', {f's{n}': {'status': 'REQUIRES_HUMAN'} for n in range(5)})
        self.out.truncate(0)
        self.out.seek(0)
        self.assertEqual(self.ork('status'), 0)
        self.assertLessEqual(len(self.out.getvalue().splitlines()), commands.STATUS_LINES)

    def test_a_project_without_second_reviews_looks_as_before(self):
        self.tasks(T1={'verdict': 'APPROVED', 'report': HEADER.format('', 'Fine.')}, T2={}, T3={}, T4={})
        for kind in ('md', 'html'):
            self.assertNotRegex(self.report(kind), '(?i)second review|later review')

    def test_damaged_records_never_stop_a_command(self):
        for bad in (7, 'x', [], [3], {'state': 'done'}, {'state': 'done', 'first': 3, 'verdict': 4}, {'state': 'skipped', 'reason': 5}):
            self.tasks(T1={'verdict': 'APPROVED', 'second_review': bad, 'audits': bad, 'audit_request': bad})
            for words in (('status',), ('progress',)):
                self.assertEqual(self.ork(*words), 0, (bad, self.text))

    def test_activity(self):
        def line(event, **data):
            return str(describe({'event': event, 'level': 'WARN', 'ts': '2026-01-02T03:04:05Z', 'data': data}))
        self.assertIn('The second reviewer requested changes.', line('gate', verdict='CHANGES_REQUIRED', second=True))
        self.assertIn('The second reviewer approved', line('gate', verdict='APPROVED', second=True))
        self.assertIn('The reviewer requested changes.', line('gate', verdict='CHANGES_REQUIRED'))
        self.assertIn('T1: second review skipped', line('second_review_skipped', summary='T1: second review skipped: x'))
        self.assertIn('no problem', line('audit_done', verdict='APPROVED'))
        self.assertIn('The merge was not changed', line('audit_done', verdict='STOP'))


if __name__ == '__main__':
    unittest.main()
