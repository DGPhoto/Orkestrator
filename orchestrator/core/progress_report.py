"""Progress report of a project, for people (V13A): a model read from the instance, and three renderings.

    model = collect(instance, clock, tz)           # one project
    multi = collect_all([inst1, inst2], clock, tz) # one section per project
    render_terminal(model, color=None)             # coloured lines (no colours if not a terminal or NO_COLOR)
    render_markdown(model)                         # readable on GitHub
    render_html(model)                             # one self-contained, printable file
    render_screen(model, color, width, height)     # ``ork progress``: one line for each task (V13)

Read-only: nothing in the instance is created, locked or changed (no ``Store``, no locks). Every
file is read tolerantly: missing, partial or corrupt state still gives a report, with the missing
part named in ``model['problems']``. Texts are cleaned of secrets (same filter as the history, V10)
and of the home folder path (shown as ``~``). Times are shown in the local time zone ``tz``
(the state files stay in UTC). The model holds only JSON values, so it can be saved or compared.
"""
import datetime as dt
import html
import json
import math
import os
import re
import subprocess
import sys
import unicodedata
from pathlib import Path

from .history import _safe_text as hide_secrets    # the common filter: names, headers, addresses, known tokens
from .plan import AUTONOMY_LEVELS, autonomy_role, priority_rank, task_approvals
from .quota_policy import HOLD, WAIT, format_reset
from .quota_watch import state_lines, waiting_until
from .services import WAITING as SERVICE_WAITS
from .state import TASK_STATES
from .telemetry import epoch as _epoch, measure

SCHEMA = 1
HEARTBEAT_FRESH_SECONDS = 180     # a heartbeat older than this means the engine is not running
TEXT_LIMIT = 600                  # longest text shown for a single item (problem, answer, summary)
NEXT_UP = 3
MAX_FILES = 50
BAR_WIDTH = 40
DAY = 86400.0
MAX_ETA_SECONDS = 3650 * DAY      # a longer estimate says nothing

# Plain-English phase of a task (the words of the report)
WRITING, TESTING, REVIEWING, MERGING = 'writing code', 'running tests', 'being reviewed', 'merging'
WAITING_YOU, BLOCKED, NOT_STARTED, DONE = 'waiting for your answer', 'blocked', 'not started', 'done'
WAITING_AI, WAITING_TASKS, UNKNOWN = 'waiting for the AI service', 'waiting for other tasks', 'unknown'
WAITING_TURN = 'waiting for its turn'       # another task, a free slot, more budget: never an AI service (F16)
STEP_PHASE = {'develop': WRITING, 'publish': TESTING, 'review': REVIEWING, 'integrate': MERGING}
STATUS_PHASE = {'DEVELOPING': WRITING, 'FIXING': WRITING, 'VALIDATING': TESTING, 'REVIEWING': REVIEWING,
                'INTEGRATING': MERGING, 'BLOCKED_TECHNICAL': BLOCKED, 'SUSPENDED': BLOCKED,
                'BLOCKED_DEPENDENCY': WAITING_TASKS, 'WAITING_SERVICE': WAITING_AI, 'WAITING_BUDGET': WAITING_TURN}
ACTIVE = (WRITING, TESTING, REVIEWING, MERGING)
# Order of the lines of the tasks (F16); inside each group, the order in which the engine picks them.
GROUPS = ('active', 'waiting', 'not started', 'done')
# Level of each phase, for colours (same names as the activity log)
PHASE_LEVEL = {DONE: 'OK', WAITING_YOU: 'QUESTION', BLOCKED: 'ERROR', UNKNOWN: 'ERROR', WAITING_AI: 'WARN',
               WRITING: 'INFO', TESTING: 'INFO', REVIEWING: 'INFO', MERGING: 'INFO', WAITING_TASKS: 'INFO',
               WAITING_TURN: 'INFO', NOT_STARTED: 'INFO'}

VERDICT_TEXT = {'APPROVED': 'approved', 'CHANGES_REQUIRED': 'changes requested',
                'VERIFICATION_PENDING': 'approved, final checks pending', 'STOP': 'asked to stop the work'}
STAGE_TEXT = {'start': 'permission to start the work on this task',
              'integrate': 'permission to put the finished work into the project'}
ENGINE_REASON = {
    'RUNNING': 'working', 'IDLE': 'no work to do right now', 'WAITING_QUOTA': 'waiting for the AI subscription limit to reset',
    'WAITING_HUMAN': 'waiting for your answer', 'WAITING_TASKS': 'waiting for tasks', 'WAITING_BUDGET': 'waiting for more budget',
    'DEGRADED': 'some AI services are unavailable', 'SAFE_MODE': 'paused for safety, see the questions',
    'PAUSED': 'work is paused', 'STOPPED': 'stopped'}
SERVICE_TEXT = {'WAITING_QUOTA': 'subscription limit reached', 'WAITING_RATE_LIMIT': 'too many requests, short pause',
                'TEMPORARILY_UNAVAILABLE': 'temporarily unavailable', 'REQUIRES_HUMAN': 'needs your attention',
                'DISABLED': 'turned off'}
# Events that close a step of a task (for the time worked)
STEP_END_EVENTS = {'develop_done', 'develop_timeout', 'no_change', 'validation_ok', 'validation_failed', 'gate',
                   'integrated', 'step_error', 'agent_error', 'protocol_error', 'interrupted', 'blocked',
                   'quarantine', 'service_wait', 'published', 'refresh', 'process_registry_error', 'regate',
                   'validation_diagnosed', 'second_review_skipped', 'audit_done', 'audit_failed'}
# Written when a new engine process takes over: steps still open belong to a process that died
ENGINE_START_EVENTS = {'stale_lock', 'start'}


# --- small tolerant readers ---------------------------------------------------------------------

class _Reader:
    """Reads the instance files and notes what is missing or unreadable."""

    def __init__(self, root):
        self.root = Path(root)
        self.problems = []
        self.damaged_log = False

    def json(self, rel, default, what, required=False):
        path = self.root / rel
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig'))
        except FileNotFoundError:
            if required:
                self.problems.append(f'{what} could not be found.')
            return default
        except (OSError, ValueError, UnicodeError, RecursionError):
            self.problems.append(f'{what} could not be read (the file is damaged or incomplete).')
            return default
        if not isinstance(data, type(default)):
            self.problems.append(f'{what} could not be read (unexpected content).')
            return default
        return data

    def settings(self, data):
        """The project settings without the parts that cannot be used, each one reported (V4RC17-X20)."""
        out = dict(data)
        for key in ('governance', 'project'):
            if not isinstance(out.get(key) or {}, dict):
                self.damaged_setting(key)
                del out[key]
        roles = (out.get('governance') or {}).get('operator_roles')
        if roles is not None and not (isinstance(roles, list) and all(isinstance(r, str) for r in roles)):
            self.damaged_setting('governance.operator_roles')
        level = out.get('autonomy')
        if level is not None and level not in AUTONOMY_LEVELS:
            self.damaged_setting('autonomy')
            del out['autonomy']
        return out

    def damaged_setting(self, name):
        self.problems.append(f'The setting "{name}" in project.json could not be read (unexpected content).')

    def log_files(self):
        d = self.root / 'logs'
        try:
            files = sorted((d / 'archive').glob('events-*.jsonl'))
        except OSError:
            files = []
        return files + [d / 'events.jsonl']

    def first_event(self):
        """When the oldest record of the log was written (epoch), or None. Only the first lines are read."""
        for f in self.log_files():
            try:
                with open(f, encoding='utf-8', errors='replace') as fh:
                    for line in fh:
                        try:
                            r = json.loads(line)
                        except (ValueError, RecursionError):
                            continue
                        when = _epoch(r.get('ts')) if isinstance(r, dict) else None
                        if when is not None:
                            return when
            except OSError:
                continue
        return None

    def stops(self, now, alive, beat, started):
        """Times without a running engine, for the estimate: [(from, to)]. The log is read backwards, only as far as
        the estimate looks, so that a refreshing view stays quick."""
        rows, found = [], []
        for f in reversed(self.log_files()):
            part = []
            try:
                with open(f, encoding='utf-8', errors='replace') as fh:
                    for line in fh:
                        try:
                            r = json.loads(line)
                        except (ValueError, RecursionError):
                            continue        # a damaged line is reported by the readers of the whole log
                        if isinstance(r, dict) and _epoch(r.get('ts')) is not None:
                            part.append(r)
            except OSError:
                continue
            rows = part + rows
            found = _stops(rows, now, alive, beat, started)
            if rows and _running_age(_epoch(rows[0]['ts']), now, found) >= DAY:
                break
        return found

    def events(self):
        """Event records of the log (archives first), skipping damaged lines."""
        out, damaged = [], False
        for f in self.log_files():
            try:
                with open(f, encoding='utf-8', errors='replace') as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            r = json.loads(line)
                        except (ValueError, RecursionError):
                            damaged = True
                            continue
                        if isinstance(r, dict):
                            out.append(r)
                        else:
                            damaged = True
            except FileNotFoundError:
                continue
            except OSError:
                damaged = True
        if damaged:
            self.damaged_log = True
            self.problems.append('Part of the activity history could not be read, so some times may be missing.')
        return out


def _list(value):
    """The value if it is a list, else an empty list (damaged state)."""
    return value if isinstance(value, list) else []


def _word(value):
    """The value if it is a text, else None (damaged state: a list cannot be looked up in a table)."""
    return value if isinstance(value, str) else None


def _now(clock):
    value = clock.now() if hasattr(clock, 'now') else clock()
    return float(value)


def local_time(value, tz=None):
    """'2026-12-21 15:04 +01:00' in the zone ``tz`` (None: the computer's zone), or None."""
    epoch = _epoch(value)
    if epoch is None:
        return None
    try:
        t = dt.datetime.fromtimestamp(epoch, dt.timezone.utc).astimezone(tz)
    except (OverflowError, OSError, ValueError):
        return None
    return t.strftime('%Y-%m-%d %H:%M ') + t.isoformat()[-6:]


def duration_text(seconds):
    if seconds is None:
        return None
    minutes = int(round(max(0.0, seconds) / 60))
    if minutes < 1:
        return 'less than a minute'
    hours, minutes = divmod(minutes, 60)
    if not hours:
        return f'{minutes} min'
    return f'{hours} h {minutes:02d} min'


# What the common filter does not know: private keys, a login without the name of its header, a signed address,
# an address whose password contains "/", a value between two tags.
_MORE_SECRETS = (
    (re.compile(r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)', re.DOTALL), '***'),
    (re.compile(r'(?i)\b(basic\s+)(?=[A-Za-z0-9+/_-]*[0-9=])[A-Za-z0-9+/_-]{8,}={0,2}'), r'\1***'),
    (re.compile(r'(?i)([?&][\w.-]*(?:sig|signature)=)[^\s&#"\'<>]+'), r'\1***'),
    (re.compile(r'(?i)\b([a-z][a-z0-9+.-]*://)[^\s:/@]*:[^\s@]+@'), r'\1***@'),
    (re.compile(r'(?i)(<([\w.:-]*(?:token|secret|passw|api_?key|credential)[\w.:-]*)(?:\s[^<>]*)?>)[^<]+(?=</\2>)'),
     r'\1***'),
)
_CONTROL_SEQUENCES = re.compile(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]')


class _Cleaner:
    """Removes secrets, control characters and the home folder from texts. Every text of the project goes through
    it before it enters the model, so no rendering can show what it hides (V4RC17-X18, X19)."""

    def __init__(self, home):
        names = {str(home)} if home else set()
        try:
            names |= {str(Path(home).resolve())} if home else set()
        except (OSError, RuntimeError):
            pass
        homes = set()
        for text in (n.rstrip('/\\') for n in names):
            if len(text) > 1:
                homes |= {text, text.replace('\\', '/'), text.replace('/', '\\'), text.replace('\\', '\\\\')}
        self.homes = sorted(homes, key=len, reverse=True)

    def __call__(self, value, limit=TEXT_LIMIT, one_line=False):
        if value is None:
            return None
        # Control characters first: one inside a name would hide a secret from the filter. Those without a width
        # disappear, the others leave a space.
        text = _CONTROL_SEQUENCES.sub('', str(value))
        text = ''.join(c if c.isprintable() or c in '\n\t' else '' if unicodedata.category(c) == 'Cf' else ' '
                       for c in text)
        text = hide_secrets(text, None)
        for pattern, shown in _MORE_SECRETS:
            text = pattern.sub(shown, text)
        for h in self.homes:
            text = re.sub(re.escape(h) + r'(?![\w-])', '~', text, flags=re.IGNORECASE if os.name == 'nt' else 0)
        if one_line:
            text = ' '.join(text.split())
        else:
            text = '\n'.join(line.rstrip() for line in text.strip().splitlines())
        if limit and len(text) > limit:
            text = text[:limit - 3].rstrip() + '...'
        return text


# --- model --------------------------------------------------------------------------------------

def default_changed_files(repo_dir, base, head, timeout=15):
    """Files changed between ``base`` and ``head`` in the task folder (read-only ``git diff``), or None."""
    if not (isinstance(base, str) and isinstance(head, str) and re.fullmatch(r'[0-9a-fA-F]{7,64}', base)
            and re.fullmatch(r'[0-9a-fA-F]{7,64}', head)) or not (Path(repo_dir) / '.git').exists():
        return None
    flags = 0x08000000 if os.name == 'nt' else 0   # CREATE_NO_WINDOW: no console flashing on Windows
    try:
        res = subprocess.run(['git', '-C', str(repo_dir), 'diff', '--name-only', '-z', base, head],
                             capture_output=True, timeout=timeout, creationflags=flags,
                             stdin=subprocess.DEVNULL, env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'})
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if res.returncode != 0:
        return None
    return sorted(p for p in res.stdout.decode('utf-8', 'replace').split('\0') if p)


def _safe(tid):
    return ''.join(c if c.isalnum() or c in '-_.' else '_' for c in str(tid))


def _beat(heartbeat):
    """Epoch of the last heartbeat of the engine, or None."""
    beat = _epoch(heartbeat.get('epoch'))
    return beat if beat is not None else _epoch(heartbeat.get('utc'))


def _engine(reader, svc, heartbeat, now, engine_state):
    state = None
    if engine_state is not None:
        try:
            state = engine_state(reader.root)
        except Exception:
            state = None
    if state not in ('running', 'starting', 'stopped'):
        beat = _beat(heartbeat)
        fresh = beat is not None and -60 <= now - beat <= HEARTBEAT_FRESH_SECONDS
        state = 'running' if fresh and svc.get('status') != 'STOPPED' else 'stopped'
    status = svc.get('status') if isinstance(svc.get('status'), str) else None
    if state == 'stopped':
        return {'state': 'stopped', 'text': 'Stopped', 'reason': 'not running (start it with: ork start)', 'level': 'WARN'}
    if state == 'starting':
        return {'state': 'starting', 'text': 'Starting', 'reason': 'the engine is starting', 'level': 'WARN'}
    if svc.get('safe_mode'):
        return {'state': 'paused', 'text': 'Paused', 'reason': ENGINE_REASON['SAFE_MODE'], 'level': 'ERROR'}
    if svc.get('paused') or status == 'PAUSED':
        return {'state': 'paused', 'text': 'Paused', 'reason': 'work is paused (continue with: ork resume)', 'level': 'WARN'}
    reason = ENGINE_REASON.get(status, 'working')
    level = 'QUESTION' if status == 'WAITING_HUMAN' else 'WARN' if status in (
        'WAITING_QUOTA', 'WAITING_BUDGET', 'DEGRADED') else 'OK'
    return {'state': 'running', 'text': 'Running', 'reason': reason, 'level': level}


def _approvals(plan_tasks, states, recorded, project, rev):
    """(pending approvals, tasks whose approvals cannot be read), with the rules of the engine and the menu (V06)."""
    level, role = project.get('autonomy'), autonomy_role(project)
    pending, damaged = [], []
    for task in plan_tasks:
        tid = task.get('id')
        state = states.get(tid) if isinstance(states.get(tid), dict) else {}
        if state.get('status') == 'DONE':
            continue
        try:
            wanted = task_approvals(task, level, role, state)
        except (AttributeError, TypeError, ValueError):
            damaged.append(tid)
            continue
        for ap in wanted:
            if not isinstance(ap, dict) or not ap.get('id'):
                continue
            stage = _word(ap.get('stage', 'start')) or 'start'
            key = json.dumps([rev, tid, ap['id'], stage], separators=(',', ':'))
            if key in recorded:
                continue
            if stage != 'integrate' or state.get('step') == 'integrate':
                pending.append({'id': str(ap['id']), 'task': tid, 'title': str(task.get('title') or ''), 'stage': stage})
    return pending, damaged


def _work_times(events, now, running, alive, heartbeat):
    """(first start, seconds worked, tasks whose time is only a minimum) from the step events of the log.

    Time in which the engine was not running is never counted. A step cut short by a crash or a power-off
    has no closing event: it counts up to the last sign of life of the engine process that ran it (its last
    event, or the heartbeat if no later process has replaced it). ``alive``: the engine is running now.
    """
    first, worked, open_, partial = {}, {}, {}, set()
    beat = _beat(heartbeat)

    def close(tid, end):
        step = open_.pop(tid)
        worked[tid] = worked.get(tid, 0.0) + max(0.0, end - step['start'])

    def close_ended(tid, end):
        """The step ended without an event of its own: at the service failure seen meanwhile, if any."""
        failure = open_[tid]['failure']
        close(tid, end if failure is None else failure)

    def close_dead(tid, limit):
        """The engine process died during the step, some time before ``limit``."""
        step = open_[tid]
        if step['failure'] is not None:
            close_ended(tid, limit)
        elif beat is not None and step['start'] <= beat <= limit:
            close(tid, max(step['last'], beat))
        else:
            partial.add(tid)
            close(tid, min(step['last'], limit))

    for r in events:
        tid, ev, ts, pid = r.get('task'), _word(r.get('event')), _epoch(r.get('ts')), r.get('pid')
        if ts is None:
            continue
        if ev in ENGINE_START_EVENTS:
            for t in list(open_):
                close_dead(t, ts)
            continue
        if ev == 'stopped':          # orderly stop: the engine waits for its steps before writing this
            for t in list(open_):
                close_ended(t, ts)
            continue
        if ev == 'recovered' and isinstance(tid, str) and tid in open_:   # written after the downtime
            close_dead(tid, ts)
        for step in open_.values():
            if step['pid'] == pid:   # only the process that runs the step proves that it was alive
                step['last'] = max(step['last'], ts)
                if ev == 'service_requires_human' and step['failure'] is None:
                    step['failure'] = ts
        if not isinstance(tid, str):
            continue
        if ev in ('step_start', 'selected', 'develop_start') and tid not in first:
            first[tid] = ts
        if ev == 'step_start':
            if tid in open_:
                if open_[tid]['pid'] == pid:
                    close_ended(tid, ts)
                else:                # the start of the new process is missing from the log
                    close_dead(tid, ts)
            open_[tid] = {'start': ts, 'last': ts, 'pid': pid, 'failure': None}
        elif ev in STEP_END_EVENTS and tid in open_:
            close(tid, ts)
    for tid in list(open_):
        if tid in running and alive:             # still working on this step: count until now
            close(tid, now)
        elif tid in running:                     # the engine died during this step
            close_dead(tid, now)
        elif open_[tid]['failure'] is not None:
            close_ended(tid, now)
        else:                                    # ended, but when is not known
            partial.add(tid)
            close(tid, open_[tid]['last'])
    return first, worked, partial


def _time_worked(seconds, partial):
    """Words for the time worked; a time that is only a minimum says so (None if nothing is known)."""
    if seconds is None or (partial and seconds < 60):
        return None
    return ('at least ' if partial else '') + duration_text(seconds)


# First line of a gate report: written by pipeline.py today, and before 4.0 ("# Gate automatico (agent)").
REVIEW_HEADER = re.compile(r'\s*#+\s*(automatic (second )?review|review after the merge|gate)\b', re.IGNORECASE)


def _review_summary(text, clean):
    """Short summary of a gate report: the reviewer's own text, without the header written by the engine."""
    if not isinstance(text, str) or not text.strip():
        return None
    lines = text.strip().splitlines()
    i = 0
    if lines and REVIEW_HEADER.match(lines[0]):
        i = 1
        while i < len(lines) and not lines[i].strip():
            i += 1
        while i < len(lines) and lines[i].lstrip().startswith('- '):
            i += 1
    body = [ln for ln in lines[i:]]
    for n, ln in enumerate(body):   # a section called summary / sintesi wins
        if re.match(r'\s*#*\s*\**\s*(summary|sintesi|riepilogo)\b', ln, re.IGNORECASE):
            rest = re.sub(r'^\s*#*\s*\**\s*(summary|sintesi|riepilogo)\s*\**\s*:?\s*\**', '', ln, flags=re.IGNORECASE)
            tail = [rest] if rest.strip() else []
            for nxt in body[n + 1:]:
                if not nxt.strip() and tail:
                    break
                if nxt.lstrip().startswith('#') and tail:
                    break
                tail.append(nxt)
            if ' '.join(tail).strip():
                return clean(' '.join(t.strip().lstrip('#').strip() for t in tail), one_line=True)
    paras, cur = [], []
    for ln in body:
        if ln.strip():
            cur.append(ln.strip().lstrip('#').strip())
        elif cur:
            paras.append(' '.join(cur))
            cur = []
    if cur:
        paras.append(' '.join(cur))
    paras = [p for p in paras if p]
    return clean(paras[0], one_line=True) if paras else None


def _gate_text(reader, state):
    """Text of the last gate report: the copy in the task state, else the report file inside the instance."""
    text = state.get('report')
    if isinstance(text, str) and text.strip():
        return text
    gate = state.get('gate_file')
    if isinstance(gate, str) and gate:
        path = Path(gate)
        try:
            inside = path.resolve().is_relative_to(reader.root.resolve())
        except (OSError, ValueError):
            inside = False
        if inside:
            try:
                return path.read_text(encoding='utf-8', errors='replace')
            except OSError:
                return None
    return None


def _checks(state, clean):
    items = []
    for v in _list(state.get('validation')):
        if not isinstance(v, dict):
            continue
        name = clean(v.get('name') or v.get('command') or 'check', 120, one_line=True)
        code = v.get('exit')
        ok = code == 0 if isinstance(code, int) and not isinstance(code, bool) else None
        items.append({'name': name, 'passed': ok})
    if not items:
        return {'result': None, 'text': 'not run yet', 'items': []}
    if any(i['passed'] is False for i in items):
        return {'result': 'failed', 'text': 'some checks failed', 'items': items}
    if state.get('validation_ok') or all(i['passed'] for i in items):
        return {'result': 'passed', 'text': 'all checks passed', 'items': items}
    return {'result': None, 'text': 'result not known', 'items': items}


def _phase(state, open_questions, pending_stages, deps_done):
    status = _word(state.get('status'))
    if status == 'DONE':
        return DONE
    if open_questions or pending_stages or status == 'BLOCKED_HUMAN':
        return WAITING_YOU if (open_questions or pending_stages) else BLOCKED
    if status in STATUS_PHASE:
        return STATUS_PHASE[status]
    job = state.get('job')
    if isinstance(job, dict) and _word(job.get('step')) in STEP_PHASE:
        return STEP_PHASE[job['step']]
    if not state or not state.get('started'):
        return NOT_STARTED if deps_done else WAITING_TASKS
    return STEP_PHASE.get(_word(state.get('step')), NOT_STARTED)


# What the engine says of an assistant that cannot start a step (``Service._agent_hold`` and ``quota_hold``).
_AI_HOLD = re.compile(r'waits: (\S+) ((?:has reached|is close to|is not available|needs your attention).*)', re.DOTALL)
_AI_STATUS = {'WAITING_QUOTA': 'has reached its usage limit',
              'REQUIRES_HUMAN': 'needs your attention, see the open questions'}


def _engine_waits(svc):
    """{task: 'waits ...'}: what the scheduler decided at its last turn, the reasons of ``orkx status``."""
    out = {}
    for line in _list(svc.get('waiting_tasks')):
        tid, found, why = line.partition(' waits') if isinstance(line, str) else ('', '', '')
        if found:
            out[tid] = 'waits' + why
    return out


def _wait_text(message):
    """'waits for F02: both change a.py' -> 'waits for F02 (both change a.py)'; '(limit: 2)' -> '(2 in use)'."""
    text = re.sub(r'\(limit: (\d+)\)$', r'(\1 in use)', message)
    parts = [re.fullmatch(r'for ([^:]+): (.+)', x, re.DOTALL) for x in text.removeprefix('waits ').split('; and ')]
    return 'waits for ' + ' and '.join(f'{m[1]} ({m[2]})' for m in parts) if all(parts) else text


def _limited(service, now):
    """This service cannot be used now. As for the engine (``Services.usable``), a wait whose time has passed is over."""
    if not isinstance(service, dict) or service.get('status') in (None, 'AVAILABLE'):
        return False
    until = _epoch(service.get('next_attempt'))
    return not (service['status'] in SERVICE_WAITS and until is not None and until <= now)


def _left(until, now):
    return f'{duration_text(until - now)} left' if until is not None and until > now else None


def _quota_holds(svc, now):
    """{agent: time} for the limits of the project that keep an assistant from starting (V15)."""
    quota = svc.get('quota') if isinstance(svc.get('quota'), dict) else {}
    roles = quota.get('roles') if isinstance(quota.get('roles'), dict) else {}
    out = {}
    for r in roles.values():
        until = _epoch(r.get('until')) if isinstance(r, dict) else None
        if until is not None and until > now and r.get('action') in (HOLD, WAIT) and isinstance(r.get('agent'), str):
            out[r['agent']] = until
    return out


def _wait(phase, s, message, services, svc, now):
    """(phase, words) of a task without a running step; words None: those of the phase. ``message``: the reason given
    by the engine, if it is running and holds the task."""
    delay = s.get('development_wait') if isinstance(s.get('development_wait'), dict) else {}
    delays = {delay['agent']: _epoch(delay.get('next_attempt'))} if isinstance(delay.get('agent'), str) else {}
    holds = _quota_holds(svc, now)

    def assistant(agent, why):
        service = services.get(agent)
        until = _epoch(service.get('next_attempt')) if _limited(service, now) else holds.get(agent) or delays.get(agent)
        left = _left(until, now)
        return WAITING_AI, f'{WAITING_AI}: {agent} {why}' + (f' ({left})' if left else '')
    if message:
        ai = _AI_HOLD.fullmatch(message)
        if not ai:
            return WAITING_TURN, _wait_text(message)
        # The time of the next attempt is in UTC there: the time left says the same to every reader.
        return assistant(ai[1], re.sub(r'; next attempt at \S+$', '', ai[2]))
    reason = _word(s.get('waiting_reason')) or ''
    if phase == WAITING_TURN:
        return phase, 'waits for more budget' + (f' ({reason})' if reason else '')
    if phase != WAITING_AI:
        return phase, None
    # Without a decision of the engine (stopped, paused) the saved reason counts only while it is still true.
    for sid, service in services.items():
        if _limited(service, now) and (reason.startswith((f'{sid} ', f'{sid}:'))
                                       or s.get('id') in _list(service.get('tasks'))):
            if sid.startswith('network:'):
                return WAITING_TURN, f'waits: the repository {sid[8:]} cannot be reached'
            return assistant(sid, _AI_STATUS.get(_word(service.get('status')), 'is not available'))
    for agents, why in ((holds, 'has reached the usage limit set for this project'),
                        (delays, 'is close to its usage limit')):
        for agent, until in agents.items():
            if until is not None and until > now and reason.startswith((f'{agent} ', f'{agent}:')):
                return assistant(agent, why)
    return (WAITING_TURN, 'ready to continue') if s.get('started') else (NOT_STARTED, None)


def _group(phase, started):
    if phase == DONE:
        return 'done'
    if phase in ACTIVE:
        return 'active'
    return 'not started' if phase == NOT_STARTED or (phase == WAITING_TASKS and not started) else 'waiting'


GROUP_PHASE = {'building': 'combining the changes', 'testing': 'testing the combined version',
               'entering': 'entering the project'}


def _merge_group(s):
    """'merging in group 3 with A02, A03 (testing the combined version)', None for a merge without a group (B01)."""
    group = s.get('batch') if isinstance(s.get('batch'), dict) else {}
    if not isinstance(s.get('job'), dict) or not isinstance(group.get('n'), int):
        return None
    others = [x for x in _list(group.get('tasks')) if isinstance(x, str) and x != s.get('id')]
    doing = GROUP_PHASE.get(_word(group.get('phase')))
    return f"{MERGING} in group {group['n']}" + (f" with {', '.join(others)}" if others else '') + (f' ({doing})' if doing else '')


def _state_words(phase, words, s, missing, working, fix_rounds, now, tz):
    """The state of a task as one reads it without colours (F16)."""
    if words:
        return words
    if phase == MERGING and working and _merge_group(s):
        return _merge_group(s)
    if phase == DONE:
        at, today = local_time(s.get('done_at'), tz), local_time(now, tz)
        return f'{DONE} {at[11:16] if today and at[:10] == today[:10] else at[:16]}' if at else DONE
    if phase == WAITING_TASKS and missing:
        names = ', '.join(missing)
        return f'waits for {names} (to be done first)' if s.get('started') else f'{NOT_STARTED} (needs {names} first)'
    if phase in ACTIVE:
        return (phase + (f' (correction round {fix_rounds})' if fix_rounds else '')
                + ('' if working else ', once the work continues'))
    return phase


def _verdict(value, clean):
    return VERDICT_TEXT.get(value) or clean(value, 80, one_line=True).replace('_', ' ').lower()


def _other_reviews(reader, state, clean, tz):
    """The second review and those after the merge (V36), in order. ``note``: what one line of the task must tell."""
    out, rec = [], state.get('second_review')
    if isinstance(rec, dict) and isinstance(state.get('verdict'), str):
        who = clean(rec.get('agent') or '-', 80, one_line=True)
        one = {'title': 'Second review', 'summary': None, 'note': None, 'level': 'INFO'}
        if rec.get('state') == 'done' and isinstance(rec.get('verdict'), str):
            out.append({**one, 'text': f"{_verdict(rec['verdict'], clean)} ({who})", 'summary': _review_summary(rec.get('report'), clean)})
        elif rec.get('state') == 'skipped':
            out.append({**one, 'text': f"skipped, {clean(rec.get('reason') or 'reason not known', 200, one_line=True)}: the first review "
                                       'decided alone', 'note': 'second review skipped', 'level': 'WARN'})
        elif rec.get('state') == 'pending':
            out.append({**one, 'text': f'still to do ({who})', 'note': 'second review to do'})
    audits = [x for x in _list(state.get('audits')) if isinstance(x, dict)]
    for x in audits:
        who, when = clean(x.get('agent') or '-', 80, one_line=True), local_time(x.get('at'), tz) or '-'
        one = {'title': 'Later review', 'summary': None, 'note': None, 'level': 'INFO'}
        if isinstance(x.get('verdict'), str):
            good, last = x['verdict'] == 'APPROVED', x is audits[-1]
            out.append({**one, 'text': f"{_verdict(x['verdict'], clean)} ({who}, {when}); the merge was not changed",
                        'summary': _review_summary(_gate_text(reader, {'gate_file': x.get('file')}), clean),
                        'note': None if good or not last else 'a later review did not approve it', 'level': 'INFO' if good else 'WARN'})
        else:
            out.append({**one, 'text': f"it could not be done ({who}, {when}): {clean(x.get('error') or '-', 300, one_line=True)}",
                        'level': 'WARN'})
    req = state.get('audit_request')
    if isinstance(req, dict):
        out.append({'title': 'Later review', 'text': f"asked to {clean(req.get('agent') or '-', 80, one_line=True)}, "
                    + clean(req.get('waiting') or 'still to do', 300, one_line=True), 'summary': None,
                    'note': 'a later review is to be done', 'level': 'INFO'})
    return out


def _review_lines(task, escape):
    """'Title: verdict — summary' for each review of a task, the first one first: [(text, level)]."""
    first = [{'title': 'Review', 'text': task['review'].get('first') or task['review']['verdict'],
              'summary': task['review']['summary'], 'level': 'INFO'}] if task['review'] else []
    return [(f"{x['title']}: {escape(x['text'])}" + (f" — {escape(x['summary'])}" if x['summary'] else ''), x['level'])
            for x in first + task.get('other_reviews', [])]


def _priority_key(plan, task):
    """Order in which the engine picks tasks: the priorities declared by the plan, then the task ID.
    Without a usable list, the number in the priority (P1 before P2)."""
    declared = plan.get('priorities')
    if isinstance(declared, list) and any(isinstance(p, str) for p in declared):
        return priority_rank(plan, task), task['id']
    m = re.search(r'[0-9]+', str(task.get('priority') or ''))
    return int(m.group()) if m and len(m.group()) <= PRIORITY_DIGITS else 99, task['id']


PRIORITY_DIGITS = 9     # a longer number is damaged, and Python may refuse to convert it (V4RC17-X20)


def _damaged_fields(task):
    """Names of the fields of a planned task that decide its order and cannot be read."""
    out = []
    priority = task.get('priority')
    if not (priority is None or type(priority) in (str, int)) or re.search(
            r'[0-9]{%d}' % (PRIORITY_DIGITS + 1), str(priority)):
        out.append('priority')
    needs = task.get('depends_on')
    if needs is not None and not (isinstance(needs, list) and all(isinstance(d, str) for d in needs)):
        out.append('depends_on')
    return out


# --- bar and estimate (V13) ---------------------------------------------------------------------

WEEKDAYS = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')
NO_ETA = 'ETA: not enough data yet'


def percent_done(done, total):
    """Whole percentage, halves up; 100 only when everything is done."""
    if not total:
        return 0
    return 100 if done >= total else min(99, (200 * done + total) // (2 * total))


def progress_bar(done, total, width=BAR_WIDTH):
    """'[####....]  58%  23/40 tasks'. Only ASCII, for every console. Any finished task is seen, and the bar is
    full only at the end."""
    percent = percent_done(done, total)
    full = width if total and done >= total else min(width - 1, max(-(-width * percent // 100), 1 if done else 0))
    return f"[{'#' * full}{'.' * (width - full)}]  {percent}%  {done}/{total} tasks"


QUIET_AFTER_WAIT = {'service_wait', 'status', 'notify'}    # what the engine writes when it begins to wait for a service
LATE_SECONDS = 600        # an engine that is alive tries a service again within seconds of the time it gave


def _stops(events, now, alive, beat, started):
    """[(from, to)] in which the project was not running, from the log of the engine (F16).

    After an orderly stop: from ``stopped`` to the next start. After a crash or a power-off: from the last sign of life
    of that process (its last event or, if nothing started since, the heartbeat ``beat``). A computer asleep leaves no
    event: it is recognised when a wait for a service, with no step running, ended much later than the time given for
    it. ``alive``: the engine runs now, since ``started``."""
    out, steps = [], set()
    last = down = pid = wait = None

    def closed(end):
        if down is not None and end > down:
            out.append((down, end))
    for r in events:
        ts, ev, who, tid = _epoch(r.get('ts')), _word(r.get('event')), r.get('pid'), _word(r.get('task'))
        if ts is None or ts > now:
            continue
        if ev in ENGINE_START_EVENTS:
            down = last if down is None else down
            if ev == 'start':
                closed(ts)
                down = None
            last, pid, wait = ts, who, None
            steps.clear()
            continue
        if ev != 'step_start' and (down is not None or (pid is not None and who != pid)):
            continue                        # written by a command, not by the engine
        if down is not None:                # the start is missing from the log
            closed(ts)
            down = None
        if ev == 'step_start':
            pid = who
        if wait is not None and not steps and ts > wait + LATE_SECONDS:
            out.append((wait, ts))
            wait = None
        if ev == 'service_wait':
            data = r.get('data') if isinstance(r.get('data'), dict) else {}
            until = _epoch(data.get('next_attempt'))
            wait = None if until is None else max(until, wait or until)
        elif ev not in QUIET_AFTER_WAIT:
            wait = None
        if ev == 'step_start':
            steps.add(tid)
        elif ev in STEP_END_EVENTS:
            steps.discard(tid)
        last = ts
        if ev == 'stopped':
            down, wait = ts, None
            steps.clear()
    if alive:
        if started is not None and started <= now:
            closed(started)                 # the start is missing from the log
    else:
        signs = [t for t in (last, beat) if t is not None and t <= now]
        if down is None and signs:
            down = max(signs)
        closed(now)
    return out


def _running_age(t, now, stops):
    """Seconds between ``t`` and now in which the project was running."""
    return now - t - sum(max(0.0, min(end, now) - max(begin, t)) for begin, end in stops)


def eta_seconds(done_times, remaining, now, start=None, paused_until=None, stops=()):
    """Seconds until the end of the plan, or None if there is nothing to estimate them from.

    The pace is the real one: tasks finished in the last 24 hours of running time, or since ``start`` if the work began
    later. The time in ``stops`` ([(from, to)], the project was not running) is left out, so a night with the engine off
    changes nothing (F16). The pauses for a subscription limit stay in and slow the pace down, as the next ones will do.
    ``paused_until``: the work waits for a limit now; it starts again only then."""
    ages = [_running_age(t, now, stops) for t in done_times if t <= now]
    span = DAY
    if start is not None:
        span = min(span, _running_age(start, now, stops))
    elif not any(age >= DAY for age in ages):
        return None                     # the work is recent, and when it began is not known
    recent = sum(age <= span for age in ages)
    if not recent or span < 60:
        return None
    seconds = remaining * span / recent + max(0.0, (paused_until or now) - now)
    return seconds if seconds <= MAX_ETA_SECONDS else None


def about(seconds):
    """'~24 hours': one unit, because an estimate is not more exact than that."""
    minutes = max(5, 5 * math.floor(seconds / 300 + 0.5))
    if minutes < 90:
        return f'~{minutes} minutes'
    hours = math.floor(seconds / 3600 + 0.5)
    if hours < 48:
        return f'~{hours} hours'
    return f'~{math.floor(seconds / DAY + 0.5)} days'


def eta_text(seconds, now, tz=None, date_format='%d/%m/%Y', working=True):
    """The line under the bar. ``working`` False: nothing goes on now, so no date is promised."""
    if seconds is None:
        return NO_ETA
    if not working:
        return f'ETA {about(seconds)} once the work continues'
    end = 300 * math.ceil((now + seconds) / 300)
    try:
        t = dt.datetime.fromtimestamp(end, dt.timezone.utc).astimezone(tz)
    except (OverflowError, OSError, ValueError):
        return NO_ETA
    return f'ETA {about(seconds)} remaining ({WEEKDAYS[t.weekday()]} {t.strftime(date_format)} {t:%H:%M})'


def collect(instance, clock, tz=None, *, engine_state=None, changed_files=default_changed_files, home=None,
            summary=False, date_format='%d/%m/%Y', settings=None, times=True):
    """Model of the progress report of one instance.

    ``clock``: object with ``now()`` (or a function) giving epoch seconds; ``tz``: zone of the shown times
    (None = the computer's zone). ``engine_state(instance)`` may say 'running', 'starting' or 'stopped'
    (the commands use the process locks); without it a recent heartbeat means running.
    ``changed_files(repo_dir, base, head)`` lists the files changed by a task (None = not known).
    ``home``: folder shown as ``~`` (default: the user's home).
    ``summary``: add the bar, the estimate of the end (dates written with ``date_format``) and a few lines for the
    top of the report. ``settings(instance, data)``: the project settings in use now (a session can change them, V10).
    ``times`` False: leave out the time worked and critical path, which need the whole log (for a refreshing view).
    """
    root = Path(instance)
    now = _now(clock)
    if home is None:
        try:
            home = Path.home()
        except (RuntimeError, KeyError, OSError):
            home = None
    clean = _Cleaner(home)

    def stage_text(stage):
        return STAGE_TEXT.get(stage) or f'approval for the step "{clean(stage, 60, one_line=True)}"'
    r = _Reader(root)
    if not root.is_dir():
        r.problems.append('The project folder could not be found.')
    project = r.settings(r.json('project.json', {}, 'The project settings (project.json)', required=True))
    if settings is not None:
        try:
            project = settings(root, project)
        except Exception:   # the options of the session only refine what is shown
            pass
    svc = r.json('state/service.json', {}, 'The engine status (state/service.json)')
    heartbeat = r.json('state/heartbeat.json', {}, 'The engine heartbeat (state/heartbeat.json)')
    plan = r.json('state/plan/current.json', {}, 'The installed plan (state/plan/current.json)')
    if not plan:
        draft = r.json('plan.json', {}, 'The plan (plan.json)')
        if draft.get('tasks'):
            plan = draft
            r.problems.append('The plan has not been installed by the engine yet; the tasks shown come from plan.json.')
    raw_tasks = plan.get('tasks') if isinstance(plan.get('tasks'), list) else []
    if plan and not isinstance(plan.get('tasks'), list):
        r.problems.append('The plan could not be read (no list of tasks).')
    tasks = [t for t in raw_tasks if isinstance(t, dict) and isinstance(t.get('id'), str)
             and t.get('status', 'approved') == 'approved']
    if len([t for t in raw_tasks if not isinstance(t, dict) or not isinstance(t.get('id'), str)]):
        r.problems.append('Some tasks of the plan could not be read and are not shown.')
    questions_doc = r.json('questions/questions.json', {}, 'The questions (questions/questions.json)')
    questions = [q for q in questions_doc.get('items') or [] if isinstance(q, dict)] \
        if isinstance(questions_doc.get('items'), list) else []
    services = r.json('state/services.json', {}, 'The AI services status (state/services.json)')
    recorded = r.json('state/approvals.json', {}, 'The approvals (state/approvals.json)')

    states, damaged = {}, []
    for t in tasks:
        path = root / 'state' / 'tasks' / f"{_safe(t['id'])}.json"
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig'))
            # The engine always writes the status: without a known one the work may well have begun (V4RC17-X21).
            valid = isinstance(data, dict) and _word(data.get('status')) in TASK_STATES
            states[t['id']] = data if valid else None
            if not valid:
                damaged.append(t['id'])
        except FileNotFoundError:   # never created: the task has not started
            states[t['id']] = {}
        except (OSError, ValueError, UnicodeError, RecursionError):
            states[t['id']] = None
            damaged.append(t['id'])
    if damaged:
        r.problems.append('The progress of task(s) ' + ', '.join(damaged) + ' could not be read.')
    broken = {t['id']: _damaged_fields(t) for t in tasks}
    for name, shown in (('priority', 'The priority'), ('depends_on', 'The list of the earlier tasks needed')):
        ids = [tid for tid, names in broken.items() if name in names]
        if ids:
            r.problems.append(f'{shown} ("{name}") of task(s) ' + ', '.join(ids) + ' could not be read.')

    meta = svc.get('plan') if isinstance(svc.get('plan'), dict) else {}
    rev = meta.get('rev')
    pending, no_approvals = _approvals(tasks, {k: v or {} for k, v in states.items()}, recorded, project, rev)
    if no_approvals:
        r.problems.append('The approvals of task(s) ' + ', '.join(no_approvals) + ' could not be read.')
    open_q = [q for q in questions if q.get('status') == 'open']
    running = {tid for tid, s in states.items() if isinstance(s, dict) and isinstance(s.get('job'), dict)}
    engine = _engine(r, svc, heartbeat, now, engine_state)
    events = r.events() if times else []
    first, worked, partial = _work_times(events, now, running,
                                         engine['state'] in ('running', 'paused'), heartbeat)

    done_ids = {tid for tid, s in states.items() if isinstance(s, dict) and s.get('status') == 'DONE'}
    out_tasks = []
    alive = engine['state'] in ('running', 'paused')
    waits = _engine_waits(svc) if engine['state'] == 'running' else {}      # left by an engine that ended: not true now
    for t in tasks:
        tid = t['id']
        s = states.get(tid)
        known = s is not None
        s = s or {}
        tq = [q for q in questions if q.get('task') == tid]
        t_open = [q for q in tq if q.get('status') == 'open']
        stages = [ap['stage'] for ap in pending if ap['task'] == tid]
        deps = [d for d in _list(t.get('depends_on')) if isinstance(d, str)]
        ready = 'depends_on' not in broken[tid] and all(d in done_ids for d in deps)
        phase = _phase(s, t_open, stages, ready) if known else UNKNOWN
        words, has_job = None, isinstance(s.get('job'), dict)
        if not has_job and phase not in (DONE, WAITING_YOU, BLOCKED, UNKNOWN):
            phase, words = _wait(phase, s, waits.get(tid), services, svc, now)
        verdict = s.get('verdict') if isinstance(s.get('verdict'), str) else None
        gate = _gate_text(r, s) if verdict or s.get('gate_file') else None
        second = s.get('second_review') if isinstance(s.get('second_review'), dict) else {}
        first_verdict = second['first'].get('verdict') if isinstance(second.get('first'), dict) else None   # V36
        first_verdict = first_verdict if isinstance(first_verdict, str) else None
        blocked = s.get('blocked') if isinstance(s.get('blocked'), dict) else {}
        counters = s.get('counters') if isinstance(s.get('counters'), dict) else {}
        fix_rounds = counters.get('fix_rounds')
        fix_rounds = fix_rounds if isinstance(fix_rounds, int) and not isinstance(fix_rounds, bool) else 0
        # A paused engine finishes the steps already begun, and begins no other.
        working = engine['state'] == 'running' or (engine['state'] == 'paused' and has_job)
        files = None
        head = s.get('integrated_sha') or s.get('candidate') or s.get('expected_head')
        if isinstance(s.get('changed_files'), list):
            files = [str(f) for f in s['changed_files']]
        elif changed_files is not None and s.get('started') and s.get('base') and head and head != s.get('base'):
            try:
                files = changed_files(root / 'worktrees' / _safe(tid) / 'repo', s.get('base'), head)
            except Exception:
                files = None
        if files is not None:
            files = [clean(f, 300, one_line=True) for f in files[:MAX_FILES]] + (
                [f'... and {len(files) - MAX_FILES} more'] if len(files) > MAX_FILES else [])
        started = first.get(tid)
        if started is None and s.get('started'):
            hist = [h for h in _list(s.get('history')) if isinstance(h, dict)]
            started = _epoch(hist[0].get('ts')) if hist else None
        merged = s.get('integrated_sha')
        if merged and not (isinstance(merged, str) and re.fullmatch(r'[0-9a-fA-F]{7,64}', merged)):
            r.problems.append(f'The version merged for task {tid} could not be read.')     # never shown (V4RC17-X19)
            merged = None
        out_tasks.append({
            'id': clean(tid, 80, one_line=True),
            'title': clean(t.get('title') or '', 200, one_line=True),
            'objective': clean(t.get('objective') or t.get('description') or '', one_line=True),
            'phase': phase,
            'state': clean(_state_words(phase, words, s, [d for d in deps if d not in done_ids], working, fix_rounds,
                                        now, tz), 300, one_line=True),
            'group': _group(phase, bool(s.get('started'))),
            'level': PHASE_LEVEL.get(phase, 'INFO'),
            'priority': clean(t.get('priority') or '', 20, one_line=True),
            'criteria': [clean(c, 300, one_line=True) for c in _list(t.get('acceptance_criteria')) if str(c).strip()],
            'criteria_met': True if phase == DONE and verdict == 'APPROVED' else None,
            'started': local_time(started, tz),
            'finished': local_time(s.get('done_at'), tz) if phase == DONE else None,
            'time_worked': _time_worked(worked.get(tid), tid in partial),
            'time_partial': tid in partial,
            'fix_rounds': fix_rounds,
            'checks': _checks(s, clean),
            'review': None if not verdict else {
                'verdict': _verdict(verdict, clean),
                'summary': _review_summary(gate, clean),
                **({'first': _verdict(first_verdict, clean)} if first_verdict else {})},
            'other_reviews': _other_reviews(r, s, clean, tz),
            'blocked_reason': ('Its progress could not be read.' if phase == UNKNOWN else
                               clean(blocked.get('reason'), one_line=True) if phase in (BLOCKED, WAITING_YOU) else None),
            'approvals': [stage_text(st) for st in stages],
            'questions': [{'id': clean(q.get('id'), 40, one_line=True),
                           'status': q.get('status') if q.get('status') in ('open', 'answered', 'withdrawn') else 'unknown',
                           'question': clean(q.get('problem'), one_line=True),
                           'answer': clean(q.get('answer') if q.get('status') == 'answered' else q.get('decision'), one_line=True),
                           'answered': local_time(q.get('answered_at'), tz)} for q in tq],
            'files': files,
            'merged': merged[:12] if merged else None,
        })
    if not tasks and not plan:
        r.problems.append('There is no plan yet, so there are no tasks to show.')

    counts = {}
    for t in out_tasks:
        counts[t['phase']] = counts.get(t['phase'], 0) + 1
    total = len(out_tasks)
    done = counts.get(DONE, 0)
    begun = sum(t['phase'] == WAITING_TURN and bool((states[raw['id']] or {}).get('started'))
                for raw, t in zip(tasks, out_tasks))        # held between two steps
    progress = {'total': total, 'done': done, 'percent': percent_done(done, total),
                'in_progress': sum(counts.get(p, 0) for p in ACTIVE) + begun,
                'waiting_for_you': counts.get(WAITING_YOU, 0),
                'blocked': counts.get(BLOCKED, 0) + counts.get(UNKNOWN, 0),
                'not_started': sum(counts.get(p, 0) for p in (NOT_STARTED, WAITING_TASKS, WAITING_AI, WAITING_TURN)) - begun,
                'revision': rev if isinstance(rev, int) and not isinstance(rev, bool) else None}

    titles = {t['id']: t.get('title') or '' for t in tasks}
    waiting_q = [{'id': clean(q.get('id'), 40, one_line=True), 'task': clean(q.get('task'), 80, one_line=True),
                  'question': clean(q.get('problem'), one_line=True), 'asked': local_time(q.get('created'), tz),
                  'answer_with': f"ork answer {clean(q.get('id'), 40, one_line=True)} \"your answer\""} for q in open_q]
    waiting_a = [{'id': clean(ap['id'], 40, one_line=True), 'task': clean(ap['task'], 80, one_line=True),
                  'title': clean(titles.get(ap['task'], ''), 200, one_line=True),
                  'asked_for': stage_text(ap['stage'])} for ap in pending]

    quotas = []
    for sid, sv in sorted(services.items()):
        if not isinstance(sv, dict):
            continue
        status = sv.get('status')
        if status is not None and not isinstance(status, str):
            status = 'UNKNOWN'   # damaged: shown as not available
        when = sv.get('next_attempt') if sv.get('next_attempt') is not None else sv.get('until')
        name = f'online copy of the project "{sid[8:]}"' if sid.startswith('network:') else sid
        limited = _limited({**sv, 'status': status}, now)
        quotas.append({'service': clean(name, 80, one_line=True),
                       'state': SERVICE_TEXT.get(status, 'not available') if limited else 'available',
                       'renews': local_time(when, tz) if limited else None,
                       'left': _left(_epoch(when), now) if limited else None,
                       'level': 'OK' if not limited else 'ERROR' if status == 'REQUIRES_HUMAN' else 'WARN'})

    quotas += [{'service': clean(label, 80, one_line=True), 'state': clean(text, 300, one_line=True), 'renews': None,
                'left': _reset_left(svc.get('quota'), text, now, tz), 'level': level}
               for label, text, level in state_lines(svc.get('quota') or {}, now, tz)]      # V15

    order = sorted(range(len(tasks)), key=lambda i: _priority_key(plan, tasks[i]))
    started_ids = {out['id'] for t, out in zip(tasks, out_tasks) if (states[t['id']] or {}).get('started')}
    next_up = [{'id': out_tasks[i]['id'], 'title': out_tasks[i]['title']} for i in order
               if out_tasks[i]['phase'] == NOT_STARTED
               or (out_tasks[i]['phase'] == WAITING_TURN and out_tasks[i]['id'] not in started_ids)][:NEXT_UP]

    meta_project = project.get('project') if isinstance(project.get('project'), dict) else {}
    name = (meta_project.get('name') or meta_project.get('id') or svc.get('project_name') or root.name)
    # The model keeps the order of the plan; what is shown follows ``place``: by state, then by priority (F16).
    for place, i in enumerate(sorted(order, key=lambda i: GROUPS.index(out_tasks[i]['group']))):
        out_tasks[i]['place'] = place
    model = {'schema': SCHEMA, 'project': clean(name, 120, one_line=True), 'folder': clean(str(root), 400, one_line=True),
             'generated': local_time(now, tz), 'engine': engine,
             'progress': progress, 'tasks': out_tasks,
             'waiting': {'questions': waiting_q, 'approvals': waiting_a},
             'quotas': quotas, 'next_up': next_up, 'problems': [clean(p, one_line=True) for p in r.problems]}
    if times and tasks:
        timing = measure(tasks, events, recorded=recorded, damaged=r.damaged_log)
        labels = {t['id']: out['id'] for t, out in zip(tasks, out_tasks)}
        timing['critical_path'] = [labels[tid] for tid in timing['critical_path']]
        for row in timing['tasks']:
            row['id'] = labels[row['id']]
        counters = svc.get('counters')
        cost = counters.get('cost_usd') if isinstance(counters, dict) else None
        timing['project_cost_usd'] = cost if type(cost) in (float, int) and 0 <= cost <= sys.float_info.max else None
        model['telemetry'] = timing
    if summary:
        beat, started = _beat(heartbeat), _epoch(svc.get('started'))
        stops = _stops(events, now, alive, beat, started) if times else r.stops(now, alive, beat, started)
        model['summary'] = _summary(model, states, svc, services, now, r, worked if times else None, partial, stops,
                                    lambda seconds, working: eta_text(seconds, now, tz, date_format, working))
    return model


def _summary(model, states, svc, services, now, reader, worked, partial, stops, eta):
    """The top of a report: bar, estimate and a few lines (percentage, times, limits, questions)."""
    g = model['progress']
    known = [s for s in states.values() if isinstance(s, dict)]
    ended = [t for t in (_epoch(s.get('done_at')) for s in known if s.get('status') == 'DONE') if t is not None]
    if g['total'] and g['done'] == g['total']:
        estimate = 'All tasks done'
    else:
        signs = [reader.first_event(), _epoch((svc.get('plan') if isinstance(svc.get('plan'), dict) else {}).get('installed'))]
        signs += [_epoch(h.get('ts')) for s in known for h in _list(s.get('history'))[:1] if isinstance(h, dict)]
        signs = [t for t in signs if t is not None and t <= now]
        until = None
        if svc.get('status') == 'WAITING_QUOTA':        # nothing goes on before the first service is back
            whens = [_epoch(sv.get('next_attempt') if sv.get('next_attempt') is not None else sv.get('until'))
                     for sv in services.values() if isinstance(sv, dict) and sv.get('status') == 'WAITING_QUOTA']
            whens += waiting_until(svc.get('quota'), now)
            until = min((w for w in whens if w is not None), default=None)
        estimate = eta(eta_seconds(ended, g['total'] - g['done'], now, min([*signs, *ended], default=None) if signs else None,
                                   until, stops), model['engine']['state'] in ('running', 'starting'))
    lines = []
    if worked is not None:
        # Only the tasks of the plan: the log can also name tasks that were removed from it.
        mine = {tid: s for tid, s in worked.items() if tid in states}
        lines.append('Time worked on all the tasks: '
                     + (_time_worked(sum(mine.values()) if mine else None, bool(partial & states.keys())) or 'not known'))
    w = model['waiting']
    lines.append(f"Waiting for you: {len(w['questions'])} question(s), {len(w['approvals'])} approval(s)")
    limits = [q for q in model['quotas'] if q['level'] != 'OK']
    lines.append('AI limits: ' + ('; '.join(_quota_text(q) for q in limits) or 'none reached'))
    return {'bar': progress_bar(g['done'], g['total']), 'eta': estimate, 'lines': lines}


def _reset_left(record, text, now, tz):
    """Time left until the reset named in a sentence of ``state_lines``, or None."""
    try:
        times = [r['until'] for r in (record.get('roles') or {}).values()]
        times += [w['resets_at'] for p in (record.get('pools') or {}).values() for w in p['windows'].values()]
        return next((_left(t, now) for t in sorted(times) if t > now and format_reset(t, now, tz) in text), None)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def _quota_text(q, escape=str):
    return (f"{escape(q['service'])}: {escape(q['state'])}"
            + (f", available again at {escape(q['renews'])}" if q['renews'] else '') + (f" ({q['left']})" if q['left'] else ''))


def collect_all(instances, clock, tz=None, **options):
    """Report of several projects: one section per project. A project that cannot be read at all still
    gets a section that says so."""
    projects = []
    for inst in instances:
        try:
            projects.append(collect(inst, clock, tz, **options))
        except Exception as ex:   # never lose the other projects because of one
            clean = _Cleaner(options.get('home') or _home())
            projects.append({'schema': SCHEMA, 'project': clean(Path(inst).name, 120, one_line=True),
                             'folder': clean(str(inst), 400, one_line=True), 'generated': local_time(_now(clock), tz),
                             'engine': {'state': 'unknown', 'text': 'Unknown', 'reason': 'the project could not be read', 'level': 'ERROR'},
                             'progress': {'total': 0, 'done': 0, 'percent': 0, 'in_progress': 0, 'waiting_for_you': 0,
                                          'blocked': 0, 'not_started': 0, 'revision': None},
                             'tasks': [], 'waiting': {'questions': [], 'approvals': []}, 'quotas': [], 'next_up': [],
                             'problems': [clean(f'The report of this project could not be made ({type(ex).__name__}).', one_line=True)]})
    return {'schema': SCHEMA, 'generated': local_time(_now(clock), tz), 'projects': projects}


def _home():
    try:
        return Path.home()
    except (RuntimeError, KeyError, OSError):
        return None


def _in_order(project):
    return sorted(project['tasks'], key=lambda t: t['place'])


def _projects(model):
    return model['projects'] if isinstance(model, dict) and 'projects' in model else [model]


# --- terminal -----------------------------------------------------------------------------------

COLORS = {'OK': 32, 'INFO': None, 'WARN': 33, 'ERROR': 31, 'QUESTION': 34}


def use_color(stream=None, env=None):
    """Colours only for a terminal and without NO_COLOR (on Windows only if the console accepts them)."""
    env = os.environ if env is None else env
    stream = sys.stdout if stream is None else stream
    if 'NO_COLOR' in env:
        return False
    try:
        if not stream.isatty():
            return False
    except (AttributeError, ValueError, OSError):
        return False
    if sys.platform == 'win32':
        try:
            from ..ui.term import _enable_vt
            return _enable_vt(stream)
        except Exception:
            return False
    return True


def _timing_lines(project):
    timing = project.get('telemetry')
    if not timing:
        return []
    path = timing['critical_path']
    if not path:
        if project['progress']['done'] or any(row.get('integrated_at') is not None for row in timing['tasks']):
            return ['Critical path unavailable. Timing records are incomplete.']
        if any(row['seconds'] for row in timing['tasks']):
            return ['The critical path can be measured after the first merge.']
        return []

    def elapsed(value):
        return f"{value:.3f}".rstrip('0').rstrip('.') + ' s'

    labels = {'queue': 'in queue', 'operator': 'waiting for you', 'quota': 'usage limit',
              'service': 'service unavailable', 'setup': 'preparation', 'acquisition': 'collecting outside work',
              'development': 'development', 'validation': 'checks', 'publishing': 'publishing',
              'review': 'review', 'integration': 'merging'}
    lines = [f"Critical path{' (incomplete)' if not timing['complete'] else ''} · "
             f"{' → '.join(path)} · {elapsed(timing['duration_seconds'])}"]
    parts = [f"{label} {elapsed(timing['seconds'][key])}" for key, label in labels.items()
             if key in timing['seconds']]
    if timing['unattributed_seconds'] > 0.0005:
        parts.append(f"time with no recorded activity details {elapsed(timing['unattributed_seconds'])}")
    if parts:
        lines.append(' · '.join(parts))
    repeats = timing['repeats']
    if repeats or timing['base_changes']:
        lines.append(f"Recorded repeated work · {elapsed(timing['repeat_seconds'])} · "
                     f"Extra rounds of checks · {repeats.get('validation', 0)} · "
                     f"Extra reviews · {repeats.get('review', 0)}")
    if timing['base_changes']:
        lines.append(f"Project updates while merging · {timing['base_changes']} · "
                     f"Checks and reviews repeated after updates · {elapsed(timing['base_repeat_seconds'])}")
    lines += [f"Measured deliveries · {timing['deliveries']} · Median time to merge · {elapsed(timing['median_seconds'])}"
              f" · 90th percentile · {elapsed(timing['p90_seconds'])}",
              f"Recorded manual actions per delivery · {timing['manual_interventions_per_delivery']:.2f}",
              f"Reviews requesting changes after merging · {timing['audit_changes_requested']} · "
              f"Defects reported after merging · {timing['post_integration_defects'] or 'unknown'}"]
    if timing['project_cost_usd'] is not None:
        lines.append(f"Recorded project cost · USD {timing['project_cost_usd']:.2f}")
    return lines


def render_terminal(model, color=None, stream=None, env=None):
    """Lines for the terminal. ``color``: True/False, or None to decide from ``stream`` and ``NO_COLOR``."""
    if color is None:
        color = use_color(stream, env)

    def paint(text, level):
        code = COLORS.get(level)
        return f'\033[{code}m{text}\033[0m' if color and code else text

    out = []
    for n, p in enumerate(_projects(model)):
        if n:
            out.append('')
        out.append(paint(f"Project: {p['project']}", None) + (f"  (report of {p['generated']})" if p.get('generated') else ''))
        if p.get('summary'):
            out += [paint(p['summary']['bar'], 'OK'), p['summary']['eta']]
        e = p['engine']
        out.append(paint(f"Orkestrator: {e['text'].lower()}, {e['reason']}", e.get('level')))
        g = p['progress']
        out.append(f"Plan: {g['done']} of {g['total']} tasks done ({g['percent']}%)"
                   f" · {g['in_progress']} in progress · {g['waiting_for_you']} waiting for you"
                   f" · {g['blocked']} blocked · {g['not_started']} not started")
        out.extend(_timing_lines(p))
        for prob in p['problems']:
            out.append(paint(f'Note: {prob}', 'WARN'))
        w = p['waiting']
        if w['questions'] or w['approvals']:
            out.append('')
            out.append(paint(f"Waiting for you: {len(w['questions'])} question(s), {len(w['approvals'])} approval(s)", 'QUESTION'))
            for q in w['questions']:
                about = f"Task {q['task']}" if q.get('task') else 'General'
                out.append(paint(f"  {q['id']}  {about}: {q['question']}", 'QUESTION'))
                out.append(f"     Answer with: {q['answer_with']}")
            for a in w['approvals']:
                out.append(paint(f"  {a['id']}  Task {a['task']} \"{a['title']}\": {a['asked_for']}", 'QUESTION'))
                out.append('     Give it with: ork menu, then choice 4')
        if p['tasks']:
            out.append('')
            out.append('Tasks:')
        for t in _in_order(p):
            out.append(paint(f"  [{t['state']}] {t['id']} {t['title']}" + (f" ({t['priority']})" if t['priority'] else ''),
                             t['level']))
            if t['objective']:
                out.append(f"     Goal: {t['objective']}")
            when = []
            if t['started']:
                when.append(f"started {t['started']}")
            if t['finished']:
                when.append(f"finished {t['finished']}")
            if t['time_worked']:
                when.append(f"worked {t['time_worked']}")
            if t['fix_rounds']:
                when.append(f"{t['fix_rounds']} correction round(s)")
            if when:
                out.append('     ' + ' · '.join(when))
            if t['checks']['result']:
                out.append(paint(f"     Tests: {t['checks']['text']}", 'OK' if t['checks']['result'] == 'passed' else 'WARN'))
            out += ['     ' + (paint(text, level) if level == 'WARN' else text) for text, level in _review_lines(t, str)]
            if t['blocked_reason']:
                out.append(paint(f"     Why: {t['blocked_reason']}", t['level']))
            if t['merged']:
                out.append(paint(f"     Merged into the project (version {t['merged']})", 'OK'))
            if t['files']:
                shown = t['files'][:5]
                out.append(f"     Files changed: {', '.join(shown)}" + (f" and {len(t['files']) - 5} more" if len(t['files']) > 5 else ''))
        if p['quotas']:
            out.append('')
            out.append('AI services:')
            for q in p['quotas']:
                out.append(paint(f'  {_quota_text(q)}', q['level']))
        if p['next_up']:
            out.append('')
            out.append('Next up: ' + ', '.join(f"{t['id']} {t['title']}" for t in p['next_up']))
    return '\n'.join(out) + '\n'


# --- one screen (``ork progress``) --------------------------------------------------------------

# Bright blue comes after plain blue: a console without the bright colours keeps the plain one, and on a black
# window plain blue alone cannot be read (V28).
SCREEN_COLORS = {'OK': '32', 'WARN': '33', 'ERROR': '31', 'QUESTION': '34;94', 'ACTIVE': '36', 'LATER': '90'}


def _width(char):
    return 0 if unicodedata.combining(char) else 2 if unicodedata.east_asian_width(char) in 'WF' else 1


def _cut(text, width):
    """``text`` in at most ``width`` columns."""
    if not width or sum(map(_width, text)) <= width:
        return text
    out, used = '', 0
    for c in text:
        used += _width(c)
        if used > width - 3:
            break
        out += c
    return (out.rstrip() + '...')[:width]


def _columns(text):
    return sum(map(_width, text))


def _pad(text, width):
    return text + ' ' * (width - _columns(text))


TITLE_MIN = 8       # columns: a shorter piece of a title says nothing


def _screen_task(t, ids, priorities, width=None):
    """(line, colour) of one task: 'F03  P1  Title: waits for F02 (both change a.py)'. ``ids`` and ``priorities``: width
    of the first two columns. In a narrow window the title is shortened, or left out, before the state (F16)."""
    level = 'ACTIVE' if t['group'] == 'active' else 'LATER' if t['group'] == 'not started' else t['level']
    start = f"  {_pad(t['id'], ids)}  " + (f"{_pad(t['priority'] or '-', priorities)}  " if priorities else '')
    state, title = t['state'], t['title']
    if t['phase'] in (BLOCKED, UNKNOWN) and t['blocked_reason']:
        state += f" - {t['blocked_reason']}"
    notes = [x['note'] for x in t.get('other_reviews', []) if x['note']]
    state += f" - {', '.join(notes)}" if notes else ''
    if width and title:
        # Only what follows the state (why it is blocked, notes) can give way to the title.
        needed = min(_columns(state), max(_columns(t['state']), width // 2))
        room = width - _columns(start) - len(': ') - needed
        title = _cut(title, room) if room >= TITLE_MIN else ''
    return start + (f'{title}: ' if title else '') + state, level


def _screen_project(p, group, width=None):
    """Lines (text, colour) of one project. ``group``: groups whose tasks share one line, to save room."""
    e, w, lines = p['engine'], p['waiting'], [(f"Project: {p['project']}", None)]
    if p.get('summary'):
        lines += [(p['summary']['bar'], 'OK'), (p['summary']['eta'], None)]
    lines.append((f"Orkestrator: {e['text'].lower()}, {e['reason']}", e.get('level')))
    lines += [(f'Note: {x}', 'WARN') for x in p['problems']]
    if p['tasks']:
        lines += [('', None), ('Tasks:', None)]
        for words, level in ('done', 'OK'), ('not started', 'LATER'):
            same = [t['id'] for t in _in_order(p) if t['group'] == words]
            if same and words in group:
                lines.append((f"  {len(same)} {words}: {', '.join(same)}", level))
        ids = max(_columns(t['id']) for t in p['tasks'])
        priorities = max(_columns(t['priority']) for t in p['tasks'])
        lines += [_screen_task(t, ids, priorities, width) for t in _in_order(p) if t['group'] not in group]
    lines.append(('', None))
    if w['questions'] or w['approvals']:
        lines.append((f"Waiting for you: {len(w['questions'])} question(s), {len(w['approvals'])} approval(s)", 'QUESTION'))
        lines += [(f"  {q['id']}  " + (f"Task {q['task']}: " if q.get('task') else '') + f"{q['question']}", 'QUESTION')
                  for q in w['questions']]
        lines += [(f"  Task {a['task']} \"{a['title']}\": {a['asked_for']}", 'QUESTION') for a in w['approvals']]
        lines.append(('  Reply with: ork menu, then choice 4', None))
    else:
        lines.append(('Waiting for you: nothing', None))
    lines += [('AI limits: ' + _quota_text(q), q['level']) for q in p['quotas'] if q['level'] != 'OK'] or [
        ('AI limits: none reached', None)]
    if p['next_up']:
        lines.append(('Next up: ' + ', '.join(f"{t['id']} {t['title']}" for t in p['next_up']), None))
    return lines


def render_screen(model, color=False, width=None, height=None, title_width=None):
    """``ork progress``: the whole project, one line for each task. ``width`` cuts the lines (``title_width``: only the
    titles of the tasks, where a longer line can go on in the next row); with ``height`` the
    finished tasks, then also those not started, share one line when they do not all fit in the window."""
    for group in ((), ('done',), ('done', 'not started')):
        lines = []
        for n, p in enumerate(_projects(model)):
            lines += [('', None)] * bool(n) + _screen_project(p, group, width or title_width)
        if not height or len(lines) <= height:
            break
    else:
        left = len(lines) - max(1, height - 1)
        lines = lines[:max(1, height - 1)] + [(f'... {left} more lines: make this window taller, or type: ork progress', 'WARN')]
    out = []
    for text, level in lines:
        code = SCREEN_COLORS.get(level) if color else None
        text = _cut(text, width)
        out.append(''.join(f'\033[{c}m' for c in code.split(';')) + text + '\033[0m' if code and text else text)
    return '\n'.join(out) + '\n'


# --- markdown -----------------------------------------------------------------------------------

_MD_SPECIAL = re.compile(r'([\\`*_\[\]#|~])')


def md(text):
    """Text safe inside Markdown on GitHub: no formatting, links, HTML or table breaks from the data."""
    text = '' if text is None else str(text)
    text = text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    text = _MD_SPECIAL.sub(r'\\\1', text)
    return ' '.join(text.split())


def code(text):
    """Text inside a pair of backticks: nothing in it can close them or begin a new line."""
    return '`' + ' '.join(str(text).replace('`', '').split()) + '`'


CRITERIA_MET = 'all accepted by the review'


def render_markdown(model):
    out = []
    projects = _projects(model)
    if 'projects' in model:
        out += ['# Progress report', '', f"Report of {md(model.get('generated'))}", '']
    level = '##' if 'projects' in model else '#'
    for p in projects:
        out += [f"{level} Progress: {md(p['project'])}", '']
        e, g = p['engine'], p['progress']
        top = p.get('summary')
        if top:
            out += ['```text', *(' '.join(str(x).replace('`', '').split('\n')) for x in (top['bar'], top['eta'])), '```', '']
        out += [f"- Report of: {md(p['generated'])}",
                f"- Orkestrator: **{md(e['text'])}** — {md(e['reason'])}",
                f"- Plan: **{g['done']} of {g['total']}** tasks done ({g['percent']}%) · {g['in_progress']} in progress · "
                f"{g['waiting_for_you']} waiting for you · {g['blocked']} blocked · {g['not_started']} not started",
                *(f'- {md(x)}' for x in (top['lines'] if top else ())),
                *(f'- {md(x)}' for x in _timing_lines(p)), '']
        if p['problems']:
            out += [f'{level}# Notes', '']
            out += [f'- {md(x)}' for x in p['problems']] + ['']
        w = p['waiting']
        out += [f'{level}# Waiting for you', '']
        if not (w['questions'] or w['approvals']):
            out += ['Nothing is waiting for you.', '']
        for q in w['questions']:
            about = f"task {md(q['task'])}" if q.get('task') else 'general'
            out.append(f"- **{md(q['id'])}** ({about}, asked {md(q['asked'] or '-')}): {md(q['question'])}")
            out.append(f"  - Answer with: {code(q['answer_with'])}")
        for a in w['approvals']:
            out.append(f"- **{md(a['id'])}** (task {md(a['task'])} \"{md(a['title'])}\"): {md(a['asked_for'])}")
            out.append('  - Give it with: `ork menu`, then choice 4')
        if w['questions'] or w['approvals']:
            out.append('')
        out += [f'{level}# Tasks', '']
        if not p['tasks']:
            out += ['No tasks yet.', '']
        if p['tasks']:
            out += ['| Task | Priority | State | Tests | Review |', '| --- | --- | --- | --- | --- |'] if top else [
                '| Task | State | Tests | Review |', '| --- | --- | --- | --- |']
            for t in _in_order(p):
                out.append(f"| {md(t['id'])} {md(t['title'])} | " + (f"{md(t['priority'] or '-')} | " if top else '')
                           + f"{md(t['state'])} | {md(t['checks']['text'])} | "
                           f"{md(t['review']['verdict']) if t['review'] else '-'} |")
            out.append('')
        for t in _in_order(p):
            out += [f"{level}## {md(t['id'])} — {md(t['title'])}", '', f"- State: **{md(t['state'])}**"]
            if t['objective']:
                out.append(f"- Goal: {md(t['objective'])}")
            if t['priority']:
                out.append(f"- Priority: {md(t['priority'])}")
            out.append(f"- Started: {md(t['started'] or '-')} · finished: {md(t['finished'] or '-')} · "
                       f"time worked: {md(t['time_worked'] or '-')} · correction rounds: {t['fix_rounds']}")
            checks = ', '.join(f"{md(c['name'])} {'passed' if c['passed'] else 'failed' if c['passed'] is False else 'unknown'}"
                               for c in t['checks']['items'])
            out.append(f"- Tests: {md(t['checks']['text'])}" + (f" ({checks})" if checks else ''))
            out += [f'- {text}' for text, _ in _review_lines(t, md)]
            if t['blocked_reason']:
                out.append(f"- Why: {md(t['blocked_reason'])}")
            for a in t['approvals']:
                out.append(f"- Waiting for {md(a)}")
            if t['merged']:
                out.append(f"- Merged into the project: version {code(t['merged'])}")
            if t['criteria']:
                out.append('- Acceptance criteria' + (f' ({CRITERIA_MET})' if t.get('criteria_met') else '') + ':')
                out += [f'  - {md(c)}' for c in t['criteria']]
            if t['questions']:
                out.append('- Questions:')
                for q in t['questions']:
                    line = f"  - {md(q['id'])} ({md(q['status'])}): {md(q['question'])}"
                    if q['answer']:
                        line += f" — answer: {md(q['answer'])}"
                    out.append(line)
            if t['files'] is not None:
                out.append('- Files changed:' + ('' if t['files'] else ' none'))
                out += [f'  - {md(f)}' for f in t['files']]
            out.append('')
        if p['quotas']:
            out += [f'{level}# AI services', '']
            out += [f'- {_quota_text(q, md)}' for q in p['quotas']] + ['']
        out += [f'{level}# Next up', '']
        out += ([f"- {md(t['id'])} {md(t['title'])}" for t in p['next_up']] or ['Nothing else is planned.']) + ['']
    return '\n'.join(out).rstrip('\n') + '\n'


# --- html ---------------------------------------------------------------------------------------

CSS = ('body{font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;margin:1.5rem auto;max-width:60rem;'
       'padding:0 1rem;color:#1d1d1f;background:#fff}h1{font-size:1.6rem}h2{font-size:1.3rem;margin-top:2rem;'
       'border-bottom:1px solid #ddd}h3{font-size:1.1rem;margin:1.2rem 0 .3rem}table{border-collapse:collapse;width:100%}'
       'td,th{padding:.35rem .5rem;border-bottom:1px solid #e3e3e3;text-align:left;vertical-align:top}th{background:#f4f4f4}'
       '.OK{color:#18794e}.WARN{color:#8a5a00}.ERROR{color:#c0262d}.QUESTION{color:#1f5fbf}.INFO{color:#1d1d1f}'
       '.task{border:1px solid #e3e3e3;border-radius:6px;padding:.4rem .9rem;margin:.8rem 0;break-inside:avoid}'
       '.muted{color:#666}.bar{background:#eee;border-radius:4px;height:.7rem;overflow:hidden}'
       '.top{font:15px/1.5 ui-monospace,Consolas,monospace;white-space:pre-wrap;background:#f4f4f4;padding:.6rem .8rem;'
       'border-radius:6px}.bar span{display:block;height:100%;background:#18794e}code{font-family:ui-monospace,Consolas,monospace}'
       '@media print{body{margin:0;max-width:none;font-size:11pt}.task{page-break-inside:avoid}a{color:inherit}}')


def render_html(model):
    e = lambda x: html.escape('' if x is None else str(x), quote=True)  # noqa: E731
    projects = _projects(model)
    multi = 'projects' in model
    title = 'Progress report' if multi else f"Progress: {projects[0]['project']}"
    out = ['<!doctype html>', '<html lang="en"><head><meta charset="utf-8">',
           '<meta name="viewport" content="width=device-width, initial-scale=1">', f'<title>{e(title)}</title>',
           f'<style>{CSS}</style></head><body>']
    if multi:
        out.append(f"<h1>Progress report</h1><p class=\"muted\">Report of {e(model.get('generated'))}</p>")
    h = 'h2' if multi else 'h1'
    sub = 'h3' if multi else 'h2'
    for p in projects:
        en, g = p['engine'], p['progress']
        out.append(f"<section><{h}>Progress: {e(p['project'])}</{h}>")
        top = p.get('summary')
        if top:     # text, so that it is also on a printed page, where browsers leave out the backgrounds
            out.append(f"<pre class=\"top\">{e(top['bar'])}\n{e(top['eta'])}</pre>")
        out.append(f"<p class=\"muted\">Report of {e(p['generated'])}</p>")
        out.append(f"<p class=\"{e(en.get('level'))}\">Orkestrator: <b>{e(en['text'])}</b> — {e(en['reason'])}</p>")
        out.append(f"<p>Plan: <b>{g['done']} of {g['total']}</b> tasks done ({g['percent']}%) · {g['in_progress']} in progress · "
                   f"{g['waiting_for_you']} waiting for you · {g['blocked']} blocked · {g['not_started']} not started</p>"
                   + ('<ul>' + ''.join(f'<li>{e(x)}</li>' for x in top['lines']) + '</ul>' if top else
                      f"<div class=\"bar\" role=\"img\" aria-label=\"{g['percent']}% done\">"
                      f"<span style=\"width:{g['percent']}%\"></span></div>"))
        timing = _timing_lines(p)
        if timing:
            out.append('<ul>' + ''.join(f'<li>{e(x)}</li>' for x in timing) + '</ul>')
        if p['problems']:
            out.append(f'<{sub}>Notes</{sub}><ul>' + ''.join(f'<li class="WARN">{e(x)}</li>' for x in p['problems']) + '</ul>')
        w = p['waiting']
        out.append(f'<{sub}>Waiting for you</{sub}>')
        if not (w['questions'] or w['approvals']):
            out.append('<p>Nothing is waiting for you.</p>')
        else:
            out.append('<ul>')
            for q in w['questions']:
                about = f"task {e(q['task'])}" if q.get('task') else 'general'
                out.append(f"<li class=\"QUESTION\"><b>{e(q['id'])}</b> ({about}, asked {e(q['asked'] or '-')}): {e(q['question'])}"
                           f"<br><span class=\"muted\">Answer with: <code>{e(q['answer_with'])}</code></span></li>")
            for a in w['approvals']:
                out.append(f"<li class=\"QUESTION\"><b>{e(a['id'])}</b> (task {e(a['task'])} &quot;{e(a['title'])}&quot;): "
                           f"{e(a['asked_for'])}<br><span class=\"muted\">Give it with: <code>ork menu</code>, then choice 4</span></li>")
            out.append('</ul>')
        out.append(f'<{sub}>Tasks</{sub}>')
        if not p['tasks']:
            out.append('<p>No tasks yet.</p>')
        else:
            out.append('<table><tr><th>Task</th>' + ('<th>Priority</th>' if top else '')
                       + '<th>State</th><th>Tests</th><th>Review</th></tr>')
            for t in _in_order(p):
                out.append(f"<tr><td>{e(t['id'])} {e(t['title'])}</td>" + (f"<td>{e(t['priority'] or '-')}</td>" if top else '')
                           + f"<td class=\"{e(t['level'])}\">{e(t['state'])}</td>"
                           f"<td>{e(t['checks']['text'])}</td><td>{e(t['review']['verdict']) if t['review'] else '-'}</td></tr>")
            out.append('</table>')
        for t in _in_order(p):
            out.append(f"<div class=\"task\"><h4>{e(t['id'])} — {e(t['title'])}</h4><ul>")
            out.append(f"<li>State: <b class=\"{e(t['level'])}\">{e(t['state'])}</b></li>")
            if t['objective']:
                out.append(f"<li>Goal: {e(t['objective'])}</li>")
            if t['priority']:
                out.append(f"<li>Priority: {e(t['priority'])}</li>")
            out.append(f"<li>Started: {e(t['started'] or '-')} · finished: {e(t['finished'] or '-')} · "
                       f"time worked: {e(t['time_worked'] or '-')} · correction rounds: {e(t['fix_rounds'])}</li>")
            checks = ', '.join(f"{e(c['name'])} {'passed' if c['passed'] else 'failed' if c['passed'] is False else 'unknown'}"
                               for c in t['checks']['items'])
            out.append(f"<li>Tests: {e(t['checks']['text'])}" + (f" ({checks})" if checks else '') + '</li>')
            out += [f'<li class="WARN">{text}</li>' if level == 'WARN' else f'<li>{text}</li>' for text, level in _review_lines(t, e)]
            if t['blocked_reason']:
                out.append(f"<li class=\"{e(t['level'])}\">Why: {e(t['blocked_reason'])}</li>")
            for a in t['approvals']:
                out.append(f"<li class=\"QUESTION\">Waiting for {e(a)}</li>")
            if t['merged']:
                out.append(f"<li class=\"OK\">Merged into the project: version <code>{e(t['merged'])}</code></li>")
            if t['criteria']:
                out.append('<li>Acceptance criteria' + (f' ({CRITERIA_MET})' if t.get('criteria_met') else '') + ':<ul>' + ''.join(f'<li>{e(c)}</li>' for c in t['criteria']) + '</ul></li>')
            if t['questions']:
                out.append('<li>Questions:<ul>' + ''.join(
                    f"<li>{e(q['id'])} ({e(q['status'])}): {e(q['question'])}" + (f" — answer: {e(q['answer'])}" if q['answer'] else '') + '</li>'
                    for q in t['questions']) + '</ul></li>')
            if t['files'] is not None:
                out.append('<li>Files changed:' + (' none' if not t['files'] else '<ul>' + ''.join(
                    f'<li><code>{e(f)}</code></li>' for f in t['files']) + '</ul>') + '</li>')
            out.append('</ul></div>')
        if p['quotas']:
            out.append(f'<{sub}>AI services</{sub}><ul>' + ''.join(
                f"<li class=\"{e(q['level'])}\">{_quota_text(q, e)}</li>" for q in p['quotas']) + '</ul>')
        out.append(f'<{sub}>Next up</{sub}>')
        out.append('<ul>' + ''.join(f"<li>{e(t['id'])} {e(t['title'])}</li>" for t in p['next_up']) + '</ul>'
                   if p['next_up'] else '<p>Nothing else is planned.</p>')
        out.append('</section>')
    out.append('</body></html>')
    return '\n'.join(out) + '\n'
