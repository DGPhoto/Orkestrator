"""``ork progress`` and ``ork report`` (V13): the whole project on one screen, and a report to keep or share.

What is shown comes from ``core/progress_report.py``. Here it meets the computer: which projects, the state of
their engines, the size of the window, the way dates are written, the file of the report.
"""
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from ..core import progress_report as pr
from . import projects, sessions, term

DEFAULT_INTERVAL = 30
MAX_INTERVAL = 3600
FORMATS = {'md': pr.render_markdown, 'html': pr.render_html}
# Where dates are not written day/month/year.
YEAR_FIRST = ('ja', 'zh', 'ko', 'hu', 'lt', 'sv')
WITH_DOTS = ('de', 'fi', 'nb', 'nn', 'no', 'da', 'pl', 'cs', 'sk', 'ru', 'uk', 'tr', 'ro')


# --- this computer -------------------------------------------------------------------------------

def _windows_short_date():
    """The short date chosen in the settings of Windows, for example dd/MM/yyyy, or None."""
    if sys.platform != 'win32':
        return None
    try:
        import ctypes
        text = ctypes.create_unicode_buffer(80)
        return text.value if ctypes.WinDLL('kernel32').GetLocaleInfoEx(None, 0x1F, text, 80) else None
    except Exception:
        return None


def date_format(env, windows_date=None):
    """How this person writes a date, for ``strftime``. Not known: 27/12/2026."""
    if windows_date:
        order = [c for c in dict.fromkeys(re.sub(r"'[^']*'", '', windows_date).lower()) if c in 'dmy']
        sign = re.search(r'[dMy]\s*([/.\-])', windows_date)
        if len(order) == 3:
            return (sign.group(1) if sign else '/').join({'d': '%d', 'm': '%m', 'y': '%Y'}[c] for c in order)
    name = next((env[k] for k in ('LC_ALL', 'LC_TIME', 'LANG') if env.get(k)), '')
    language = re.match(r'[A-Za-z]*', name).group().lower()
    if re.match(r'(?i)en[_-]us', name):
        return '%m/%d/%Y'
    return '%Y-%m-%d' if language in YEAR_FIRST else '%d.%m.%Y' if language in WITH_DOTS else '%d/%m/%Y'


def engine_state(instance, ctx):
    """Like ``commands.engine_state``, but it never creates the lock files that it looks at."""
    from ..core.util import is_locked
    from .commands import start_in_progress
    instance = Path(instance)
    if any((instance / name).is_file() and is_locked(instance / name) for name in ('instance.lock', 'supervisor.lock')):
        return 'running'
    return 'starting' if start_in_progress(instance, ctx) else 'stopped'


# --- the model -----------------------------------------------------------------------------------

def chosen(a, ctx):
    """Folders of the projects to show."""
    from .commands import NO_PROJECT, Stop, find_instance
    if not getattr(a, 'all', False):
        return [find_instance(a, ctx)]
    projects.only_all(a)
    folders = [path for _, path in projects.everywhere(ctx)]
    if not folders:
        raise Stop(NO_PROJECT)
    return folders


def collect(ctx, folders, every=False, **options):
    """The model of one project, or of several (``every``) with a section for each one."""
    model = pr.collect_all(folders, ctx.now, ctx.tz, home=ctx.home, summary=True,
                           date_format=date_format(ctx.env, _windows_short_date()),
                           engine_state=lambda instance: engine_state(instance, ctx),
                           settings=sessions.effective_settings, **options)
    clean = pr._Cleaner(ctx.home)
    for folder, one in zip(folders, model['projects']):
        try:
            _why_it_waits(ctx, Path(folder), one['engine'], clean)
        except (OSError, ValueError, TypeError, AttributeError):
            pass                                # only a better explanation of the first line
    return model if every else model['projects'][0]


def _why_it_waits(ctx, instance, engine, clean):
    """The reasons that ``ork status`` gives too: a full disk, a run that ended suddenly."""
    from .commands import _read, disk_problem, ended_suddenly
    alive = engine['state'] in ('running', 'paused')
    low = disk_problem(ctx, instance, _read(instance / 'state' / 'service.json', {}), 'running' if alive else 'stopped')
    if low and alive:
        engine.update(state='paused', text='Paused', reason=clean(low, one_line=True), level='WARN')
        return
    sudden = ended_suddenly(ctx, instance, engine['state']) if engine['state'] == 'stopped' else None
    for reason in filter(None, (sudden, low)):
        engine.update(reason=engine['reason'] + '. ' + clean(reason[:1].upper() + reason[1:], one_line=True), level='WARN')


# --- ork progress --------------------------------------------------------------------------------

def screen(ctx, folders, every=False, width=None, height=None):
    # The time worked and the changed files are not on this screen: without them a refresh costs little.
    model = collect(ctx, folders, every, changed_files=None, times=False)
    shared = _shared_work(ctx, folders, every)
    if height and shared:
        shared = shared[:max(0, height - 4)]        # the tasks come first in a very low window
        height -= len(shared)
    # Once in a window: only the titles are shortened, so that nothing else is lost (F16).
    titles = ctx.window_size()[0] if width is None and term.can_redraw(ctx.stdout, ctx.env) else None
    text = pr.render_screen(model, pr.use_color(ctx.stdout, ctx.env), width, height, titles)
    return text + ''.join(pr._cut(line, width) + '\n' for line in shared)


def _shared_work(ctx, folders, every):
    """Why the last assistants were chosen, while the work of a role is shared (V35)."""
    from .commands import balance_lines, project_name
    clean, out = pr._Cleaner(ctx.home), []
    for folder in folders:
        try:
            lines = balance_lines(Path(folder))
            out += [('AI choice, ' + (f'{project_name(Path(folder))}, ' if every else '')) + clean(line, one_line=True)
                    for line in lines]
        except (OSError, ValueError, TypeError, AttributeError):
            continue                            # only a better explanation
    return out


def cmd_progress(a, ctx):
    from .commands import Stop
    interval = getattr(a, 'interval', None)
    if interval is not None and not 1 <= interval <= MAX_INTERVAL:
        raise Stop(f'--interval: write a number of seconds from 1 to {MAX_INTERVAL}.')
    if getattr(a, 'watch', False) or interval is not None:
        return watch(a, ctx, interval or DEFAULT_INTERVAL)
    ctx.write(screen(ctx, chosen(a, ctx), getattr(a, 'all', False)), end='')
    return 0


def watch(a, ctx, interval=DEFAULT_INTERVAL, until_enter=False):
    """Show the progress again and again, until Ctrl+C or, in the menu, until Enter."""
    every = getattr(a, 'all', False)
    folders = chosen(a, ctx)
    if ctx.stdout is sys.stdout:
        from .commands import project_name
        term.set_title('Orkestrator progress - ' + ('all projects' if every else project_name(folders[0])), ctx.stdout)
    window = term.can_redraw(ctx.stdout, ctx.env)
    end = 'Press Enter to go back.' if until_enter else 'Press Ctrl+C to close.'
    first = True
    try:
        while not ctx.output_closed:
            size = ctx.window_size() if window else None
            # Two rows stay free: the line below, and the one where the cursor stops.
            text = screen(ctx, folders, every, size and size[0], size and max(4, size[1] - 2))
            at = datetime.fromtimestamp(ctx.now(), timezone.utc).astimezone(ctx.tz)
            text += pr._cut(f'Updated at {at:%H:%M:%S}, again every {interval} s. {end}', size and size[0]) + '\n'
            ctx.write(term.redraw(text, first) if window else text, end='')
            first = False
            if until_enter:
                if ctx.wait_enter(interval):
                    return 0
            else:
                ctx.sleep(interval)
            folders = chosen(a, ctx) if every else folders      # a project may have been added
    except KeyboardInterrupt:
        ctx.write('')
    return 0


# --- ork report ----------------------------------------------------------------------------------

def report_file(a, ctx, folders, kind):
    """Where the report goes. Without --out the name says the minute: only a report of the same minute is replaced."""
    from .commands import Stop
    at = datetime.fromtimestamp(ctx.now(), timezone.utc).astimezone(ctx.tz)
    name = f'progress-{at:%Y%m%d-%H%M}'
    if getattr(a, 'out', None):
        path = Path(ctx.cwd) / Path(a.out).expanduser()
        if not path.is_dir():
            if not path.parent.is_dir():
                raise Stop(f'The folder {path.parent} does not exist. Create it, or choose another file with --out.')
            return path
        folder = path
    else:
        every = getattr(a, 'all', False)
        folder = (projects.registry_file(ctx).parent if every else Path(folders[0])) / 'reports'
        folder.mkdir(parents=True, exist_ok=True)
    return folder / f'{name}.{kind}'


def report_format(a):
    """--format, else what the name given with --out says, else Markdown."""
    if getattr(a, 'format', None):
        return a.format
    return 'html' if str(getattr(a, 'out', None) or '').lower().endswith(('.html', '.htm')) else 'md'


def cmd_report(a, ctx):
    from .commands import Stop, computer_reason
    folders, kind = chosen(a, ctx), report_format(a)
    text = FORMATS[kind](collect(ctx, folders, getattr(a, 'all', False)))
    try:
        path = report_file(a, ctx, folders, kind)
        tmp = path.with_name(f'.{path.name}.{uuid.uuid4().hex[:8]}.tmp')
        try:
            tmp.write_bytes(text.encode('utf-8', 'replace'))
            os.replace(tmp, path)               # never half a report in the place of a good one
        finally:
            tmp.unlink(missing_ok=True)
    except OSError as ex:
        raise Stop(f'The report could not be saved: {computer_reason(ex)}. Choose another file with --out FILE.', 1) from ex
    ctx.write(f'Report saved: {path}', 'OK')
    if getattr(a, 'open', False) and not ctx.open_file(path):
        ctx.write('It could not be opened from here. Open that file yourself.', 'WARN')
    return 0
