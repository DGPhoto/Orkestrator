"""Durable record of one engine update: its phases, and what to do next after a crash (docs/V41-U01.md).

Only the standard library and local.py: nothing here depends on the engine that is being replaced.

Each phase is saved BEFORE its work is done, and that work can be repeated safely. So the last saved phase
always gives one next action. Nothing is kept in memory: every call reads the file again, so a save that failed
half way cannot leave a caller with a different idea of the phase. Whoever writes holds the update lock.
"""
import json
import math
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .local import read, write

SCHEMA = 1
JOURNAL_FILE = 'engine-update.json'

REQUESTED = 'requested'
DRAINING = 'draining'
SAFE_POINT = 'safe_point_reached'
INSTALLING = 'installing'
TRIAL = 'trial'
CONFIRMED = 'confirmed'
RETURNED = 'returned_to_previous'
REFUSED = 'refused'

# Until the installation begins an update can be refused; from then on it is confirmed or goes back.
TRANSITIONS = {
    REQUESTED: (DRAINING, REFUSED),
    DRAINING: (SAFE_POINT, REFUSED),
    SAFE_POINT: (INSTALLING, DRAINING, REFUSED),   # back to draining: something started working again
    INSTALLING: (TRIAL, RETURNED),
    TRIAL: (CONFIRMED, RETURNED),
    CONFIRMED: (),
    RETURNED: (),
    REFUSED: (),
}
PHASES = tuple(TRANSITIONS)
FINAL = tuple(phase for phase, following in TRANSITIONS.items() if not following)

# Next actions.
NOTHING = 'nothing'                        # no update was ever requested
NO_UPDATE = 'no_update'                    # the journal cannot be trusted: install nothing, tell the person why
DRAIN = 'drain'
WAIT_SAFE_POINT = 'wait_for_safe_point'
CHECK_SAFE_POINT = 'check_safe_point'      # check it again, then save installing (or draining)
INSTALL = 'install'
CONTINUE_TRIAL = 'continue_trial'
USE_NEW = 'use_new_version'
USE_OLD = 'use_old_version'
ACTIONS = {
    REQUESTED: DRAIN,
    DRAINING: WAIT_SAFE_POINT,
    SAFE_POINT: CHECK_SAFE_POINT,
    INSTALLING: INSTALL,
    TRIAL: CONTINUE_TRIAL,
    CONFIRMED: USE_NEW,
    RETURNED: USE_OLD,
    REFUSED: USE_OLD,
}

_SHA = re.compile(r'[0-9a-f]{40,64}')
_MISSING = object()


class JournalError(ValueError):
    """The journal was not changed."""


class IllegalTransition(JournalError):
    """The update cannot go from its present phase to the requested one."""


class JournalUnreadable(JournalError):
    """The journal cannot be read or is damaged. It is never overwritten."""


@dataclass(frozen=True)
class Reading:
    """What the journal says: always exactly one action, with the reason for it."""
    action: str
    reason: str
    phase: Optional[str] = None
    old_version: Optional[dict] = None
    new_version: Optional[dict] = None
    record: Optional[dict] = None      # the whole journal, None if missing or not readable

    @property
    def readable(self):
        return self.action != NO_UPDATE


def _check_versions(old, new):
    for name, version in (('old', old), ('new', new)):
        if not isinstance(version, dict) or not isinstance(version.get('tag'), str) or not version['tag'].strip():
            raise ValueError('the %s version has no tag' % name)
    if not isinstance(new.get('sha'), str) or not _SHA.fullmatch(new['sha']):
        raise ValueError('the new version has no full commit id')
    if old['tag'] == new['tag']:
        raise ValueError('the old and the new version are the same')


def _check_entry(entry):
    if not isinstance(entry, dict):
        raise ValueError('a transition is not a record')
    when = entry.get('time')
    if isinstance(when, bool) or not isinstance(when, (int, float)) or not math.isfinite(when):
        raise ValueError('a transition has no valid time')
    if not isinstance(entry.get('reason'), str) or not entry['reason'].strip():
        raise ValueError('a transition has no reason')
    if not isinstance(entry.get('evidence'), dict) or not entry['evidence']:
        raise ValueError('a transition has no evidence')
    _check_versions(entry.get('old_version'), entry.get('new_version'))


def _check(record):
    """ValueError unless the record tells one possible story from the request to the present phase."""
    if not isinstance(record, dict):
        raise ValueError('it is not a journal')
    if type(record.get('schema')) is not int or record['schema'] != SCHEMA:
        raise ValueError('its format is not known to this version of the supervisor')
    if not isinstance(record.get('update_id'), str) or not record['update_id']:
        raise ValueError('the update has no identifier')
    entries = record.get('transitions')
    if not isinstance(entries, list) or not entries:
        raise ValueError('it has no transitions')
    following = (REQUESTED,)
    for entry in entries:
        _check_entry(entry)
        phase = entry.get('phase')
        if phase not in following:
            raise ValueError('its phases are not in a possible order')
        if any(entry[key] != entries[0][key] for key in ('old_version', 'new_version')):
            raise ValueError('the versions change during the update')
        following = TRANSITIONS[phase]


class UpdateJournal:
    def __init__(self, path, *, clock=time.time, new_id=lambda: uuid.uuid4().hex):
        self.path = Path(path)
        self.last_path = self.path.with_name(self.path.stem + '.last' + self.path.suffix)
        self.clock, self.new_id = clock, new_id

    def read(self):
        """The Reading of the file as it is now. It never raises for a missing, damaged or locked file."""
        try:
            record = read(self.path, _MISSING)
            if record is _MISSING:
                return Reading(NOTHING, 'No engine update was requested.')
            _check(record)
        except OSError as ex:
            return self._no_update('cannot be read (%s)' % (ex.strerror or type(ex).__name__))
        except RecursionError:
            return self._no_update('is damaged: it is not a journal')
        except ValueError as ex:
            why = 'it is not complete JSON text' if isinstance(ex, (json.JSONDecodeError, UnicodeError)) else str(ex)
            return self._no_update('is damaged: ' + why)
        last = record['transitions'][-1]
        return Reading(ACTIONS[last['phase']], last['reason'], last['phase'], last['old_version'],
                       last['new_version'], record)

    def _no_update(self, problem):
        return Reading(NO_UPDATE, 'No engine update will be installed: the update journal %s %s.' % (self.path, problem))

    def request(self, old_version, new_version, *, reason, evidence):
        """Begin the record of a new update. The one before must be finished; a copy of it is kept."""
        now = self._readable()
        if now.phase is not None and now.phase not in FINAL:
            raise IllegalTransition('another engine update is not finished: it is in phase ' + now.phase)
        entry = self._entry(REQUESTED, old_version, new_version, reason, evidence)
        if now.record:
            write(self.last_path, now.record)      # first: a crash here leaves the finished update in place
        return self._save({'schema': SCHEMA, 'update_id': self.new_id(), 'transitions': [entry]})

    def advance(self, phase, *, reason, evidence):
        """Save the next phase; do its work only after this returns. If it raises OSError, read() again:
        the phase on the disk, old or new, is the right one."""
        now = self._readable()
        if now.phase is None:
            raise IllegalTransition('no engine update was requested')
        if phase not in TRANSITIONS[now.phase]:
            raise IllegalTransition('an engine update cannot go from %s to %s' % (now.phase, phase))
        entry = self._entry(phase, now.old_version, now.new_version, reason, evidence)
        return self._save({**now.record, 'transitions': [*now.record['transitions'], entry]})

    def _readable(self):
        now = self.read()
        if not now.readable:
            raise JournalUnreadable(now.reason)
        return now

    def _entry(self, phase, old, new, reason, evidence):
        entry = {'phase': phase, 'time': self.clock(), 'old_version': old, 'new_version': new,
                 'reason': reason, 'evidence': evidence}
        try:
            _check_entry(entry)
            # Everything that cannot be written is refused here, before any file is touched.
            text = json.dumps(entry, ensure_ascii=False, allow_nan=False)
            text.encode('utf-8')
            return json.loads(text)
        except (TypeError, ValueError, RecursionError) as ex:
            raise JournalError('this step of the update cannot be recorded: %s' % ex) from ex

    def _save(self, record):
        _check(record)
        write(self.path, record)
        return self.read()
