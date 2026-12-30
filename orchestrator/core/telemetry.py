"""Read-only delivery measurements from structured events and the approved plan."""
import datetime as dt
import json
from collections import Counter, defaultdict
from graphlib import CycleError, TopologicalSorter
from math import floor
from statistics import median


def epoch(value):
    """Epoch seconds of a persisted time (ISO text, with or without zone = UTC, or a number), or None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if value == value and abs(value) < 1e11 else None
    if isinstance(value, str) and value.strip():
        try:
            t = dt.datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
        except ValueError:
            return None
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        try:
            return t.timestamp()
        except (OverflowError, OSError, ValueError):
            return None
    return None


# Only structured boundaries. Neither the message nor an estimated retry date is evidence.
_STEPS = {'develop': 'development', 'acquire': 'acquisition', 'review': 'review',
          'publish': 'publishing', 'integrate': 'integration'}
_START = {'develop_start': 'development', 'review_start': 'review', 'validation_start': 'validation'}
_END = {'develop_done': ('development', 'acquisition'), 'develop_timeout': ('development',),
        'no_change': ('development',), 'regate': ('development',),
        'conflict_resolved': ('development',), 'conflict_unresolved': ('development',),
        'validation_ok': ('validation',), 'validation_failed': ('validation',),
        'published': ('publishing',), 'gate': ('review',), 'validation_diagnosed': ('review',),
        'second_review_skipped': ('review',),
        'integrated': ('integration',), 'refresh': ('integration',), 'conflict_resolving': ('integration',)}
_ABORT = {'interrupted', 'step_error', 'agent_error', 'protocol_error', 'process_registry_error', 'quarantine'}
_BASE = {'refresh', 'refresh_recovered', 'conflict_resolving'}
_WAIT = {'operator', 'quota', 'service'}
_EVENTS = (_START.keys() | _END.keys() | _ABORT | _BASE |
           {'selected', 'step_start', 'blocked', 'answer', 'requeued', 'service_wait', 'resumed',
            'recovered', 'protocol_recovery', 'audit_done', 'post_integration_defect'})


def _observations(events):
    """Index the log in append order. Never pair a running step across engine lifetimes."""
    releases, rows = {}, defaultdict(list)
    damaged = False
    generation = 0
    for record in events:
        if not isinstance(record, dict):
            damaged = True
            continue
        name, tid = record.get('event'), record.get('task')
        if not isinstance(name, str):
            damaged = True
            continue
        if name in ('start', 'stale_lock', 'stopped'):
            generation += 1
            continue
        if name != 'plan_installed' and (not isinstance(tid, str) or name not in _EVENTS):
            continue
        ts = epoch(record.get('ts_epoch', record.get('ts')))
        data = record.get('data')
        data = data if isinstance(data, dict) else {}
        if name == 'plan_installed':
            delta = data.get('delta')
            if not isinstance(delta, dict):
                damaged = True
                continue
            removed = delta.get('removed')
            if isinstance(removed, list):
                for key in removed:
                    if isinstance(key, str):
                        releases.pop(key, None)
                        rows.pop(key, None)
            added, changed = delta.get('added'), delta.get('changed')
            if isinstance(added, list):
                for key in added:
                    if isinstance(key, str):
                        releases[key] = ts
                        rows.pop(key, None)  # a removed task id can be used again
            if isinstance(changed, dict):
                for key, fields in changed.items():
                    if isinstance(fields, list) and ('status' in fields or 'depends_on' in fields):
                        if not rows.get(key):
                            releases[key] = ts
                        else:
                            rows[key].append((ts, 'plan_changed', {}, None))
        else:
            rows[tid].append((ts, name, data, (generation, record.get('pid'))))
    return releases, rows, damaged


def _approval_matches_time(decision, boundary):
    # Saved approvals truncate to whole seconds. A tie at that precision
    # confirms the action but provides no measurable subsecond wait.
    return decision >= boundary or decision == floor(boundary)


def _approvals(recorded, releases):
    """Approval events have no task id. Use the structured keys of the saved decisions."""
    by_task = defaultdict(list)
    for key, item in recorded.items():
        try:
            parts = json.loads(key)
        except (ValueError, TypeError, RecursionError):
            continue
        if not isinstance(parts, list) or len(parts) != 4 or not isinstance(item, dict):
            continue
        _, tid, approval, stage = parts
        at = epoch(item.get('at'))
        if (isinstance(tid, str) and isinstance(approval, str) and isinstance(stage, str)
                and at is not None and releases.get(tid) is not None and _approval_matches_time(at, releases[tid])):
            by_task[tid].append((approval, stage, at))
    return by_task


def _approval_seconds(waits, since, until):
    """Union of approval waits in a queue interval. Announcements can precede readiness."""
    cursor, total = since, 0.
    for start, end in waits:  # already in announcement order
        if end > until:
            return None
        total += max(0., end - max(start, cursor))
        cursor = max(cursor, end)
    return total


def _task(tid, ready, rows, approvals):
    """Partition a delivery into disjoint closed intervals. Drop ambiguous intervals."""
    seconds, runs, issues = Counter(), Counter(), set()
    phase, since, owner = 'queue', ready, None
    finished = last = None
    changes = repeated = base_repeat = answers = audits = defects = 0
    base_rechecks = set()
    review_sha = None
    reviewed_twice = repeat_second = False
    answer_seen = False
    approval_waits = []
    agent_started = False
    if ready is None:
        issues.add('missing_availability')

    def switch(new, at, *, valid=True, bucket=None):
        nonlocal phase, since, repeated, base_repeat
        if not valid:
            issues.add('unmatched_boundary')
        elif phase and since is not None:
            elapsed = at - since
            label = bucket or phase
            if label == 'queue' and approval_waits:
                wait = _approval_seconds(approval_waits, since, at)
                if wait is None:
                    issues.add('overlapping_approval')
                else:
                    seconds['operator'] += wait
                    seconds[label] += max(0., elapsed - wait)
            else:
                seconds[label] += elapsed
            if runs[label] > 1:
                repeated += elapsed
                if label in base_rechecks:
                    base_repeat += elapsed
            base_rechecks.discard(label)
        approval_waits.clear()
        phase, since = new, at

    for at, name, data, process in rows:
        if finished is not None:
            if name == 'integrated':
                issues.add('duplicate_integration')
            elif at is not None and at >= finished:
                if name == 'audit_done' and data.get('verdict') == 'CHANGES_REQUIRED':
                    audits += 1
                elif name == 'post_integration_defect':
                    defects += 1
            continue
        if at is None or (last is not None and at < last):
            issues.add('invalid_time')
            phase = None
            continue
        last = at
        if name == 'plan_changed':
            issues.add('plan_changed')
            continue
        if name == 'blocked' and data.get('approval'):
            matches = [end for approval, stage, end in approvals
                       if approval == data['approval'] and stage == data.get('stage') and _approval_matches_time(end, at)]
            if not matches:
                issues.add('missing_approval')
                phase = None
            elif ready is not None and min(matches) > max(ready, at):
                if phase == 'queue':
                    approval_waits.append((at, min(matches)))
                else:
                    issues.add('overlapping_approval')
            continue
        if since is not None and at < since:
            issues.add('invalid_time')
            phase = None
            continue
        if phase not in _WAIT and phase not in (None, 'queue') and (owner != process or name == 'recovered'):
            issues.add('interrupted_step')
            phase = None
        if name == 'step_start':
            step = data.get('step')
            new = _STEPS.get(step) if isinstance(step, str) else None
            switch(new, at, valid=phase == 'queue' and new is not None)
            owner = process
            agent_started = False
            answer_seen = False
            if new:
                runs[new] += 1
            if new != 'review':
                repeat_second = False
                review_sha = None
            if new == 'integration':
                base_rechecks.clear()
        elif name in _START or name == 'protocol_recovery':
            new = _START.get(name, phase)
            if name == 'validation_start':
                switch(new, at, valid=phase == 'publishing')
                runs[new] += 1
            elif new in ('development', 'review'):
                switch(new, at, valid=phase == new and not agent_started, bucket='setup')
                agent_started = True
            else:
                switch(None, at, valid=False)
            owner = process
        elif name in _END:
            skipped = name == 'second_review_skipped' and phase == 'review' and not agent_started
            if skipped:
                runs['review'] -= 1
                repeat_second = False
            if name == 'gate':
                sha = data.get('sha')
                if data.get('second') is True:
                    reviewed_twice = isinstance(sha, str) and bool(sha) and sha == review_sha
                    base_rechecks.discard('review')
                    if not reviewed_twice:
                        issues.add('unmatched_second_review')
                    elif repeat_second:
                        base_rechecks.add('review')
                    repeat_second = False
                else:
                    # The engine can require both reviews even when the first requests changes.
                    repeat_second = 'review' in base_rechecks and reviewed_twice and data.get('verdict') != 'STOP'
                    review_sha, reviewed_twice = sha, False
            switch('publishing' if name == 'validation_ok' else 'queue', at,
                   valid=phase in _END[name], bucket='setup' if skipped else None)
            if name == 'integrated':
                finished = at
        elif name in _ABORT:
            switch('queue', at, valid=phase not in _WAIT and phase != 'queue')
        elif name in ('blocked', 'service_wait'):
            wait = 'operator' if name == 'blocked' else 'quota' if data.get('status') == 'WAITING_QUOTA' else 'service'
            answer_seen = False
            if phase != wait:
                switch(wait, at, valid=phase not in _WAIT)
        elif name == 'answer' and not answer_seen:
            # Journal recovery can log the same answer again before work resumes.
            answer_seen = True
            answers += 1
            switch('queue', at, valid=phase == 'operator')
        elif name == 'resumed' and phase in ('quota', 'service', 'acquisition'):
            switch('queue', at)
        elif name == 'requeued' and phase == 'operator':
            switch('queue', at, valid=False)
        elif name in ('recovered', 'refresh_recovered'):
            switch('queue', at, valid=False)

        if name in _BASE:
            changes += 1
            base_rechecks = {'validation', 'review'}
        elif name in ('validation_failed', 'gate', 'second_review_skipped'):
            base_rechecks.clear()

    if finished is None:
        issues.add('missing_integration')
    duration = None
    if ready is not None and finished is not None and not issues.intersection(
            {'invalid_time', 'duplicate_integration', 'plan_changed'}):
        duration = finished - ready
    if finished is not None:
        answers += sum(end <= finished for _, _, end in approvals)
    gap = max(0., duration - sum(seconds.values())) if duration is not None else None
    return dict(id=tid, ready_at=ready, integrated_at=finished, duration_seconds=duration,
                seconds=dict(seconds), unattributed_seconds=gap, issues=sorted(issues),
                repeats={name: n - 1 for name, n in runs.items() if n > 1},
                base_changes=changes, repeat_seconds=repeated, base_repeat_seconds=base_repeat,
                manual_interventions=answers, audit_changes_requested=audits,
                post_integration_defects=defects or None)


def measure(tasks, events, *, recorded=None, damaged=False):
    """Longest measured dependency chain, retaining independent prefixes of incomplete plans."""
    releases, rows, damaged_events = _observations(events)
    approvals = _approvals(recorded if isinstance(recorded, dict) else {}, releases)
    graph, invalid = {}, set()
    for task in tasks:
        if not isinstance(task, dict) or not isinstance(task.get('id'), str):
            damaged = True
            continue
        tid, deps = task['id'], task.get('depends_on', [])
        if tid in graph or not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            invalid.add(tid)
            deps = []
        graph[tid] = deps
    order = TopologicalSorter(graph)
    try:
        order.prepare()
    except CycleError:
        pass  # get_ready still yields the independent part
    totals, parent, depth, results = {}, {}, {}, {}

    def best(ids):
        return min(ids, key=lambda t: (-totals[t], -depth[t], t), default=None)

    while order.is_active():
        batch = order.get_ready()
        for tid in batch:
            if tid not in graph or tid in invalid or not all(d in totals for d in graph[tid]):
                continue
            ready = releases.get(tid)
            if ready is not None:
                ready = max([ready] + [results[d]['integrated_at'] for d in graph[tid]])
            row = results[tid] = _task(tid, ready, rows[tid], approvals[tid])
            if row['duration_seconds'] is None:
                continue
            parent[tid] = best(graph[tid])
            depth[tid] = depth.get(parent[tid], 0) + 1
            totals[tid] = totals.get(parent[tid], 0) + row['duration_seconds']
        order.done(*batch)
    for tid in graph.keys() - results.keys():
        results[tid] = dict(id=tid, duration_seconds=None, seconds={}, issues=['invalid_or_incomplete_dependencies'])

    path, seconds, repeats = [], Counter(), Counter()
    end = node = best(totals)
    while node is not None:
        path.append(node)
        seconds.update(results[node]['seconds'])
        repeats.update(results[node]['repeats'])
        node = parent[node]
    path.reverse()
    deliveries = [results[t] for t in totals]
    durations = sorted(row['duration_seconds'] for row in deliveries)
    defects = sum(row['post_integration_defects'] or 0 for row in deliveries)
    manual = sum(row['manual_interventions'] for row in deliveries)
    return dict(critical_path=path, duration_seconds=totals.get(end), seconds=dict(seconds),
                unattributed_seconds=sum(results[t]['unattributed_seconds'] for t in path) if path else None,
                complete=bool(path) and not damaged and not damaged_events and not any(r['issues'] for r in results.values()),
                tasks=[results[t] for t in graph], deliveries=len(deliveries),
                median_seconds=median(durations) if durations else None,
                p90_seconds=durations[(9 * len(durations) - 1) // 10] if durations else None,
                repeats=dict(repeats), base_changes=sum(results[t]['base_changes'] for t in path),
                repeat_seconds=sum(results[t]['repeat_seconds'] for t in path),
                base_repeat_seconds=sum(results[t]['base_repeat_seconds'] for t in path),
                manual_interventions=manual, manual_interventions_per_delivery=manual / len(deliveries) if deliveries else None,
                audit_changes_requested=sum(row['audit_changes_requested'] for row in deliveries),
                post_integration_defects=defects or None)
