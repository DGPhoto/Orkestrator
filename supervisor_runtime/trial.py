"""Judges a new engine during its trial (U06; R19 and D6 of the 4.1 roadmap): continue, confirm or return.

A pure function over what the caller saw: it reads no file, starts nothing and waits for nothing.

* Confirmed only on proof: every project at work reports healthy signals of the version on trial for long enough.
  Time that passes, a successful start or completed work are not a proof.
* Return to the previous version: a failed start, a wrong version, an unhealthy engine, a second crash, or no
  healthy signal in time.
* An AI service limit, a network failure, a blocked task or a decision of the person says nothing against the
  version: the trial goes on, for as long as needed.

Only the standard library; no engine imports.
"""
import math
from dataclasses import dataclass

from .manager import PROBATION_SECONDS

HEALTHY_SECONDS = 60                    # same as parent.SOAK_SECONDS (parent.py may import this module one day)
SILENCE_SECONDS = PROBATION_SECONDS     # longest wait for a healthy signal

CONTINUE, CONFIRM, RETURN = 'continue', 'confirm', 'return_to_previous'

ENGINE = 'engine'                       # also when nobody knows the cause
AI_SERVICE, NETWORK, TASK, OPERATOR = 'ai_service', 'network', 'task', 'operator'
ELSEWHERE = {AI_SERVICE: 'AI service limit', NETWORK: 'network failure', TASK: 'blocked task',
             OPERATOR: 'stopped or paused by the operator'}
START, HEALTH, EXIT, WORK = 'start', 'health', 'exit', 'work'
DETAIL_CHARS = 200


@dataclass(frozen=True)
class Signal:
    """One thing the caller saw. Use the functions below to make it."""
    kind: str
    at: float
    project: str
    ok: bool = True
    cause: str = ENGINE                 # of a signal that is not ok
    version: str = None
    detail: str = ''

    def __post_init__(self):
        if self.kind not in (START, HEALTH, EXIT, WORK):
            raise ValueError('unknown kind of signal: %r' % (self.kind,))
        if self.cause != ENGINE and self.cause not in ELSEWHERE:
            raise ValueError('unknown cause: %r' % (self.cause,))
        if type(self.ok) is not bool:
            raise ValueError('ok must be True or False')
        _number(self.at, 'at')


def start(at, project, ok, *, version=None, cause=ENGINE, detail=''):
    """Result of a start. ``version`` is the one that the engine says it is."""
    return Signal(START, at, project, ok, cause, version, detail)


def health(at, project, ok, *, version=None, cause=ENGINE, detail=''):
    """A look at a running engine. ``ok``: state, process, lock and heartbeat agree. Not ok with the cause ENGINE is
    a fault that was seen, not a signal still missing; with another cause it says what the project waits for."""
    return Signal(HEALTH, at, project, ok, cause, version, detail)


def ended(at, project, code, *, cause=ENGINE, detail=''):
    """The engine ended. Without another known cause it is a crash, whatever the exit code."""
    return Signal(EXIT, at, project, False, cause, None, ('exit %s. %s' % (code, detail or '')).strip())


def work(at, project, *, detail=''):
    """The project completed a piece of work."""
    return Signal(WORK, at, project, detail=detail)


@dataclass(frozen=True)
class Evidence:
    at: float
    project: str
    text: str


@dataclass(frozen=True)
class Verdict:
    decision: str                       # CONTINUE, CONFIRM or RETURN
    reason: str
    evidence: tuple = ()


def _number(value, name):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError('%s must be a finite number' % name)
    return value


def _seen(signal, text):
    detail = ' '.join(str(signal.detail or '').split())[:DETAIL_CHARS]
    return Evidence(signal.at, signal.project, text + (': ' + detail if detail else ''))


class _Project:
    """What the signals of one project say, read in order of time."""

    def __init__(self, since):
        self.running = False
        self.run_since = since
        self.anchor = since             # silence is counted from here
        self.block = None               # Evidence of the cause elsewhere that is still open
        self.first = self.last = None   # healthy signals without interruption
        self.extra = 0                  # a run after a crash must last longer than the one that crashed
        self.started = self.crashed = self.worked = self.ignored = None

    def forget_health(self):
        self.first = self.last = None

    def healthy_for(self):
        return self.last - self.first if self.last is not None else 0

    def facts(self):
        found = [x for x in (self.started, self.crashed, self.block, self.worked, self.ignored) if x]
        return sorted(found, key=lambda x: x.at)


def evaluate(version, signals, *, projects, started_at, clock, healthy_seconds=HEALTHY_SECONDS,
             silence_seconds=SILENCE_SECONDS):
    """Verdict on ``version``.

    signals: every Signal since the trial began, in any order (signals of the same instant: in the order they came).
    Those older than ``started_at`` are ignored.
    projects: names of the projects that should be at work now. With none, the version is not confirmed.
    started_at and the times of the signals are read from the same ``clock``.
    """
    if not version:
        raise ValueError('the version on trial is missing')
    for value, name in ((healthy_seconds, 'healthy_seconds'), (silence_seconds, 'silence_seconds')):
        if _number(value, name) <= 0:
            raise ValueError('%s must be more than 0' % name)
    started_at, now = _number(started_at, 'started_at'), _number(clock(), 'clock')
    if isinstance(projects, str):
        raise ValueError('projects must be a list of names')
    projects = list(dict.fromkeys(projects))
    seen = {name: _Project(started_at) for name in projects}
    crashes = []

    for signal in sorted(signals, key=lambda s: s.at):
        if signal.at < started_at:
            continue
        good = signal.ok or signal.kind == WORK
        if good and signal.at > now:
            continue                    # the clock went back: not a proof of anything
        project = seen.setdefault(signal.project, _Project(started_at))

        if not good and signal.cause != ENGINE:
            project.block = _seen(signal, ELSEWHERE[signal.cause])
            if signal.kind != HEALTH:
                project.running = False
            if signal.kind != HEALTH or signal.cause == OPERATOR:
                project.forget_health()     # another run, or a pause: the proof begins again

        elif signal.kind == START:
            if not signal.ok:
                return Verdict(RETURN, 'the new version did not start',
                               (*crashes, _seen(signal, 'the start failed')))
            if signal.version is not None and signal.version != version:
                return Verdict(RETURN, 'another version started instead of the one on trial', (
                    *crashes, _seen(signal, 'version %s expected, %s started' % (version, signal.version))))
            if not project.running or project.block:
                project.anchor = signal.at
            project.running, project.run_since, project.block = True, signal.at, None
            project.forget_health()
            project.started = _seen(signal, 'the engine started')

        elif signal.kind == EXIT:
            project.crashed = _seen(signal, 'the engine ended unexpectedly')
            crashes.append(project.crashed)
            if len(crashes) > 1:
                return Verdict(RETURN, 'the new version ended unexpectedly more than once', tuple(crashes))
            project.extra = signal.at - project.run_since
            if project.block:           # the time of the block is not silence of the engine
                project.anchor = signal.at
            project.running, project.block = False, None
            project.forget_health()

        elif signal.kind == WORK:
            project.worked = _seen(signal, 'work completed')
            if project.block:           # it is over: from now on silence counts again
                project.anchor, project.block = signal.at, None

        elif not signal.ok:
            return Verdict(RETURN, 'the new version is not healthy',
                           (*crashes, _seen(signal, 'the health check found a fault')))

        elif signal.version != version or not project.running:
            project.ignored = _seen(signal, 'healthy signal ignored, %s' % (
                'the engine was not running' if signal.version == version
                else 'version %s' % (signal.version or 'not reported')))

        else:
            if project.last is None or signal.at - project.last >= silence_seconds:
                project.first = signal.at
            project.last = project.anchor = signal.at
            project.block = None

    if not projects:
        return Verdict(CONTINUE, 'no project is at work: the new version has not been tried', tuple(crashes))

    # A crash also counts when its project is not at work any more.
    found = [crash for crash in crashes if crash.project not in projects]
    silent, missing = [], []
    for name in projects:
        project = seen[name]
        found += project.facts()
        if project.last is not None:
            found.append(Evidence(project.last, name, 'healthy signals of the version on trial for %d seconds'
                                  % project.healthy_for()))
        quiet = now - project.anchor
        needed = healthy_seconds + project.extra
        if not project.block and quiet >= silence_seconds:
            silent.append(Evidence(now, name, 'no healthy signal for %d seconds' % quiet))
        elif project.last is None or quiet >= silence_seconds:
            missing.append(Evidence(now, name, 'no recent healthy signal'))
        elif project.healthy_for() < needed:
            missing.append(Evidence(now, name, 'healthy for %d of %d seconds'
                                    % (project.healthy_for(), math.ceil(needed))))
    if silent:
        return Verdict(RETURN, 'the new version gave no healthy signal in time', (*found, *silent))
    if missing:
        blocked = any(seen[name].block for name in projects)
        return Verdict(CONTINUE, 'a project is waiting for a cause that is not the engine' if blocked
                       else 'the new version has not been healthy for long enough yet', (*found, *missing))
    return Verdict(CONFIRM, 'the new version was healthy in every project at work', tuple(found))
