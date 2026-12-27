"""Suggest one independently reviewable change to a plan, without installing it."""
import copy
import re
import sys
import tempfile
from collections import Counter
from pathlib import Path

from ..adapters.protocol import strict_json
from ..core import plan as engine
from ..core.config import ConfigError, load_config
from . import analysis, context
from .draft import _destination, _rename_noreplace
from .evidence import cited_files
from .reviewer import DraftError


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
            raise DraftError('Include every file from the objective and criteria in the task description.')
        other = sentence
        for path in sorted(paths, key=len, reverse=True):
            other = other.replace(path, '')
        words = tuple(re.findall(r'[^\W\d_]+', other.casefold()))
        if words:
            outcomes.setdefault(paths, {})[words] = sentence

    groups = [paths for paths in outcomes if not any(paths < p for p in outcomes)]
    if len(groups) < 2 or set().union(*groups) != files or sum(map(len, groups)) != len(files):
        raise DraftError('No separate goals found. Describe each independent outcome with its own files.')
    if any(paths and not any(paths <= group for group in groups) for _, paths in parts):
        raise DraftError('One instruction or criterion covers multiple goals. Keep the work together.')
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
            raise DraftError('Describe distinct outcomes for the files before splitting this task.')
    return goals


def _instructions(text, files):
    sentences = re.split(r'\n+|(?<=[.;!?])\s+', text)
    return [(s, frozenset(cited_files(s, files))) for s in sentences if s.strip()]


def _goals(task, row, config):
    """Keep whole instructions and criteria. Never divide a file list by position."""
    text, complete = analysis._mandate(config.root, task)
    if not complete or not row['mandate_complete']:
        raise DraftError('Restore the missing description file before splitting this task.')
    files = set(row['cited_files'])
    if row['outside_scope'] or set(cited_files(text, files)) != files:
        raise DraftError('Check the task description and allowed paths before splitting this task.')
    criteria = task['acceptance_criteria']
    if not criteria or not all(isinstance(c, str) and c.strip() for c in criteria):
        raise DraftError('Write clear acceptance criteria before splitting this task.')
    if len(files) < 2:
        raise DraftError('Identify separate goals and the files each needs in the task description.')
    folder = next(path for repo, branch, path in context.copies(config)
                  if (repo, branch) == (task['repository'], task['integration_branch']))
    for name in sorted(files):
        path = context.check_path(folder, name)
        if path and path.is_dir():
            raise DraftError('Name individual files for each goal instead of directories.')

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
            raise DraftError('Give every goal at least one acceptance criterion.')
        goals.append((sorted(group), '\n'.join(targets), '\n'.join(lines) or goal, assigned))
    return goals


def _replace(plan, tid, goals):
    proposal = copy.deepcopy(plan)
    parent = engine.tasks_by_id(proposal)[tid]
    children = []
    for number, (paths, goal, description, criteria) in enumerate(goals, 1):
        child = copy.deepcopy(parent)
        child.pop('description_file', None)  # Its instructions are now inline.
        child.update(id=f'{tid}{number}', title=f"{parent['title']} ({number})",
                     objective=goal,
                     description=description, allowed_paths=paths,
                     acceptance_criteria=criteria)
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


def _show(label, plan, report, ids):
    print(label)
    print(analysis.render(report))
    tasks = engine.tasks_by_id(plan)
    for tid in ids:
        task = tasks[tid]
        print(f"\n{tid} goal  {task['objective']}")
        print('  Acceptance criteria')
        for criterion in task['acceptance_criteria']:
            print(f'    - {criterion}')


def _suggest(plan, selected, config, destination):
    before = analysis.analyze(plan, config.root, config)
    before['plan_file'] = str(config.root / 'plan.json')
    if before['errors']:
        raise DraftError(analysis.render(before))
    tasks = engine.tasks_by_id(plan)
    if selected is not None and selected not in tasks:
        raise DraftError('Unknown task. Choose an ID from plan.json.')
    ranked = _candidates(before, selected)
    _show('Before', plan, before, [row['id'] for _, _, row in ranked])
    if not ranked:
        print('\nNo large task or task with two or more conflicts. Use --task ID to check a particular task.')
        return None
    print('\nTasks to check in order')
    for count, size, row in ranked:
        print(f"  {row['id']}  Conflicts ({count})  Cited files ({size or 'unknown'})")
    for _, _, row in ranked:
        tid = row['id']
        try:
            goals = _goals(tasks[tid], row, config)
        except DraftError as exc:
            print(f'No split for {tid}. {exc}')
            continue
        proposal = _replace(plan, tid, goals)
        after = analysis.analyze(proposal, config.root, config)
        after['plan_file'] = str(destination)
        if after['errors']:
            raise DraftError(f'Cannot split {tid}. ' + analysis.render(after))
        ids = [task['id'] for task in proposal['tasks'] if task['id'] not in tasks]
        if any(row['outside_scope'] or row['cited_files'] != row['allowed_paths']
               for row in after['tasks'] if row['id'] in ids):
            raise DraftError(f'Cannot split {tid}. Check the files named in each instruction.')
        print(f"\nSplit {tid} into {', '.join(ids)}. The goals use separate files.")
        _show('After', proposal, after, ids)
        if after['conflicts']:
            print('\nConflicts remain. Check the pairs above before using the proposal.')
        if after['first_start']['limited_count'] <= before['first_start']['limited_count']:
            print('The estimated number of starts with available slots does not increase.')
        return proposal
    return None


def split(root, selected, out):
    try:
        config = load_config(root.resolve(strict=True))
        out = _destination(config, out)
        try:
            plan = strict_json((config.root / 'plan.json').read_text(encoding='utf-8-sig'))
        except (OSError, ValueError, RecursionError) as exc:
            raise DraftError('Check plan.json in the selected instance. Use valid JSON with unique fields.') from exc
        proposal = _suggest(plan, selected, config, out / 'plan.json')
        if proposal is None:
            print('No proposal saved. The original plan is unchanged.')
            return 0
        out = _destination(config, out)
        out.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=out) as tmp:
            source = Path(tmp) / 'plan.json'
            source.write_bytes(engine.plan_text(proposal).encode('utf-8'))
            _rename_noreplace(source, out / 'plan.json')
    except DraftError as exc:
        print(f'Error  {exc}', file=sys.stderr)
        return 1
    except ConfigError:
        print('Error  Check project.json in the selected instance.', file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        print('Error  Cannot prepare the split. Check the instance, plan and output folder.', file=sys.stderr)
        return 1
    print(f'\nOriginal plan identifier  {engine.plan_hash(plan)}')
    print(f'Proposal saved in {out / "plan.json"}. Nothing was applied. '
          'Check that the goals are independent and all requirements are covered before using plan apply.')
    return 0
