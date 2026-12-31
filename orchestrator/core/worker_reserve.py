"""Fixed worker reserve for reviews, fixes and recovery (docs/V41-G07.md).

New development may use the workers that are not reserved; reviews, fixes and recovery may use them all.
Pure decision: the caller supplies the configuration, the running and waiting steps and the quota state.
Nothing here reads files, asks an AI service, looks at the time or changes the number of workers."""
from dataclasses import dataclass

DEVELOPMENT = 'development'  # the first development of a task
FIX = 'fix'                  # corrections after a review or a failed check
REVIEW = 'review'
RECOVERY = 'recovery'        # work resumed after an interruption
KINDS = (DEVELOPMENT, FIX, REVIEW, RECOVERY)
FIRST_ON_ONE_WORKER = (REVIEW, RECOVERY)


@dataclass(frozen=True)
class Decision:
    may_start: bool
    reason: str = ''  # plain English, for the user; empty when the step may start


START = Decision(True)


def _whole(name, value, minimum):
    if type(value) is not int or value < minimum:
        raise ValueError(f'{name}: must be a whole number, {minimum} or more')
    return value


def _kinds(name, values):
    values = tuple(values)
    for value in values:
        if value not in KINDS:
            raise ValueError(f'{name}: unknown kind of step {value!r}')
    return values


def _count(number, noun):
    return f"{number} {noun}{'' if number == 1 else 's'}"


def effective_reserve(total, reserve):
    """The workers really kept aside: one worker always stays open to development."""
    return min(_whole('reserve', reserve, 0), _whole('total', total, 1) - 1)


def decide(kind, *, total, reserve, running=(), waiting=(), quota_low=False):
    """May a step of this kind start now?

    ``running``: the kind of every step at work. ``waiting``: the kind of every other step that could start
    now if it had a worker; a step held for another reason must be left out, or it would hold development
    on a single worker for as long as it is held. ``quota_low``: the caller found the AI quota low."""
    _kinds('kind', (kind,))
    running, waiting = _kinds('running', running), _kinds('waiting', waiting)
    if type(quota_low) is not bool:
        raise ValueError('quota_low: must be true or false')
    kept = effective_reserve(total, reserve)

    if reserve == 0:
        # As without this module: reviews take no development slot, all the rest shares the slots.
        if kind == REVIEW or sum(k != REVIEW for k in running) < total:
            return START
        return Decision(False, f'waits for a free development slot (limit: {total})')

    if kind == DEVELOPMENT and quota_low:
        return Decision(False, 'waits: the AI quota is low, and what is left is kept for reviews, fixes and recovery')
    if len(running) >= total:
        return Decision(False, f"waits for a free worker ({_count(total, 'worker')} in total, all busy)")
    if kind != DEVELOPMENT:
        return START
    if total == 1:
        first = [k for k in FIRST_ON_ONE_WORKER if k in waiting]
        if first:
            return Decision(False, f"waits: there is only one worker, and waiting {' and '.join(first)} work goes first")
    elif running.count(DEVELOPMENT) >= total - kept:
        return Decision(False, f"waits: new development may use {_count(total - kept, 'worker')} of {total}; "
                               'the rest is reserved for reviews, fixes and recovery')
    return START
