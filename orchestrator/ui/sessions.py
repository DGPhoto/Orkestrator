"""Work sessions (V10): what ``ork start`` opens, ``ork stop`` closes and ``ork --resume`` continues.

The history of the project (``core/history.py``) is the only source of truth for "the last session" and its
options. ``state/session.json`` is a working copy for the session in progress: its id, the options that the engine
applies without changing project.json (``core/config.py``) and the tasks already finished when it began. A missing
or damaged copy never stops the work.

``ork start`` opens the session. The process that looks after the engine (``orchestrator supervise``) closes it
when it ends, and so does ``ork stop``: the first one counts. A session that nobody closed is found at the next
start: the program crashed or the computer was turned off.
"""
import argparse
import os
from datetime import datetime, timezone
from pathlib import Path

from ..core import history
from ..core.config import SESSION_ENV, SESSION_FILE, session_record, with_session_options
from ..core.plan import AUTONOMY_LEVELS
from ..core.util import read_json, write_json
from . import home, projects

MAX_AUTHORS = 3                     # as in the project wizard
OPTION_TEXT = {'autonomy': 'how much Orkestrator asks you', 'authors': 'authors at the same time',
               'log_window': 'activity window'}
NO_SESSION = ('There is no earlier work session to continue. Start working with: ork start '
              '(or create a project with: ork new-project).')


# --- history of the actions ----------------------------------------------------------------------

def current(instance, ctx):
    """Id of the session in progress, or None."""
    from .commands import engine_state
    sid = session_record(instance).get('session')
    return sid if sid and engine_state(instance, ctx) != 'stopped' else None


def note(ctx, instance, kind, **fields):
    """Record an action of the person. Never stops the command (``history`` shows a warning by itself)."""
    try:
        history.record(instance, current(instance, ctx), kind, clock=ctx.now, tz=ctx.tz, home=ctx.home, **fields)
    except Exception:
        pass


def note_request(ctx, instance, cmd, args):
    """Record a request sent to the engine, from the menu, ``ork`` or the commands of version 3."""
    from .menu import NEW_TASK_REASON
    if cmd == 'answer':
        note(ctx, instance, 'answer', question=args.get('question'), text=args.get('text'))
    elif cmd == 'approve':
        note(ctx, instance, 'approval', task=args.get('task') or args.get('id'), stage=args.get('stage'),
             approved=True)
    elif cmd == 'plan-apply':
        if args.get('reason') != NEW_TASK_REASON:       # a new task is recorded with its title
            note(ctx, instance, 'command', argv=['plan', 'apply', '--reason', str(args.get('reason') or '')])
    else:
        words = [str(v) for k, v in args.items() if v is not None
                 and k in ('task', 'agent', 'service', 'key', 'value', 'priority', 'paths')]
        note(ctx, instance, 'command', argv=[cmd, *words, *(['--now'] if args.get('now') else [])])


# --- state of the work ---------------------------------------------------------------------------

def _dict(path):
    try:
        data = read_json(path, {})
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def work(instance, options=None):
    """{'done', 'in_progress', 'blocked', 'questions', 'approvals'}: lists of ids, the last one a number.
    ``options``: see ``effective_settings``."""
    from .commands import BLOCKED, IN_PROGRESS, _questions
    from .menu import waiting_for_you
    out = {'done': [], 'in_progress': [], 'blocked': []}
    tasks = _dict(instance / 'state' / 'plan' / 'current.json').get('tasks')
    for task in tasks if isinstance(tasks, list) else []:
        if not isinstance(task, dict) or task.get('status', 'approved') != 'approved':
            continue
        state = _dict(instance / 'state' / 'tasks' / f"{task.get('id')}.json")
        status = state.get('status')
        key = ('done' if status == 'DONE' else 'blocked' if status in BLOCKED
               else 'in_progress' if status in IN_PROGRESS or state.get('started') else None)
        if key:
            out[key].append(str(task.get('id')))
    out['questions'] = [str(q.get('id')) for q in _questions(instance) if q.get('status') == 'open']
    out['approvals'] = len(waiting_for_you(instance, options)[0][1])
    return out


# --- beginning and end ---------------------------------------------------------------------------

def begin(ctx, instance, options, argv):
    """Open a session and return its id. ``options``: autonomy and authors if given, and log_window."""
    done = work(instance)['done']
    sid = history.open_session(instance, options, ctx.now, tz=ctx.tz, home=ctx.home, command=argv, boot=ctx.boot)
    write_json(instance / 'state' / SESSION_FILE,
               {'session': sid, 'done': done, 'options': {k: options[k] for k in ('autonomy', 'authors') if k in options}})
    projects.remember(ctx, instance, active=True)       # for ork --resume (V14)
    return sid


def ended_how(instance, code):
    # The engine removes RUNNING.lock whenever it ends by itself.
    return 'crash' if (instance / 'RUNNING.lock').exists() else 'error' if code else 'stopped'


def finish(ctx, instance, sid, code=0, outcome=None):
    """Close the session ``sid`` with a summary, unless it is already closed. The engine is not running.
    ``code``: exit code of the engine, to know how it ended when ``outcome`` is not given."""
    record = session_record(instance)
    mine = record.get('session') == sid
    # The engine has already released its locks: the options of its session are given explicitly.
    now = work(instance, (record.get('options') or {}) if mine else None)
    summary = {'blocked': now['blocked'], 'in_progress': now['in_progress'], 'questions': now['questions'],
               'approvals': now['approvals']}
    before = record.get('done')
    if mine and isinstance(before, list):
        summary = {'finished': [t for t in now['done'] if t not in before], **summary}
    closed = history.close_session(instance, sid, outcome or ended_how(instance, code), summary, clock=ctx.now,
                                   tz=ctx.tz, home=ctx.home)
    if mine:
        try:
            (instance / 'state' / SESSION_FILE).unlink(missing_ok=True)
        except OSError:
            pass            # replaced at the next start; meanwhile only an engine with its id would use it
    return closed


def finish_current(ctx, instance):
    """After ``ork stop``. The process that looks after the engine may have closed it already."""
    sid = session_record(instance).get('session')
    if sid:
        try:
            finish(ctx, instance, sid)
        except Exception:
            pass            # the history never makes a stop fail


def ended_normally(instance):
    """The engine is not running: did it end by itself? (It can end without anybody closing the session.)"""
    return (not (instance / 'RUNNING.lock').exists()
            and _dict(instance / 'state' / 'service.json').get('status') == 'STOPPED')


def settle(ctx, instance):
    """Close the sessions left open. Call it only while the engine is not running."""
    last = history.last_session(instance)
    if last and last['open'] and ended_normally(instance):
        finish(ctx, instance, last['id'])
    return history.detect_unclean(instance, ctx.now, engine_running=lambda i: False, boot=ctx.boot, tz=ctx.tz)


def around_engine(instance, argv, run):
    """Run the process that looks after the engine (``orchestrator supervise``) and close the session at its end.
    Started by hand, as in version 3, it opens the session too."""
    from .commands import System, engine_state
    ctx, sid, opened = System(), os.environ.get(SESSION_ENV), False
    try:
        if not sid and (instance / 'project.json').is_file() and engine_state(instance, ctx) == 'stopped':
            settle(ctx, instance)
            sid = begin(ctx, instance, {}, argv)
            os.environ[SESSION_ENV] = sid
            opened = True
    except Exception:       # for example a full disk: the engine explains it better
        pass
    code = 1
    try:
        code = run()
        return code
    finally:
        if opened:
            os.environ.pop(SESSION_ENV, None)
        if sid and session_record(instance).get('session') == sid:
            try:
                finish(ctx, instance, sid, code)
            except Exception:
                pass


# --- the project of the last session -------------------------------------------------------------

def _same(a, b):
    try:
        return a.expanduser().resolve() == b.expanduser().resolve()
    except (OSError, RuntimeError):
        return False


def _started(session):
    """When it began. A damaged opening has no time, but the id begins with it: S-YYYYMMDD-HHMMSS."""
    if session['started'] and not session['incomplete']:
        return history._epoch(session['started']) or 0
    try:
        return datetime.strptime(session['id'][2:17], '%Y%m%d-%H%M%S').replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return history._epoch(session['started']) or 0


def find_last(a, ctx):
    """[(project folder, last session)] of the projects to continue (V14). One, if it is named or the current folder is
    in it. Otherwise every project that was started and that the person did not stop on its own; if there is none, the
    one with the most recent session."""
    from .commands import Stop, find_instance
    if projects.explicit(a, ctx) or projects.choose(a, ctx).source == projects.core.FROM_CURRENT_FOLDER:
        instance = find_instance(a, ctx)
        last = history.last_session(instance)
        if last is None:
            raise Stop(NO_SESSION, 1)
        return [(instance, last)]
    registry = projects.load(ctx)
    found, active = [], []
    for name, path in projects.known(ctx, registry):
        last = history.last_session(path)
        if last:
            found.append((path, last))
            if registry.get(name).extra.get(projects.ACTIVE):
                active.append((path, last))
    if not found:
        raise Stop(NO_SESSION, 1)
    return active or [max(found, key=lambda x: (_started(x[1]), x[1]['id']))]


# --- options -------------------------------------------------------------------------------------

def shown(name, value):
    if name == 'log_window':
        return 'open' if value else 'not opened'
    return str(value)


def check_options(a):
    """The session options given with ``ork start``: {'autonomy', 'authors', 'log_window'}, only the given ones."""
    from .commands import Stop
    out = {}
    if getattr(a, 'autonomy', None):
        out['autonomy'] = a.autonomy
    count = getattr(a, 'authors', None)
    if count is not None:
        if not 1 <= count <= MAX_AUTHORS:
            raise Stop(f'--authors: write a number from 1 to {MAX_AUTHORS}.')
        out['authors'] = count
    if getattr(a, 'no_log_window', False) or getattr(a, 'log_window', False):
        out['log_window'] = not a.no_log_window
    return out


def saved_options(instance, last):
    """(options to apply again, names of those left out because the project setting was changed afterwards)."""
    options = {}
    for name, right in (('autonomy', lambda v: v in AUTONOMY_LEVELS),
                        ('authors', lambda v: type(v) is int and 1 <= v <= MAX_AUTHORS),
                        ('log_window', lambda v: type(v) is bool)):
        value = last['options'].get(name)
        if isinstance(value, (str, int)) and right(value):
            options[name] = value
    changed, after = [], False
    for e in history.read_entries(instance)[0]:
        if e['kind'] == 'session_open' and e.get('session') == last['id']:
            after = True
        elif after and e['kind'] == 'settings':
            changes = (e.get('data') or {}).get('changes')
            changed += [n for n in (changes if isinstance(changes, dict) else {}) if n in options and n not in changed]
    for name in changed:
        del options[name]
    return options, changed


def effective_settings(instance, data, options=None):
    """The settings with the options of a session, for the commands that read project.json. ``options``: the ones
    of a session that is ending or about to start ({}: only the project settings). None: those of the session in
    progress, if the engine is running."""
    if options is not None:
        return with_session_options(data, {'options': options})
    from ..core.util import is_locked
    record = session_record(instance)
    if not record or not any((instance / n).exists() and is_locked(instance / n)
                             for n in ('instance.lock', 'supervisor.lock')):
        return data
    return with_session_options(data, record)


# --- ork --resume --------------------------------------------------------------------------------

def recap(ctx, instance, last, options=None):
    """What happened in the last session and what is waiting now. ``options``: those of the session about to
    start, which decide the approvals; None if the engine is running."""
    level, line = history.format_session_header(last, ctx.tz)
    ctx.write('Last session' + line[len('Session'):] + '.', level)
    now, record = work(instance, options), session_record(instance)
    finished = last['summary'].get('finished')
    if not isinstance(finished, list) and record.get('session') == last['id'] and isinstance(record.get('done'), list):
        finished = [t for t in now['done'] if t not in record['done']]
    if isinstance(finished, list):
        ctx.write(f'  Tasks finished in it: {_ids(finished)}')
    else:
        ctx.write(f'  Tasks finished so far: {_ids(now["done"])}')
    ctx.write(f'  Tasks in progress: {_ids(now["in_progress"])}')
    if now['blocked']:
        ctx.write(f'  Tasks on hold: {_ids(now["blocked"])}', 'WARN')
    waiting = now['questions']
    ctx.write(f'  Questions waiting for you: {_ids(waiting)}' + ('. See them with: ork questions' if waiting else ''),
              'QUESTION' if waiting else None)
    count = now['approvals']
    ctx.write(f'  Approvals waiting for you: {count or "none"}' + ('. See them with: ork approvals' if count else ''),
              'QUESTION' if count else None)


def _ids(ids):
    return f'{len(ids)} ({", ".join(map(str, ids[:10]))}{", ..." if len(ids) > 10 else ""})' if ids else 'none'


def resume(a, ctx):
    """``ork --resume``: the work and the options of the last session, for every project that was working (V14)."""
    from .commands import Stop, project_name
    explicit = check_options(a)
    projects.finish_moves(ctx)
    found = find_last(a, ctx)
    if len(found) == 1:
        return resume_one(a, ctx, *found[0], explicit)
    ctx.write(f'{len(found)} projects were working: they are continued one after the other. For only one of them: '
              'ork --resume --project NAME')
    code = 0
    for instance, last in found:
        ctx.write('')
        ctx.write(f'Project: {project_name(instance)} ({instance})')
        try:
            code = resume_one(a, ctx, instance, last, explicit, several=True) or code
        except Stop as ex:                      # one project never keeps the others from starting
            ctx.write(str(ex), 'ERROR')
            code = ex.code
    return code


def resume_one(a, ctx, instance, last, explicit, several=False):
    from .commands import Stop, cmd_start, engine_state, open_log, open_progress, project_name
    default = home.default_instance(ctx.settings)
    if not several and (default is None or not _same(default, instance)):
        ctx.write(f'The last session was on the project "{project_name(instance)}" ({instance})'
                  + ('.' if default is None or projects.explicit(a, ctx) else ', which is not your default project.')
                  + ' That project is used.')
    if engine_state(instance, ctx) != 'stopped':
        recap(ctx, instance, last)
        ctx.write('Orkestrator is already running. No second copy was started.', 'WARN')
        if {'autonomy', 'authors'} & explicit.keys():
            ctx.write('The options you gave were not applied. Change them now with: ork settings (see ork settings '
                      '--help)', 'WARN')
        if _dict(instance / 'state' / 'service.json').get('paused'):
            ctx.write('Work is paused. Continue with: ork resume', 'WARN')
        if explicit.get('log_window', True):
            open_log(ctx, instance)
        if getattr(a, 'progress_window', False):        # V13: only when it is asked now, it is not remembered
            open_progress(ctx, instance)
        return 0
    settle(ctx, instance)
    last = history.last_session(instance) or last
    saved, changed = saved_options(instance, last)
    options = {**saved, **explicit}
    recap(ctx, instance, last, options)
    if last['outcome'] in ('crash', 'power_off', 'unexpected') and not last['incomplete']:
        ctx.write('The last session did not end normally. The saved work is kept: Orkestrator checks it and continues '
                  'from there.', 'WARN')
    if last['incomplete'] and not {'autonomy', 'authors'} <= explicit.keys():
        raise Stop('The options of the last session are not known: the line of the history that holds them is lost or '
                   'damaged, so nothing was started. Start with the project settings: ork start. Or say the options '
                   'you want: ork --resume --autonomy balanced --authors 1', 1)
    for name, value in explicit.items():
        if name in saved and saved[name] != value:
            ctx.write(f'  Option {OPTION_TEXT[name]}: {shown(name, value)}, as you asked now, instead of '
                      f'{shown(name, saved[name])} of the last session.')
    for name in changed:
        if name not in explicit:
            ctx.write(f'  Option {OPTION_TEXT[name]}: the project setting is used, because you changed it after the '
                      'last session began.')
    again = {k: v for k, v in saved.items() if k not in explicit}
    if again:
        ctx.write('  Options of the last session used again: '
                  + ', '.join(f'{OPTION_TEXT[k]}: {shown(k, v)}' for k, v in again.items()) + '.')
    window = options.get('log_window', True)
    return cmd_start(argparse.Namespace(
        instance=str(instance), approve_plan=getattr(a, 'approve_plan', False), autonomy=options.get('autonomy'),
        authors=options.get('authors'), no_log_window=not window, log_window=window, resume=False, continue_work=True,
        progress_window=getattr(a, 'progress_window', False), typed=getattr(a, 'typed', None)), ctx)


# --- ork history ---------------------------------------------------------------------------------

DEFAULT_LAST = 10


def cmd_history(a, ctx):
    from .commands import Stop, engine_state, find_instance
    instance = find_instance(a, ctx)
    given = any(x is not None for x in (a.session, a.last, a.since, a.grep))
    try:
        result = history.query(instance, a.session, a.last, a.since, a.grep, tz=ctx.tz)
    except ValueError as ex:
        raise Stop(str(ex)) from None
    if a.session and not result.sessions:
        raise Stop(f'There is no session {a.session}' + (' with these events' if a.since or a.grep else '')
                   + '. See the sessions with: ork history', 1)
    older = 0
    if not given:
        older = max(0, len(result.sessions) - DEFAULT_LAST)
        if older:
            result = history.query(instance, last=DEFAULT_LAST, tz=ctx.tz)
    running = engine_state(instance, ctx) != 'stopped'
    normal = not running and ended_normally(instance)
    # Only looked at, never written: the next start records it.
    for s in history.detect_unclean(instance, ctx.now, engine_running=lambda i: running, boot=ctx.boot, mark=False):
        for g in result.sessions:
            if g['id'] == s['id']:
                g.update({k: s[k] for k in ('open', 'outcome', 'detected', 'ended')})
                if normal and g is result.sessions[-1]:
                    g['outcome'] = 'stopped'
    for level, line in history.format_query(result, ctx.tz):
        ctx.write(line, level)
    if older:
        ctx.write('')
        ctx.write(f'{older} earlier session(s) not shown. See more with: ork history --last {older + DEFAULT_LAST}')
    return 0
