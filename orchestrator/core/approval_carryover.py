"""Which approvals survive a new revision of the plan (R13).

An approval is kept only if nothing it was given for has changed: the full definition of its task, every task it
depends on, every task that depends on it (directly or not) and the mode of the plan. In doubt it is asked again.
Nothing is read or written here: the engine applies the result.
"""
import json
from typing import NamedTuple

from .plan import ancestors, same_role_names, tasks_by_id
from .util import canonical_json

NAMES = {'allowed_paths': 'allowed files', 'depends_on': 'dependencies', 'approval_required': 'required approvals',
         'validation': 'automatic checks'}


class Carryover(NamedTuple):
    """Every approval is in exactly one of the two, under the key it was saved with."""
    kept: dict       # key -> the record of the approval, as it was
    ask_again: dict  # key -> why it is not valid for the new plan, for the user


def _some(items, limit=5):
    return ', '.join(items[:limit]) + (f' and {len(items) - limit} more' if len(items) > limit else '')


def _changed_fields(old, new):
    """Unlike ``plan.delta``, a field that is missing is not the same as an empty one: without
    ``approval_required`` the autonomy level decides, with an empty one nothing is asked."""
    old, new = same_role_names(old), same_role_names(new)
    return sorted(k for k in set(old) | set(new)
                  if k not in old or k not in new or canonical_json(old[k]) != canonical_json(new[k]))


def _changes(old, new, changed_descriptions):
    """{task id: what happened to it, to be read after its name}, for the tasks that are not the same."""
    out = {}
    for tid in sorted(set(old) | set(new)):
        if tid not in new:
            out[tid] = 'was removed from the plan'
        elif tid not in old:
            out[tid] = 'was added to the plan'
        else:
            fields = [NAMES.get(f, f.replace('_', ' ')) for f in _changed_fields(old[tid], new[tid])]
            if fields:
                out[tid] = f'changed ({_some(fields)})'
            elif new[tid].get('description_file'):
                if changed_descriptions is None:
                    out[tid] = 'has a description file that was not checked for changes'
                elif tid in changed_descriptions:
                    out[tid] = 'changed (text of the description file)'
    return out


def _parse(key):
    """(revision, task id) of a saved approval, or None if the key is not one of the engine."""
    try:
        parts = json.loads(key)
    except (TypeError, ValueError, RecursionError):
        return None
    if (not isinstance(parts, list) or len(parts) != 4 or type(parts[0]) is not int
            or not all(isinstance(p, str) for p in parts[1:])):
        return None
    return parts[0], parts[1]


def carry_over(old_plan, new_plan, approvals, revision, changed_descriptions=None):
    """Divide the saved approvals into those still valid for ``new_plan`` and those to ask again.

    ``approvals``: the content of ``approvals.json``, {'[revision,task,approval,stage]': record}.
    ``revision``: the number of ``old_plan``. An approval of another revision was already lost: it never comes back.
    ``changed_descriptions``: ids of the tasks whose ``description_file`` has a different text now. The plan holds
    only the name of that file: with None (not checked) the tasks that have one count as changed.
    Both plans must be valid (``validate_plan``); ``old_plan`` can be None.
    """
    old_plan = old_plan or {'tasks': []}
    old, new = tasks_by_id(old_plan), tasks_by_id(new_plan)
    changes = _changes(old, new, changed_descriptions)
    before, after = ancestors(old_plan), ancestors(new_plan)
    # A dependency that exists in only one of the two plans counts too.
    prerequisites = {tid: before.get(tid, set()) | after.get(tid, set()) for tid in set(old) | set(new)}
    mode_changed = ('mode' in old_plan, old_plan.get('mode')) != ('mode' in new_plan, new_plan.get('mode'))

    def reason(key, record):
        parsed = _parse(key)
        if parsed is None or not isinstance(record, dict):
            return 'The saved approval cannot be read.'
        given_for, tid = parsed
        if given_for != revision:
            return f'The approval was given for revision {given_for} of the plan, not for revision {revision}.'
        if tid not in old and tid not in new:
            return f'Task {tid} is not in the plan.'
        if tid not in old or tid not in new:
            return f'Task {tid} {changes[tid]}.'
        parts = []
        if tid in changes:
            parts.append(f'Task {tid} {changes[tid]}.')
        needed = [f'{t} {changes[t]}' for t in sorted(prerequisites[tid]) if t in changes]
        if needed:
            parts.append(f'Task {tid} depends on tasks that are not the same: {_some(needed)}.')
        dependent = [f'{t} {changes[t]}' for t in changes if tid in prerequisites[t]]
        if dependent:
            parts.append(f'Tasks that depend on {tid} are not the same: {_some(dependent)}.')
        if mode_changed:
            parts.append('The mode of the plan changed.')
        return ' '.join(parts)

    result = Carryover({}, {})
    for key, record in (approvals or {}).items():
        why = reason(key, record)
        if why:
            result.ask_again[key] = why
        else:
            result.kept[key] = record
    return result
