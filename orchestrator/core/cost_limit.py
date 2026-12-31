"""Cost limits (G01): recorded spending by task and by calendar day, and whether another AI step may start.

Pure functions: the caller passes the records, the limits and the clock. A record is a mapping with ``task``,
``ts`` (when the step ended: epoch seconds or ISO text) and ``cost_usd``. The rules are in docs/V41-G01.md.
"""
import datetime as dt
import math
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from .telemetry import epoch

TASK, DAY = 'task', 'day'


@dataclass(frozen=True)
class Spend:
    """Recorded spending. ``unknown_steps`` are steps whose cost is not part of ``usd``."""
    usd: float = 0.0
    known_steps: int = 0
    unknown_steps: int = 0


@dataclass(frozen=True)
class Decision:
    """``scope``, ``spent_usd`` and ``limit_usd`` describe the limit that was reached; None when allowed.

    ``resume_at`` (epoch seconds) is when a daily wait ends; a task wait has none.
    ``task`` and ``day`` are always filled in, so the spending can be shown before a limit is reached.
    """
    allowed: bool
    task: Spend
    day: Spend
    scope: str = None
    spent_usd: float = None
    limit_usd: float = None
    resume_at: float = None


def _amount(value):
    """A finite amount of zero or more, or None. True and False are not amounts."""
    if type(value) not in (int, float):
        return None
    try:
        return value if math.isfinite(value) and value >= 0 else None
    except OverflowError:  # an integer too large for a float
        return None


def _spend(costs):
    known = [c for c in map(_amount, costs) if c is not None]
    # Added as decimal text: with plain float addition ten steps of 0.10 stay just below a limit of 1.00.
    return Spend(float(sum((Decimal(str(c)) for c in known), Decimal(0))), len(known), len(costs) - len(known))


def _group(records, key):
    groups = defaultdict(list)
    for record in records:
        groups[key(record)].append(record.get('cost_usd'))
    return {name: _spend(costs) for name, costs in groups.items()}


def _date(ts, tz):
    """Calendar day of a persisted time in ``tz`` (None: the zone of this computer), or None if unreadable."""
    at = epoch(ts)
    if at is None:
        return None
    try:
        return dt.datetime.fromtimestamp(at, dt.timezone.utc).astimezone(tz).date()
    except (OverflowError, OSError, ValueError):
        return None


def spend_by_task(records):
    """``{task id: Spend}``."""
    return _group(records, lambda record: record.get('task'))


def spend_by_day(records, tz=None):
    """``{date: Spend}``. Steps without a readable time are under None."""
    return _group(records, lambda record: _date(record.get('ts'), tz))


def _limit(name, value):
    if value is not None and _amount(value) is None:
        raise ValueError(f'{name} must be a number of zero or more, or null for no limit')
    return value


def decide(records, task_id, clock, *, task_limit_usd=None, day_limit_usd=None, tz=None):
    """Whether another AI step of ``task_id`` may start now. A reached limit is a wait, never an exception.

    The task limit comes first: when both are reached, the end of the day would not release the task.
    Only an invalid limit raises ValueError: ignoring it would silently remove the protection.
    """
    task_limit = _limit('task_limit_usd', task_limit_usd)
    day_limit = _limit('day_limit_usd', day_limit_usd)
    records = list(records)
    today = dt.datetime.fromtimestamp(clock.now(), dt.timezone.utc).astimezone(tz).date()
    task = spend_by_task(records).get(task_id, Spend())
    days = spend_by_day(records, tz)
    day, undated = days.get(today, Spend()), days.get(None, Spend())
    # A step without a readable time may belong to today: report it, do not guess.
    day = Spend(day.usd, day.known_steps, day.unknown_steps + undated.known_steps + undated.unknown_steps)
    if task_limit is not None and task.usd >= task_limit:
        return Decision(False, task, day, TASK, task.usd, task_limit)
    if day_limit is not None and day.usd >= day_limit:
        midnight = dt.datetime.combine(today + dt.timedelta(days=1), dt.time.min, tzinfo=tz)
        return Decision(False, task, day, DAY, day.usd, day_limit, midnight.timestamp())
    return Decision(True, task, day)
