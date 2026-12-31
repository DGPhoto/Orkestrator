"""All the projects on one local page, only to look at (M12, R08).

    model = collect(ctx)        # one entry for each project in the list, only JSON values
    text = render(model)        # one self-contained HTML page
    path = save(ctx)            # both, written in Orkestrator's own data folder

What is shown comes from the report of V13 (``ui/progress.py``) and from the coordination of V14B
(``core/multiproject.py``). Nothing is written in a project. What could not be read is shown as "not known",
never as zero, and a project that cannot be used never hides the others.

The page has no script, link, form or address: a browser has nothing to load and nothing to send.
"""
import html
import os
from pathlib import Path

from ..core import multiproject as mp
from ..core import progress_report as pr
from ..core import projects as core
from . import progress, projects

SCHEMA = 1
FILE_NAME = 'dashboard.html'
NOT_KNOWN = 'not known'
ALIVE = (mp.RUNNING, mp.PAUSED)


# --- the model -----------------------------------------------------------------------------------

def collect(ctx):
    """The model of the page. ``commands.Stop`` if the list of the projects itself cannot be used."""
    clean = pr._Cleaner(ctx.home)
    entries = []
    for project in projects.load(ctx, strict=True).projects():
        try:
            entry = _entry(ctx, project, clean)
        except Exception as ex:                 # never lose the other projects because of one
            entry = _unavailable(project, f'it could not be read ({type(ex).__name__})', clean)
        entries.append(entry)
    return {'schema': SCHEMA, 'generated': pr.local_time(ctx.now(), ctx.tz), 'projects': entries}


def _blank(project, clean):
    """An entry in which nothing is known yet."""
    return {'name': project.name, 'title': None, 'folder': clean(project.instance, 400, one_line=True),
            'available': True, 'state': 'Not known', 'reason': '', 'level': 'WARN',
            'workers': {'count': None, 'text': NOT_KNOWN, 'tasks': []},
            'progress': {'percent': None, 'text': NOT_KNOWN},
            'questions': {'count': None, 'items': []}, 'approvals': 0,
            'data_time': None, 'data_age': None, 'notes': []}


def _unavailable(project, reason, clean, notes=()):
    return {**_blank(project, clean), 'available': False, 'state': 'Unavailable', 'level': 'ERROR',
            'reason': clean(reason, one_line=True), 'notes': list(notes)}


def _entry(ctx, project, clean):
    path = Path(project.instance)
    if not os.path.isdir(path):
        return _unavailable(project, 'its folder was not found', clean)
    status = mp.statuses([mp.Project(path, project.name)], clock=ctx.now, pid_alive=ctx.pid_alive)[0]
    report = progress.collect(ctx, [path], every=True, changed_files=None, times=False)['projects'][0]
    settings = _settings_problem(path)
    # An engine that works is shown as such even if its settings were damaged after it started.
    if report['engine']['state'] == 'unknown' or (settings and status.engine not in (*ALIVE, mp.STARTING)):
        return _unavailable(project, settings or 'it could not be read', clean, report['problems'])

    entry = _blank(project, clean)
    entry['title'] = report['project'] if report['project'] != project.name else None
    entry.update(_state(status, report['engine'], clean))
    entry['workers'] = _workers(ctx, path, status, report['tasks'], clean)
    entry['progress'] = _progress(status, report)
    if status.questions is not None:
        waiting = report['waiting']['questions']
        entry['questions'] = {'count': len(waiting), 'items': [
            {'id': q['id'], 'task': q['task'], 'question': q['question']} for q in waiting]}
    entry['approvals'] = len(report['waiting']['approvals'])
    beat = pr._beat(mp._soft(path / 'state' / 'heartbeat.json', {}))
    entry['data_time'] = pr.local_time(beat, ctx.tz)
    if entry['data_time'] and ctx.now() >= beat:
        entry['data_age'] = pr.duration_text(ctx.now() - beat)
    entry['notes'] = list(report['problems'])
    return entry


def _settings_problem(path):
    try:
        os.stat(path / 'project.json')
        mp._json(path / 'project.json', {})
    except FileNotFoundError:
        return 'its settings (project.json) were not found'
    except (mp._Unreadable, OSError):
        return 'its settings (project.json) could not be read'
    return None


def _state(status, engine, clean):
    """V14B says whether the engine runs, because it asks for proof. V13 adds why it works or waits."""
    if status.engine == mp.UNKNOWN:
        return {'state': 'Not known', 'reason': clean(status.detail, one_line=True), 'level': 'WARN'}
    if status.engine == engine['state'] or (status.engine in ALIVE and engine['state'] in ALIVE):
        return {'state': engine['text'], 'reason': engine['reason'], 'level': engine['level']}
    text, level = projects.STATE_TEXT[status.engine]        # it changed between the two looks
    return {'state': text[:1].upper() + text[1:], 'reason': '', 'level': level or 'INFO'}


def _workers(ctx, path, status, tasks, clean):
    """Tasks on which an assistant or a check works now, from the last sign of the running engine."""
    jobs = mp._heartbeat_jobs(path, ctx.now(), ctx.pid_alive) if status.engine in ALIVE else None
    if jobs:
        phases = {t['id']: t['phase'] for t in tasks if t['phase'] in pr.ACTIVE}
        names = [clean(job, 80, one_line=True) for job in jobs]
        return {'count': len(jobs), 'text': f'{len(jobs)} working',
                'tasks': [{'id': name, 'phase': phases.get(name)} for name in names]}
    if status.step_running is False:
        return {'count': 0, 'text': 'none working', 'tasks': []}
    text = 'working, number not known' if status.step_running else NOT_KNOWN
    return {'count': None, 'text': text, 'tasks': []}


def _progress(status, report):
    done, total, percent = (report['progress'][k] for k in ('done', 'total', 'percent'))
    if status.tasks_total is None or any(t['phase'] == pr.UNKNOWN for t in report['tasks']):
        return {'percent': None, 'text': NOT_KNOWN}
    if not total:
        return {'percent': None, 'text': 'no tasks yet'}
    return {'percent': percent, 'text': f'{done} of {total} tasks done'}


# --- the page ------------------------------------------------------------------------------------

CSS = pr.CSS + ('body{max-width:80rem}td{overflow-wrap:anywhere}td ul{margin:.3rem 0 0;padding-left:1.1rem}'
                '.bar{width:7rem;margin:.3rem 0}.small{font-size:.85rem}')
COLUMNS = ('Project', 'State', 'Workers', 'Completed', 'Open questions', 'Time of the data')
# A second barrier after the escaping: the browser itself refuses scripts, forms and the network.
POLICY = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"


def _e(value):
    return html.escape('' if value is None else str(value), quote=True)


def _small(text, kind='muted'):
    return f'<div class="{kind} small">{_e(text)}</div>'


def _strong(text, level):
    return f'<b class="{_e(level)}">{_e(text)}</b>'


def _items(lines):
    return '<ul class="small">' + ''.join(f'<li>{_e(line)}</li>' for line in lines) + '</ul>' if lines else ''


def _project_cell(p):
    name = f'<b>{_e(p["title"] or p["name"])}</b>'
    if p['title']:
        name += _small('name for commands: ' + p['name'])
    return name + _small(p['folder'])


def _state_cell(p):
    return (_strong(p['state'], p['level']) + (_small(p['reason']) if p['reason'] else '')
            + ''.join(_small(note, 'WARN') for note in p['notes']))


def _workers_cell(p):
    return _e(p['workers']['text']) + _items(
        [t['id'] + (': ' + t['phase'] if t['phase'] else '') for t in p['workers']['tasks']])


def _progress_cell(p):
    percent, text = p['progress']['percent'], p['progress']['text']
    if percent is None:
        return _e(text)
    return (f'<b>{percent:d}%</b><div class="bar" aria-hidden="true"><span style="width:{percent:d}%"></span></div>'
            + _small(text))


def _questions_cell(p):
    count = p['questions']['count']
    if count is None:
        cell = NOT_KNOWN
    else:
        cell = _strong(count, 'QUESTION' if count else 'INFO') + _items(
            [q['id'] + (f' (task {q["task"]})' if q['task'] else '') + f': {q["question"]}'
             for q in p['questions']['items']])
    if p['approvals']:
        cell += _small(f'{p["approvals"]} approval(s) also waiting for you', 'QUESTION')
    return cell


def _time_cell(p):
    return _e(p['data_time'] or NOT_KNOWN) + (_small(p['data_age'] + ' before this page') if p['data_age'] else '')


CELLS = (_project_cell, _state_cell, _workers_cell, _progress_cell, _questions_cell, _time_cell)


def render(model):
    out = ['<!doctype html>', '<html lang="en"><head><meta charset="utf-8">',
           f'<meta http-equiv="Content-Security-Policy" content="{POLICY}">',
           '<meta name="viewport" content="width=device-width, initial-scale=1">',
           f'<title>Orkestrator projects</title><style>{CSS}</style></head><body>', '<h1>Projects</h1>',
           f'<p class="muted">Page made at {_e(model["generated"])}. It does not update by itself.</p>']
    if model['projects']:
        out.append('<table><thead><tr>' + ''.join(f'<th scope="col">{c}</th>' for c in COLUMNS) + '</tr></thead><tbody>')
        out += ['<tr>' + ''.join(f'<td>{cell(p)}</td>' for cell in CELLS) + '</tr>' for p in model['projects']]
        out += ['</tbody></table>', '<p class="muted">Time of the data: the last sign of activity of Orkestrator in '
                'that project. The state and the questions were read when the page was made.</p>']
    else:
        out.append('<p>There are no projects yet.</p>')
    out.append('</body></html>')
    return '\n'.join(out) + '\n'


# --- the file ------------------------------------------------------------------------------------

def page_file(ctx):
    """Next to the list of the projects, in the data folder of the person."""
    return projects.registry_file(ctx).with_name(FILE_NAME)


def save(ctx):
    """Make the page and return its path. The earlier page stays whole until the new one is complete."""
    from .commands import Stop, computer_reason
    data = render(collect(ctx)).encode('utf-8', 'replace')
    path = page_file(ctx)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        core._write_bytes_atomic(path, data)
    except OSError as ex:
        raise Stop(f'The page of your projects could not be saved: {computer_reason(ex)}.', 1) from ex
    return path
