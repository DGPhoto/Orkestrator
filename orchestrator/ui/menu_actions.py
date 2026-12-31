"""What a person can do from the menu, on one project (D23, M05). The menu itself is connected in M06.

``Actions(ctx, instance)`` belongs to one project folder and never looks for another one. Every action takes the
same words as the command line, read by the same parser, and calls the same functions: an option added to a command
is available here too.

    actions = Actions(ctx, instance)
    actions.run('answer', ['Q-007', '2'], shown=question)

``run`` asks for a confirmation that names the project, looks at the project again and only then applies the choice.
``prepare`` and ``apply`` do the same in two steps, for a screen that asks by itself. ``shown`` is what the person was
looking at. If another window changed it meanwhile, ``Changed`` tells the present state and nothing is sent.

See docs/V41-M05.md.
"""
import argparse
import contextlib
import hashlib
import io
from pathlib import Path
from typing import NamedTuple

from ..core import history
from ..core.config import STRUCTURE_ERRORS, ConfigError, load_config
from ..core.questions import resolve
from ..core.util import acquire_stable
from . import commands, updates
from .activity import short_command
from .commands import Stop, _questions, _read, engine_state, find_instance, find_question, one_line, project_name
from .menu import (STAGES, Menu, approval_name, check_approval, check_ready_for_new_task, installed_plan,
                   plan_approvals, plan_change_waiting, queued, waiting_for_you)

LOCK = 'menu-actions.lock'      # state/menu-actions.lock: one choice at a time is checked and sent
LOCK_WAIT_SECONDS = commands.REQUEST_WAIT_SECONDS + 5      # its holder may be waiting for the engine
PRIORITY_REASON = 'Priority changed from the menu'
QUESTION_FIELDS = ('id', 'status', 'kind', 'task', 'created', 'problem', 'context', 'alternatives', 'actions', 'sha')


class Action(NamedTuple):
    key: str
    title: str
    about: str
    command: tuple      # the words of the command line, before those given to ``run``


ACTIONS = (
    Action('answer', 'Answer a question', 'Send your answer to a question that is waiting for you.', ('answer',)),
    Action('approve', 'Give an approval', 'Give an approval that is waiting for you.', ('approve',)),
    Action('pause', 'Pause', 'Start no new work. The work that is already running ends normally.', ('pause',)),
    Action('resume', 'Continue', 'Continue the work after a pause.', ('resume',)),
    Action('stop', 'Stop', 'Stop after the current work, or immediately with --now. The work is kept.', ('stop',)),
    Action('new-task', 'New task', 'Describe a new task and add it to the plan.', ('task', 'add')),
    Action('priority', 'Change the priority', 'Change how urgent a task is.', ('task', 'priority')),
    Action('kill', 'Stop one task', 'Stop a task immediately. The other tasks continue.', ('task', 'kill')),
    Action('restart', 'Start a task again', 'Stop a task and start it again, also with another assistant.',
           ('task', 'restart')),
    Action('settings', 'Settings', 'Show or change the settings of the project.', ('settings',)),
)
BY_KEY = {action.key: action for action in ACTIONS}
SEPARATE = ('kill', 'restart')      # D21: usable only when the command line has them
# Who can give the command. Not here: any operator. None: checked against the question or the approval.
GROUPS = {'answer': None, 'approve': None, 'priority': 'plan_approvers'}


class Changed(Stop):
    """Another window was faster. The message tells the present state; nothing was sent."""

    def __init__(self, message):
        super().__init__(message, 1)


class Choice(NamedTuple):
    """An action ready to be confirmed."""
    action: Action
    options: argparse.Namespace
    seen: object        # what the choice is about, compared again before it is applied
    prompt: str         # the confirmation, with the name of the project; '' when there is nothing to confirm yet
    record: tuple       # the command, for the activity log


class ProjectMenu(Menu):
    """The questions of the menu for one project: every confirmation names it."""

    def __init__(self, actions):
        super().__init__(argparse.Namespace(instance=str(actions.instance), project=None), actions.ctx)
        self.actions = actions

    def confirm(self, prompt, default=False):
        name = self.actions.label()
        return super().confirm(prompt if prompt.startswith(name) else f'{name}: {prompt}', default)

    def apply_plan(self, instance, new, task, installed, sha, disk, disk_path):
        """The last step of a new task, after all the questions."""
        def check():
            check_ready_for_new_task(instance)
            present = installed_plan(instance)
            # Before the first start the plan is only the file, which another window may just have written.
            if present[2] != sha or (installed is None and (present[0] is not None or _read(disk_path, {}) != disk)):
                raise Changed(f'{self.actions.label()}: the plan was changed in another window, so your task was not '
                              'added. Add it again to the present plan.')
        with self.actions.hold(check):
            self.actions.log(('task', 'add', '--title', task['title']))
            return super().apply_plan(instance, new, task, installed, sha, disk, disk_path)


def priority_parser():
    """The options of ``python -m orchestrator task priority``."""
    p = argparse.ArgumentParser(prog='task priority', add_help=False, description=BY_KEY['priority'].about)
    p.add_argument('task', metavar='TASK', help='number of the task, for example T1')
    p.add_argument('priority', metavar='PRIORITY', help='for example P1')
    p.add_argument('--reason', default=PRIORITY_REASON, metavar='TEXT', help='why, to keep with the change of the plan')
    p.add_argument('-h', '--help', action=commands.CommandHelp, nargs=0, default=argparse.SUPPRESS,
                   help='show this help')
    return p


def _parse(parser, words):
    """The options, or Stop with the reason instead of the end of the program."""
    said = io.StringIO()
    try:
        with contextlib.redirect_stderr(said):
            return parser.parse_args(words)
    except SystemExit:
        reason = said.getvalue().strip().rpartition(' error: ')[2]
        raise Stop(f'These options cannot be used: {one_line(reason)}. Nothing was changed.') from None


def available(key):
    """False for an action that this version does not have yet."""
    if key not in BY_KEY:
        return False
    if key in SEPARATE:
        try:
            _parse(commands.parser(), [*BY_KEY[key].command, 'T1'])
        except Stop:
            return False
    return True


def question_shown(question):
    """What makes a question the same one for the person who answers."""
    return {k: question.get(k) for k in QUESTION_FIELDS}


def task_shown(instance, tid):
    """The state of a task, to give as ``shown``. Stop if the plan in use does not have it."""
    plan = installed_plan(instance)[0]
    if plan is None:
        raise Stop('No plan is in use yet. Start the project first.', 1)
    task = next((t for t in plan['tasks'] if isinstance(t, dict) and str(t.get('id')).casefold() == tid.casefold()),
                None)
    if task is None:
        raise Stop(f'The task {one_line(tid, 60)} is not in the plan in use.', 1)
    state = _read(instance / 'state' / 'tasks' / f"{task['id']}.json", {})
    job = state.get('job')
    return {'task': task['id'], 'priority': task.get('priority'), 'plan_status': task.get('status', 'approved'),
            'status': state.get('status'), 'step': state.get('step'),
            'since': job.get('started') if isinstance(job, dict) else None}


def _in_plan(task):
    """What a change of priority depends on: the plan, not the step in progress."""
    return {k: task.get(k) for k in ('task', 'priority', 'plan_status')}


class Actions:
    """The actions of one project. The folder is chosen once and never changes."""

    def __init__(self, ctx, instance):
        self.ctx = ctx
        self.instance = Path(instance).expanduser().resolve()

    def label(self):
        return f'Project "{project_name(self.instance)}"'

    def help(self, key):
        """The options of an action, as shown by the command line."""
        try:
            self._options(self._action(key), ['--help'])
        except commands.HelpWanted as ex:
            return str(ex)

    # --- the two steps ---------------------------------------------------------------------------
    def run(self, key, words=(), shown=None, confirm=None):
        """Prepare, ask and apply. Returns the exit code of the command, 0 if the person says no.
        ``confirm``: called with the text of the confirmation (without it: the usual question of the menu)."""
        try:
            choice = self.prepare(key, words, shown)
        except commands.HelpWanted as ex:
            self.ctx.write(str(ex))
            return 0
        if choice.prompt and not (confirm or ProjectMenu(self).confirm)(choice.prompt):
            return 0
        return self.apply(choice)

    def prepare(self, key, words=(), shown=None):
        """Read the words and look at the project. Nothing is written."""
        action = self._action(key)
        a = self._options(action, words)
        seen, prompt, record = self._look(action, a)
        if shown is not None and seen is not None:
            if key == 'answer':
                shown = question_shown(shown)
            elif key == 'priority':
                shown = {**seen, 'task': _in_plan(shown)}
            if shown != seen:
                self._changed(key, seen)
        return Choice(action, a, seen, prompt and f'{self.label()}: {prompt}', record)

    def apply(self, choice):
        """Apply a confirmed choice, unless the project changed in the meantime."""
        key, a = choice.action.key, choice.options
        self.ctx.write(self.label())

        def check():
            seen = self._look(choice.action, a)[0]
            if seen != choice.seen:
                self._changed(key, seen)
        if key == 'new-task':       # it can ask questions: checked again and logged by ProjectMenu.apply_plan
            check()
            given = any(getattr(a, name) is not None for name in commands.TASK_OPTIONS)
            return ProjectMenu(self).do_new_task(a if given else None)
        if key == 'settings' and not choice.prompt:
            return commands.cmd_settings(a, self.ctx)
        if key != 'settings':
            # Before the lock: a project of version 3 may ask who the person is, and nobody must wait for that.
            commands.identity(self.instance, GROUPS.get(key, 'operator_roles'),
                              live=engine_state(self.instance, self.ctx) != 'stopped', ctx=self.ctx)
        if key in ('pause', 'resume', 'stop'):      # two of them do no harm, and a stop can wait for long
            check()
            return self._send(choice)
        with self.hold(check):
            return self._send(choice)

    def _send(self, choice):
        self.log(choice.record)
        try:
            if choice.action.key == 'priority':
                return self._send_priority(choice.options)
            return commands.COMMANDS[choice.action.command[0]](choice.options, self.ctx)
        except Stop:
            self.log(choice.record, applied=False)
            raise

    def _send_priority(self, a):
        # The engine refuses it if the plan is no longer the one that was looked at.
        return commands.request(
            self.ctx, self.instance, 'priority-set',
            {'task': a.task, 'priority': a.priority, 'reason': a.reason, 'expected_sha': a.expected_sha},
            'plan_approvers', f'The priority of the task {a.task} is now {a.priority}.',
            f'The priority of the task {a.task} will be {a.priority} when Orkestrator starts.')

    def log(self, words, applied=True):
        """One line in the activity log of the project. The history is written by the functions of the commands."""
        safe = history.sanitize([str(w) for w in words], self.ctx.home)
        text = short_command(' '.join(f'"{w}"' if not w or ' ' in w else w for w in safe))
        what = 'Operator command' if applied else 'Operator command not applied'
        updates.write_activity(self.instance, 'INFO' if applied else 'WARN', f'{what}, from the menu. {self.label()}: {text}',
                               self.ctx.now(), self.ctx.tz)

    @contextlib.contextmanager
    def hold(self, check):
        """Check and send with no other menu in between. ``check`` is called also while waiting: when another window
        has just sent the same answer, the person knows it at once."""
        find_instance(argparse.Namespace(instance=str(self.instance)), self.ctx)    # not moved or deleted
        end = self.ctx.now() + LOCK_WAIT_SECONDS
        while (lock := acquire_stable(self.instance / 'state' / LOCK)) is None:
            check()
            if self.ctx.now() >= end:
                raise Stop(f'{self.label()}: another window is still changing it, so nothing was sent. Try again in a '
                           'moment.', 1)
            self.ctx.sleep(0.5)
        try:
            check()
            yield
        finally:
            lock.release()

    # --- reading ---------------------------------------------------------------------------------
    def _action(self, key):
        action = BY_KEY.get(key)
        if action is None:
            raise Stop(f'"{one_line(key, 40)}" is not an action of the menu.')
        if not available(key):
            raise Stop(f'{action.title}: this action is not available in this version of Orkestrator. Nothing was '
                       'changed.', 1)
        return action

    def _options(self, action, words):
        words = [str(w) for w in words]
        if action.key == 'priority':
            a = _parse(priority_parser(), words)
        else:
            a = _parse(commands.parser(), [*action.command, *words])
        if getattr(a, 'instance', None) or getattr(a, 'project', None) or getattr(a, 'all', False):
            raise Stop(f'{self.label()}: this menu works only on this project. Leave out --project, --instance and '
                       '--all. Nothing was changed.')
        a.instance, a.project, a.typed = str(self.instance), None, [*action.command, *words]
        return a

    def _look(self, action, a):
        """(what the choice is about, confirmation, command for the log). Stop if there is nothing to do any more."""
        find_instance(a, self.ctx)
        if action.key in SEPARATE:
            return self._look_task(action, a)
        return getattr(self, '_look_' + action.key.replace('-', '_'))(a)

    def _changed(self, key, seen):
        if key == 'answer':
            what = f'the question {seen["id"]} is not the one you were reading any more. Read it again'
        elif key == 'approve':
            what = 'the plan or the task of this approval changed. Look again at what is waiting for you'
        elif key == 'settings':
            what = 'the settings were changed in another window. Look at them again'
        elif key == 'new-task':
            what = 'the approvals changed. Look at them again'
        else:
            task = task_shown(self.instance, (seen['task'] if key == 'priority' else seen)['task'])
            what = (f'the task {task["task"]} or its approvals changed. Now its priority is {task["priority"]} and its '
                    f'state is {task["status"] or "waiting to start"}'
                    + ('' if task['plan_status'] == 'approved' else f' ({task["plan_status"]})') + '. Look at it again')
        raise Changed(f'{self.label()}: {what}. Nothing was sent.')

    def _look_answer(self, a):
        # The queue first: an answer that has just left it is already in the questions.
        sent = [r['args'] for r in queued(self.instance) if r.get('cmd') == 'answer']
        question = find_question(_questions(self.instance), a.question)
        if question is None:
            raise Stop(f'{self.label()}: the question {one_line(a.question, 40)} was not found. Nothing was sent.', 1)
        qid = question['id']
        if question.get('status') == 'answered':
            raise Changed(f'{self.label()}: the question {qid} was already answered by {question.get("answered_by")}: '
                          f'"{one_line(question.get("answer"), 200)}". Your answer was not sent.')
        if question.get('status') != 'open':
            raise Changed(f'{self.label()}: the question {qid} is closed. Your answer was not sent.')
        earlier = next((args for args in sent if args.get('question') == qid), None)
        if earlier:
            raise Changed(f'{self.label()}: an answer to {qid} was already sent: "{one_line(earlier.get("text"), 200)}". '
                          'Orkestrator reads it when it runs. Your answer was not sent.')
        if a.file:
            text = f'the text of the file {a.file}'
        elif not a.text or not a.text.strip():
            raise Stop(f'{self.label()}: the answer to {qid} is empty. Nothing was sent.')
        else:
            try:
                text = f'"{one_line(resolve(question, a.text)[0])}"'
            except ValueError as ex:
                raise Stop(f'{self.label()}, question {qid}: {ex}') from ex
        return question_shown(question), f'send this answer to {qid}: {text}?', ('answer', qid)

    def _look_approve(self, a):
        if not a.approval:
            raise Stop(f'{self.label()}: say which approval to give. Nothing was sent.')

        def wanted(ap):
            return (a.approval.casefold() in (str(ap['id']).casefold(), str(ap['task']).casefold())
                    and a.task in (None, ap['task']) and a.stage in (None, ap['stage']))
        (_, waiting), (_, sent) = waiting_for_you(self.instance)
        found = [ap for ap in waiting if wanted(ap)]
        if not found:
            for items, state in ((sent, 'was already sent. Orkestrator reads it when it runs'),
                                 (plan_approvals(self.instance)[0], 'was already given')):
                ap = next(filter(wanted, items), None)
                if ap:
                    raise Changed(f'{self.label()}: {approval_name(ap)} {state}. Nothing was sent.')
            raise Changed(f'{self.label()}: no approval "{one_line(a.approval, 60)}" is waiting for you now. Nothing was '
                          'sent.')
        if len(found) > 1:
            raise Stop(f'{self.label()}: more than one approval has this name. Say which one: '
                       + '; '.join(commands.approve_words(ap, waiting) for ap in found) + '. Nothing was sent.', 1)
        [ap] = found
        check_approval(self.instance, ap)
        # From now on exactly this one, also if another approval with the same name begins to wait.
        a.approval, a.task, a.stage = str(ap['id']), ap['task'], ap['stage']
        what = STAGES.get(ap['stage'], f'the approval for the step "{ap["stage"]}"')
        return ap, f'give {what} (task {ap["task"]})?', ('approve', ap['id'], '--task', ap['task'], '--stage', ap['stage'])

    def _look_pause(self, a):
        return None, 'pause new work? The work that is already running ends normally.', ('pause',)

    def _look_resume(self, a):
        return None, 'continue the work?', ('resume',)

    def _look_stop(self, a):
        if engine_state(self.instance, self.ctx) == 'stopped':
            raise Changed(f'{self.label()}: it is not running, there is nothing to stop.')
        if a.now:
            return None, 'stop immediately? Unfinished work is kept for later.', ('stop', '--now')
        return None, 'stop? Work in progress finishes first; nothing is lost.', ('stop',)

    def _asked_again(self):
        """The approvals already given, which a change of the plan makes useless."""
        given = plan_approvals(self.instance)[0]
        names = ', '.join(map(approval_name, given))
        return given, f' You will be asked again for: {names}.' if given else ''

    def _look_new_task(self, a):
        if a.task or a.show:
            raise Stop(f'{self.label()}: a new task gets its number by itself. Leave out TASK and --show.')
        if all(getattr(a, name) is None for name in commands.TASK_OPTIONS):
            return None, '', ()     # described step by step, with its own confirmation at the end
        given, note = self._asked_again()
        a.yes = True                # that is what the person confirms here
        return given, f'add the task "{one_line(a.title or "", 80)}" to the plan?{note}', ()

    def _look_priority(self, a):
        if plan_change_waiting(self.instance):
            raise Changed(f'{self.label()}: an earlier change to the plan has not been read by Orkestrator yet. Nothing '
                          'was sent. If it is stopped, start it; then look at the task again.')
        if any(r.get('cmd') == 'approve' for r in queued(self.instance)):
            raise Changed(f'{self.label()}: an approval you gave has not been read by Orkestrator yet, and changing the '
                          'plan now would make it useless. Nothing was sent. If it is stopped, start it; then try again.')
        plan, _, a.expected_sha = installed_plan(self.instance)
        task = task_shown(self.instance, a.task)
        a.task = tid = task['task']
        names = [str(p) for p in (plan or {}).get('priorities') or []] or ['P1', 'P2', 'P3']
        if task['priority'] and task['priority'] not in names:
            names.append(task['priority'])
        same = [p for p in names if p.casefold() == a.priority.casefold()]
        if not same:
            raise Stop(f'{self.label()}: "{one_line(a.priority, 40)}" is not one of the priorities: {", ".join(names)}. '
                       'Nothing was sent.')
        if not a.reason.strip():
            raise Stop(f'{self.label()}: the reason of the change is empty. Nothing was sent.')
        if task['status'] == 'DONE':
            raise Changed(f'{self.label()}: the task {tid} is already finished. Nothing was sent.')
        a.priority = same[0]
        if task['priority'] == a.priority:
            raise Changed(f'{self.label()}: the priority of the task {tid} is already {a.priority}. Nothing was sent.')
        given, note = self._asked_again()
        return ({'task': _in_plan(task), 'approvals': given},
                f'change the priority of the task {tid} from {task["priority"]} to {a.priority}?{note}',
                ('task', 'priority', tid, a.priority))

    def _look_task(self, action, a):
        """D21. Its commands decide what happens; here only that the task is still the one that was shown."""
        if not getattr(a, 'task', None):
            raise Stop(f'{self.label()}: say which task. Nothing was sent.')
        sent = [r for r in queued(self.instance) if str(r.get('cmd')).startswith('task-')]
        task = task_shown(self.instance, a.task)
        a.task = tid = task['task']
        if task['status'] == 'DONE':
            raise Changed(f'{self.label()}: the task {tid} is already finished. Nothing was sent.')
        if any(r['args'].get('task') == tid for r in sent):
            raise Changed(f'{self.label()}: another request for the task {tid} was already sent and is still waiting. '
                          'Nothing was sent.')
        agent = getattr(a, 'agent', None)
        what = f'stop the task {tid} immediately'
        if action.key == 'restart':
            what += ' and start it again' + (f' with {agent}' if agent else '')
        return task, what + '?', (*action.command, tid, *(['--agent', agent] if agent else []))

    def _look_settings(self, a):
        from .settings import PROJECT_OPTIONS
        updating = a.auto_update is not None or a.update_channel is not None
        if not updating and a.agent is None and all(getattr(a, name) is None for name in PROJECT_OPTIONS):
            return None, '', ()     # only shown
        note = ''
        if a.validation is not None:
            try:
                steps = len(load_config(self.instance).data['validation']['steps'])
            except (ConfigError, OSError, *STRUCTURE_ERRORS):
                steps = 0           # the command explains the problem of the file
            if steps > 1:
                note = f' This command takes the place of the {steps} automatic checks of the project.'
        if updating:
            note += ' The automatic updates change for all the projects on this computer.'
        a.yes = True                # that is what the person confirms here
        try:
            seen = hashlib.sha256((self.instance / 'project.json').read_bytes()).hexdigest()
        except OSError as ex:
            raise Stop(f'{self.label()}: the settings cannot be read: {commands.computer_reason(ex)}.', 1) from ex
        asked = short_command(' '.join(history.sanitize(a.typed[1:], self.ctx.home)))
        return seen, f'change the settings: {asked}?{note}', tuple(a.typed)
