"""Local effort estimates and timing samples from completed work."""
import json
import math
import re
import sys
from collections import defaultdict
from statistics import median

from ..core.progress_report import ENGINE_START_EVENTS, STEP_END_EVENTS, _epoch
from .context import direct_path
from .evidence import Integration, cited_files

FILE_POINTS = 0.5
BYTES_PER_POINT = 16 * 1024
MAX_SIZE_POINTS = 2
LITERAL_POINTS = 0.25
PATTERN_POINTS = 1
CRITERION_POINTS = 0.25
TEXT_POINTS = 0.25
CHARACTERS_PER_BLOCK = 500
LINES_PER_POINT = 100
SECONDS_PER_HOUR = 3600
DEFAULT_HOURS_PER_POINT = 1
DEFAULT_FIXED_HOURS = {'publish': 0.15, 'review': 0.25, 'integrate': 0.10}
END_PHASE = {'develop_done': 'develop', 'validation_ok': 'publish', 'validation_failed': 'publish',
             'published': 'publish', 'gate': 'review', 'integrated': 'integrate'}


def _scope(paths, cited, sizes):
    scope = sum(PATTERN_POINTS if any(c in path for c in '*?[') else LITERAL_POINTS
                for path in sorted(set(paths)))
    return scope + sum(FILE_POINTS + min(MAX_SIZE_POINTS, sizes.get(name, 0) / BYTES_PER_POINT)
                       for name in cited)


def weight(task, text, cited, sizes, warnings):
    value = task.get('estimate')
    if 'estimate' in task:
        if type(value) in (float, int) and 0 < value <= sys.float_info.max:
            return value, 'plan'
        warnings.append('Use a positive number of points for estimate. Using the assignment instead.')
    blocks = math.ceil(len(text) / CHARACTERS_PER_BLOCK)
    points = (_scope(task['allowed_paths'], cited, sizes)
              + CRITERION_POINTS * len(task['acceptance_criteria']) + TEXT_POINTS * blocks)
    return points, 'assignment'


def divide(points, goals, source):
    """Only divide development work. Common instructions and checks may be repeated."""
    shares = []
    for goal in goals:
        paths = goal['allowed_paths']
        cited = cited_files(goal['description'], source.names or (), paths)
        shares.append(_scope(paths, cited, source.sizes))
    total = sum(shares)
    return [points * (share / total) for share in shares]


def _log_lines(folder, name, suffix):
    try:
        archive = folder / 'archive'
        files = sorted(archive.glob(f'{name}-*.{suffix}')) if direct_path(archive) else []
    except (OSError, RuntimeError):
        files = []
    for path in files + [folder / f'{name}.{suffix}']:
        try:
            if not direct_path(path) or not path.is_file() or path.stat().st_nlink != 1:
                continue
            with path.open(encoding='utf-8-sig', errors='replace') as stream:
                yield from stream
        except (OSError, RuntimeError):
            continue


def _events(root, directory):
    for line in _log_lines(root / directory, 'events', 'jsonl'):
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(record, dict):
            yield record


# The service records the full ID in data.sha and its first 12 digits in the message.
_MERGED = re.compile(r'([\w.-]+): merged ([0-9a-fA-F]{7,64}) into (\S+)')


def _integration(record):
    data = record.get('data')
    if not isinstance(data, dict):
        data = {}

    def field(*names, pattern=None):
        for fields in (data, record):
            for name in names:
                value = fields.get(name)
                if isinstance(value, str) and value and (not pattern or re.fullmatch(pattern, value)):
                    return value

    sha = field('sha', 'integrated_sha', pattern='[0-9a-fA-F]{7,64}')
    branch = field('branch', 'integration_branch')
    match = _MERGED.fullmatch(field('message') or '')
    if match and match[1] == record.get('task'):
        sha = sha or match[2]
        branch = branch or match[3]
    return Integration(record['task'], sha.lower() if sha else None, field('repository'), branch)


def _supplement_ids(root, integrations, directory):
    missing = {item.tid: item for item in integrations if not item.sha}
    if missing and directory == 'state':
        for record in _events(root, 'logs'):
            tid = record.get('task')
            if record.get('event') == 'integrated' and isinstance(tid, str) and tid in missing:
                logged = _integration(record)
                if logged.sha:
                    item = missing.pop(tid)
                    item.sha = logged.sha
                    item.repository = item.repository or logged.repository
                    item.branch = item.branch or logged.branch
    if missing:
        for line in _log_lines(root / 'logs', 'orchestrator', 'log'):
            fields = line.split(maxsplit=3)
            if len(fields) == 4 and fields[1] == 'INFO' and fields[2] in missing:
                match = _MERGED.fullmatch(fields[3].rstrip())
                if match and match[1] == fields[2]:
                    item = missing.pop(match[1])
                    item.sha = match[2].lower()
                    item.branch = item.branch or match[3]
                    if not missing:
                        break


def _samples(events):
    """Pair only observed intervals. Never charge idle time between steps or across restarts."""
    active = {}
    totals = defaultdict(lambda: defaultdict(float))
    completed = {}
    integrations = []
    refreshed = set()
    for record in events:
        event, tid = record.get('event'), record.get('task')
        if not isinstance(event, str):
            continue
        if event in ENGINE_START_EVENTS:
            active.clear()
        if not isinstance(tid, str) or not tid:
            continue
        if event in ('refresh', 'refresh_recovered', 'conflict_resolved'):
            refreshed.add(tid)
        if event == 'integrated':
            # Even an integration without timings or with its own line count
            # can be the base of the next task on this branch.
            item = _integration(record)
            item.refreshed = tid in refreshed
            integrations.append(item)
        if tid in completed:
            continue
        data = record.get('data')
        if not isinstance(data, dict):
            data = {}
        stamp = _epoch(record.get('ts'))
        pid = record.get('pid')
        if event == 'step_start':
            active[tid] = (data.get('step'), stamp, pid)
        elif event in STEP_END_EVENTS or event == 'recovered':
            phase, start, owner = active.pop(tid, (None, None, None))
            if (phase and END_PHASE.get(event) == phase and owner == pid
                    and start is not None and stamp is not None and stamp > start):
                totals[tid][phase] += (stamp - start) / SECONDS_PER_HOUR
        changed = data.get('changed_lines')
        if type(changed) is int and 0 < changed <= sys.maxsize:
            totals[tid]['lines'] = changed
        if event == 'integrated' and totals[tid].get('develop'):
            completed[tid] = totals.pop(tid)
            completed[tid]['integration'] = item
    return completed, integrations


def history(root):
    for directory in ('state', 'logs'):
        samples, integrations = _samples(_events(root, directory))
        if samples:
            if any('lines' not in row for row in samples.values()):
                _supplement_ids(root, integrations, directory)
            return samples, f'{directory}/events.jsonl', integrations
    return {}, 'defaults', []


def calibrate(samples, source, sources):
    from_events = sum('lines' in row for row in samples.values())
    for branch in sources.values():
        for tid, count in branch.lines.items():
            samples[tid].setdefault('lines', count)
    rates = [row['develop'] * LINES_PER_POINT / row['lines']
             for row in samples.values() if row.get('lines')]
    medians = {}
    counts = {}
    for phase in ('develop', *DEFAULT_FIXED_HOURS):
        values = [row[phase] for row in samples.values() if phase in row]
        medians[phase] = median(values) if values else None
        counts[phase] = len(values)
    fixed = sum(medians[phase] or default for phase, default in DEFAULT_FIXED_HOURS.items())
    rate = median(rates) if rates else medians['develop'] or DEFAULT_HOURS_PER_POINT
    return dict(source=source, sample_size=len(samples), line_sample_size=len(rates),
                line_sources={'events': from_events, 'git': len(rates) - from_events},
                median_hours=medians, phase_counts=counts, fixed_hours=fixed, hours_per_point=rate)


def summary(calibration):
    c = calibration
    fallback = ''
    breakdown = ''
    if c['line_sample_size']:
        sources = c['line_sources']
        breakdown = f", {sources['events']} from events and {sources['git']} from local Git history"
    if c['sample_size']:
        labels = {'publish': 'checks', 'review': 'review', 'integrate': 'integration'}
        missing = [label for phase, label in labels.items() if not c['phase_counts'][phase]]
        if missing:
            fallback = 'Using defaults for ' + ', '.join(missing) + '. '
        if not c['line_sample_size']:
            fallback += 'One point uses the median development time. '
    return (f"Timing from {c['source']} ({c['sample_size']} completed tasks, "
            f"{c['line_sample_size']} with changed line counts{breakdown}). {fallback}"
            f"Fixed cost {c['fixed_hours']:.3f} h per task. Development {c['hours_per_point']:.3f} h per point. "
            "Times are estimates, not promises.")
