"""Which events deserve a notification, once each, and the daily summary (docs/V41-M14.md).

Pure functions: no files, no clock, no processes. The caller supplies the records of the technical log, what it
saw of the project and the time, keeps the returned state and runs the hook. A given state is never changed.

A *matter* is something the person should know: a question, an exhausted quota, a milestone. Its key is made only
of names that survive a restart, so the same matter is recognized until it is resolved. The hook receives fixed
sentences and names, never a text written by the engine or by an AI: that is where secrets could hide.
"""
import copy
import datetime as dt
import hashlib

from .progress_report import _Cleaner     # the filter of the reports: known secrets, headers, addresses, keys
from .util import iso

SCHEMA = 1

DECISION, PERSON, QUOTA = 'decision_required', 'person_required', 'quota_exhausted'
MILESTONE, STOPPED, RELEASE = 'milestone', 'abnormal_stop', 'release_ready'
TYPES = (DECISION, PERSON, QUOTA, MILESTONE, STOPPED, RELEASE)
SUMMARY = 'daily_summary'                 # the only other value of "event" in the data of the hook

# Kinds of question that ask what the person wants. The others report a problem that needs a person.
DECISION_KINDS = {'decision', 'agent_stop', 'reviewer_stop', 'review_loop', 'approval', 'task_on_hold', 'quota_limit',
                  'storage_changes'}
# Events of the technical log that carry a question: type when the question itself is not known.
QUESTION_EVENTS = {'blocked': DECISION, 'question_open': DECISION, 'storage_changes': DECISION,
                   'process_hold': PERSON, 'quarantine': PERSON}

QUESTIONS, STATUS, LOG = 'ork questions', 'ork status', 'ork log'
# Subject of a matter: (type, sentence, command). A question has the type of its kind.
SUBJECTS = {
    'question': (DECISION, 'Your answer is needed.', QUESTIONS),
    'approval': (DECISION, 'Your approval is needed.', 'ork menu (then choice 4)'),
    'service': (PERSON, 'An AI assistant needs your attention.', QUESTIONS),
    'safe_mode': (PERSON, 'Work is paused for safety.', STATUS),
    'disk_low': (PERSON, 'The disk is almost full: work is paused.', 'ork doctor'),
    'quota': (QUOTA, 'The usage limit of an AI assistant was reached.', STATUS),
    'quota_limit': (QUOTA, 'An AI assistant is at the usage limit you set.', STATUS),
    'budget': (QUOTA, 'A limit you set was reached: work waits.', STATUS),
    'plan_complete': (MILESTONE, 'All the planned work is complete.', STATUS),
    'milestone': (MILESTONE, 'A milestone was reached.', STATUS),
    'interrupted': (STOPPED, 'Orkestrator ended suddenly and was started again.', LOG),
    'keyboard': (STOPPED, 'Orkestrator was interrupted from the keyboard.', STATUS),
    'stopped': (STOPPED, 'Orkestrator ended suddenly and is not running.', STATUS),
    'release': (RELEASE, 'A release is ready.', STATUS),
}
PERSON_QUESTION = 'Work is on hold: a person is needed.'
ONCE = {'plan_complete', 'milestone', 'interrupted', 'keyboard'}   # facts: nothing remains open after them
RECENT_LIMIT = 500                        # ended matters kept for a summary that is never asked for
NAME_LIMIT = 100
NAMES = ('task', 'agent', 'question', 'name', 'stage')
_clean = _Cleaner(None)


# --- classification
def _matter(subject, key, type_=None, **names):
    return {'key': key, 'type': type_ or SUBJECTS[subject][0], 'subject': subject, **{k: names.get(k) for k in NAMES}}


def _data(record):
    return record['data'] if isinstance(record.get('data'), dict) else {}


def _question_matter(qid, question, task=None, fallback=DECISION):
    question = question or {}
    kind = question.get('kind')
    type_ = (DECISION if kind in DECISION_KINDS else PERSON) if kind else fallback
    task = question.get('task') or task
    if question.get('service'):           # the same problem as the event "service_requires_human"
        return _matter('service', f"service:{question['service']}", agent=question['service'], question=qid, task=task)
    return _matter('question', f'question:{qid}', type_, question=qid, task=task)


def classify(record, question=None):
    """The matter opened by a record of the technical log, or None for an ordinary event.

    ``question``: its entry in questions.json, if known. It tells a decision from a problem."""
    if not isinstance(record, dict):
        return None
    event, task, agent, data = record.get('event'), record.get('task'), record.get('agent'), _data(record)
    if event == 'blocked' and data.get('approval'):
        name, stage = data['approval'], data.get('stage') or 'start'
        return _matter('approval', f'approval:{task}:{name}:{stage}', task=task, name=name, stage=stage)
    if event in QUESTION_EVENTS:
        qid = data.get('question')
        return _question_matter(qid, question, task, QUESTION_EVENTS[event]) if qid else None
    if event == 'service_requires_human' and agent:
        return _matter('service', f'service:{agent}', agent=agent)
    if event == 'service_wait' and data.get('status') == 'WAITING_QUOTA' and agent:
        return _matter('quota', f'quota:{agent}', agent=agent)
    if event in ('quota_wait', 'quota_switch') and agent:
        return _matter('quota_limit', f'quota_limit:{agent}', agent=agent)
    if event == 'budget_reached':
        return _matter('budget', 'budget')
    if event == 'safe_mode':
        return _matter('safe_mode', 'safe_mode')
    if event == 'status' and data.get('disk'):
        return _matter('disk_low', 'disk_low')
    if event == 'plan_complete':
        return _matter('plan_complete', f"plan_complete:{record.get('ts')}")
    if event == 'milestone' and data.get('milestone'):
        return _matter('milestone', f"milestone:{data['milestone']}", name=data['milestone'])
    if event == 'stale_lock':             # found at the next start
        return _matter('interrupted', f"interrupted:{record.get('ts')}")
    if event == 'keyboard_interrupt':
        return _matter('keyboard', f"keyboard:{record.get('ts')}")
    if event == 'abnormal_stop':
        return _matter('stopped', 'stopped')
    if event == 'release_ready' and data.get('version'):
        return _matter('release', f"release:{data['version']}", name=data['version'])
    return None


def _ends(record):
    """Keys of the matters that a record of the technical log ends."""
    event, agent = record.get('event'), record.get('agent')
    if event == 'service_available':
        return [f'quota:{agent}', f'service:{agent}']
    if event == 'quota_resumed':
        return [f'quota_limit:{agent}']
    if event in ('budget_set', 'budget_window'):
        return ['budget']
    if event == 'safe_mode_cleared':
        return ['safe_mode']
    if event == 'resumed' and not record.get('task'):      # with a task it is about that task only
        return ['disk_low']
    if event == 'start':
        return ['stopped']
    if event == 'release_done':
        return [f"release:{_data(record).get('version')}"]
    return []


# --- state
def load(saved, notified=None):
    """The state to work with, from what was saved. Anything missing or not readable is left out.

    ``notified``: the record of the notifications sent by version 4.0 (service.json). It is used only when there is
    no state yet, so that the questions already announced by that version are not announced again."""
    state = {'schema': SCHEMA, 'open': {}, 'recent': [], 'omitted': 0, 'facts': [], 'told': {}, 'last_summary': None}
    if not isinstance(saved, dict):
        for key, at in (notified.items() if isinstance(notified, dict) else ()):
            if str(key).startswith(('q:', 'svc:', 'quarantine:')):
                state['told'][str(key).rpartition(':')[2]] = at
        return state
    saved = copy.deepcopy(saved)
    if isinstance(saved.get('open'), dict):
        state['open'] = {k: m for k, m in saved['open'].items() if _readable(m) and m['key'] == k}
    if isinstance(saved.get('recent'), list):
        state['recent'] = [m for m in saved['recent'] if _readable(m)]
    if type(saved.get('omitted')) is int:
        state['omitted'] = saved['omitted']
    if isinstance(saved.get('facts'), list):
        state['facts'] = [k for k in saved['facts'] if isinstance(k, str)]
    if isinstance(saved.get('told'), dict):
        state['told'] = saved['told']
    if _day(saved.get('last_summary')):
        state['last_summary'] = saved['last_summary']
    return state


def _readable(m):
    return (isinstance(m, dict) and isinstance(m.get('key'), str) and m.get('type') in TYPES
            and m.get('subject') in SUBJECTS)


def _open(state, matter, now, since=None):
    key = matter['key']
    if key in state['open'] or key in state['facts']:
        return
    if matter['subject'] == 'interrupted' and 'stopped' in state['open']:
        return                            # the same stop, already known from who watches the engine
    matter = {**matter, 'since': since or iso(now), 'announced': state['told'].get(matter['question']), 'closed': None}
    if matter['subject'] in ONCE:
        state['facts'].append(key)
        _keep(state, {**matter, 'closed': matter['since']})
    else:
        state['open'][key] = matter


def _open_question(state, matter, question, now):
    qid = matter['question']
    if any(m.get('question') == qid for m in state['open'].values()):
        return
    current = state['open'].get(matter['key'])
    if current and not current.get('question'):
        current['question'] = qid         # the service was announced first, its question comes now
        return
    if current:                           # a second question about the same service
        matter = {**matter, 'key': f'question:{qid}'}
    _open(state, matter, now, _timestamp((question or {}).get('created')))


def _keep(state, matter):
    state['recent'].append(matter)
    extra = len(state['recent']) - RECENT_LIMIT
    if extra > 0:
        del state['recent'][:extra]
        state['omitted'] += extra


def _close(state, key, now):
    matter = state['open'].pop(key, None)
    if matter:
        _keep(state, {**matter, 'closed': iso(now)})


def observe(state, record, now, questions=()):
    """The state after a record of the technical log. ``questions``: the entries of questions.json."""
    if not isinstance(record, dict):
        return state
    qid = _data(record).get('question')
    question = next((q for q in questions or () if q.get('id') == qid), None) if qid else None
    matter, ends = classify(record, question), _ends(record)
    if not matter and not any(k in state['open'] for k in ends):
        return state                      # nearly every record
    state = copy.deepcopy(state)
    for key in ends:
        # An open question about the service still waits for its answer: reconcile() ends it.
        if not (state['open'].get(key) or {}).get('question'):
            _close(state, key, now)
    if matter and matter['question']:
        if not question or question.get('status') == 'open':
            _open_question(state, matter, question, now)
    elif matter:
        _open(state, matter, now)
    return state


def reconcile(state, now, *, questions=None, services=None, approvals=None, service=None):
    """The state after a look at the project: many matters end without a record in the technical log.

    ``questions``: entries of questions.json. ``services``: state of each AI assistant, by name. ``approvals``: the
    (task, approval, stage) still missing. ``service``: the content of service.json. None means "not looked at" or
    "not readable" and ends nothing; an empty value means that there are none."""
    state = copy.deepcopy(state)
    waiting = None if questions is None else {q['id']: q for q in questions if q.get('status') == 'open'}
    missing = None if approvals is None else {f'approval:{t}:{a}:{s}' for t, a, s in approvals}
    for key, m in list(state['open'].items()):
        subject, over = m['subject'], False
        if m.get('question'):
            over = waiting is not None and m['question'] not in waiting
        elif subject in ('service', 'quota') and services is not None:
            status = str((services.get(m.get('agent')) or {}).get('status'))
            over = status != 'REQUIRES_HUMAN' if subject == 'service' else not status.startswith('WAITING')
        elif subject == 'approval' and missing is not None:
            over = key not in missing
        elif subject in ('safe_mode', 'disk_low', 'budget') and service is not None:
            over = not service.get('budget_notified' if subject == 'budget' else subject)
        if over:
            _close(state, key, now)
    for qid, q in (waiting or {}).items():
        _open_question(state, _question_matter(qid, q), q, now)
    return state


def resolve(state, key, now):
    """The state after the end of one matter, for what neither a record nor reconcile() can tell."""
    state = copy.deepcopy(state)
    _close(state, key, now)
    return state


# --- announcements
def pending(state):
    """The matters to announce now, oldest first. What ended before being announced is only in the summary."""
    found = [m for m in state['open'].values() if not m.get('announced')]
    found += [m for m in state['recent'] if m['subject'] in ONCE and not m.get('announced')]
    return copy.deepcopy(_by_time(found, 'since'))


def mark_announced(state, keys, now):
    """The state after the announcement of ``keys``. Save it before running the hook: a sudden end of the engine
    must not announce twice."""
    state, keys = copy.deepcopy(state), set(keys)
    for m in [*state['open'].values(), *state['recent']]:
        if m['key'] in keys and not m.get('announced'):
            m['announced'] = iso(now)
    return state


def daily_summary(state, project, now, day=None, questions=None):
    """(data for the hook, new state), or (None, same state) when no summary is due.

    At most one for each ``day`` ("YYYY-MM-DD"; default: the UTC day of ``now``). In full: the matters never
    announced and those ended since the last summary. Announced and still open: only their number."""
    today = _day(day or iso(now)[:10])
    if today is None:
        raise ValueError(f'Not a day: {day!r}')
    last = _day(state['last_summary'])
    # The clock can be put back by a day. Further in the future, the last day was a mistake of the clock.
    if last and today <= last <= today + dt.timedelta(days=1):
        return None, state
    new = [m for m in state['open'].values() if not m.get('announced')]
    ended, omitted = state['recent'], state['omitted']
    still_open = len(state['open']) - len(new)
    if not (new or ended or still_open):
        return None, state                # nothing to say: the day stays available
    oldest = oldest_question(questions, now)
    data = {'schema': SCHEMA, 'event': SUMMARY, 'ts': iso(now), 'project': _name(project), 'day': today.isoformat(),
            'message': f'Daily summary: {len(new)} new, {len(ended) + omitted} ended, '
                       f'{still_open} already announced and still open.',
            'new': [_public(m) for m in _by_time(new, 'since')],
            'resolved': [_public(m) for m in _by_time(ended, 'closed')],
            'resolved_omitted': omitted, 'still_open': still_open,
            'oldest_question': oldest and {**oldest, 'question': _name(oldest['question'])}}
    after = mark_announced(state, [m['key'] for m in new], now)
    after.update(recent=[], omitted=0, last_summary=today.isoformat())
    return data, after


def _by_time(matters, field):
    return sorted(matters, key=lambda m: (str(m.get(field)), m['key']))


# --- data of the hook
def _name(value):
    return _clean(value, NAME_LIMIT, one_line=True)


def _public(m):
    _, sentence, command = SUBJECTS[m['subject']]
    if m['subject'] == 'question' and m['type'] == PERSON:
        sentence = PERSON_QUESTION
    # The key can contain any name: outside, only its digest.
    return {'id': hashlib.sha256(m['key'].encode('utf-8', 'surrogatepass')).hexdigest()[:16], 'type': m['type'],
            'message': sentence, 'command': command, 'since': _timestamp(m.get('since')),
            'resolved': _timestamp(m.get('closed')), **{k: _name(m.get(k)) for k in NAMES}}


def hook_data(matter, project, now):
    """The JSON data given to the hook for one matter of pending()."""
    return {'schema': SCHEMA, 'event': matter['type'], 'ts': iso(now), 'project': _name(project), **_public(matter)}


# --- age of the oldest question
def _instant(value):
    try:
        at = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        return (at if at.tzinfo else at.replace(tzinfo=dt.timezone.utc)).timestamp()
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def _timestamp(value):
    at = _instant(value)
    return None if at is None else iso(at)


def _day(value):
    try:
        return dt.date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def oldest_question(questions, now):
    """{'question', 'since', 'age_seconds'} of the open question that has waited longest, or None.

    A question without a readable time is left out. The age is never negative, also if the clock was put back."""
    found = [(at, str(q.get('id'))) for q in questions or () if q.get('status') == 'open'
             for at in [_instant(q.get('created'))] if at is not None]
    if not found:
        return None
    at, qid = min(found)
    return {'question': qid, 'since': iso(at), 'age_seconds': max(0, int(now - at))}
