"""When an engine may be replaced: safe point, drain and the records exchanged about them (docs/V41-U03.md).

Pure functions: no files, no clock, no processes. The caller supplies what it saw and the time. Nothing here
ends a process or cancels a step: the safe point is waited for, never forced. What is not known counts as an
obstacle, never as a go-ahead.

The supervisor is the only writer of the request, each engine of its own acknowledgement.
"""
from .util import OrchestratorError

SCHEMA = 1
REQUEST, ACK = 'drain_request', 'drain_ack'

# Actions of a request: DRAIN -> INSTALL -> DONE, or DRAIN -> CANCEL
DRAIN, CANCEL, INSTALL, DONE = 'DRAIN', 'CANCEL', 'INSTALL', 'DONE'
ACTIONS = (DRAIN, CANCEL, INSTALL, DONE)

# States of an acknowledgement
DRAINING, SAFE, RESUMED = 'DRAINING', 'SAFE', 'RESUMED'

# Kinds of obstacle
STEP, PROCESS, CLONE, INTEGRATION, UNKNOWN = 'step', 'process', 'clone', 'integration', 'unknown'
KINDS = (STEP, PROCESS, CLONE, INTEGRATION, UNKNOWN)
SECTIONS = ('jobs', 'processes', 'clones', 'integrations')


class DrainError(OrchestratorError):
    """The requested change of the drain is not allowed."""


# --- safe point
def _blocker(project, kind, name, detail):
    return {'project': project, 'kind': kind, 'name': name, 'detail': detail}


def _obstacle(project, section, entry):
    """The obstacle described by one entry of the snapshot, or None if the entry is proved harmless."""
    if not isinstance(entry, dict):
        return _blocker(project, UNKNOWN, section, f'entry not readable: {entry!r}')
    if section == 'jobs':
        return _blocker(project, STEP, str(entry.get('task') or 'unknown task'),
                        f"step {entry.get('step') or 'unknown'} is running")
    if section == 'processes':
        owner = entry.get('owner') or 'unknown task'
        return _blocker(project, PROCESS, str(entry.get('marker') or 'unknown process'),
                        f"process of {owner} not proved to have ended: {entry.get('reason') or 'no detail'}")
    if section == 'clones':
        busy = entry.get('busy')
        if busy is False:
            return None
        name = str(entry.get('path') or 'unknown clone')
        if busy is not True:
            return _blocker(project, CLONE, name, 'it is not known whether the clone is in use')
        return _blocker(project, CLONE, name, f"clone in use by {entry.get('used_by') or 'unknown'}")
    return _blocker(project, INTEGRATION, str(entry.get('task') or 'unknown task'),
                    f"merge into {entry.get('branch') or 'unknown branch'} is not finished")


def blockers(snapshot, project=''):
    """Everything that keeps one project from the safe point, in the order of the snapshot. [] = reached."""
    if not isinstance(snapshot, dict):
        return [_blocker(project, UNKNOWN, 'snapshot', 'the state of the project is not known')]
    out = []
    for section in SECTIONS:
        entries = snapshot.get(section)
        if not isinstance(entries, (list, tuple)):
            out.append(_blocker(project, UNKNOWN, section, 'missing from the snapshot or not readable'))
            continue
        out += [b for b in (_obstacle(project, section, entry) for entry in entries) if b]
    return out


def global_safe_point(projects):
    """``projects``: name -> snapshot, for every project that shares the installation (None = state not known).

    Returns {'reached': bool, 'blockers': [...]}; the list is complete, not only the first obstacle.
    """
    if not isinstance(projects, dict):
        found = [_blocker('', UNKNOWN, 'projects', 'the list of projects is not known')]
    else:
        found = [b for name in sorted(projects) for b in blockers(projects[name], name)]
    return {'reached': not found, 'blockers': found}


# --- request (written by the supervisor)
def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _record(value, kind):
    return (isinstance(value, dict) and type(value.get('schema')) is int and value['schema'] == SCHEMA
            and value.get('kind') == kind and _text(value.get('update')))


def valid_request(request):
    return _record(request, REQUEST) and request.get('action') in ACTIONS


def _need(request, *actions):
    if not valid_request(request):
        raise DrainError('The update request is not readable.')
    if request['action'] not in actions:
        raise DrainError(f"Not possible: update {request['update']} is at {request['action']}.")


def request_drain(update, now, previous=None):
    """Request of a new update. ``previous``: the request on record, if any; it must be over.

    Each attempt needs a new id, also after a cancel: otherwise an acknowledgement of the first attempt
    would be good for the second.
    """
    if not _text(update):
        raise DrainError('The update needs an id.')
    if previous is not None:
        _need(previous, CANCEL, DONE)
        if previous['update'] == update:
            raise DrainError(f'Update id {update} was already used.')
    return {'schema': SCHEMA, 'kind': REQUEST, 'update': update, 'action': DRAIN, 'at': now}


def cancel(request, now):
    """Give up the update: normal starts come back. Allowed only before the installation begins."""
    _need(request, DRAIN, CANCEL)
    return dict(request) if request['action'] == CANCEL else {**request, 'action': CANCEL, 'at': now}


def begin_install(request, acks, projects, now):
    """From DRAIN to INSTALL, if every project confirms the safe point for this update.

    ``projects``: names of all the projects involved, read now; ``acks``: name -> acknowledgement.
    From here on the update can no longer be cancelled.
    """
    _need(request, DRAIN)
    waiting = []
    for name in sorted(projects):
        ack = acks.get(name)
        why = ack_refusal(request, ack, name)
        if not why and ack['state'] != SAFE:
            why = 'safe point not reached'
        if why:
            waiting.append(f'{name}: {why}')
    if waiting:
        raise DrainError('The update cannot be installed yet. ' + '; '.join(waiting))
    return {**request, 'action': INSTALL, 'at': now}


def finish(request, now):
    """The installation is over, with the new version or back on the earlier one: normal starts come back."""
    _need(request, INSTALL, DONE)
    return dict(request) if request['action'] == DONE else {**request, 'action': DONE, 'at': now}


# --- engine
def starts_allowed(request):
    """May the engine start a new step? ``request`` is None only if there is no request at all.

    It looks at the drain only: stop, pause and the other holds of the engine still apply. A request that
    cannot be read holds the starts. Running steps are never touched.
    """
    return request is None or (valid_request(request) and request['action'] in (CANCEL, DONE))


def acknowledge(request, snapshot, project, now):
    """Answer of the engine of ``project``. Take the snapshot after the starts have been held."""
    _need(request, *ACTIONS)
    if not _text(project):
        raise DrainError('The answer needs the name of the project.')
    held = not starts_allowed(request)
    found = blockers(snapshot, project) if held else []
    state = RESUMED if not held else DRAINING if found else SAFE
    return {'schema': SCHEMA, 'kind': ACK, 'update': request['update'], 'project': project, 'state': state,
            'blockers': found, 'at': now}


# --- supervisor
def ack_refusal(request, ack, project):
    """Why ``ack`` is not a valid answer of ``project`` to ``request``, or None if it is."""
    if not valid_request(request):
        return 'the update request is not readable'
    if ack is None:
        return 'no answer yet'
    if not _record(ack, ACK):
        return 'the answer is not readable'
    if ack['update'] != request['update']:
        return f"the answer is for another update ({ack['update']})"
    if ack.get('project') != project:
        return 'the answer is of another project'
    state, found = ack.get('state'), ack.get('blockers')
    if state not in (DRAINING, SAFE, RESUMED) or not isinstance(found, list) or bool(found) != (state == DRAINING):
        return 'the answer is not consistent'
    if (state == RESUMED) != starts_allowed(request):
        return 'the answer is for an earlier phase of the update'
    return None
