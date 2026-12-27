"""Plan optional tool use with the same read-only reviewer as draft."""
import re

from ..core.gitops import Perimeter
from ..core.plan import tasks_by_id
from . import context, reviewer
from .catalog import public_text, valid_name
from .reviewer import DraftError

_INVALID = 'The reviewer returned invalid tool suggestions. Request one list for each task.'
_MENTION = re.compile(
    r'(?i)\b(skill|mcp(?:[ \t]+server)?|server[ \t]+mcp)(?:[ \t]*[:=(][ \t]*|[ \t]+)'
    r"""[`"']?([\w@][\w.:@/+\-]*)|(?<!\w)\$([\w.-]+)|\bmcp__([\w.-]+?)__""")
_HEADER = ('title', 'name', 'description', 'objective', 'summary', 'header', 'project', 'goal')


def project_context(config, locations, catalog, plan=None):
    """Keep enough space for an assignment and the existing draft file lists."""
    data = {'catalog': [], 'readme': {}}
    if plan:
        data['plan'] = {k: plan[k] for k in _HEADER if k in plan and isinstance(plan[k], str)}
        data['plan']['schema_version'] = plan.get('schema_version')
        priorities = plan.get('priorities', [])
        if all(isinstance(p, str) for p in priorities):
            data['plan']['priorities'] = priorities
    seen = set()
    for (rid, branch), folder in locations.items():
        if not folder or folder in seen:
            continue
        seen.add(folder)
        visible = context._visible(folder, config, Perimeter(config.repo(rid)), top_only=True)
        for name in visible:
            if name.lower() in ('readme.md', 'readme', 'readme.txt', 'readme.rst'):
                path = context.check_path(folder, name)
                if path in catalog.private_files:
                    continue
                excerpt, shortened = context._excerpt(path)
                if excerpt:
                    data['readme'][f'{rid}/{branch}'] = excerpt
                    if shortened:
                        data['readme_shortened'] = True
                    break
    for entry in catalog.entries.values():
        data['catalog'].append({k: entry[k] for k in ('type', 'name', 'description')})
    # Preserve all names, shortening long descriptions equally across domains.
    limit = context.INPUT_BYTES // 2
    if context._size(data) > limit:
        for entry in data['catalog']:
            entry['description'] = entry['description'][:120]
        if context._size(data) > limit:
            raise DraftError('The project context is too large. Shorten the catalog or plan header.')
        print('Warning  Tool descriptions were shortened for the reviewer.')
    return data


def _missing(task, catalog):
    fields = [task.get(k) for k in ('title', 'description', 'objective')]
    if isinstance(task.get('acceptance_criteria'), list):
        fields.extend(task['acceptance_criteria'])
    text = '\n'.join(field for field in fields if isinstance(field, str))
    for match in _MENTION.finditer(text):
        label, name, skill, server = match.groups()
        kind = 'skill' if skill or (label or '').lower() == 'skill' else 'mcp'
        name = (name or skill or server).rstrip('.:')
        if valid_name(name) and (kind, name) not in catalog.entries:
            yield f'The assignment mentions {kind} {name}, which is missing from the catalog.'


def checked(catalog, assignment, suggestions):
    if not isinstance(suggestions, list):
        raise DraftError(_INVALID)
    warnings = list(dict.fromkeys(_missing(assignment, catalog)))
    result = []
    seen = set()
    for item in suggestions:
        if not isinstance(item, dict) or set(item) != {'type', 'name', 'reason'}:
            raise DraftError(_INVALID)
        kind, name = item['type'], item['name']
        if not isinstance(kind, str) or not isinstance(name, str):
            raise DraftError(_INVALID)
        key = kind.lower(), name
        if key in seen:
            continue
        seen.add(key)
        entry = catalog.entries.get(key)
        if entry is None:
            label = name if valid_name(name) else 'an unknown name'
            warnings.append(f'The reviewer suggested {label} outside the catalog. Suggestion discarded.')
            continue
        reason = item['reason']
        if not isinstance(reason, str) or not reason.strip() or not reason.isprintable():
            raise DraftError(_INVALID)
        if len(result) >= 8:
            continue
        if key[0] == 'mcp' and not public_text(reason):
            warnings.append(f'Check the explanation for {name}. Suggestion discarded for privacy.')
            continue
        result.append({k: entry[k] for k in ('name', 'type', 'installed', 'source')} | {'reason': reason.strip()})
        if not entry['installed']:
            warnings.append(f"{name} is not installed. Check its source ({entry['source']}).")
        if key[0] == 'mcp' and catalog.unavailable(name):
            warnings.append(f'MCP server {name} is disabled for the author. Check the author settings.')
    return result, warnings


def tool_line(item):
    kind = 'MCP' if item['type'] == 'mcp' else 'skill'
    status = 'installed' if item['installed'] else 'not installed'
    return f"{item['name']} ({kind}, {status}) — {item['reason']}"


def annotate(task, catalog, tid):
    """Consume the review-only field before the engine validates the proposal."""
    if not isinstance(task, dict) or not isinstance(task.get('description'), str):
        return
    if not task['description'].strip():
        raise DraftError('Each task needs a nonempty description.')
    include_section = catalog.entries or 'tools_to_consider' in task
    items, warnings = checked(catalog, task, task.pop('tools_to_consider', []))
    if include_section:
        append_section(task, items)
    for warning in warnings:
        print(f'Warning  {tid}  {warning}')


def append_section(task, items):
    lines = ['- ' + tool_line(item) for item in items] or ['No tools suggested.']
    task['description'] += '\n\n## Tools to consider\n\n' + '\n'.join(lines)


def _selection(reply, ids):
    if not isinstance(reply, dict) or set(reply) != {'tasks'} or not isinstance(reply['tasks'], list):
        raise DraftError(_INVALID)
    selected = {}
    for entry in reply['tasks']:
        if (not isinstance(entry, dict) or set(entry) != {'id', 'tools_to_consider'}
                or not isinstance(entry['id'], str) or entry['id'] in selected):
            raise DraftError(_INVALID)
        selected[entry['id']] = entry['tools_to_consider']
    if selected.keys() != ids:
        raise DraftError(_INVALID)
    return selected


def recommend(config, plan, rows, out, catalog, locations):
    """Attach verified advice to report rows. Publish nothing until every batch succeeds."""
    tasks = tasks_by_id(plan)
    extra = project_context(config, locations, catalog, plan)
    assignments = {}
    for row in rows:
        task = tasks[row['id']]
        data = context.assignment(config, task, catalog.private_files)
        data.update(repository=task['repository'], integration_branch=task['integration_branch'])
        assignments[task['id']] = data

    def review(batch):
        reply = reviewer.propose(config, {**extra, 'tasks': list(batch.values())}, out, tools=True)
        return _selection(reply, batch.keys())

    selected = {}
    budget = context.INPUT_BYTES - context._size({**extra, 'tasks': []})
    batch = {}
    remaining = budget
    for tid, data in assignments.items():
        cost = context._size(data) + 1
        if cost > budget:
            raise DraftError('Shorten the task assignment before requesting tools.')
        if cost > remaining:
            selected.update(review(batch))
            batch = {}
            remaining = budget
        batch[tid] = data
        remaining -= cost
    if batch:
        selected.update(review(batch))
    for row in rows:
        tid = row['id']
        items, warnings = checked(catalog, assignments[tid], selected[tid])
        row['tools_to_consider'] = items
        row['warnings'].extend(warnings)
