"""V15A: quota policy for AI subscriptions (warnings, stop limit, fallback agents).

Pure policy, used by the engine through ``quota_watch`` (V15): the caller passes the usage readings, the configuration,
the clock (`now`, epoch seconds), the local time zone (`tz`) and the path of a small JSON state
file. Nothing here starts processes, reads the user's home or looks at the real clock (except
the age of a stale lock file, see `_StateLock`).

Usage reading, one per quota pool ("provider"; the caller decides the key, e.g. ``provider-a``
or ``provider-a:work`` for a second account)::

    {'session': {'used_percent': 42.0, 'resets_at': 1767000000.0},
     'week':    {'used_percent': 76.0, 'resets_at': 1767400000.0}}

Window names from ``provider_limits.read_limits`` (``sessione``/``settimana``) and the raw
provider names (``primary``/``secondary``) are accepted too. The percentage is the one the
provider reports, i.e. the total use of the subscription by every project: the limits apply to
that total, while the state file (one per project) makes each project warn once.

The core knows no provider by name: the caller passes ``labels`` ({provider: name shown to the
user}); without a label the provider key itself is shown.
"""
import contextlib
import datetime as dt
import json
import math
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from .roles import ROLE_NAMES as ROLES, canonical_keys, canonical_role, two_names
from .util import pid_alive, write_json

STATE_VERSION = 1
DEFAULT_WARN_AT = (50, 75)
AUTONOMOUS = 'autonomous'
FALLBACK_KEYS = {'author': 'author_fallback', 'reviewer': 'reviewer_fallback'}
EARLIER_FALLBACK = 'coder_fallback'   # accepted for author_fallback (V50)

# Decision actions for a role.
CONTINUE = 'continue'  # below the limit: work normally
HOLD = 'hold'          # limit reached, a question is open: start no new step with this agent
SWITCH = 'switch'      # use the fallback agent until the quota resets
ASK = 'ask'            # limit reached: ask the user now (options in Decision.options)
WAIT = 'wait'          # limit reached: start nothing with this agent until resume_at
ACTIONS = (CONTINUE, HOLD, SWITCH, ASK, WAIT)

# Answers to the question (record_choice).
CHOICE_SWITCH, CHOICE_WAIT, CHOICE_RAISE = 'switch', 'wait', 'raise'

# Two readings of the same period may differ slightly ("resets 11pm" parsed at different
# minutes, provider rounding): resets closer than this belong to the same period.
PERIOD_TOLERANCE = 30 * 60
# Entries whose period ended this long ago are dropped from the state file.
STATE_RETENTION = 8 * 86400
MAX_TIME = 32503680000  # year 3000: the C library on Windows converts no later date
# A state file that exists but cannot be read (Windows: antivirus, sharing) is tried again.
READ_ATTEMPTS = 5

_WINDOW_NAMES = {
    'session': 'session', 'sessione': 'session', 'primary': 'session',
    'week': 'week', 'weekly': 'week', 'settimana': 'week', 'secondary': 'week',
}
_WINDOW_LABELS = {'session': 'session', 'week': 'weekly'}
_DAYS = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')
_MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')


# ---------------------------------------------------------------------------------------------
# Settings

@dataclass(frozen=True)
class QuotaSettings:
    warn_at_percent: tuple = DEFAULT_WARN_AT
    stop_at_percent: float = None
    author_fallback: str = None
    reviewer_fallback: str = None
    # V15. Limits of single agents: {agent_id: {'warn_at_percent': (...), 'stop_at_percent': n or None}}.
    agents: dict = None
    windows: tuple = ('session', 'week')   # the windows that the limits look at
    # In autonomous mode: ask also when no fallback can take over, instead of only waiting.
    ask_without_fallback: bool = False

    def warn_at(self, ids):
        """Warning thresholds of a pool used by the agents ``ids``: those of each one, put together."""
        found = [(self.agents or {}).get(aid, {}).get('warn_at_percent', self.warn_at_percent) for aid in ids]
        return tuple(sorted(set().union(*found))) if found else tuple(self.warn_at_percent)

    def stop_at(self, agent):
        return (self.agents or {}).get(agent, {}).get('stop_at_percent', self.stop_at_percent)

    def fallback(self, role):
        role = canonical_role(role)
        return getattr(self, FALLBACK_KEYS[role], None) if role in FALLBACK_KEYS else None


def _num(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:  # an integer too large for a float (possible in a damaged JSON file)
        return False


def _percent(value):
    return _num(value) and 1 <= value <= 100


def _time(value):
    """An epoch that every platform can convert to a local date."""
    return _num(value) and 0 <= value <= MAX_TIME


def _text(value):
    """A string that can be written back as UTF-8 (JSON escapes can hide lone surrogates)."""
    if not isinstance(value, str):
        return False
    try:
        value.encode('utf-8')
    except UnicodeError:
        return False
    return True


def parse_settings(raw):
    """Return (QuotaSettings, errors). Missing section or keys = defaults (3.x: no stop limit).

    Invalid values are reported in `errors` (English) and replaced by the default, so a caller
    that only warns still gets a usable policy.
    """
    errors = []
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        return QuotaSettings(), ['quota: expected a section with settings']
    key = FALLBACK_KEYS['author']
    raw, differ = canonical_keys(raw, key, EARLIER_FALLBACK)
    if differ:
        errors.append(f'quota.{key}: ' + two_names(f'quota.{key}', f'quota.{EARLIER_FALLBACK}'))
    warn = DEFAULT_WARN_AT
    if 'warn_at_percent' in raw:
        value = raw['warn_at_percent']
        if isinstance(value, (list, tuple)) and all(_percent(v) for v in value):
            warn = tuple(sorted(set(value)))
        else:
            errors.append('quota.warn_at_percent: a list of percentages between 1 and 100, e.g. [50, 75]')
    stop = raw.get('stop_at_percent')
    if stop is not None and not _percent(stop):
        errors.append('quota.stop_at_percent: a percentage between 1 and 100, or leave it out')
        stop = None
    fallbacks = {}
    for key in FALLBACK_KEYS.values():
        value = raw.get(key)
        if value is not None and not (isinstance(value, str) and value):
            errors.append(f'quota.{key}: the name of a configured AI agent, or leave it out')
            value = None
        fallbacks[key] = value
    return QuotaSettings(warn, stop, **fallbacks), errors


def provider_label(provider, labels=None):
    """User-facing name of a quota pool, from the caller's `labels`.

    A label for the full key ('provider-a:work') wins over the one for its base ('provider-a').
    """
    labels, key = labels or {}, str(provider)
    base = key.split(':', 1)[0]
    return labels.get(key) or labels.get(base) or base


def check_roles(roles, agents, settings, labels=None):
    """Check the roles and the fallbacks. Return (errors, warnings), both English sentences.

    roles: {'author': agent_id, 'reviewer': agent_id}; agents: {agent_id: provider}.
    The author and the reviewer must stay distinct agents, fallbacks included; sharing the same
    provider is allowed but the review is less independent (warning).
    """
    errors, warnings = [], []
    roles, _ = canonical_keys(roles)
    author, reviewer = roles.get('author'), roles.get('reviewer')
    if author and author == reviewer:
        errors.append('The author and the reviewer must be two different AI agents.')
    elif author and reviewer and _same_provider(agents, author, reviewer):
        warnings.append(f'The author and the reviewer both use {provider_label(agents[author], labels)}: '
                        'the review is less independent.')
    for role in ROLES:
        other = 'reviewer' if role == 'author' else 'author'
        fallback, key = settings.fallback(role), FALLBACK_KEYS[role]
        if not fallback:
            continue
        if fallback not in agents:
            errors.append(f'quota.{key}: the AI agent "{fallback}" is not configured.')
        elif fallback == roles.get(role):
            errors.append(f'quota.{key}: the fallback must be a different AI agent than the {role}.')
        elif fallback in (roles.get(other), settings.fallback(other)):
            errors.append(f'quota.{key}: the author and the reviewer must stay two different AI agents.')
        elif roles.get(other) and _same_provider(agents, fallback, roles[other]):
            warnings.append(f'If the {role} switches to "{fallback}", the author and the reviewer both use '
                            f'{provider_label(agents[fallback], labels)}: the review is less independent.')
    return errors, warnings


def _same_provider(agents, a, b):
    return a in agents and b in agents and agents[a] == agents[b]


# ---------------------------------------------------------------------------------------------
# Time and text

def _local(ts, tz):
    return dt.datetime.fromtimestamp(ts, tz) if tz is not None else dt.datetime.fromtimestamp(ts).astimezone()


def format_reset(resets_at, now, tz=None):
    """Local time of a reset in English, independent of the system locale: 'Tue 23:00'.

    A reset six days or more away also shows the date ('Tue Dec 29 23:00') to avoid confusion
    with today's weekday. The days are those of the local clock too: in the week when the clocks go
    forward, six days are an hour shorter (V4C8B-X05).
    """
    local, today = _local(resets_at, tz), _local(now, tz)
    day = _DAYS[local.weekday()]
    if (resets_at - now >= 6 * 86400
            or local.replace(tzinfo=None) - today.replace(tzinfo=None) >= dt.timedelta(days=6)):
        return f'{day} {_MONTHS[local.month - 1]} {local.day} {local:%H:%M}'
    return f'{day} {local:%H:%M}'


def _pct(value):
    return f'{value:g}%'


def warning_text(provider, window, threshold, resets_at, now, tz=None, labels=None):
    return (f'{provider_label(provider, labels)} has used {_pct(threshold)} of its {_WINDOW_LABELS[window]} quota; '
            f'resets {format_reset(resets_at, now, tz)}')


# ---------------------------------------------------------------------------------------------
# Usage readings

def normalize_usage(usage, now):
    """{provider: {window: {...}}} -> {provider: {'session'|'week': (used, resets_at)}}.

    Invalid entries are ignored. A window whose reset time has passed counts as renewed (no
    use) even if the reading is older: this is the automatic resume after the reset.
    """
    result = {}
    if not isinstance(usage, dict):
        return result
    for provider, windows in usage.items():
        if not isinstance(provider, str) or not isinstance(windows, dict):
            continue
        clean = {}
        for name, w in windows.items():
            key = _WINDOW_NAMES.get(str(name).lower())
            if key is None or not isinstance(w, dict):
                continue
            used, reset = w.get('used_percent'), w.get('resets_at')
            if not (_num(used) and used >= 0) or not _time(reset) or reset <= now:
                continue
            clean[key] = (min(float(used), 100.0), float(reset))
        if clean:
            result[provider] = clean
    return result


def _same_period(stored_reset, reset, now):
    return now < stored_reset and abs(reset - stored_reset) <= PERIOD_TOLERANCE


# ---------------------------------------------------------------------------------------------
# State file (one per project)

def empty_state():
    return {'version': STATE_VERSION, 'warned': {}, 'raised': {}, 'asked': {}, 'choices': {}, 'readings': {}}


def _clean_state(data):
    """Tolerant reading: anything unexpected is dropped, never an error."""
    state = empty_state()
    if not isinstance(data, dict):
        return state
    for section in ('warned', 'raised', 'readings'):
        pools = data.get(section)
        if not isinstance(pools, dict):
            continue
        for provider, windows in pools.items():
            if not _text(provider) or not isinstance(windows, dict):
                continue
            for window, entry in windows.items():
                if window not in _WINDOW_LABELS or not isinstance(entry, dict) or not _time(entry.get('resets_at')):
                    continue
                if section == 'warned':
                    marks = entry.get('thresholds')
                    marks = sorted({m for m in marks if _percent(m)}) if isinstance(marks, list) else []
                    clean = {'resets_at': entry['resets_at'], 'thresholds': marks}
                elif section == 'readings':
                    used = entry.get('used_percent')
                    if not _num(used) or not 0 <= used <= 100:
                        continue
                    clean = {'resets_at': entry['resets_at'], 'used_percent': used}
                else:
                    if not _percent(entry.get('limit')):
                        continue
                    clean = {'resets_at': entry['resets_at'], 'limit': entry['limit']}
                state[section].setdefault(provider, {})[window] = clean
    asked, _ = canonical_keys(data.get('asked'))   # saved under the earlier name of the role (V50)
    for role, entry in (asked.items() if isinstance(asked, dict) else ()):
        if (role in ROLES and isinstance(entry, dict) and _text(entry.get('provider'))
                and _time(entry.get('until')) and isinstance(entry.get('windows'), dict)):
            fallback = entry.get('fallback')
            state['asked'][role] = {
                'provider': entry['provider'], 'until': entry['until'],
                'windows': {w: r for w, r in entry['windows'].items() if w in _WINDOW_LABELS and _time(r)},
                'fallback': fallback if _text(fallback) else None,
                'at': entry['at'] if _num(entry.get('at')) else 0}
    choices, _ = canonical_keys(data.get('choices'))
    for role, entry in (choices.items() if isinstance(choices, dict) else ()):
        if (role in ROLES and isinstance(entry, dict) and entry.get('choice') in (CHOICE_SWITCH, CHOICE_WAIT)
                and _time(entry.get('until'))):
            agent, provider = entry.get('agent'), entry.get('provider')
            if entry['choice'] == CHOICE_SWITCH and not _text(agent):
                continue
            state['choices'][role] = {'choice': entry['choice'], 'agent': agent if _text(agent) else None,
                                      'provider': provider if _text(provider) else None,
                                      'until': entry['until'], 'at': entry['at'] if _num(entry.get('at')) else 0}
    return state


def _read_state(path, attempts=READ_ATTEMPTS):
    """Missing or corrupt file -> empty state. Any other read error is retried, then raised:
    the file may hold an answer from the user and must not be replaced by an empty state."""
    for attempt in range(1, attempts + 1):
        try:
            return _clean_state(json.loads(Path(path).read_text(encoding='utf-8-sig')))
        except FileNotFoundError:
            return empty_state()
        except (ValueError, RecursionError):  # not JSON, not UTF-8, absurd nesting
            return empty_state()
        except OSError:
            if attempt >= attempts:
                raise
            time.sleep(0.05 * attempt)


def load_state(path):
    """Read the state file for display. Missing, unreadable or corrupt -> empty state (no exception).

    Do not write the result back: use `evaluate` / `record_choice`, which never overwrite a
    file that exists but cannot be read.
    """
    try:
        return _read_state(path, attempts=1)
    except OSError:
        return empty_state()


def _prune(state, now):
    for section in ('warned', 'raised'):
        for provider in list(state[section]):
            windows = state[section][provider]
            for window in list(windows):
                if windows[window]['resets_at'] < now - STATE_RETENTION:
                    del windows[window]
            if not windows:
                del state[section][provider]
    for provider in list(state['readings']):
        windows = {w: e for w, e in state['readings'][provider].items() if e['resets_at'] > now}
        if windows:
            state['readings'][provider] = windows
        else:
            del state['readings'][provider]
    for section in ('asked', 'choices'):
        for role in list(state[section]):
            if state[section][role]['until'] <= now:
                del state[section][role]
    return state


class _StateLock:
    """Exclusive lock beside the state file (O_EXCL works on Linux, macOS and Windows).

    Serializes the engine and an answer from the user, so a recorded choice is not
    overwritten by a concurrent evaluation. A lock left by a crashed process is removed at once
    when the process it names has ended (V4C8B-X04), in any case after STALE seconds; if the lock
    cannot be taken in WAIT seconds the update goes ahead anyway (the policy must never stop the engine).
    """
    STALE = 60
    WAIT = 5

    def __init__(self, path):
        self.path = Path(str(path) + '.lock')
        self.held = False

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.WAIT
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                self.held = True
                return self
            except FileExistsError:
                with contextlib.suppress(OSError):
                    if self._abandoned():
                        self.path.unlink()
                        continue
            except PermissionError:
                # Windows: a lock file being deleted by its owner gives "access denied" for a
                # moment. That is contention, so retry; elsewhere the folder is not writable.
                if os.name != 'nt':
                    return self
            except OSError:
                return self
            if time.monotonic() >= deadline:
                return self
            time.sleep(0.02)

    def _abandoned(self):
        """True if nobody can still hold the lock. An owner that has not written its number yet, or a number
        that now belongs to another program, is told by the age only."""
        if abs(time.time() - self.path.stat().st_mtime) > self.STALE:   # also a clock that was moved back
            return True
        owner = self.path.read_bytes()
        # Read twice: the lock may have passed to another process while the first one was looked for.
        return owner.isdigit() and not pid_alive(int(owner)) and self.path.read_bytes() == owner

    def __exit__(self, *exc):
        if self.held:
            with contextlib.suppress(OSError):
                self.path.unlink()
        return False


def _update(path, change):
    """Read, change and write the state file under the lock. Returns change()'s result."""
    with _StateLock(path):
        state = _read_state(path)
        result = change(state)
        write_json(path, state)
        return result


# ---------------------------------------------------------------------------------------------
# Decisions

@dataclass
class Notice:
    provider: str
    window: str
    threshold: float
    resets_at: float
    text: str


@dataclass
class Decision:
    role: str
    agent: str
    action: str = CONTINUE
    use_agent: str = None          # agent to use for new steps (None: start nothing new)
    provider: str = None           # provider whose limit was reached
    windows: list = field(default_factory=list)
    resume_at: float = None        # epoch: automatic resume after the reset
    message: str = ''              # English, for the activity log / question
    options: list = field(default_factory=list)   # for ASK/HOLD: [{'id', 'label'}]
    warnings: list = field(default_factory=list)  # e.g. author and reviewer on the same provider

    @property
    def may_start(self):
        return self.use_agent is not None


@dataclass
class Evaluation:
    notices: list
    decisions: dict
    saved: bool = True
    state_read: bool = True   # False: decided without the saved answers and readings (file unreadable)

    @property
    def warnings(self):
        return [n.text for n in self.notices]


def _limits(state, provider, stop_at, windows):
    """Effective stop limit per window, with "raise the limit for this period" applied."""
    raised = state['raised'].get(provider, {})
    limits = {}
    for window, (_used, reset) in windows.items():
        entry = raised.get(window)
        same = entry and abs(entry['resets_at'] - reset) <= PERIOD_TOLERANCE
        limits[window] = max(entry['limit'], stop_at) if same else stop_at
    return limits


def _blocking(state, usage, provider, stop_at):
    """[(window, used, limit, resets_at)] of the windows at or over the limit."""
    windows = usage.get(provider) or {}
    if stop_at is None or not windows:
        return []
    limits = _limits(state, provider, stop_at, windows)
    return [(w, used, limits[w], reset) for w, (used, reset) in sorted(windows.items()) if used >= limits[w]]


def _with_last_readings(state, usage):
    """Store the new readings and complete them with the last known ones.

    A window missing from `usage` (the provider did not answer, or only in part) keeps its last
    reading until its reset time, so a known limit does not vanish. `_prune` drops expired ones.
    """
    for provider, windows in usage.items():
        pool = state['readings'].setdefault(provider, {})
        for window, (used, reset) in windows.items():
            pool[window] = {'used_percent': used, 'resets_at': reset}
    return {provider: {w: (e['used_percent'], e['resets_at']) for w, e in windows.items()}
            for provider, windows in state['readings'].items()}


def _collect_notices(state, usage, settings, agents, now, tz, labels):
    notices = []
    for provider in sorted(usage):
        warn_at = settings.warn_at([aid for aid, pool in agents.items() if pool == provider])
        if not warn_at:
            continue
        for window in ('session', 'week'):
            if window not in usage[provider]:
                continue
            used, reset = usage[provider][window]
            pools = state['warned'].setdefault(provider, {})
            entry = pools.get(window)
            if not entry or not _same_period(entry['resets_at'], reset, now):
                entry = {'resets_at': reset, 'thresholds': []}
            crossed = [t for t in warn_at if used >= t]
            new = [t for t in crossed if t not in entry['thresholds']]
            if new:
                # Several thresholds crossed at once: one line, for the highest.
                top = max(new)
                notices.append(Notice(provider, window, top, reset,
                                      warning_text(provider, window, top, reset, now, tz, labels)))
                entry['thresholds'] = sorted(set(entry['thresholds']) | set(crossed))
            if entry['thresholds'] or window in pools:
                pools[window] = entry
        if not state['warned'].get(provider):
            state['warned'].pop(provider, None)
    return notices


def _describe_block(provider, blocking, now, tz, labels):
    window, used, limit, _reset = max(blocking, key=lambda b: b[3])
    resume = max(b[3] for b in blocking)
    return (f'{provider_label(provider, labels)} has used {_pct(used)} of its {_WINDOW_LABELS[window]} quota '
            f'(limit {_pct(limit)}); resets {format_reset(resume, now, tz)}'), resume


def _decide(role, state, usage, agents, roles, settings, autonomy, now, tz, taken, labels):
    agent = roles.get(role)
    decision = Decision(role, agent, CONTINUE, agent)
    provider = agents.get(agent)
    blocking = _blocking(state, usage, provider, settings.stop_at(agent)) if provider else []
    if not blocking:
        return decision
    text, resume = _describe_block(provider, blocking, now, tz, labels)
    decision.provider, decision.windows, decision.resume_at = provider, [b[0] for b in blocking], resume
    when = format_reset(resume, now, tz)
    other = 'reviewer' if role == 'author' else 'author'

    fallback = settings.fallback(role)
    if not (fallback and fallback in agents and fallback != agent and fallback not in taken
            and fallback != roles.get(other)
            and not _blocking(state, usage, agents[fallback], settings.stop_at(fallback))):
        fallback = None

    def switch_to(target):
        decision.action, decision.use_agent = SWITCH, target
        decision.message = f'{text}. The {role} now uses "{target}" until then.'
        if roles.get(other) and _same_provider(agents, target, roles[other]):
            decision.warnings.append(f'The author and the reviewer now both use {provider_label(agents[target], labels)}: '
                                     'the review is less independent.')
        return decision

    def wait():
        decision.action, decision.use_agent = WAIT, None
        decision.message = f'{text}. No new work starts with "{agent}" until then.'
        return decision

    choice = state['choices'].get(role)
    # An answer given for one provider does not apply when the role moved to another one.
    if choice and choice['until'] > now and choice['provider'] in (None, provider):
        if choice['choice'] == CHOICE_SWITCH:
            target = choice['agent']
            if (target in agents and target != agent and target not in taken and target != roles.get(other)
                    and not _blocking(state, usage, agents[target], settings.stop_at(target))):
                return switch_to(target)
        return wait()

    if autonomy == AUTONOMOUS and (fallback or not settings.ask_without_fallback):
        return switch_to(fallback) if fallback else wait()

    options = []
    if fallback:
        options.append({'id': CHOICE_SWITCH, 'label': f'Switch the {role} to "{fallback}" until the quota resets'})
    options.append({'id': CHOICE_WAIT, 'label': f'Wait until the quota resets ({when})'})
    if all(used < 100 for _window, used, _limit, _reset in blocking):  # at 100% raising cannot help
        options.append({'id': CHOICE_RAISE, 'label': 'Raise the limit for this period'})
    decision.options, decision.use_agent = options, None
    decision.message = f'{text}. What should the {role} do?'
    asked = state['asked'].get(role)
    if asked and asked['until'] > now and asked['provider'] == provider and abs(asked['until'] - resume) <= PERIOD_TOLERANCE:
        decision.action, asked_at = HOLD, asked['at']
    else:
        decision.action, asked_at = ASK, now
    # Refreshed on HOLD too: the answer must match the options shown now.
    state['asked'][role] = {'provider': provider, 'until': resume, 'windows': {b[0]: b[3] for b in blocking},
                            'fallback': fallback, 'at': asked_at}
    return decision


def compute(state, *, usage, agents, roles, settings, autonomy=None, now, tz=None, labels=None):
    """Pure core of `evaluate`: changes `state` in place and returns an Evaluation.

    agents: {agent_id: provider}; roles: {'author': agent_id, 'reviewer': agent_id};
    settings: QuotaSettings; autonomy: 'autonomous' | 'balanced' | 'supervised' | None;
    labels: {provider: name shown to the user}.
    """
    roles, _ = canonical_keys(roles)
    _prune(state, now)
    clean = normalize_usage(usage, now)
    clean = {provider: {w: v for w, v in windows.items() if w in settings.windows} for provider, windows in clean.items()}
    notices = _collect_notices(state, clean, settings, agents, now, tz, labels)
    clean = {provider: {w: v for w, v in windows.items() if w in settings.windows}
             for provider, windows in _with_last_readings(state, clean).items()}
    decisions, taken = {}, set()
    for role in ROLES:
        if roles.get(role) is None:
            continue
        decision = _decide(role, state, clean, agents, roles, settings, autonomy, now, tz, taken, labels)
        if decision.action == SWITCH:
            taken.add(decision.use_agent)
        decisions[role] = decision
    for role, decision in decisions.items():
        if decision.action not in (ASK, HOLD):
            # Resolved without an answer (reset reached, limit raised, autonomy changed): closed.
            state['asked'].pop(role, None)
    return Evaluation(notices, decisions)


def evaluate(state_path, *, usage, agents, roles, settings, autonomy=None, now, tz=None, labels=None):
    """Evaluate the policy and persist which warnings and questions were already given.

    Each returned notice and each ASK decision appears once per threshold and per reset
    period; repeated calls return HOLD for an open question. If the state cannot be written
    the evaluation is still returned with `saved=False`; if it cannot even be read, the file is
    left alone and `state_read` is False too: saved answers were not considered, so the caller
    should keep its previous decisions and evaluate again later.
    """
    holder = {}

    def change(state):
        holder['result'] = compute(state, usage=usage, agents=agents, roles=roles, settings=settings,
                                   autonomy=autonomy, now=now, tz=tz, labels=labels)
        return holder['result']

    try:
        return _update(state_path, change)
    except OSError:
        if 'result' in holder:
            holder['result'].saved = False
            return holder['result']
        try:
            state, state_read = _read_state(state_path, attempts=1), True
        except OSError:
            state, state_read = empty_state(), False
        evaluation = compute(state, usage=usage, agents=agents, roles=roles,
                             settings=settings, autonomy=autonomy, now=now, tz=tz, labels=labels)
        evaluation.saved, evaluation.state_read = False, state_read
        return evaluation


def apply_choice(state, role, choice, *, now, raise_to=100):
    """Pure core of `record_choice`. Returns True if the open question for `role` was answered.

    False: no open question for this role or its period already ended (the quota reset: the
    agent works again without any answer). ValueError: the answer cannot be applied (English
    reason); the question stays open.
    """
    if choice not in (CHOICE_SWITCH, CHOICE_WAIT, CHOICE_RAISE):
        raise ValueError(f'unknown choice: {choice}')
    role = canonical_role(role)
    _prune(state, now)
    asked = state['asked'].get(role)
    if not asked or asked['until'] <= now:
        return False
    if choice == CHOICE_SWITCH:
        if not asked['fallback']:
            raise ValueError('no fallback agent is available now: choose another option')
        state['choices'][role] = {'choice': CHOICE_SWITCH, 'agent': asked['fallback'],
                                  'provider': asked['provider'], 'until': asked['until'], 'at': now}
    elif choice == CHOICE_WAIT:
        state['choices'][role] = {'choice': CHOICE_WAIT, 'agent': None,
                                  'provider': asked['provider'], 'until': asked['until'], 'at': now}
    else:
        if not _percent(raise_to):
            raise ValueError('raise_to: a percentage between 1 and 100')
        readings = state['readings'].get(asked['provider'], {})
        used = max((readings[w]['used_percent'] for w in asked['windows'] if w in readings), default=0)
        if raise_to <= used:
            raise ValueError(f'the new limit must be higher than the quota already used ({_pct(used)})')
        pool = state['raised'].setdefault(asked['provider'], {})
        for window, reset in asked['windows'].items():
            pool[window] = {'resets_at': reset, 'limit': raise_to}
        state['choices'].pop(role, None)
    del state['asked'][role]
    return True


def record_choice(state_path, role, choice, *, now, raise_to=100):
    """Record the user's answer (switch / wait / raise) to the open question for `role`.

    Written atomically under the lock; an OSError (state file not readable or not writable) is
    raised, not swallowed, so the caller can tell the user that the answer was not saved.
    """
    return _update(state_path, lambda state: apply_choice(state, role, choice, now=now, raise_to=raise_to))


# ---------------------------------------------------------------------------------------------
# Sharing the work of a role (V35). Pure functions: the engine passes the readings and the clock.

WEEK = 7 * 86400
EVEN_PACE = 100 / WEEK      # percent for each second: the whole quota in a whole week
MIN_TIME_LEFT = 3600        # with a reset in a few minutes the quota left is as good as with one in an hour


def standings(state, usage, agents, settings, now, minimums=None):
    """How much each agent can still do: {agent: {'used', 'resets_at', 'limit_until', 'avoid_until'}}.

    ``used`` and ``resets_at``: the weekly quota, None if not known. ``limit_until``: end of the stop limit of the
    project (with "raise the limit" applied), None below it: no step may start. ``avoid_until``: also for a quota that
    is finished, or with less left than ``minimums`` ({agent: percent}): another agent is better.
    ``state`` (see ``load_state``) is changed, not saved."""
    _prune(state, now)
    known = _with_last_readings(state, normalize_usage(usage, now))
    out = {}
    for aid, provider in agents.items():
        windows = known.get(provider) or {}
        limited = {provider: {w: v for w, v in windows.items() if w in settings.windows}}
        limit = max((b[3] for b in _blocking(state, limited, provider, settings.stop_at(aid))), default=None)
        minimum = (minimums or {}).get(aid) or 0
        spent = [reset for used, reset in windows.values() if used >= 100 or 100 - used < minimum]
        used, reset = windows.get('week') or (None, None)
        out[aid] = {'used': used, 'resets_at': reset, 'limit_until': limit,
                    'avoid_until': max([*spent, *([limit] if limit else [])], default=None)}
    return out


def _known(standing, now):
    return bool(standing) and standing['used'] is not None and standing['resets_at'] > now


def spare(standing, now):
    """Weekly quota left for each second until the reset. Not known, or just reset: as much as the time that passes."""
    if not _known(standing, now):
        return EVEN_PACE
    return (100 - standing['used']) / max(standing['resets_at'] - now, MIN_TIME_LEFT)


def avoided_until(aid, table, now, away=None):
    """When ``aid`` can work again, None if it can now. ``away``: {agent: time} for other reasons."""
    ends = [t for t in ((table.get(aid) or {}).get('avoid_until'), (away or {}).get(aid)) if t is not None and t > now]
    return max(ends, default=None)


def pick(ids, table, now, away=None, busy=()):
    """(agent, True if it can work now): the one with the most quota to spare, a free one before a busy one. When nobody
    can work, the first that will. With the same quota the order of ``ids`` decides."""
    can = [aid for aid in ids if avoided_until(aid, table, now, away) is None]
    if can:
        return min(can, key=lambda aid: (aid in busy, -spare(table.get(aid), now))), True
    return min(ids, key=lambda aid: avoided_until(aid, table, now, away)), False


def state_of(aid, table, now, tz=None, away=None, busy=()):
    """What a person should know about one agent: '"a" has 70% left, resets Tue 23:00'."""
    standing = table.get(aid) or {}
    until = standing.get('avoid_until')
    if until and until > now:
        return f'"{aid}" is at its usage limit until {format_reset(until, now, tz)}'
    if avoided_until(aid, table, now, away) is not None:
        return f'"{aid}" is not available now'
    text = (f'"{aid}" has {_pct(round(100 - standing["used"], 1))} left, resets '
            f'{format_reset(standing["resets_at"], now, tz)}' if _known(standing, now)
            else f'the quota of "{aid}" is not known')
    return text + (' and is busy' if aid in busy else '')


def why_picked(chosen, ids, table, now, tz=None, away=None, busy=()):
    """Why ``pick`` chose an agent, for the log and the commands."""
    others = [aid for aid in ids if aid != chosen]
    rivals = [aid for aid in others if avoided_until(aid, table, now, away) is None and (aid in busy) <= (chosen in busy)]
    mine = spare(table.get(chosen), now)
    if not rivals:
        why = 'it is the only one that can take this work now'
    elif any(spare(table.get(aid), now) >= mine for aid in rivals):
        why = 'the quota to spare is the same, so the order in the settings decides'
    elif _known(table.get(chosen), now):
        why = 'it has the most weekly quota left for the time until its reset'
    else:
        why = 'the others have used their weekly quota faster than the week goes by'
    return f"{why} ({'; '.join(state_of(aid, table, now, tz, away, busy) for aid in (chosen, *others))})"


def balance_lines(record):
    """Who got the last work of each role and why, from ``service.json``. A damaged record shows nothing."""
    chosen = record.get('chosen') if isinstance(record, dict) else None
    lines = []
    for role in ROLES:
        last = chosen.get(role) if isinstance(chosen, dict) else None
        if isinstance(last, dict) and _text(last.get('text')) and _text(last.get('task')):
            lines.append(f"{last['task']}: {last['text']}")
    return lines
