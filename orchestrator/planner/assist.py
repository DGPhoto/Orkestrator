"""Ask for parts of one assignment. Only the Planner edits the plan copy."""
import re
from itertools import combinations

from ..core import plan as engine
from ..core.gitops import Perimeter
from . import context, reviewer, tools
from .catalog import Catalog
from .evidence import cited_files
from .reviewer import DraftError


def _text(value):
    return isinstance(value, str) and value.strip() and '\0' not in value


def suggest_for_children(config, task, folder, out, assignment, proposal, rows, manual):
    """The local split still needs a safe original assignment before sending any of it."""
    locations = {(task['repository'], task['integration_branch']): folder}
    available = Catalog(config, locations, manual)
    if not available.entries:
        tools.project_context(config, locations, available, optional=True)
        return
    if context.assignment(config, task, available.private_files)['description'] != assignment:
        raise DraftError(f"The description file for {task['id']} changed. Check the assignment and try again.")
    tools.recommend(config, proposal, rows, out, available, locations, optional=True)
    children = engine.tasks_by_id(proposal)
    for row in rows:
        tools.append_section(children[row['id']], row.get('tools_to_consider'))


def goals(config, task, folder, out, assignment, plan, manual):
    scope = Perimeter(config.repo(task['repository']), task['allowed_paths'])
    locations = {(task['repository'], task['integration_branch']): folder}
    available = Catalog(config, locations, manual)
    extra = tools.project_context(config, locations, available, plan, optional=True)
    inputs = context.split_inputs(config, task, folder, scope, extra, available.private_files)
    if inputs['description'] != assignment:
        raise DraftError(f"The description file for {task['id']} changed. Check the assignment and try again.")
    if inputs['truncated']:
        print('Warning  Some file names or excerpts were shortened for the reviewer.')
    reply = reviewer.propose(config, inputs, out, split=True)
    context.check_proposal(reply)
    if not isinstance(reply, dict) or set(reply) != {'parts'} or not isinstance(reply['parts'], list):
        raise DraftError('The reviewer must return a list of parts.')
    parts = reply['parts']
    if not parts:
        return [], {}
    if not 2 <= len(parts) <= 4:
        raise DraftError('Ask the reviewer for 2 to 4 parts.')
    allowed = set(task.get('depends_on', []))
    allowed.update(f"{task['id']}{n}" for n in range(1, len(parts) + 1))
    sections = {}
    for index, part in enumerate(parts, 1):
        tid = f"{task['id']}{index}"
        sections[tid] = tools.take_suggestions(part, available, tid, requested='catalog' in extra)
        if not isinstance(part, dict) or set(part) != {
                'title', 'description', 'allowed_paths', 'acceptance_criteria', 'depends_on'}:
            raise DraftError('Each part needs only a title, description, allowed paths, criteria and dependencies.')
        if not _text(part['title']) or not _text(part['description']):
            raise DraftError('Each part needs a nonempty title and description.')
        for field in ('allowed_paths', 'acceptance_criteria', 'depends_on'):
            items = part[field]
            if not isinstance(items, list) or not all(_text(item) for item in items):
                raise DraftError(f'Each part needs a list of names or statements for {field}.')
        if not part['allowed_paths'] or not part['acceptance_criteria']:
            raise DraftError('Each part needs files and acceptance criteria.')
        for dependency in part['depends_on']:
            if dependency not in allowed:
                raise DraftError(f'{tid} cannot depend on {dependency!r}. Only the new parts and the '
                                 'original prerequisites are allowed as dependencies.')
        for name in part['allowed_paths']:
            if context.is_directory(folder, name):
                raise DraftError('Name individual files for each part instead of directories.')
            if not scope.allowed(name):
                raise DraftError('A proposed file is outside the original allowed paths or project rules.')
    assigned = {item for part in parts for item in part['acceptance_criteria']}
    if not set(task['acceptance_criteria']) <= assigned:
        raise DraftError('The split is missing an original acceptance criterion. Keep every criterion unchanged.')
    return parts, sections


# Only recognize a direct instruction at the start of a sentence or list item.
# "Do not touch x" and "Edit y to match x" can both cite x as context.
_DIRECT_EDIT = re.compile(
    r'(?:^|[.!?;]\s)[ \t]*(?:[-*][ \t]+)?(?:please\s+)?'
    r'(?:change|edit|modify|update|rewrite|replace|delete|remove|rename|create|touch)\s+'
    r'''(?:the file\s+)?(?:([`"'])([^\n`"']+)\1|([\w.+/-]+))''', re.I | re.M)


def check_parts(proposal, ids, rows):
    """Check instructions and overlap even for parts absent from the conflict count."""
    tasks = engine.tasks_by_id(proposal)
    files = {path for tid in ids for path in tasks[tid]['allowed_paths']}
    references = {}
    for row in rows:
        part = row['id']
        if part not in ids:
            continue
        # A new file assigned to a sibling may not yet be in the local inventory.
        description = tasks[part]['description']
        mentioned = files.intersection(cited_files(description, files))
        references[part] = sorted(set(row['outside_scope']) | (mentioned - set(row['allowed_paths'])))
        for match in _DIRECT_EDIT.finditer(description):
            name = (match[2] or match[3].rstrip('.')).removeprefix('./')
            if name in references[part]:
                raise DraftError(f'{part} asks to change {name} outside its allowed paths. '
                                 'Check the files named in its instructions.')

    predecessors = engine.ancestors(proposal)
    for left, right in combinations(ids, 2):
        if left in predecessors[right] or right in predecessors[left]:
            continue
        # The reviewer can only supply literal paths. Protect case-insensitive drives too.
        left_files = {path.casefold() for path in tasks[left]['allowed_paths']}
        if any(path.casefold() in left_files for path in tasks[right]['allowed_paths']):
            raise DraftError(f'The files for {left} and {right} overlap. Separate them or declare a dependency.')
    return references
