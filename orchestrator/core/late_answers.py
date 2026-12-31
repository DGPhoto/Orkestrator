"""Answers that the author never read, because they came after its last session had begun (C64).

Everything here is a function of two saved records: the state of the task and the questions. No clock, file or memory
of the process takes part, so an engine that restarts comes to the same decision. The engine:

1. calls ``decide`` between two steps of a task and does what the ``Decision`` says;
2. calls ``begin_session`` before the author starts, puts the text in the mandate and saves the task;
3. calls ``session_ended`` with the outcome. Only then is an answer delivered.

A stop between 2 and 3 leaves the answers undelivered: the next session gets them again. See docs/V41-G03.md.
"""
import datetime as dt
import re
from typing import NamedTuple

from . import external
from .questions import (ANSWERED, ON_HOLD, ONLY_CHOICES, OWN_TEXT, RETRY, REWORK, TOPICS, Topic, asked, resolve)
from .state import BLOCKED, DONE, STEP_DEVELOP, STEP_INTEGRATE, STEP_PUBLISH, STEP_REVIEW

FIELD = 'answer_delivery'   # in the task state: {'sessions': n, 'delivered': {id: {...}}, 'open': {...} or None}
KIND = 'late_answer'        # the question to the person

NONE = 'none'               # go on; at the development step, the next session takes ``answers`` with it
DEVELOP = 'develop'         # back to development
ASK = 'ask'                 # ask the person, with ``Decision.problem``
WAIT = 'wait'               # not now: decide again when the task goes on
MERGED = 'merged'           # too late for this task: tell the person, then call ``told``

# The session had the mandate and came to an end by itself. After a stop, a usage limit or an error it is not certain.
RECEIVED = ('ok', 'invalid_output', 'timeout')
# Asked by the AI, or about its remarks: here even a listed choice is an instruction for the author.
ASKED_BY_AI = ('agent_stop', 'reviewer_stop', 'review_loop', 'regate_exhausted')

TOPICS[KIND] = Topic(   # as in external.py: the catalogue has no other place for the words of a feature
    'The AI has not read an answer you gave, because it had already finished its work on this task.',
    'The work passed the automatic checks and is in review or about to be merged. Sending it back means new work, '
    'new checks and a new review. ' + ON_HOLD,
    (('Send the task back to the AI with my answer, then check and review it again.', REWORK),
     ('Keep the finished work and go on. The AI reads my answer only if it works on this task again.', RETRY)),
    'Choose 1 if your answer changes what the AI must do. Otherwise choose 2.')
ABOUT = 'Answers the AI has not read: '     # first line of the question: says which answers a choice is about


class Answer(NamedTuple):
    id: str
    question: str
    text: str
    by: str
    at: str


class Decision(NamedTuple):
    action: str
    answers: tuple = ()     # the undelivered answers it is about
    after_git: bool = False     # DEVELOP: an interrupted git operation must be completed first (redevelop_pending)
    problem: str = ''       # ASK: the text of the question, always the same for the same answers


class Session(NamedTuple):
    id: int
    text: str               # for the mandate; '' without new answers
    answers: tuple


def _action(q):
    try:
        return resolve(q, q.get('answer'))[1]
    except ValueError:
        return None


def _for_author(q, tid):
    """An answer with something to say to the author of ``tid``, not only a command to the engine ("Try again.")."""
    kind = q.get('kind')
    if q.get('status') != ANSWERED or not str(q.get('answer') or '').strip():
        return False
    if tid not in (q.get('blocked_tasks') or [q.get('task')]):
        return False
    if (q.get('storage') or q.get('service') or q.get('quarantine') or kind == 'service'
            or kind in OWN_TEXT or kind in ONLY_CHOICES or kind in external.QUESTIONS):
        return False
    action = _action(q)
    return action is None or (action == RETRY and kind in ASKED_BY_AI)


def _record(t):
    rec = t.get(FIELD)
    return rec if isinstance(rec, dict) and isinstance(rec.get('delivered'), dict) else None


def _instant(value):
    if isinstance(value, (int, float)):
        return float(value)
    try:
        at = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return (at if at.tzinfo else at.replace(tzinfo=dt.timezone.utc)).timestamp()


def _missed_before_records(t, q, last_started):
    """For a task whose sessions were run by an earlier version, which did not record what they received."""
    if not t.get('started'):
        return True
    if last_started is not None:
        begun, given = _instant(last_started), _instant(q.get('answered_at'))
        return begun is None or given is None or given >= begun     # in doubt it is not lost
    # The only evidence in the state: the question that held the task last, and where the task went on.
    last = t.get('last_block') or {}
    return last.get('question') == q['id'] and (t.get('step') == STEP_DEVELOP or last.get('resume_step') != STEP_DEVELOP)


def undelivered(t, questions, last_started=None):
    """The answers for the author of this task that no session has received, oldest first.

    ``questions``: the saved questions (``Questions.items()``). ``last_started``: when the last development session
    began, if the caller knows it; it is used only for a task without a record of its sessions."""
    rec = _record(t)
    found = []
    for q in questions:
        if not _for_author(q, t['id']):
            continue
        if q['id'] in rec['delivered'] if rec else not _missed_before_records(t, q, last_started):
            continue
        found.append(Answer(q['id'], asked(q), str(q['answer']), str(q.get('answered_by') or '-'),
                            str(q.get('answered_at') or '-')))
    return tuple(found)


def _choices(t, questions):
    """{id of an answer: REWORK or RETRY}: what the person chose for it. The last choice counts."""
    chosen = {}
    for q in questions:
        if q.get('kind') != KIND or q.get('task') != t['id'] or q.get('status') != ANSWERED:
            continue
        action = _action(q)
        first = str((q.get('technical') or q).get('problem') or '').split('\n', 1)[0]
        if action in (REWORK, RETRY) and first.startswith(ABOUT):
            chosen.update(dict.fromkeys(re.findall(r'[^\s,]+', first[len(ABOUT):]), action))
    return chosen


def decide(t, questions, step=None, last_started=None):
    """What to do with the answers the author has not read. Changes nothing. To be called while no step of the task
    is running, before the next one starts. ``step``: the present step, if it is not the one in the state."""
    step = step or t.get('step')
    t = {**t, 'step': step}
    if t.get('delivery') or t.get('delivery_request'):
        return Decision(NONE)       # work done outside: there is no author to tell
    late = undelivered(t, questions, last_started)
    if not late:
        return Decision(NONE)
    chosen = _choices(t, questions)
    unsettled = tuple(a for a in late if chosen.get(a.id) != RETRY)
    if t.get('status') == DONE:
        # Tasks completed by an earlier version are left alone: nothing says what their sessions received.
        return Decision(MERGED, unsettled) if unsettled and _record(t) else Decision(NONE)
    if step == STEP_DEVELOP:
        return Decision(NONE, late)
    if not unsettled or step not in (STEP_PUBLISH, STEP_REVIEW, STEP_INTEGRATE):
        return Decision(NONE)
    if t.get('status') in BLOCKED:
        return Decision(WAIT, unsettled)        # it waits for an answer already: one question at a time
    git = any(t.get(k) for k in ('publish_journal', 'refresh_journal', 'integration_journal'))
    # At the review step there may be no finished work: only checks that failed, and a diagnosis to be made.
    diagnosis = step == STEP_REVIEW and bool((t.get('validation_progress') or {}).get('diagnosis_pending'))
    if step == STEP_PUBLISH or diagnosis or any(chosen.get(a.id) == REWORK for a in unsettled):
        return Decision(DEVELOP, unsettled, after_git=git)
    if git:
        return Decision(WAIT, unsettled)        # half merged: it cannot be sent back before the merge is settled
    return Decision(ASK, unsettled, problem=ABOUT + ', '.join(a.id for a in unsettled) + '\n' + _listed(unsettled))


def _listed(answers):
    def quoted(text):
        return text.strip().replace('\n', '\n  ')
    return '\n'.join(f'- Question {a.id}: {quoted(a.question)}\n  Answer ({a.at}, {a.by}): {quoted(a.text)}'
                     for a in answers)


def mandate_text(answers):
    """The answers, complete, as the author reads them; '' without answers."""
    if not answers:
        return ''
    return ('NEW ANSWERS FROM THE PERSON. No earlier development session has read them. Check the existing work '
            'against each answer and correct it where they differ. If an answer needs no change, say so in the '
            'report.\n' + _listed(answers))


def begin_session(t, questions, at, last_started=None):
    """Record in ``t`` which answers the session about to start gets, and return its ``Session``. The caller saves
    the task before the author starts. ``at``: the time, as in the rest of the state. Not for a session that only
    repeats an unclear reply: it does not get the mandate."""
    late = undelivered(t, questions, last_started)
    rec = _record(t)
    if rec is None:
        # First session with a record: what an earlier version delivered is written down once, and never judged again.
        ids = {a.id for a in late}
        rec = t[FIELD] = {'sessions': 0, 'open': None, 'delivered': {
            q['id']: {'session': None, 'at': None} for q in questions if _for_author(q, t['id']) and q['id'] not in ids}}
    number = int(rec.get('sessions') or 0) + 1
    rec.update(sessions=number, open={'session': number, 'started': at, 'answers': [a.id for a in late]})
    return Session(number, mandate_text(late), late)


def session_ended(t, session, kind):
    """Close a session. ``kind``: outcome of the AI program (``AgentResult.kind``). Returns the ids of the answers that
    are now delivered. A session that is not the open one, or was closed already, changes nothing."""
    rec = _record(t)
    now = (rec or {}).get('open')
    if not now or now.get('session') != session:
        return []
    rec['open'] = None
    if kind not in RECEIVED:
        return []
    for qid in now['answers']:
        rec['delivered'][qid] = {'session': session, 'at': now['started']}
    return list(now['answers'])


def told(t, answers):
    """After MERGED: the person knows that these answers were not used. They are not reported again."""
    rec = _record(t)
    for a in answers if rec else ():
        rec['delivered'].setdefault(a.id, {'session': None, 'at': None, 'told': True})
