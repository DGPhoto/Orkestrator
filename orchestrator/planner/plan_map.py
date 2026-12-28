"""Render a validated plan and its analysis as one offline HTML document."""
from collections import defaultdict
from graphlib import TopologicalSorter
from html import escape
from pathlib import Path
from string import Template
from textwrap import wrap

from ..core import state
from . import estimates
from .analysis import main_warnings
from .context import server_definition
from .tools import tool_line

WIDTH, HEIGHT = 292, 164
COLUMN, ROW = WIDTH + 104, HEIGHT + 42
LEFT, TOP = 56, 64


def _display(value):
    # The map also shows completed tasks that were never sent for review.
    text = str(value)
    return 'Server settings omitted.' if server_definition(text) else text


def _text(value):
    return escape(_display(value))


def _status(task, detail):
    saved = detail['status']
    if detail['completed']:
        return 'completed', 'Completed'
    if (task.get('status') == 'suspended' or saved in state.BLOCKED
            or saved in (state.WAITING_SERVICE, state.WAITING_BUDGET)):
        return 'suspended', 'Suspended'
    if detail['started'] or saved in state.RUNNING_STATUS.values() or saved == state.FIXING:
        return 'active', 'In progress'
    return 'todo', 'To do'


def _layout(tasks):
    """Use the longest dependency chain, retaining plan order within a level."""
    graph = {t['id']: t.get('depends_on', []) for t in tasks}
    levels = {}
    for tid in TopologicalSorter(graph).static_order():
        levels[tid] = max((levels[parent] + 1 for parent in graph[tid]), default=0)
    columns = defaultdict(list)
    for task in tasks:
        columns[levels[task['id']]].append(task)
    positions = {}
    for level in range(len(columns)):
        for row, task in enumerate(columns[level]):
            positions[task['id']] = (LEFT + level * COLUMN, TOP + row * ROW)
    return columns, positions


def _dependency(parent, child, positions):
    x, y = positions[parent]
    end, bottom = positions[child]
    x += WIDTH
    y += HEIGHT // 2
    bottom += HEIGHT // 2
    if end - x < COLUMN:
        mid = (x + end) // 2
        path = f'M{x} {y} C{mid} {y} {mid} {bottom} {end - 4} {bottom}'
    else:
        # Route past intermediate columns in the space between rows.
        path = f'M{x} {y} h32 V{y + ROW // 2} H{end - 32} V{bottom} H{end - 4}'
    return (f'<path class="dependency" data-from="{_text(parent)}" data-to="{_text(child)}" '
            f'd="{path}" marker-end="url(#arrow)"/>')


def _conflict(pair, positions):
    a, b = pair['tasks']
    x, y = positions[a]
    end, bottom = positions[b]
    y += HEIGHT - 25
    bottom += HEIGHT - 25
    if x == end:
        offset = 16 + min(30, 6 * (abs(bottom - y) // ROW))
        path = f'M{x} {y} h-{offset} V{bottom} H{end}'
    else:
        if x > end:
            x, end, y, bottom = end, x, bottom, y
        path = f'M{x + WIDTH} {y} h22 V{y + 38} H{end - 22} V{bottom} H{end}'
    label = _text(f"{a} and {b} cannot run together because {pair['reason']}.")
    return (f'<g class="conflict" role="button" tabindex="0" aria-label="{label}" aria-controls="reason">'
            f'<title>{label}</title><path class="hit" d="{path}"/>'
            f'<path d="{path}" stroke-dasharray="7 5"/></g>')


def _node(task, status, position, first, faded, row):
    x, y = position
    tid, title, priority = _text(task['id']), _text(task['title']), _text(task['priority'])
    kind, label = status
    classes = f'node {kind}' + (' first' if first else '') + (' faded' if faded else '')
    badge = '<text class="badge" x="274" y="27" text-anchor="end">First start</text>' if first else ''
    name = f'{tid} · {title} · {label} · Priority {priority}' + (' · First start' if first else '')
    timing = ''
    if row:
        value = f"{row['weight']:.3f} points · {row['estimated_hours']:.3f} h"
        name += ' · ' + value
        timing = f'<text x="18" y="108">{value}</text>'
    lines = wrap(_display(task['title']), width=28, max_lines=2, placeholder='…')
    heading = ''.join(f'<text class="heading" x="18" y="{59 + i * 22}">{_text(line)}</text>'
                      for i, line in enumerate(lines))
    return f'''<g class="{classes}" transform="translate({x} {y})" tabindex="0" role="button"
    data-id="{tid}" data-title="{title}" aria-label="{name}" aria-controls="task-{tid}">
<title>{name}</title>
<rect class="card" width="{WIDTH}" height="{HEIGHT}" rx="14"/>
<text class="identifier" x="18" y="28">{tid}</text>{badge}
{heading}
{timing}
<circle cx="23" cy="138" r="5"/>
<text class="status" x="36" y="143">{label}</text>
<text class="priority" x="274" y="143" text-anchor="end">Priority {priority}</text>
</g>'''


def _items(values):
    if not values:
        return '<p>None</p>'
    return '<ul>' + ''.join(f'<li>{_text(item)}</li>' for item in values) + '</ul>'


def _panel(task, status, detail, conflicts, row):
    timing = ''
    if row:
        timing = (f"<p>Estimated weight · {row['weight']:.3f} points ({row['weight_source']})"
                  f" · {row['estimated_hours']:.3f} estimated hours</p>")
    tools = ''
    if 'tools_to_consider' in row:
        tools = '<h3>Tools to consider</h3>' + _items([tool_line(t) for t in row['tools_to_consider']])
    tid = _text(task['id'])
    description = detail['file_text'] if detail['file_text'] is not None else task['description']
    scope = task['allowed_paths']
    resources = task.get('shared_resources')
    shared = '<h3>Shared resources</h3>' + _items(resources) if resources else ''
    return f'''<dialog id="task-{tid}" aria-labelledby="heading-{tid}">
<form method="dialog"><button autofocus>Close</button></form>
<h2 id="heading-{tid}">{tid} · {_text(task['title'])}</h2>
<p>{status[1]} · Priority {_text(task['priority'])}</p>
{timing}<h3>Description</h3><div class="description">{_text(description)}</div>
<h3>Objective</h3><p>{_text(task['objective'])}</p>
<h3>Acceptance criteria</h3>{_items(task['acceptance_criteria'])}
{tools}<h3>Allowed paths</h3><p>{_text(task['repository'])} / {_text(task['integration_branch'])}</p>
{_items(scope)}{shared}
<h3>Depends on</h3>{_items(task.get('depends_on'))}
<h3>Conflicts</h3>{_items(conflicts)}
<h3>Warnings</h3>{_items(row.get('warnings'))}
</dialog>'''


def render_map(plan, report):
    tasks = plan['tasks']
    details = report['details']
    columns, positions = _layout(tasks)
    rows = {row['id']: row for row in report['tasks']}
    start = report['first_start']
    first = set(start['theoretical'] if start['limited'] is None else start['limited'])
    completed = sum(d['completed'] for d in details.values())
    conflicts = defaultdict(list)
    edges = [_dependency(parent, task['id'], positions)
             for task in tasks for parent in task.get('depends_on', [])]
    for pair in report['conflicts']:
        edges.append(_conflict(pair, positions))
        a, b = pair['tasks']
        conflicts[a].append(f"With {b} because {pair['reason']}.")
        conflicts[b].append(f"With {a} because {pair['reason']}.")

    nodes, panels = [], []
    for level in range(len(columns)):
        nodes.append(f'<text class="level" x="{LEFT + level * COLUMN}" y="32">Level {level + 1}</text>')
        for task in columns[level]:
            tid = task['id']
            detail = details[tid]
            status = _status(task, detail)
            faded = detail['completed'] and not report['include_completed']
            nodes.append(_node(task, status, positions[tid], tid in first, faded, rows.get(tid)))
            panels.append(_panel(task, status, detail, conflicts[tid], rows.get(tid, {})))

    mode = ('The estimate includes completed tasks and simulates the plan from the beginning.'
            if report['include_completed'] else 'Completed tasks satisfy dependencies and appear dimmed.')
    slots = ('Slot limits are unknown.' if start['limited'] is None
             else f"{start['theoretical_count']} could start without slot limits.")
    template = Template(Path(__file__).with_name('map.html').read_text(encoding='utf-8'))
    sim = report['simulation']
    return template.substitute(
        critical_path=_text(' → '.join(sim['critical_path']) or 'none'),
        hours=f"{sim['critical_path_hours']:.3f}", parallelism=f"{sim['weighted_average_parallelism']:.2f}",
        calibration=_text(estimates.summary(report['calibration'])),
        source=_text(report['plan_file']), remaining=len(tasks) - completed, completed=completed,
        starts=len(first), pairs=len(report['conflicts']), mode=mode, slots=slots,
        warnings=_text(main_warnings(report)), general=_items(report['warnings']) if report['warnings'] else '',
        width=len(columns) * COLUMN - (COLUMN - WIDTH) + LEFT * 2,
        height=TOP + max(map(len, columns.values())) * ROW,
        edges='\n'.join(edges), nodes='\n'.join(nodes), panels='\n'.join(panels))
