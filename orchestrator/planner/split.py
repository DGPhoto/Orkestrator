"""Suggest one independently reviewable change to a plan, without installing it."""
import copy
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

from ..core import plan as engine
from ..core.config import ConfigError, load_config
from . import analysis, assist, context, estimates, tools
from .draft import _destination, _rename_noreplace
from .evidence import cited_files
from .reviewer import DraftError


class NoGroups(DraftError):
    """The assignment is available but the local rules cannot separate it."""


def _blocked(root, tid):
    state = analysis.task_state(root, tid)
    if state is None:
        return f'Cannot verify the saved state of {tid}. Check its file in state/tasks.'
    if analysis.completed(state):
        return f'{tid} is already complete.'
    if analysis.started(state):
        return f'{tid} has already started. Its allowed paths cannot be narrowed.'
    return None


def _candidates(report, selected):
    # P01 already excludes ordered pairs (including transitive dependencies).
    counts = Counter(tid for pair in report['conflicts'] for tid in pair['tasks'])
    ranked = []
    for row in report['tasks']:
        tid = row['id']
        size = row['cited_count'] or 0
        if selected is not None:
            if tid != selected:
                continue
        elif counts[tid] < 2 and size <= row['thresholds']['max_cited']:
            continue
        ranked.append((counts[tid], size, row))
    return sorted(ranked, key=lambda item: (-item[0], -item[1], item[2]['id']))


def _outcomes(parts, files):
    """Keep maximal sets so that a check for one file can refine a larger goal."""
    outcomes = {}
    for sentence, paths in parts:
        if not paths:
            continue
        if not paths <= files:
            raise NoGroups('Include every file from the objective and criteria in the task description.')
        other = sentence
        for path in sorted(paths, key=len, reverse=True):
            other = other.replace(path, '')
        words = tuple(re.findall(r'[^\W\d_]+', other.casefold()))
        if words:
            outcomes.setdefault(paths, {})[words] = sentence

    groups = [paths for paths in outcomes if not any(paths < p for p in outcomes)]
    if len(groups) < 2 or set().union(*groups) != files or sum(map(len, groups)) != len(files):
        raise NoGroups('No separate goals found. Describe each independent outcome with its own files.')
    if any(paths and not any(paths <= group for group in groups) for _, paths in parts):
        raise NoGroups('One instruction or criterion covers multiple goals. Keep the work together.')
    # Repeated labels such as "File src/a" and "File src/x" do not describe
    # distinct work. Look for an instruction or check specific to each group.
    counts = Counter(words for group in groups for words in outcomes[group])
    goals = {}
    for group in groups:
        for words, sentence in outcomes[group].items():
            if counts[words] == 1:
                goals[group] = sentence
                break
        else:
            raise NoGroups('Describe distinct outcomes for the files before splitting this task.')
    return goals


def _instructions(text, files):
    sentences = re.split(r'\n+|(?<=[.;!?])\s+', text)
    return [(s, frozenset(cited_files(s, files))) for s in sentences if s.strip()]


def _goals(task, row, text, folder):
    """Keep whole instructions and criteria. Never divide a file list by position."""
    criteria = task['acceptance_criteria']
    if not criteria or not all(isinstance(c, str) and c.strip() for c in criteria):
        raise DraftError('Write clear acceptance criteria before splitting this task.')
    files = set(row['cited_files'])
    if set(cited_files(text, files)) != files:
        raise DraftError('Check the task description and allowed paths before splitting this task.')
    if row['outside_scope']:
        raise NoGroups('Check the task description and allowed paths before splitting this task.')
    if len(files) < 2:
        raise NoGroups('Identify separate goals and the files each needs in the task description.')
    for name in sorted(files):
        if isinstance(folder, context.BranchFiles) and name in folder.links:
            raise NoGroups('Choose individual files instead of links.')
        if context.is_directory(folder, name):
            raise NoGroups('Name individual files for each goal instead of directories.')

    parts = _instructions(text, files)
    objectives = _instructions(task['objective'], files)
    checks = [(s, frozenset(cited_files(s, files))) for s in criteria]
    goals = []
    for group, goal in _outcomes(parts + objectives + checks, files).items():
        # Empty sets belong to every group. Keep shared requirements verbatim.
        lines = [s for s, paths in parts if paths <= group]
        targets = [s for s, paths in objectives if paths <= group]
        if goal not in targets:
            targets.insert(0, goal)
        assigned = [s for s, paths in checks if paths <= group]
        if not assigned:
            raise NoGroups('Give every goal at least one acceptance criterion.')
        goals.append(dict(allowed_paths=sorted(group), objective='\n'.join(targets),
                          description='\n'.join(lines) or goal, acceptance_criteria=assigned))
    return goals


def _replace(plan, tid, goals, weights):
    proposal = copy.deepcopy(plan)
    parent = engine.tasks_by_id(proposal)[tid]
    children = []
    for number, part in enumerate(goals, 1):
        child = copy.deepcopy(parent)
        child.pop('description_file', None)  # Its instructions are now inline.
        title = part.get('title', f"{parent['title']} ({number})")
        child.update(id=f'{tid}{number}', estimate=weights[number - 1], title=title,
                     objective=part.get('objective', title), description=part['description'],
                     allowed_paths=part['allowed_paths'],
                     acceptance_criteria=part['acceptance_criteria'])
        if parent.get('depends_on') or part.get('depends_on'):
            dependencies = parent.get('depends_on', []) + part.get('depends_on', [])
            child['depends_on'] = list(dict.fromkeys(dependencies))
        if parent.get('development_branch'):
            child['development_branch'] = f"{parent['development_branch']}-{number}"
        children.append(child)
    tasks = proposal['tasks']
    index = tasks.index(parent)
    tasks[index:index + 1] = children
    ids = [child['id'] for child in children]
    for task in tasks:
        for field in ('depends_on', 'independent_of'):
            if field in task and not isinstance(task[field], list):
                raise DraftError(f"Use a list of task IDs for {field} in {task['id']}.")
            if tid in task.get(field, []):
                task[field] = [new for old in task[field] for new in (ids if old == tid else [old])]
    return proposal


def _show(label, plan, report, ids, *, references=None):
    print(label)
    print(analysis.render(report))
    tasks = engine.tasks_by_id(plan)
    for tid in ids:
        task = tasks[tid]
        print(f"\n{tid} goal  {task['objective']}")
        if references is not None:
            print(f"  {task['description']}")
            if references[tid]:
                print(f"  Warning  {tid} mentions {', '.join(references[tid])} outside its allowed paths. "
                      "Confirm that these references are read-only.")
        print('  Acceptance criteria')
        for criterion in task['acceptance_criteria']:
            print(f'    - {criterion}')


def _analyze(plan, config, path, include_completed, measurements):
    report = analysis.analyze(plan, config.root, config, remaining_only=not include_completed,
                              measurements=measurements)
    report.update(plan_file=str(path), include_completed=include_completed)
    if report['errors']:
        raise DraftError(analysis.render(report))
    return report


def _check_work(before, remaining, in_progress):
    if {row['id'] for row in before['tasks']} != remaining:
        raise DraftError('Completed tasks changed during the check. Check the task IDs and try again.')
    if before['in_progress'] != in_progress:
        raise DraftError('Work in progress changed during the check. Review the current tasks and try again.')


def _check_parts(before, after, proposal, tid, ids, reviewed):
    # A completion during a review must not count as a benefit of the split.
    remaining = {row['id'] for row in before['tasks']} - {tid}
    _check_work(after, remaining | set(ids), before['in_progress'])
    if reviewed:
        return assist.check_parts(proposal, ids, after['tasks'])
    for row in after['tasks']:
        if row['id'] not in ids:
            continue
        if row['outside_scope'] or row['cited_files'] != row['allowed_paths']:
            raise DraftError(f'Cannot split {tid}. Check the files named in each instruction.')


def _improves_tie(old, new, parent, ids, fixed):
    # Extra checks alone raise work / elapsed time. Look for actual concurrent parts.
    if parent not in old['timeline'] or any(tid not in new['timeline'] for tid in ids):
        print('No improvement. The schedule does not include all the work being compared.')
        return False
    intervals = sorted((new['timeline'][tid]['start_hours'], new['timeline'][tid]['finish_hours'])
                       for tid in ids)
    overlap = any(right[0] < left[1] for left, right in zip(intervals, intervals[1:]))
    original = old['timeline'][parent]['finish_hours']
    finish = max(end for _, end in intervals)
    print('The estimated critical path takes the same time.')
    if finish != original:
        print(f'The last part finishes at {finish:.3f} h instead of {original:.3f} h.')
    if overlap and finish <= original:
        print('The parts overlap and finish no later than the original task.')
        return True
    if not overlap:
        print('No improvement. The parts do not overlap.')
    else:
        print('No improvement. The parts overlap but finish later than the original task.')
    print(f'The fixed cost of extra checks, review and integration adds {(len(ids) - 1) * fixed:.3f} hours of work.')
    return False


def _improves(before, after, parent, ids):
    if after['conflicts']:
        delta = len(after['conflicts']) - len(before['conflicts'])
        print(f'\nConflicts remain. Change in conflicting pairs {delta:+d}.')
        peers = {}
        for pair in after['conflicts']:
            if any(tid in ids for tid in pair['tasks']):
                for tid, paths in pair['scopes'].items():
                    if tid not in ids and paths:
                        peers.setdefault(tid, set()).update(paths)
        for tid, paths in peers.items():
            print(f"Narrow the allowed paths of {tid} ({', '.join(sorted(paths))}) if possible.")
    if after['first_start']['limited_count'] <= before['first_start']['limited_count']:
        print('The estimated number of starts with available slots does not increase.')
    old, new = before['simulation'], after['simulation']
    change = new['critical_path_hours'] - old['critical_path_hours']
    if new['steps'] < old['steps']:
        print('The schedule uses fewer steps (start groups).')
    elif new['steps'] > old['steps']:
        print('The split adds steps (start groups).')
    fixed = after['calibration']['fixed_hours']
    if change > 0:
        print(f'No improvement. The estimated critical path is {change:.3f} hours longer.')
        extra = len(new['critical_path']) - len(old['critical_path'])
        if extra > 0:
            print(f'The fixed cost of checks, review and integration adds {extra * fixed:.3f} hours '
                  f'to this path ({fixed:.3f} hours per task).')
            if extra * fixed > change:
                print('This outweighs the development time saved on the path.')
        return False
    if change == 0:
        if not _improves_tie(old, new, parent, ids, fixed):
            return False
    else:
        print(f'The estimated critical path is {-change:.3f} hours shorter.')
    if new['weighted_average_parallelism'] > old['weighted_average_parallelism']:
        print('Average parallelism increases when weighted by time.')
    return True


def _suggest(plan, selected, config, source, out, include_completed, assisted, catalog):
    measurements = analysis.Measurements()
    before = _analyze(plan, config, source, include_completed, measurements)
    tasks = engine.tasks_by_id(plan)
    if selected is not None and selected not in tasks:
        raise DraftError(f'Unknown task. Choose an ID from {source}.')
    ranked = _candidates(before, selected)
    _show('Before', plan, before, [row['id'] for _, _, row in ranked])
    if selected and not ranked:
        print(f'No split for {selected}. The task is already complete.')
        return None
    if not ranked:
        print('\nNo large task or task with two or more conflicts. Use --task ID to check a particular task.')
        return None
    print('\nTasks to check in order')
    for count, size, row in ranked:
        print(f"  {row['id']}  Conflicts ({count})  Cited files ({size or 'unknown'})")
    for _, _, row in ranked:
        tid = row['id']
        reason = _blocked(config.root, tid)
        if reason:
            print(f'No split for {tid}. {reason}')
            continue
        task = tasks[tid]
        folder = next(path for repo, branch, path in context.copies(config)
                      if (repo, branch) == (task['repository'], task['integration_branch']))
        sections = None
        text, complete = analysis._mandate(config.root, task)
        if not complete or not row['mandate_complete']:
            print(f'No split for {tid}. Restore the missing description file before splitting this task.')
            continue
        try:
            goals = _goals(task, row, text, folder)
        except NoGroups as exc:
            if not assisted:
                print(f'No split for {tid}. {exc}')
                continue
            print(f'No separate file groups found for {tid}.')
            # Every possible review needs at least these two IDs.
            required = {f'{tid}1'.casefold(), f'{tid}2'.casefold()}
            for existing in tasks:
                if existing.casefold() in required:
                    raise DraftError(f'Cannot split {tid}. Task {existing} is already in the plan.')
            goals, sections = assist.goals(config, task, folder, _destination(config, out), text, plan, catalog)
            if not goals:
                print(f'No split for {tid}. The reviewer found no independent parts.')
                return None
        except DraftError as exc:
            print(f'No split for {tid}. {exc}')
            continue
        branch = task['repository'], task['integration_branch']
        weights = estimates.divide(row['weight'], goals, measurements.sources[branch])
        proposal = _replace(plan, tid, goals, weights)
        after = _analyze(proposal, config, out / 'plan.json', include_completed, measurements)
        ids = [task['id'] for task in proposal['tasks'] if task['id'] not in tasks]
        references = _check_parts(before, after, proposal, tid, ids, sections is not None)
        if sections is not None:
            proposed = engine.tasks_by_id(proposal)
            for child, items in sections.items():
                tools.append_section(proposed[child], items)
        elif assisted:
            children = [row for row in after['tasks'] if row['id'] in ids]
            assist.suggest_for_children(config, task, folder, _destination(config, out), text,
                                        proposal, children, catalog)
        print(f"\nSplit {tid} into {', '.join(ids)}.")
        _show('After', proposal, after, ids, references=references)
        if _improves(before, after, tid, ids):
            return proposal, text, before
    return None


def _recheck(root, source, path, plan, proposal, assignment, before):
    """Check the source again immediately before publication, especially after a slow review."""
    if analysis.load_plan(root, source) != (path, plan):
        raise DraftError('The source plan changed. Check the current plan and try again.')
    changes = engine.delta(plan, proposal)
    for tid in changes['removed']:
        task = engine.tasks_by_id(plan)[tid]
        if analysis._mandate(root, task) != (assignment, True):
            raise DraftError(f'The description file for {tid} changed. Check the assignment and try again.')
    for tid in changes['changed']:
        state = analysis.task_state(root, tid)
        if state is None or analysis.completed(state) or state.get('integration_journal'):
            raise DraftError(f'Cannot update dependencies for {tid}. Check its saved state.')
    for tid in changes['added'] + changes['removed']:
        reason = _blocked(root, tid)
        if reason:
            raise DraftError(reason)
    if not before['include_completed']:
        # Tool suggestions for a local split can take time after the second analysis.
        current = {'warnings': []}
        work = analysis._work_plan(plan, root, current, remaining_only=True, with_details=False)
        _check_work(before, set(engine.tasks_by_id(work)), current['in_progress'])


def split(root, selected, out, *, source=None, include_completed=False, assist=False, catalog=None):
    try:
        config = load_config(root.resolve(strict=True))
        out = _destination(config, out)
        path, plan = analysis.load_plan(config.root, source)
        if plan is None:
            raise DraftError(f'Cannot read {path}. Use valid JSON with unique fields.')
        # A split prints objectives and copies even the tasks outside the review.
        context.check_proposal(plan)
        result = _suggest(plan, selected, config, path, out, include_completed, assist, catalog)
        if result is None:
            print('No proposal saved. The original plan is unchanged.')
            return 0
        proposal, assignment, before = result
        out = _destination(config, out)
        out.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=out) as tmp:
            staged = Path(tmp) / 'plan.json'
            staged.write_bytes(engine.plan_text(proposal).encode('utf-8'))
            _recheck(config.root, source, path, plan, proposal, assignment, before)
            _rename_noreplace(staged, out / 'plan.json')
    except DraftError as exc:
        print(f'Error  {exc}\nNo proposal saved.', file=sys.stderr)
        return 1
    except ConfigError:
        print('Error  Check project.json in the selected instance.', file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, OverflowError,
            subprocess.SubprocessError):
        print('Error  Cannot prepare the split. Check the instance, plan and output folder.', file=sys.stderr)
        return 1
    print(f'\nOriginal plan identifier  {engine.plan_hash(plan)}')
    print(f'Proposal saved in {out / "plan.json"}. Nothing was applied. '
          'Check that the goals are independent and all requirements are covered before running plan apply manually.')
    return 0
