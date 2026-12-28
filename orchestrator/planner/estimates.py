"""Local effort estimates and timing samples from completed work."""
import json
import math
import sys
from collections import defaultdict
from statistics import median

from ..core.progress_report import ENGINE_START_EVENTS, STEP_END_EVENTS, _epoch
from .context import direct_path
from .evidence import cited_files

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


def _events(root, directory):
    folder = root / directory
    try:
        archive = folder / 'archive'
        files = sorted(archive.glob('events-*.jsonl')) if direct_path(archive) else []
    except (OSError, RuntimeError):
        files = []
    for path in files + [folder / 'events.jsonl']:
        try:
            if not direct_path(path) or not path.is_file() or path.stat().st_nlink != 1:
                continue
            with path.open(encoding='utf-8-sig', errors='replace') as stream:
                for line in stream:
                    try:
                        record = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(record, dict):
                        yield record
        except (OSError, RuntimeError):
            continue


def _samples(events):
    """Pair only observed intervals. Never charge idle time between steps or across restarts."""
    active = {}
    totals = defaultdict(lambda: defaultdict(float))
    completed = {}
    for record in events:
        event, tid = record.get('event'), record.get('task')
        if not isinstance(event, str):
            continue
        if event in ENGINE_START_EVENTS:
            active.clear()
        if not isinstance(tid, str) or not tid or tid in completed:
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
    return completed


def history(root):
    for directory in ('state', 'logs'):
        samples = _samples(_events(root, directory))
        if samples:
            return samples, f'{directory}/events.jsonl'
    return {}, 'defaults'


def calibrate(samples, source, sources):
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
                median_hours=medians, phase_counts=counts, fixed_hours=fixed, hours_per_point=rate)


def summary(calibration):
    c = calibration
    fallback = ''
    if c['sample_size']:
        labels = {'publish': 'checks', 'review': 'review', 'integrate': 'integration'}
        missing = [label for phase, label in labels.items() if not c['phase_counts'][phase]]
        if missing:
            fallback = 'Using defaults for ' + ', '.join(missing) + '. '
        if not c['line_sample_size']:
            fallback += 'One point uses the median development time. '
    return (f"Timing from {c['source']} ({c['sample_size']} completed tasks, "
            f"{c['line_sample_size']} with changed line counts). {fallback}"
            f"Fixed cost {c['fixed_hours']:.3f} h per task. Development {c['hours_per_point']:.3f} h per point. "
            "Times are estimates, not promises.")
