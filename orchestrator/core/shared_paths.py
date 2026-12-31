"""Files that several tasks may extend at the same time, and approved extensions of a task (docs/V41-M22.md).

Pure functions: no files, no Git, no clock. The caller supplies the contents and the time.

A shared file is declared in the plan, in every task that extends it. The plan is changed only by a person with
the right role, so an agent cannot declare one. An agent may ask for an extension of its task, never approve it.
"""
import fnmatch

from .util import OrchestratorError, canonical_json, sha256_bytes

FIELD = 'shared_append_paths'
SCHEMA = 1
EXTENSION = 'scope_extension'
_REQUEST_FIELDS = ('schema', 'kind', 'task', 'repository', 'allowed_paths', 'paths', 'reason', 'asked_by', 'asked_at')


class SharedPathError(OrchestratorError):
    """The extension cannot be asked for, approved or applied."""


# --- declaration in the plan
def _exact(path):
    from .plan import _valid_scope_path  # plan imports this module
    return _valid_scope_path(path) and not any(ch in path for ch in '*?[')


def declared(task):
    """Files the task shares in append-only mode. Values that are not exact names share nothing."""
    value = task.get(FIELD)
    return {p for p in value if _exact(p)} if isinstance(value, list) else set()


def declaration_problems(task):
    """What is wrong in the declaration of the task ([] if it is absent or valid)."""
    if FIELD not in task:
        return []
    value = task[FIELD]
    if not isinstance(value, list):
        return [f'{FIELD} must be a list of files']
    out = [f'{FIELD}: use the exact path of one file, without wildcards: {p!r}' for p in value if not _exact(p)]
    if not out and len(set(value)) != len(value):
        out.append(f'{FIELD}: a file is listed twice')
    return out


def unused(task):
    """Shared files that the task may not change: the declaration has no effect."""
    patterns = task.get('allowed_paths') or []
    return sorted(p for p in declared(task) if not any(fnmatch.fnmatchcase(p, a) for a in patterns))


def shared_by(t, u):
    """Files that both tasks declare: one declaration alone is not enough."""
    return declared(t) & declared(u)


# --- check of a candidate
def _lines(data):
    """Lines with their ending. Only a line feed ends a line, as in Git."""
    parts = data.split(b'\n')
    return [part + b'\n' for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def addition_problem(name, before, after):
    """Why the change of ``name`` is not only an addition of lines, or None if it is.

    ``before``, ``after``: contents in bytes, None if the file does not exist. New lines may be anywhere; every
    earlier line must still be there, identical and in the same order.
    """
    if before is None and after is None:
        return None
    if after is None:
        return f'{name}: this file is shared between tasks and cannot be deleted'
    if b'\0' in after or b'\0' in (before or b''):
        return f'{name}: this file is shared between tasks and must be plain text'
    new = iter(_lines(after))
    for line in _lines(before or b''):
        # The last line may have no line ending: adding one, in order to continue after it, is not an edit.
        same = {line} if line.endswith(b'\n') else {line, line + b'\n', line + b'\r\n'}
        if not any(other in same for other in new):  # goes on from the line after the previous match
            return (f'{name}: this file is shared between tasks: add new lines only, '
                    'without changing, moving or deleting the existing ones')
    return None


def candidate_problems(task, before, after):
    """Refusals for all the shared files of the task ([] = accepted).

    ``before``, ``after``: functions from a file name to its contents in bytes (None if it does not exist), at the
    version the candidate starts from and at the candidate.
    """
    found = (addition_problem(name, before(name), after(name)) for name in sorted(declared(task)))
    return [problem for problem in found if problem]


# --- extension of a task, approved by a person
def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _task(plan, task_id):
    from .plan import tasks_by_id
    task = tasks_by_id(plan).get(task_id)
    if task is None:
        raise SharedPathError(f'The task does not exist: {task_id}')
    return task


def _fingerprint(request):
    return sha256_bytes(canonical_json({k: request.get(k) for k in _REQUEST_FIELDS}).encode('utf-8'))


def _need_request(request):
    if not (isinstance(request, dict) and type(request.get('schema')) is int and request['schema'] == SCHEMA
            and request.get('kind') == EXTENSION and set(_REQUEST_FIELDS) <= set(request)):
        raise SharedPathError('The request to extend the task is not readable.')


def _need_approver(config, who):
    if (not isinstance(who, str) or who not in config.data['governance']['humans']
            or not config.can_approve_plan(who)):
        raise SharedPathError(f'{who!r} cannot approve the extension of a task: '
                              'a person who may approve the plan is needed')


def request_extension(plan, task_id, paths, reason, asked_by, now):
    """Request to add ``paths`` to the allowed paths of a task. It changes nothing until a person approves it."""
    from .plan import with_scope_added
    task = _task(plan, task_id)
    if not isinstance(paths, (list, tuple)) or not paths:
        raise SharedPathError(f'{task_id}: name at least one path to add')
    with_scope_added(plan, task_id, paths)  # refuses paths that are not valid or already allowed
    if len(set(paths)) != len(paths):
        raise SharedPathError(f'{task_id}: a path is listed twice')
    if not _text(reason):
        raise SharedPathError('A reason is required.')
    return {'schema': SCHEMA, 'kind': EXTENSION, 'task': task_id, 'repository': task.get('repository'),
            'allowed_paths': list(task['allowed_paths']), 'paths': list(paths), 'reason': reason.strip(),
            'asked_by': asked_by, 'asked_at': now, 'approval': None}


def approve_extension(request, who, config, now):
    """The request with the approval of ``who``, to be saved. ``who`` must come from a verified command."""
    _need_request(request)
    _need_approver(config, who)
    if request.get('approval') is not None:
        raise SharedPathError('The request has already been approved.')
    return {**request, 'approval': {'by': who, 'at': now, 'request': _fingerprint(request)}}


def extended_plan(plan, request, config):
    """New plan with the approved extension; the plan received is not changed.

    Applying the same request again gives the same plan, so a restart in the middle does no harm.
    """
    from .plan import with_scope_added
    _need_request(request)
    tid, approval = request['task'], request.get('approval')
    if not isinstance(approval, dict) or not _text(approval.get('at')):
        raise SharedPathError(f'{tid}: the extension needs the approval of a person')
    _need_approver(config, approval.get('by'))
    if approval.get('request') != _fingerprint(request):
        raise SharedPathError(f'{tid}: the request changed after it was approved. Ask for a new approval.')
    task = _task(plan, tid)
    if task.get('repository') == request['repository']:
        if task['allowed_paths'] == request['allowed_paths'] + request['paths']:
            return with_scope_added(plan, tid, [])
        if task['allowed_paths'] == request['allowed_paths']:
            return with_scope_added(plan, tid, request['paths'])
    raise SharedPathError(f'{tid}: the task changed after the request. Ask for a new approval.')
