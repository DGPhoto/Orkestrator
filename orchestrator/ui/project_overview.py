"""The overview of one project (M03): what it is doing and what it needs from the person, on one screen.

    view = snapshot(ctx, instance)                      # JSON values only, can be compared or kept
    text = render(view, width=80, height=24, color=False)

Read-only: no file of the project is created or changed and no AI program is started, so it can be made again every
few seconds. Tasks, progress and estimate come from ``progress.collect``, the same as ``ork progress``. Each part is
read on its own: one that is missing, damaged or being written is named, and the others are still shown.
"""
import json
import os
import re
from pathlib import Path

from ..adapters.provider_limits import quota_pool
from ..core import progress_report as pr
from ..core import quota_policy
from . import agents, commands, menu, progress
from .activity import STARTED_LINES

ERRORS = 3
MIN_WIDTH = 10
SETTINGS, SERVICE, SERVICES = 'project.json', 'state/service.json', 'state/services.json'
PLAN, QUESTIONS, APPROVALS = 'state/plan/current.json', 'questions/questions.json', 'state/approvals.json'
LOG = 'logs/activity.log'
NOT_FOUND, NOT_READ = 'was not found', 'could not be read, it may be damaged or being written'


# --- the snapshot --------------------------------------------------------------------------------

def _load(instance, rel):
    """(content, None), or ({}, why it is not available)."""
    try:
        data = json.loads((instance / rel).read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        return {}, NOT_FOUND
    except (OSError, ValueError, RecursionError):
        return {}, NOT_READ
    return (data, None) if isinstance(data, dict) else ({}, NOT_READ)


def _dict(value):
    return value if isinstance(value, dict) else {}


def _model(ctx, instance):
    """(the model of ``ork progress`` or None, why not)."""
    try:
        # The time worked and the changed files are not shown: without them a refresh costs little.
        model = progress.collect(ctx, [instance], changed_files=None, times=False)
    except Exception:           # whatever is wrong there, the other parts are still shown
        model = None
    if model is None or model['engine']['state'] == 'unknown':
        return None, ['The status, the tasks and the progress could not be read.']
    return model, []


def _questions(instance, model, clean):
    """Open questions, in the words of ``ork questions`` (those of an earlier version are in English there)."""
    try:
        now = {clean(q.get('id'), 40, one_line=True): q for q in commands._questions(instance)
               if q.get('status') == 'open'}
    except Exception:           # damaged content: the model reads it with more tolerance
        now = {}
    if model:
        return [{'id': q['id'], 'task': q['task'],
                 'text': clean(_dict(now.get(q['id'])).get('problem'), one_line=True) or q['question'] or ''}
                for q in model['waiting']['questions']]
    return [{'id': qid, 'task': clean(q.get('task'), 80, one_line=True),
             'text': clean(q.get('problem'), one_line=True) or ''} for qid, q in now.items()]


def _mark_sent(instance, questions, approvals, clean):
    """``sent``: the person has already replied, and the engine has not read it yet."""
    answers, given = set(), set()
    try:
        for request in menu.queued(instance):
            args = request['args']
            if request.get('cmd') == 'answer':
                answers.add(clean(args.get('question'), 40, one_line=True))
            elif request.get('cmd') == 'approve':
                stage = args.get('stage')
                words = menu.STAGES.get(stage) or f'approval for the step "{clean(stage, 60, one_line=True)}"'
                given.add((clean(args.get('id'), 40, one_line=True), clean(args.get('task'), 80, one_line=True), words))
    except (OSError, TypeError, ValueError, AttributeError):
        pass                    # shown as still to do
    for q in questions:
        q['sent'] = q['id'] in answers
    for a in approvals:
        a['sent'] = (a['id'], a['task'], a['text']) in given


def _agents(ctx, project, svc, services, model, usage, clean):
    """([{'agent', 'state', 'quota', 'level'}], [{'text', 'level'}] for the other limits in force). ``services`` None:
    the file is not available."""
    now, saved = ctx.now(), {p: v for p, v in _dict(_dict(svc.get('quota')).get('pools')).items() if isinstance(v, dict)}
    known = quota_policy.normalize_usage({p: v.get('windows') for p, v in saved.items()}, now)
    pools = {aid: p for p, v in saved.items() if isinstance(v.get('agents'), list)
             for aid in v['agents'] if isinstance(aid, str)}
    settings = _dict(project.get('agents'))
    names = settings or dict.fromkeys([*(s for s in services or {} if not s.startswith('network:')), *pools])
    quotas = model['quotas'] if model else []
    states = {}
    for q in quotas:
        states.setdefault(q['service'], q)      # first the services, then the limits set for the project
    out, shown = [], set()
    for aid in names:
        name = clean(aid, 80, one_line=True)
        shown.add(name)
        windows = dict(known.get(pools.get(aid), {}))
        if usage and isinstance(settings.get(aid), dict):
            try:
                windows.update(usage.get(quota_pool(aid, settings[aid], _dict(project.get('env')))) or {})
            except (TypeError, ValueError, AttributeError):
                pass
        q = states.get(name)
        if services is None or not model:
            state, level = 'state not known', None
        elif q and q['level'] != 'OK':
            state, level = pr._quota_text(q).removeprefix(name + ': '), q['level']
        else:
            state, level = 'available', None
        out.append({'agent': name, 'state': state, 'level': level,
                    'quota': agents._quota_text(windows, now, ctx.tz) if windows else None})
    limits = [{'text': pr._quota_text(q), 'level': q['level']} for q in quotas
              if q['level'] != 'OK' and not (q['service'] in shown and states[q['service']] is q)]
    return out, limits


def _errors(instance, clean):
    """(the last different errors since the last start, newest first; None, or why they are not available). As in
    ``ork status``, the errors of a finished task are over."""
    word = commands.capital(str(commands.mode_words(instance)['task']))
    about = re.compile(rf'(?:Task|{re.escape(word)}) ([A-Za-z0-9][\w.-]*) ')
    found = {}

    def over(text):
        task = about.match(text)
        return bool(task) and commands._read(instance / 'state' / 'tasks' / f'{task[1]}.json', {}).get('status') == 'DONE'
    try:
        with open(instance / LOG, 'rb') as f:
            end = os.fstat(f.fileno()).st_size
            whole = True
            if end:
                f.seek(end - 1)
                whole = f.read(1) == b'\n'
            lines = commands.lines_backwards(f, end)
            if not whole:
                next(lines, None)               # still being written
            for line in lines:
                level, parts = commands._level(line), line.split(None, 4)
                text = parts[4] if len(parts) > 4 else ''
                if level == 'INFO' and text in STARTED_LINES:
                    break
                if level != 'ERROR' or over(text):
                    continue
                found.setdefault(clean(text, one_line=True), f'{parts[0]} {parts[1][:5]}')
                if len(found) == ERRORS:
                    break
    except FileNotFoundError:
        return [], NOT_FOUND
    except OSError:
        return [], NOT_READ
    return [{'at': clean(at, 40, one_line=True), 'text': text} for text, at in found.items()], None


def _unavailable(instance, files, problems, log):
    """{file: why it is not available now}. ``problems``: what the model says about the files it read."""
    out = {rel: why for rel, (_, why) in files.items() if why}
    if QUESTIONS not in out and not isinstance(files[QUESTIONS][0].get('items', []), list):
        out[QUESTIONS] = NOT_READ
    for rel in files:       # read at another moment: what could not be read then is not in the model
        if any(f'({rel})' in p and 'could not be read' in p for p in problems):
            out[rel] = NOT_READ
    if log:
        out[LOG] = log
    if out.get(APPROVALS) == NOT_FOUND:
        del out[APPROVALS]                      # it is written with the first approval
    begun = any(out.get(rel) != NOT_FOUND for rel in (SERVICE, PLAN)) or (instance / 'state' / 'tasks').is_dir()
    # Before the first start nothing was written yet, so nothing is missing.
    return {rel: why for rel, why in out.items() if begun or why != NOT_FOUND or rel == SETTINGS}


def snapshot(ctx, instance, usage=None):
    """Everything the overview shows, for the project in the folder ``instance``.

    ``usage``: the result of ``agents.readings``, if the caller has a recent one. That call asks the AI programs and
    can take seconds, so it is never made here: without it the quota is the one that the engine saw last."""
    instance = Path(instance)
    clean = pr._Cleaner(ctx.home)
    model, notes = _model(ctx, instance)
    files = {rel: _load(instance, rel) for rel in (SETTINGS, SERVICE, SERVICES, PLAN, QUESTIONS, APPROVALS)}
    tasks = sorted(model['tasks'], key=lambda t: t['place']) if model else []
    errors, log = _errors(instance, clean)
    notes += model['problems'] if model else []
    gone = _unavailable(instance, files, notes, log)
    notes += [f'Not available now: {rel} {gone[rel]}.' for rel in (SETTINGS, SERVICE)
              if rel in gone and not any(f'({rel})' in n for n in notes)]

    questions = _questions(instance, model, clean)
    approvals = [{'id': a['id'], 'task': a['task'], 'title': a['title'], 'text': a['asked_for']}
                 for a in (model['waiting']['approvals'] if model else ())]
    _mark_sent(instance, questions, approvals, clean)
    assistants, limits = _agents(ctx, files[SETTINGS][0], files[SERVICE][0],
                                 None if SERVICES in gone else files[SERVICES][0], model, usage, clean)
    waiting = {q['task'] for q in questions} | {a['task'] for a in approvals}
    name = model['project'] if model else clean(
        _dict(files[SETTINGS][0].get('project')).get('name') or instance.name, 120, one_line=True)
    return {
        'project': name, 'folder': clean(str(instance), 400, one_line=True),
        'generated': pr.local_time(ctx.now(), ctx.tz),
        'engine': {k: model['engine'][k] for k in ('state', 'text', 'reason', 'level')} if model else None,
        'progress': dict(model['progress']) if model and (tasks or PLAN not in gone) else None,
        'eta': model['summary']['eta'] if model else None,
        # In progress, or begun and held. A task that waits only for the person is among the questions.
        'tasks': [{'id': t['id'], 'title': t['title'], 'phase': t['phase'], 'state': t['state'], 'level': t['level'],
                   'reason': t['blocked_reason']} for t in tasks if t['group'] in ('active', 'waiting')
                  and not (t['phase'] == pr.WAITING_YOU and t['id'] in waiting)],
        'questions': questions, 'approvals': approvals, 'agents': assistants, 'limits': limits, 'errors': errors,
        'unavailable': gone, 'notes': notes}


# --- the screen ----------------------------------------------------------------------------------

def _wrap(text, width, rows, indent=0):
    """``text`` in at most ``rows`` lines of at most ``width`` columns; the lines after the first one begin a little
    further right."""
    indent = min(indent, width // 4)
    hang = min(indent + 2, width // 4)
    if indent + pr._columns(text) <= width:
        return [' ' * indent + text]
    lines, line, used, empty = [], ' ' * indent, indent, True
    for word in text.split():
        size = pr._columns(word)
        if not empty and used + 1 + size <= width:
            line, used = f'{line} {word}', used + 1 + size
            continue
        if not empty:
            lines.append(line)
            line, used = ' ' * hang, hang
        for c in word:                          # a word longer than the line goes on in the next one
            if used + pr._width(c) > width:
                lines.append(line)
                line, used = ' ' * hang, hang
            line, used = line + c, used + pr._width(c)
        empty = False
    lines.append(line)
    if len(lines) > rows:
        last = lines[rows - 1]
        while pr._columns(last) > width - 3:
            last = last[:-1]
        lines = [*lines[:rows - 1], last.rstrip() + '...']
    return lines


def _count(items, word):
    return f'{len(items)} {word}' + ('' if len(items) == 1 else 's')


def _why(gone, rel):
    return f'not available now ({rel} {gone[rel]})'


def _waiting(view, gone):
    """The part about what the person has to do."""
    questions = [q for q in view['questions'] if not q['sent']]
    approvals = [a for a in view['approvals'] if not a['sent']]
    items = [(f"{q['id']} " + (f"Task {q['task']}: " if q['task'] else '') + q['text'], 'QUESTION') for q in questions]
    items += [(f"Approval, task {a['task']}" + (f' "{a["title"]}"' if a['title'] else '') + f": {a['text']}", 'QUESTION')
              for a in approvals]
    extra = []
    sent = [q['id'] for q in view['questions'] if q['sent']]
    sent += [f"approval of {a['task']}" for a in view['approvals'] if a['sent']]
    if sent:
        extra.append((f"Already sent, not read by Orkestrator yet: {', '.join(sent)}", None))
    doubts = []
    if QUESTIONS in gone:
        doubts.append(f'Questions: {_why(gone, QUESTIONS)}')
    if PLAN in gone:
        doubts.append(f'Approvals: {_why(gone, PLAN)}')
    elif view['engine'] is None:
        doubts.append('Approvals: not available now')
    elif APPROVALS in gone:
        doubts.append(f'Some approvals may already be given. Their list is {_why(gone, APPROVALS)}')
    extra += [(text, 'WARN') for text in doubts]
    if items:
        what = ' and '.join(_count(x, word) for x, word in ((questions, 'question'), (approvals, 'approval')) if x)
        return f'>>> WAITING FOR YOU: {what}. Reply with: ork questions', 'QUESTION', items, extra
    return ('Waiting for you: ' + ('not known completely' if doubts else 'nothing'), 'WARN' if doubts else None, [], extra)


def _progress(view, gone, width):
    done, eta = view['progress'], [(view['eta'], None)]
    if done is None:
        return 'Progress and ETA: ' + (_why(gone, PLAN) if PLAN in gone else 'not available now'), 'WARN', [], []
    if not done['total']:
        return 'Progress: no tasks yet', None, [], eta
    # The function that draws the bar also says how much room its numbers take.
    numbers = pr._columns(pr.progress_bar(done['done'], done['total'], 1)) - 1
    bar = pr.progress_bar(done['done'], done['total'], max(4, min(pr.BAR_WIDTH, width - numbers)))
    counts = ', '.join(f'{done[key]} {words}' for key, words in (
        ('in_progress', 'in progress'), ('waiting_for_you', 'waiting for you'), ('blocked', 'blocked'),
        ('not_started', 'not started')) if done[key])
    return bar, 'OK', [], eta + ([(counts, None)] if counts else [])


def _sections(view, width):
    """[(title, level, items, extra)]: ``items`` can be reduced to a few, the ``extra`` lines always stay."""
    gone, engine = view['unavailable'], view['engine']
    status = (f"Status: {engine['text'].lower()}, {engine['reason']}", engine['level']) if engine else (
        'Status: not available now', 'WARN')
    out = [(f"Project: {view['project']}", None, [], [status]), _waiting(view, gone), _progress(view, gone, width)]
    if view['progress'] is not None:
        items = [(f"{t['id']} " + (f"{t['title']}: " if t['title'] else '') + t['state']
                  + (f" - {t['reason']}" if t['reason'] else ''), 'ACTIVE' if t['phase'] in pr.ACTIVE else t['level'])
                 for t in view['tasks']]
        out.append(('Current tasks:' if items else 'Current tasks: none', None, items, []))
    items = [(x['text'], x['level']) for x in view['limits']]
    items += [(f"{a['agent']}: {a['state']}; {a['quota'] or 'quota used not known'}", a['level']) for a in view['agents']]
    items.sort(key=lambda item: item[1] is None)            # the limits first: the end of the list can be left out
    out.append(('AI assistants:' if items else 'AI assistants: not known', None, items,
                [(f'AI limits: {_why(gone, SERVICES)}', 'WARN')] if SERVICES in gone else []))
    if LOG in gone:
        out.append((f'Last errors: {_why(gone, LOG)}', 'WARN', [], []))
    else:
        today = str(view['generated'])[:10]
        items = [(f"{e['at'].removeprefix(today).strip()} {e['text']}", 'ERROR') for e in view['errors']]
        out.append(('Last errors:' if items else 'Last errors: none', 'ERROR' if items else None, items, []))
    if view['notes']:
        out.append(('Notes:', 'WARN', [(note, 'WARN') for note in view['notes']], []))
    return out


# From the most to the least room: items in each part, lines for each item, an empty line between the parts.
ROOM = ((None, 4, True), (6, 2, True), (4, 1, True), (4, 1, False), (2, 1, False), (0, 1, False))


def _lines(sections, width, most, rows, spaced):
    out = []
    for n, (title, level, items, extra) in enumerate(sections):
        if spaced and n:
            out.append(('', None))
        out += [(line, level) for line in _wrap(title, width, max(2, rows))]
        # "1 more" would take the room of that one.
        shown = items if most is None or len(items) <= most + 1 else items[:most]
        for text, colour in shown:
            out += [(line, colour) for line in _wrap(text, width, rows, 2)]
        if len(shown) < len(items):
            left = len(items) - len(shown)
            out += [(line, level) for line in _wrap(f'{left} more' if shown else f'{left} not shown here', width, 1, 2)]
        for text, colour in extra:
            out += [(line, colour) for line in _wrap(text, width, max(2, rows))]
    return out


def render(view, width=80, height=None, color=False):
    """The text of a snapshot, in at most ``width`` columns (not less than 10) and ``height`` lines (None: as many as
    needed). In a low window every part is shortened before one is left out; the last to go are the status and what
    waits for the person."""
    width = max(MIN_WIDTH, width or 80)
    sections = _sections(view, width)
    for room in ROOM:
        lines = _lines(sections, width, *room)
        if not height or len(lines) <= height:
            break
    else:
        left = len(lines) - height + 1
        lines = lines[:height - 1] + [(pr._cut(f'... {left} more lines: make this window taller', width), 'WARN')]
    out = []
    for text, level in lines:
        code = pr.SCREEN_COLORS.get(level) if color and text else None
        out.append(''.join(f'\033[{c}m' for c in code.split(';')) + text + '\033[0m' if code else text)
    return '\n'.join(out) + '\n'
