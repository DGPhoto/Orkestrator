"""What an agent declares about itself, and whether a task suits it (docs/V41-M07.md).

The declaration is the optional group ``agents.<name>.declared`` of project.json. It is neither the list
``agents.<name>.capabilities`` ("code", "review") nor the section ``capabilities`` of the plan (R03), which
lists skills and MCP services. Pure functions: no files, no clock, no processes.
"""
import math
import sys
from fractions import Fraction
from typing import NamedTuple

from .roles import AUTHOR, REVIEWER, canonical_role

FIELD = 'declared'
CONTEXT, TOOLS, EDIT, READ_ONLY = FIELDS = ('context_tokens', 'tools', 'edit_files', 'read_only_review')

SUITABLE, UNSUITABLE, UNKNOWN = 'suitable', 'unsuitable', 'unknown'

# A rough average, the same for all models: the real number depends on the model and on the text.
BYTES_PER_TOKEN = 4

# What each role cannot do without: field, reason if it is false, reason if it is not declared
NEEDS = {
    AUTHOR: (EDIT, 'the agent cannot edit files, and the author of a task must',
             'the agent does not declare whether it can edit files'),
    REVIEWER: (READ_ONLY, 'the agent has no read-only mode, and a reviewer must not change files',
               'the agent does not declare whether it can review in read-only mode'),
}


class Verdict(NamedTuple):
    status: str
    reason: str

    @property
    def allowed(self):
        """Only a proved obstacle excludes an agent: what is unknown is handled as it was without declarations."""
        return self.status != UNSUITABLE


def problems(declared, path=FIELD):
    """Texts about what is wrong in a declaration, in the form used for the settings. [] = valid or absent."""
    if declared is None:
        return []
    if not isinstance(declared, dict):
        return [f'{path}: a group of settings is required']
    out = [f'{path}.{name}: unknown setting (known: {", ".join(FIELDS)})'
           for name in sorted(map(str, declared.keys() - set(FIELDS)))]
    size = declared.get(CONTEXT)
    if size is not None and not (type(size) is int and size > 0):
        out.append(f'{path}.{CONTEXT}: a whole number of tokens greater than 0')
    return out + [f'{path}.{name}: true or false' for name in (TOOLS, EDIT, READ_ONLY)
                  if declared.get(name) is not None and type(declared[name]) is not bool]


def _known_weight(weight):
    """The rule of the Planner for ``estimate``: a positive, finite number of points."""
    return type(weight) in (int, float) and 0 < weight <= sys.float_info.max


def _known_size(size):
    return type(size) is int and size >= 0


def needed_tokens(weight, mandate_bytes):
    """Estimated context for a task: its mandate plus the material that its weight stands for.

    The Planner counts one point for each ``BYTES_PER_POINT`` bytes of the files to work on. A part that is
    not known counts 0, so the result is then a minimum."""
    from ..planner.estimates import BYTES_PER_POINT  # here: the Planner imports modules of the core
    size = Fraction(mandate_bytes if _known_size(mandate_bytes) else 0)
    if _known_weight(weight):
        size += Fraction(weight) * BYTES_PER_POINT
    return math.ceil(size / BYTES_PER_TOKEN)


def evaluate(declared, role, weight=None, mandate_bytes=None):
    """Verdict on an agent for a task.

    ``declared``: the group of the settings, or None; ``role``: author (or coder, its earlier name) or reviewer;
    ``weight``: points of the task as calculated by the Planner; ``mandate_bytes``: size of the mandate in UTF-8.
    None = not known. Every reason of the resulting status is given, not only the first."""
    role = canonical_role(role)
    if role not in NEEDS:
        raise ValueError(f'unknown role: {role!r}')
    wrong = problems(declared)
    if wrong:
        return Verdict(UNKNOWN, 'the declaration of the agent is not valid: ' + '; '.join(wrong))
    declared = {k: v for k, v in (declared or {}).items() if v is not None}
    if not declared:
        return Verdict(UNKNOWN, 'the agent declares no limits')

    against, unsure = [], []
    field, cannot, undeclared = NEEDS[role]
    if field not in declared:
        unsure.append(undeclared)
    elif not declared[field]:
        against.append(cannot)

    if TOOLS not in declared:
        unsure.append('the agent does not declare whether it can use tools')
    elif not declared[TOOLS]:
        unsure.append('the agent cannot use tools: it may be unable to open files or run checks by itself')

    context = declared.get(CONTEXT)
    if context is None:
        unsure.append('the agent does not declare the size of its context')
    else:
        need = needed_tokens(weight, mandate_bytes)
        missing = [text for text, known in (('the weight of the task', _known_weight(weight)),
                                            ('the size of the mandate', _known_size(mandate_bytes))) if not known]
        if need > context:
            against.append(f'the task is too large: it needs {"at least" if missing else "about"} {need} tokens '
                           f'and the agent declares a context of {context}')
        elif missing:
            unsure.append(f'{" and ".join(missing)} {"are" if len(missing) > 1 else "is"} not known')

    if against:
        return Verdict(UNSUITABLE, '; '.join(against))
    if unsure:
        return Verdict(UNKNOWN, '; '.join(unsure))
    return Verdict(SUITABLE, f'the task needs about {need} tokens of the {context} declared, '
                             f'and the agent can work as {role}')
