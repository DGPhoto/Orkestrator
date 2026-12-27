"""Deterministic plan checks and an estimate for an empty queue."""
import math
from pathlib import Path
from statistics import median

from ..core import plan as engine
from ..core.gitops import Perimeter
from .evidence import cited_files, evidence


def _first_start(plan, tasks, predecessors, conflicts, config):
    roots = [t for tid, t in tasks.items() if not predecessors[tid] and t.get('status', 'approved') == 'approved']
    selected = []
    for task in sorted(roots, key=lambda t: (engine.priority_rank(plan, t), t['id'])):
        tid = task['id']
        if all(frozenset((tid, other)) not in conflicts for other in selected):
            selected.append(tid)
    workers = sessions = limited = None
    if config:
        workers = int(config.data['workers']['development'])
        sessions = int(config.agents[config.role_agent('author')]['max_sessions'])
        limited = selected[:min(workers, sessions)]
    return {'theoretical': selected, 'theoretical_count': len(selected),
            'workers': workers, 'max_sessions': sessions, 'limited': limited,
            'limited_count': len(limited) if limited is not None else None}


def _mandate(root, task):
    text = task['description']
    ref = task.get('description_file')
    if ref:
        try:
            path = (root / ref).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                raise ValueError
            text += '\n' + path.read_text(encoding='utf-8-sig')
        except (OSError, ValueError, RuntimeError):
            return text, False
    return text, True


def _task_report(root, task, predecessors, repo, names, changes, max_cited, scope_ratio):
    tid = task['id']
    patterns = task['allowed_paths']
    perimeter = Perimeter(repo, patterns)
    literals = {p for p in patterns if not any(c in p for c in '*?[')}
    known = literals.union(names or ())
    allowed = None
    if literals == set(patterns):
        allowed = sum(perimeter.allowed(p) for p in literals)
    elif names is not None:
        allowed = sum(perimeter.allowed(p) for p in known)

    warnings = []
    text, complete = _mandate(root, task)
    if not complete:
        warnings.append(f"Cannot read {task['description_file']}. Check the task description file inside the instance.")
    cited = cited_files(text, known)
    outside = [p for p in cited if not perimeter.allowed(p)]
    if not cited and complete:
        warnings.append('No file names found. Add the files to the task description if known.')
    if outside:
        warnings.append('Files outside the allowed paths. Check the description and repository rules.')
    row = {'id': tid, 'status': task.get('status', 'approved'), 'priority': task['priority'],
           'repository': task['repository'], 'integration_branch': task['integration_branch'],
           'allowed_paths': patterns, 'allowed_count': allowed, 'depends_on': task.get('depends_on', []),
           'ancestors': sorted(predecessors), 'cited_files': cited, 'cited_count': len(cited) or None,
           'mandate_complete': complete, 'outside_scope': outside, 'warnings': warnings}
    sample = [{'id': other, 'changed_count': size} for other, size in changes.items() if other != tid]
    typical = None
    if sample:
        typical = median(item['changed_count'] for item in sample)
        row['history'] = {'sample': sample, 'median_changed': typical}
    limit = max_cited if max_cited is not None else max(10, math.ceil(2 * (typical or 0)))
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


def analyze(plan, root, config=None, *, max_cited=None, scope_ratio=3):
    """Analyze an in-memory plan without installing it. The caller loads the optional configuration."""
    root = Path(root).resolve()
    report = {'errors': _validate(plan, config), 'warnings': [], 'conflicts': [], 'tasks': [], 'first_start': None}
    if config is None:
        report['warnings'].append('No usable project.json. Repository rules, branches, roles, validation steps '
                                  'and slot limits cannot be checked. Supply the project settings to check them.')
    if report['errors']:
        return report
    tasks = engine.tasks_by_id(plan)
    predecessors = engine.ancestors(plan)
    conflicts = engine.concurrent_conflicts(plan)
    report['conflicts'] = [
        {'tasks': [a, b], 'reason': engine.conflict_text(tasks[a], tasks[b]), 'reasons': reasons}
        for a, b, reasons in conflicts.values()]
    report['first_start'] = _first_start(plan, tasks, predecessors, conflicts, config)
    sources = evidence(root, plan, config)
    for tid, task in tasks.items():
        repo = config.repo(task['repository']) if config else {}
        names, changes = sources[task['repository'], task['integration_branch']]
        report['tasks'].append(_task_report(root, task, predecessors[tid], repo, names, changes,
                                            max_cited, scope_ratio))
    return report


def render(report):
    def listed(values):
        return ', '.join(values) or 'none'

    def count(value):
        return 'unknown' if value is None else str(value)

    lines = ['Plan analysis']
    lines.extend(f'Warning  {w}' for w in report['warnings'])
    if report['errors']:
        lines.extend(f'Error  {error}' for error in report['errors'])
        lines.append('Correct the plan and run the analysis again.')
        return '\n'.join(lines)
    start = report['first_start']
    lines += ['', 'Estimated first start with an empty queue',
              f"  Theoretical ({start['theoretical_count']}) {listed(start['theoretical'])}"]
    if start['limited'] is not None:
        lines.append(f"  With available slots ({start['limited_count']}) {listed(start['limited'])}"
                     f"  (workers {start['workers']}, author sessions {start['max_sessions']})")
    lines += ['', f"Conflicts ({len(report['conflicts'])})"]
    for pair in report['conflicts']:
        lines.append(f"  Warning  {' and '.join(pair['tasks'])} cannot run together because {pair['reason']}.")
    if report['conflicts']:
        lines.append('  Narrow the paths or order the tasks if they must share a resource.')
    for row in report['tasks']:
        thresholds = row['thresholds']
        lines += ['', f"{row['id']}  {row['status']}  {row['priority']}  "
                      f"{row['repository']} / {row['integration_branch']}",
                  f"  Depends on {listed(row['depends_on'])}  |  All predecessors {listed(row['ancestors'])}",
                  f"  Allowed paths  {listed(row['allowed_paths'])}",
                  f"  Cited files  {listed(row['cited_files']) if row['cited_files'] else 'unknown'}",
                  f"  {count(row['allowed_count'])} allowed, {count(row['cited_count'])} cited"]
        if row['outside_scope']:
            lines.append(f"  Outside the allowed paths  {listed(row['outside_scope'])}")
        if 'history' in row:
            history = row['history']
            sample = ', '.join(f"{s['id']} ({s['changed_count']})" for s in history['sample'])
            lines.append(f"  {history['median_changed']} changed (median, sample size {len(history['sample'])})  {sample}")
        lines.append(f"  Size limit {thresholds['max_cited']} cited files  |  Scope ratio {thresholds['scope_ratio']}x")
        lines.extend(f'  Warning  {w}' for w in row['warnings'])
    return '\n'.join(lines)
