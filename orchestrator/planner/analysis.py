"""Deterministic plan checks and an estimate of which tasks can start together."""
import math
from collections import Counter
from pathlib import Path
from statistics import median

from ..adapters.protocol import strict_json
from ..core import plan as engine
from ..core.gitops import Perimeter
from ..core.state import DONE, FIXING, RUNNING_STATUS, SUSPENDED
from ..core.util import read_json, safe_name
from .context import server_definition, settings_file
from .evidence import cited_files, evidence
from .tools import tool_line


def load_plan(root, explicit):
    """Keep the selected path for the report, including on read failure."""
    source = explicit or root / 'state' / 'plan' / 'current.json'
    try:
        if explicit is None:
            try:
                source.lstat()
            except FileNotFoundError:
                source = root / 'plan.json'
            if not source.resolve().is_relative_to(root) or not source.is_file():
                return source, None
        return source, strict_json(source.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError, RuntimeError):
        return source, None


def task_state(root, tid):
    """Avoid creating a Store. Distinguish missing state from unverifiable state."""
    path = root / 'state' / 'tasks' / f'{safe_name(tid)}.json'
    try:
        if not path.resolve().is_relative_to(root):
            return None
        state = read_json(path)
        if isinstance(state, dict) and state.get('id', tid) == tid:
            return state
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def completed(state):
    merged = state.get('integrated_sha')
    return state.get('status') == DONE or (isinstance(merged, str) and bool(merged.strip()))


def started(state):
    return (state.get('started') or state.get('job') is not None or state.get('integration_journal')
            or state.get('status') in RUNNING_STATUS.values() or state.get('status') == FIXING)


def _work_plan(plan, root, report, remaining_only, with_details):
    """Read each saved state once, retaining only the fields needed by the map."""
    report['in_progress'] = []
    if not remaining_only and not with_details:
        return plan
    if with_details:
        report['details'] = {}
    done = set()
    for task in plan['tasks']:
        tid = task['id']
        state = task_state(root, tid)
        if with_details:
            saved = state or {}
            report['details'][tid] = dict(completed=completed(saved), status=saved.get('status'),
                                          started=bool(saved.get('started')), file_text=_description_file(root, task))
        if not remaining_only:
            continue
        if state is None:
            report['warnings'].append(f'Cannot verify {safe_name(tid)}.json in state/tasks. Keeping {tid} in the analysis.')
        elif completed(state):
            done.add(tid)
        elif started(state) and (state.get('status') != SUSPENDED or state.get('job') is not None):
            report['in_progress'].append(tid)
    if not done:
        return plan
    tasks = [{**task, 'depends_on': [d for d in task.get('depends_on', []) if d not in done]}
             for task in plan['tasks'] if task['id'] not in done]
    return {**plan, 'tasks': tasks}


def _parallel(ready, conflicts, limit=None):
    selected = []
    for tid in ready:
        if all(frozenset((tid, other)) not in conflicts for other in selected):
            selected.append(tid)
            if len(selected) == limit:
                break
    return selected


def _critical_path(schedule, tasks, conflicts):
    """Trace one binding constraint per step, preferring actual dependencies."""
    if not schedule:
        return []
    path = [schedule[-1][0]]
    for previous in reversed(schedule[:-1]):
        tid = path[-1]
        deps = tasks[tid].get('depends_on', [])
        # Otherwise a conflicting peer or a full set of slots delayed this task.
        blocker = next((p for p in previous if p in deps), None)
        if blocker is None:
            blocker = next((p for p in previous if frozenset((tid, p)) in conflicts), previous[0])
        path.append(blocker)
    return path[::-1]


def _simulate(plan, tasks, conflicts, config, report):
    running = set(report['in_progress'])
    pending = sorted((tid for tid, t in tasks.items() if t.get('status', 'approved') == 'approved'),
                     key=lambda tid: (tid not in running, engine.priority_rank(plan, tasks[tid]), tid))
    deps = {tid: set(tasks[tid].get('depends_on', [])) for tid in pending}
    workers = sessions = limit = None
    if config:
        workers = int(config.data['workers']['development'])
        sessions = int(config.agents[config.role_agent('author')]['max_sessions'])
        limit = min(workers, sessions)

    selected = _parallel((tid for tid in pending if not deps[tid]), conflicts)
    limited = selected[:limit] if config else None
    report['first_start'] = {'theoretical': selected, 'theoretical_count': len(selected),
                             'workers': workers, 'max_sessions': sessions, 'limited': limited,
                             'limited_count': len(limited) if limited is not None else None}
    # Each task occupies a slot for one step. No size estimate in time units is available.
    wave = selected[:limit]
    schedule = []
    done = set()
    while wave:
        schedule.append(wave)
        done.update(wave)
        pending = [tid for tid in pending if tid not in done]
        wave = _parallel((tid for tid in pending if deps[tid] <= done), conflicts, limit)
    if pending:
        report['warnings'].append('These tasks need unapproved work and are excluded from the estimate  '
                                  + ', '.join(pending))
    report['simulation'] = dict(schedule=schedule, steps=len(schedule),
                                max_parallelism=max(map(len, schedule), default=0),
                                average_parallelism=len(done) / len(schedule) if schedule else 0,
                                critical_path=_critical_path(schedule, tasks, conflicts))


def _conflict(a, b, reasons):
    overlaps = [(x, y) for x in a['allowed_paths'] for y in b['allowed_paths'] if engine.patterns_overlap(x, y)]
    scopes = {task['id']: sorted({pair[i] for pair in overlaps}) for i, task in enumerate((a, b))}
    return dict(tasks=[a['id'], b['id']], reason=engine.conflict_text(a, b), reasons=reasons, scopes=scopes)


def _description_file(root, task):
    ref = task.get('description_file')
    if ref:
        try:
            path = (root / ref).resolve()
            if path.is_relative_to(root) and path.is_file() and not settings_file(path):
                text = path.read_text(encoding='utf-8-sig')
                if not server_definition(text):
                    return text
        except (OSError, ValueError, RuntimeError):
            pass
    return None


def _combined(task, file_text):
    if file_text is None:
        return task['description'], not task.get('description_file')
    return task['description'] + '\n' + file_text, True


def _mandate(root, task):
    return _combined(task, _description_file(root, task))


def _size_limit(max_cited, typical):
    return max_cited if max_cited is not None else max(10, math.ceil(2 * (typical or 0)))


def _task_report(task, file_text, predecessors, repo, names, changes, max_cited, scope_ratio):
    tid = task['id']
    patterns = task['allowed_paths']
    perimeter = Perimeter(repo, patterns)
    literals = {p for p in patterns if not any(c in p for c in '*?[')}
    allowed = None
    if literals == set(patterns):
        allowed = sum(perimeter.allowed(p) for p in literals)
    elif names is not None:
        allowed = sum(perimeter.allowed(p) for p in literals.union(names))

    warnings = []
    text, complete = _combined(task, file_text)
    if not complete:
        warnings.append(f"Cannot read {task['description_file']}. Check the task description file inside the instance.")
    cited = cited_files(text, names or (), patterns)
    outside = [p for p in cited if not perimeter.allowed(p)]
    if not cited and complete:
        warnings.append('No file names found. Add the files to the task description if known.')
    if outside:
        warnings.append('Files outside the allowed paths. Check the description and repository rules.')
    row = {'id': tid, 'status': task.get('status', 'approved'), 'priority': task['priority'],
           'repository': task['repository'], 'integration_branch': task['integration_branch'],
           'allowed_paths': patterns, 'allowed_count': allowed, 'depends_on': task.get('depends_on', []),
           'ancestors': sorted(predecessors), 'cited_files': cited, 'cited_count': len(cited) or None,
           'mandate_complete': complete, 'outside_scope': outside, 'warnings': warnings,
           'changed_count': changes.get(tid)}
    sample = [{'id': other, 'changed_count': size} for other, size in changes.items() if other != tid]
    typical = None
    if sample:
        typical = median(item['changed_count'] for item in sample)
        row['history'] = {'sample': sample, 'median_changed': typical}
    limit = _size_limit(max_cited, typical)
    row['thresholds'] = {'max_cited': limit, 'scope_ratio': scope_ratio}
    if len(cited) > limit:
        warnings.append(f'Large task. More than {limit} files are cited. Consider splitting the work.')
    if allowed is not None:
        comparisons = []
        if complete and cited and allowed >= scope_ratio * len(cited):
            comparisons.append('cited files')
        if typical and allowed >= scope_ratio * typical:
            comparisons.append('past changes')
        if comparisons:
            warnings.append('Wide scope compared with ' + ' and '.join(comparisons) + '. Narrow the allowed paths.')
    return row


def _validate(plan, config):
    try:
        # The engine's warnings describe the same pairs. Render them once using conflict_text.
        errors, _ = engine.validate_plan(plan, config)
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        # Some malformed JSON shapes are outside validate_plan's input contract.
        return ['Check the types of the plan fields and task lists.']
    if errors:
        return errors
    if not isinstance(plan.get('priorities', []), list):
        errors.append('Use a list for priorities.')
    for task in plan['tasks']:
        for field in ('id', 'repository', 'integration_branch', 'description', 'description_file', 'priority'):
            if field in task and not isinstance(task[field], str):
                errors.append(f"{task['id']} needs text for {field}.")
        for field in ('depends_on', 'shared_resources'):
            value = task.get(field, [])
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                errors.append(f"{task['id']} needs a list of names for {field}.")
    return errors


def analyze(plan, root, config=None, *, remaining_only=False, max_cited=None, scope_ratio=3,
            with_details=False):
    """Analyze an in-memory plan without installing it. The caller loads the optional configuration."""
    root = Path(root).resolve()
    report = {'errors': _validate(plan, config), 'warnings': [], 'conflicts': [], 'tasks': [], 'first_start': None}
    if config is None:
        report['warnings'].append('No usable project.json. Repository rules, branches, roles, validation steps '
                                  'and slot limits cannot be checked. Supply the project settings to check them.')
    if report['errors']:
        return report
    # Validate the full plan before treating completed prerequisites as satisfied.
    work = _work_plan(plan, root, report, remaining_only, with_details)
    tasks = engine.tasks_by_id(work)
    report['excluded_completed'] = len(plan['tasks']) - len(tasks)
    predecessors = engine.ancestors(work)
    conflicts = engine.concurrent_conflicts(work)
    report['conflicts'] = [_conflict(tasks[a], tasks[b], reasons) for a, b, reasons in conflicts.values()]
    _simulate(work, tasks, conflicts, config, report)
    # Completed tasks still identify past commits on the integration branch.
    sources = evidence(root, plan, config) if tasks else {}
    report['baselines'] = []
    branches = set()
    for tid, task in tasks.items():
        repo = config.repo(task['repository']) if config else {}
        key = task['repository'], task['integration_branch']
        names, changes = sources[key]
        if key not in branches:
            branches.add(key)
            typical = median(changes.values()) if changes else None
            report['baselines'].append({'repository': key[0], 'integration_branch': key[1],
                                        'sample_size': len(changes), 'median_changed': typical,
                                        'max_cited': _size_limit(max_cited, typical), 'scope_ratio': scope_ratio})
        file_text = report['details'][tid]['file_text'] if with_details else _description_file(root, task)
        report['tasks'].append(_task_report(task, file_text, predecessors[tid], repo, names, changes,
                                            max_cited, scope_ratio))
    return report


def main_warnings(report):
    counts = Counter()
    for row in report['tasks']:
        for warning in row['warnings']:
            if warning.startswith('Wide scope'):
                counts['Wide scope'] += 1
            elif warning.startswith('Cannot read'):
                counts['Missing description file'] += 1
            else:
                counts[warning.partition('.')[0]] += 1
    if report['warnings']:
        counts['General warnings'] = len(report['warnings'])
    return ', '.join(f'{name} ({n})' for name, n in counts.most_common(3)) or 'none'


def render(report):
    def listed(values):
        return ', '.join(values) or 'none'

    def count(value):
        return 'unknown' if value is None else str(value)

    lines = ['Plan analysis' + (f"  {report['plan_file']}" if 'plan_file' in report else '')]
    if report['errors']:
        lines.extend(f'Warning  {w}' for w in report['warnings'])
        lines.extend(f'Error  {error}' for error in report['errors'])
        lines.append('Correct the plan and run the analysis again.')
        return '\n'.join(lines)
    start = report['first_start']
    sim = report['simulation']
    label = 'Tasks in plan' if report.get('include_completed') else 'Tasks remaining'
    lines += [f"{label}  {len(report['tasks'])}  |  {report['excluded_completed']} completed excluded",
              f"Can start now  {count(start['limited_count'])} with available slots"
              f"  |  {start['theoretical_count']} without slot limits",
              f"Conflicting pairs  {len(report['conflicts'])}",
              f"Main warnings  {main_warnings(report)}",
              f"Steps  {sim['steps']}  |  Maximum parallelism  {sim['max_parallelism']}"
              f"  |  Average parallelism  {sim['average_parallelism']:.2f}",
              "Critical path  " + (' -> '.join(sim['critical_path']) or 'none')]
    lines.extend(f'Warning  {w}' for w in report['warnings'])
    for baseline in report['baselines']:
        history = 'No past changes found'
        if baseline['sample_size']:
            history = (f"{baseline['median_changed']} changed files per task "
                       f"(median, sample size {baseline['sample_size']})")
        lines += ['', f"History and limits  {baseline['repository']} / {baseline['integration_branch']}",
                  f"  {history}  |  Size limit {baseline['max_cited']} cited files"
                  f"  |  Scope ratio {baseline['scope_ratio']}x"]
    lines += ['', 'Estimated first start',
              f"  Theoretical ({start['theoretical_count']}) {listed(start['theoretical'])}"]
    if start['limited'] is not None:
        lines.append(f"  With available slots ({start['limited_count']}) {listed(start['limited'])}"
                     f"  (workers {start['workers']}, author sessions {start['max_sessions']})")
    lines += ['', f"Conflicts ({len(report['conflicts'])})"]
    for pair in report['conflicts']:
        lines.append(f"  Warning  {' and '.join(pair['tasks'])} cannot run together because {pair['reason']}.")
        for tid, paths in pair['scopes'].items():
            if paths:
                lines.append(f"    {tid} allows {listed(paths)}.")
    if report['conflicts']:
        lines.append('  Narrow the paths or order the tasks if they must share a resource.')
    for row in report['tasks']:
        lines += ['', f"{row['id']}  {row['status']}  {row['priority']}  "
                      f"{row['repository']} / {row['integration_branch']}",
                  f"  Depends on {listed(row['depends_on'])}  |  All predecessors {listed(row['ancestors'])}",
                  f"  Allowed paths  {listed(row['allowed_paths'])}",
                  f"  Cited files  {listed(row['cited_files']) if row['cited_files'] else 'unknown'}",
                  f"  {count(row['allowed_count'])} allowed, {count(row['cited_count'])} cited"]
        if row['outside_scope']:
            lines.append(f"  Outside the allowed paths  {listed(row['outside_scope'])}")
        if row['changed_count'] is not None:
            lines.append(f"  Files changed by this task  {row['changed_count']}")
        if 'tools_to_consider' in row:
            lines.append('  Tools to consider')
            lines.extend(['    - ' + tool_line(item) for item in row['tools_to_consider']] or ['    None'])
        lines.extend(f'  Warning  {w}' for w in row['warnings'])
    return '\n'.join(lines)
