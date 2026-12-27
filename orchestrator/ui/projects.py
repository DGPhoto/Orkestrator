"""The projects of this person (V14): the list, the choice of the project for a command, ``ork projects``.

The data and the rules are in ``core/projects.py`` (registry) and ``core/multiproject.py`` (state of several
projects). Here they meet the computer: which file, which projects of earlier versions, which questions.

``projects.json`` is in the data folder of the person. Reading never writes it: projects that an earlier version
knew (default project of settings.json, folders in ``<engine>/instances``, sessions.json) are added in memory,
and saved with the first change. ``settings.json`` keeps its ``default_instance``, so that an earlier version still
works; if somebody else changes it after the list was saved, that project becomes the last used one.
"""
import errno
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

from ..core import controlauth
from ..core import projects as core
from ..core.gitops import git_config_fingerprint
from ..core.util import ProcessLock, read_json, write_json
from . import home

SESSIONS_INDEX = 'sessions.json'    # V10, next to the settings: only read now
FORGOTTEN = 'forgotten'             # in projects.json: folders removed from the list by the person
DEFAULT_SEEN = 'default_seen'       # in projects.json: default_instance when the list was last saved
MOVING = 'moving'                   # in projects.json: moves in progress, {old folder: new folder}
ACTIVE = 'active'                   # of a project: started, and not stopped on its own by the person since
COPY_OF = 'copied-from.json'       # in a copied project, until its original is removed
MOVE_FOLDER = '.moving-'
LOCK_FILES = ('state/launcher.lock', 'instance.lock', 'supervisor.lock')


# --- places --------------------------------------------------------------------------------------

def family(platform):
    """The platform for real paths: a simulated Windows on another system (tests) keeps the paths of this one."""
    return platform if (platform == 'win32') == (os.name == 'nt') else sys.platform


def _home(ctx):
    return getattr(ctx, 'home', None) or Path.home()


def registry_file(ctx):
    return core.registry_path(family(ctx.platform), ctx.env, _home(ctx))


def new_instance_dir(ctx, name):
    """Where the wizard puts a new project: never in the engine folder nor in the person's files."""
    return core.projects_dir(family(ctx.platform), ctx.env, _home(ctx)) / name


def _object(path):
    try:
        data = read_json(path, {})
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _real(path):
    try:
        return Path(path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def project_folder(instance):
    """The folder with the files of the person (``storage.project_dir``), or None."""
    storage = _object(Path(instance) / 'project.json').get('storage')
    value = storage.get('project_dir') if isinstance(storage, dict) else None
    if not isinstance(value, str) or not value.strip() or '\0' in value:
        return None
    folder = Path(os.path.expanduser(value))
    real = _real(folder if folder.is_absolute() else Path(instance) / folder)
    return str(real) if real else None


# --- the list ------------------------------------------------------------------------------------

def _earlier(ctx):
    """Folders of the projects known to earlier versions, the default one first."""
    found = [home.default_instance(ctx.settings)]
    try:
        found += sorted((Path(ctx.engine) / 'instances').iterdir())
    except OSError:
        pass
    more = _object(Path(ctx.settings).with_name(SESSIONS_INDEX)).get('instances')
    found += [Path(p) for p in (more if isinstance(more, list) else []) if isinstance(p, str)]
    return [p for p in found if p]


def saved_folders(ctx):
    """Folders of the projects in the file, for the installation. Nothing is written; [] if it cannot be read."""
    try:
        registry = core.load_registry(registry_file(ctx), family(ctx.platform))
    except (core.ProjectsError, OSError):
        return []
    return [Path(p.instance) for p in registry.projects()]


def _forgotten(registry):
    value = registry.extra.get(FORGOTTEN)
    return [p for p in value if isinstance(p, str)] if isinstance(value, list) else []


def complete(registry, ctx):
    """Add the projects known to earlier versions, and read again where the files of each project are."""
    if registry.converted_from:                 # the folder is as it was written in settings.json
        for project in registry.projects():
            real = _real(project.instance)
            project.instance = str(real) if real else project.instance
    forgotten = _forgotten(registry)
    for folder in _earlier(ctx):
        path = _real(folder)
        if (path is None or not (path / 'project.json').is_file() or registry.find_instance(path)
                or any(core.same_path(path, p, registry.platform) for p in forgotten)):
            continue
        registry.add(core.suggest_name(path.name, registry.names()), str(path))
    for project in registry.projects():
        if os.path.isfile(os.path.join(project.instance, 'project.json')):
            project.project_dir = project_folder(project.instance)
    default = home.default_instance(ctx.settings)
    default = _real(default) if default else None
    if default and registry.extra.get(DEFAULT_SEEN) != str(default):
        project = registry.find_instance(default)
        if project:
            registry.last_used = project.name
    return registry


def load(ctx, strict=False):
    """The list with every known project. Nothing is written, unless the file is damaged: then it is kept aside and
    the last good copy is used. ``strict``: a list of a newer version stops the command."""
    from .commands import Stop
    path, platform = registry_file(ctx), family(ctx.platform)
    try:
        try:
            registry = core.load_registry(path, platform, ctx.settings, _home(ctx))
        except core.RegistryDamaged:
            registry, kept = core.repair_registry(path, ctx.now(), platform)
            if kept:
                ctx.write(f'The list of your projects was damaged. It was kept as {kept}, and the last good copy is '
                          'used. If a project is missing, use it once with: ork status --instance FOLDER', 'WARN')
    except (core.ProjectsError, OSError) as ex:
        if strict:
            raise Stop(f'The list of your projects cannot be used: {_reason(ex)} '
                       'You can still choose a project with --instance FOLDER.', 1) from ex
        registry = core.Registry(platform)
    return complete(registry, ctx)


def _reason(ex):
    from .commands import computer_reason
    return str(ex) if isinstance(ex, core.ProjectsError) else computer_reason(ex) + '.'


def update(ctx, change):
    """Change the list on the disk. ``change(registry)`` also sees the projects of earlier versions."""
    def apply(registry):
        complete(registry, ctx)
        result = change(registry)
        default = home.default_instance(ctx.settings)
        registry.extra[DEFAULT_SEEN] = str(_real(default)) if default else None
        return result
    path = registry_file(ctx)
    try:
        return core.update_registry(path, apply, family(ctx.platform), ctx.settings, _home(ctx))
    except core.RegistryDamaged:
        core.repair_registry(path, ctx.now(), family(ctx.platform))
        return core.update_registry(path, apply, family(ctx.platform), ctx.settings, _home(ctx))


def remember(ctx, instance, active=None):
    """Put a project in the list and make it the last used one. ``active``: it was started now. A list that cannot
    be written never stops the work: False, and it is said."""
    instance = Path(instance)

    def change(registry):
        registry.extra[FORGOTTEN] = [p for p in _forgotten(registry)
                                     if not core.same_path(p, instance, registry.platform)]
        project = registry.find_instance(instance)
        if project is None:
            project = registry.add(core.suggest_name(instance.name, registry.names()), str(instance),
                                   project_folder(instance))
        registry.mark_used(project.name, ctx.now())
        if active is not None:
            project.extra[ACTIVE] = active
    try:
        update(ctx, change)
        return True
    except (core.ProjectsError, OSError) as ex:
        ctx.write(f'The list of your projects could not be saved: {_reason(ex)}', 'WARN')
        return False


def stopped_alone(ctx, instance):
    """The person stopped this project on its own: ``ork --resume`` does not start it with the others."""
    try:
        if not registry_file(ctx).is_file():
            return
        project = load(ctx).find_instance(instance)
        if project is None or not project.extra.get(ACTIVE):
            return

        def change(registry):
            found = registry.find_instance(instance)
            if found:
                found.extra[ACTIVE] = False
        update(ctx, change)
    except (core.ProjectsError, OSError):
        pass                                    # only a convenience of ork --resume


def known(ctx, registry=None):
    """[(name, folder)] of the projects that exist, in alphabetical order."""
    registry = load(ctx) if registry is None else registry
    return [(p.name, Path(p.instance)) for p in registry.projects()
            if os.path.isfile(os.path.join(p.instance, 'project.json'))]


def everywhere(ctx):
    """The same, with the projects whose engine runs from this installation without being in the list."""
    from . import updates
    from .commands import engine_state
    registry = load(ctx)
    out = known(ctx, registry)
    names, forgotten = registry.names(), _forgotten(registry)
    for path in updates.project_folders(ctx.engine, ctx.env, ctx.settings, ctx.pid_alive):
        if any(core.same_path(path, p, registry.platform) for p in forgotten) and engine_state(path, ctx) == 'stopped':
            continue
        if (path / 'project.json').is_file() and not any(core.same_path(path, p, registry.platform) for _, p in out):
            name = core.suggest_name(path.name, names)
            names.append(name)
            out.append((name, path))
    return out


def running(ctx):
    from .commands import engine_state
    return [(name, path) for name, path in everywhere(ctx) if engine_state(path, ctx) != 'stopped']


# --- choice --------------------------------------------------------------------------------------

def explicit(a, ctx):
    """The person named the project, with an option or with ORCH_INSTANCE."""
    return bool(getattr(a, 'project', None) or getattr(a, 'instance', None) or ctx.env.get('ORCH_INSTANCE'))


def _by_name(registry, name):
    """The project called ``name``, also with the name shown on the screen ("My app" for my-app), or None."""
    from .commands import project_name
    if name in registry:
        return registry.get(name)
    shown = [p for p in registry.projects()
             if core.name_key(str(project_name(Path(p.instance)))) == core.name_key(name)]
    if len(shown) == 1:
        return shown[0]
    guess = core.suggest_name(name)
    return registry.get(guess) if not shown and guess in registry else None


def choose(a, ctx):
    """``core.projects.Choice`` for a command. Order: --project, --instance, ORCH_INSTANCE, the current folder,
    the last used project, the only one."""
    from .commands import Stop
    name, folder = getattr(a, 'project', None), getattr(a, 'instance', None)
    if name and folder:
        raise Stop('Use --project or --instance, not both.')
    if not name and (folder or ctx.env.get('ORCH_INSTANCE')):
        path = str(Path(folder or ctx.env['ORCH_INSTANCE']).expanduser().resolve())
        return core.Choice(core.USE, core.FROM_INSTANCE_OPTION, None, path)
    registry = load(ctx, strict=True)
    if name:
        project = _by_name(registry, name)
        return core.choose_project(registry, project=project.name if project else name)
    try:
        here = str(Path(ctx.cwd).resolve())
    except (OSError, RuntimeError):             # the current folder was deleted
        here = None
    return core.choose_project(registry, cwd=here)


def find(a, ctx, ask=True):
    """Folder of the project chosen for this command. In a terminal the person chooses when it is not clear."""
    from .commands import NO_PROJECT, Stop
    from .menu import Menu, interactive
    choice = choose(a, ctx)
    if choice.outcome == core.USE:
        return Path(choice.instance)
    if choice.outcome == core.NONE:
        raise Stop(NO_PROJECT)
    if choice.outcome == core.UNKNOWN:
        raise Stop(f'{choice.message} See them with: ork projects')
    names = ', '.join(choice.choices)
    if not ask or not interactive(ctx):
        raise Stop(f'{choice.message} Add --project NAME, with one of: {names}')
    registry = load(ctx)
    try:
        name = Menu(a, ctx).ask_choice(choice.message, [(n, n) for n in choice.choices], choice.choices[0])
    except EOFError:
        raise Stop(f'No project was chosen. Add --project NAME, with one of: {names}') from None
    a.project, a.instance = None, registry.get(name).instance     # the whole command uses the same answer
    return Path(a.instance)


# --- several projects together ---------------------------------------------------------------------

SHARED_LIMITS = 'The usage limits of your AI subscriptions are shared by all your projects.'


def only_all(a):
    from .commands import Stop
    if getattr(a, 'project', None) or getattr(a, 'instance', None):
        raise Stop('--all means every project: do not use it with --project or --instance.')


def _states(ctx, projects):
    from ..core import multiproject as mp
    return mp.statuses([mp.Project(path, name) for name, path in projects], clock=ctx.now, pid_alive=ctx.pid_alive)


STATE_TEXT = {'running': ('running', 'OK'), 'paused': ('running, work is paused', 'WARN'),
              'starting': ('starting', 'WARN'), 'stopped': ('stopped', None),
              'unknown': ('not known', 'WARN')}


def state_line(state):
    text, level = STATE_TEXT[state.engine]
    if state.engine == 'unknown':
        text += f' ({state.detail})'
    tasks = 'tasks not known' if state.tasks_total is None else \
        f'tasks {state.tasks_done}/{state.tasks_total} done' if state.tasks_total else 'no tasks in the plan in use'
    questions = 'questions not known' if state.questions is None else \
        'no questions' if not state.questions else f'{state.questions} question(s) waiting for you'
    work = f', working on {", ".join(state.jobs)}' if state.jobs else ''
    return f'{state.name}: {text}{work} - {tasks} - {questions}', 'QUESTION' if state.questions else level


def status_all(a, ctx):
    from .commands import NO_PROJECT, Stop, limit_problems
    only_all(a)
    projects = everywhere(ctx)
    if not projects:
        raise Stop(NO_PROJECT)
    states = _states(ctx, projects)
    active = sum(s.engine not in ('stopped', 'unknown') for s in states)
    ctx.write(f'Projects: {len(states)}, {active} running')
    for state in states:
        ctx.write(*state_line(state))
    for state in states:
        if state.engine not in ('stopped', 'unknown'):
            for text, level in limit_problems(state.path, ctx):
                ctx.write(f'[{state.name}] {text}', level)
    ctx.write(SHARED_LIMITS)
    ctx.write('More about one project: ork status --project NAME')
    return 0


def log_all(a, ctx):
    """The activity of every project, in order of time, each line with the name of its project."""
    from ..core import multiproject as mp
    from .commands import NO_PROJECT, Stop, _level, _noise
    only_all(a)

    def instances():
        return [mp.Project(path, name) for name, path in everywhere(ctx)]

    def show(lines):
        for line in lines:
            if not _noise(line.text):
                ctx.write(str(line), _level(line.text))
    if not instances():
        raise Stop(NO_PROJECT)
    window_title(ctx, 'all projects')
    follower = mp.LogFollower(instances)
    try:
        if not a.no_follow:
            follower.poll()                     # from here on; a line written meanwhile can only be shown twice
        lines = mp.read_logs(instances, limit=max(0, a.lines))
        show(lines)
        if not lines:
            ctx.write('No activity yet.')
        if a.no_follow:
            return 0
        ctx.write('Following the activity of all the projects. Press Ctrl+C to close.')
        while not ctx.output_closed:
            ctx.sleep(1)
            show(follower.poll())
    except KeyboardInterrupt:
        ctx.write('')
    return 0


def stop_all(a, ctx):
    """Ask every running project to stop, then wait for all of them. ``ork --resume`` continues them all."""
    from .. import cli
    from . import sessions
    from .commands import Stop, computer_reason, engine_state, identity, refusal
    only_all(a)
    waiting, failed = {}, 0
    projects = running(ctx)
    if not projects:
        ctx.write('No project is running.')
        return 0
    for name, path in projects:
        try:
            rid = cli.post(path, 'stop', identity(path, 'operator_roles', live=True, ctx=ctx), {'now': a.now})
        except (Stop, OSError) as ex:           # one project never keeps the others running
            failed += 1
            ctx.write(f'[{name}] It could not be asked to stop: '
                      f'{computer_reason(ex) if isinstance(ex, OSError) else ex}', 'ERROR')
            continue
        waiting[name] = (path, rid)
        sessions.note_request(ctx, path, 'stop', {'now': a.now})
        ctx.write(f'[{name}] ' + ('Stopping now. Unfinished work is kept for later.' if a.now
                                  else 'Stopping. Work in progress finishes first.'))
    end = ctx.now() + a.wait
    try:
        while waiting and ctx.now() < end:
            for name, (path, rid) in list(waiting.items()):
                if engine_state(path, ctx) == 'stopped':
                    sessions.finish_current(ctx, path)
                    ctx.write(f'[{name}] Orkestrator stopped.', 'OK')
                    del waiting[name]
                    continue
                result = cli.processed_result(path, rid)
                if result is not None and not result.get('ok'):
                    ctx.write(f"[{name}] The stop request was refused: {refusal(result.get('error'))}", 'ERROR')
                    failed += 1
                    del waiting[name]
            if waiting:
                ctx.sleep(1)
    except KeyboardInterrupt:
        ctx.write('')
    if waiting:
        ctx.write(f'Still finishing the current work: {", ".join(waiting)}. They will stop by themselves. Check with: '
                  'ork status --all', 'WARN')
    return 1 if failed else 0


def window_title(ctx, name):
    """The title of the log window says which project it follows."""
    from .term import set_title
    if ctx.stdout is sys.stdout:
        set_title(f'Orkestrator log - {name}', ctx.stdout)


# --- ork projects ----------------------------------------------------------------------------------

def add_options(sp):
    sp.add_argument('--remove', metavar='NAME', help='take this project off the list; its files are never touched')
    sp.add_argument('--move', metavar='NAME', nargs='?', const='',
                    help="move Orkestrator's files of the projects that are inside the program folder to your data "
                         'folder (without NAME: all of them)')
    sp.add_argument('--yes', action='store_true', help='answer yes to the confirmation (for scripts)')


def confirmed(a, ctx, question):
    from .commands import Stop
    from .menu import Menu, interactive
    if a.yes:
        return True
    if not interactive(ctx):
        raise Stop(f'{question} Add --yes to confirm. Nothing was changed.', 1)
    try:
        return Menu(a, ctx).confirm(question)
    except EOFError:
        raise Stop('No answer was given. Nothing was changed.', 1) from None


def cmd_projects(a, ctx):
    from .commands import Stop
    if a.remove and a.move is not None:
        raise Stop('Use --remove or --move, one at a time.')
    finish_moves(ctx)
    if a.remove:
        return remove(a, ctx)
    if a.move is not None:
        return move(a, ctx)
    registry = load(ctx, strict=True)
    if not len(registry):
        ctx.write('There are no projects yet. Create one with: ork new-project')
        return 0
    last = registry.last_project()
    for state in _states(ctx, [(p.name, p.instance) for p in registry.projects()]):
        if state.engine == 'unknown' and not state.path.is_dir():
            ctx.write(f'{state.name}: its folder was not found ({state.path}). If it no longer exists: '
                      f'ork projects --remove {state.name}', 'WARN')
            continue
        text, level = state_line(state)
        ctx.write(text + (' (last used)' if last and last.name == state.name else ''), level)
        folder = registry.get(state.name).project_dir
        if folder:
            ctx.write(f'   Project folder: {folder}')
        ctx.write(f"   Orkestrator's files: {state.path}")
    ctx.write('Choose one for a command with --project NAME, or type the command inside its project folder.')
    inside = in_engine(ctx, registry)
    if inside:
        ctx.write(f'{len(inside)} project(s) are inside the program folder: {", ".join(p.name for p in inside)}. Move '
                  'them to your data folder with: ork projects --move', 'WARN')
    return 0


def _named(registry, name):
    from .commands import Stop
    project = _by_name(registry, name)
    if project is None:
        raise Stop(core.choose_project(registry, project=name).message, 1)
    return project


def remove(a, ctx):
    from .commands import Stop, engine_state
    project = _named(load(ctx, strict=True), a.remove)
    path = Path(project.instance)
    if path.is_dir() and engine_state(path, ctx) != 'stopped':
        raise Stop(f'The project "{project.name}" is running. Stop it first with: ork stop --project {project.name}', 1)
    if not confirmed(a, ctx, f'Take the project "{project.name}" off the list? Its files stay where they are.'):
        return 0

    def change(registry):
        found = registry.find_instance(project.instance)
        if found:
            registry.remove(found.name)
        registry.extra[FORGOTTEN] = [*_forgotten(registry), project.instance]
    try:
        update(ctx, change)
    except (core.ProjectsError, OSError) as ex:
        raise Stop(f'The list of your projects could not be saved: {_reason(ex)}', 1) from ex
    ctx.write(f'The project "{project.name}" is no longer in the list. Its files are still in {project.instance}. '
              f'To use it again: ork status --instance "{project.instance}", or ork start --instance with the same '
              'folder to put it back in the list.', 'OK')
    return 0


# --- out of the program folder ---------------------------------------------------------------------
#
# Versions before V14 put the files of each project in <engine>/instances. They are moved with one rename, or, to
# another disk, with a copy that is compared with the original before the original is removed. The move is written
# in projects.json before it begins (MOVING): if the computer is turned off, the next command finishes it.

def in_engine(ctx, registry):
    engine = _real(ctx.engine)
    return [p for p in registry.projects() if engine and core.inside(p.instance, engine, registry.platform)
            and os.path.isfile(os.path.join(p.instance, 'project.json'))]


def move(a, ctx):
    from .commands import Stop, computer_reason
    registry = load(ctx, strict=True)
    projects = in_engine(ctx, registry)
    if a.move:
        chosen = _named(registry, a.move)
        projects = [p for p in projects if p.name == chosen.name]
    if not projects:
        ctx.write('No project is inside the program folder: there is nothing to move.', 'OK')
        return 0
    for project in projects:
        ctx.write(f'{project.name}: from {project.instance}')
        ctx.write(f'   to {free_place(ctx, project.name)}')
    if not confirmed(a, ctx, "Move Orkestrator's files of these projects? Your own project folders do not change."):
        return 0
    failed = 0
    for project in projects:
        try:
            new = move_instance(ctx, Path(project.instance), free_place(ctx, project.name))
            ctx.write(f'{project.name}: moved to {new}', 'OK')
        except Stop as ex:
            failed += 1
            ctx.write(f'{project.name}: not moved. {ex}', 'ERROR')
        except (core.ProjectsError, OSError) as ex:
            failed += 1
            why = computer_reason(ex) + '.' if isinstance(ex, OSError) else str(ex)
            ctx.write(f'{project.name}: the move did not finish: {why} Nothing was lost. Try again with: '
                      'ork projects --move', 'ERROR')
    return 1 if failed else 0


def free_place(ctx, name):
    target, n = new_instance_dir(ctx, name), 2
    while os.path.lexists(target):
        target, n = new_instance_dir(ctx, f'{name}-{n}'), n + 1
    return target


def _hold(instance):
    """Locks that keep every engine away from the project, or Stop."""
    from .commands import Stop
    from .updates import _workers_alive
    held = []
    (instance / 'state').mkdir(exist_ok=True)
    for name in LOCK_FILES:
        lock = ProcessLock(instance / name)
        if not lock.try_acquire():
            _release(held)
            raise Stop('It is running. Stop it first (ork stop --all), then try again.', 1)
        held.append(lock)
    if _workers_alive(instance):
        _release(held)
        raise Stop('A piece of its work is still running. Start and stop the project, then try again.', 1)
    return held


def _release(held):
    for lock in held:
        lock.release()
    held.clear()


def move_instance(ctx, old, new):
    from .commands import Stop
    folder = project_folder(old)
    if folder and _relative_outside(old, folder):
        raise Stop('Its project folder is written as a path relative to the program folder. Write the full path in '
                   f'"project_dir", in {old / "project.json"}, then try again.', 1)
    held = _hold(old)
    try:
        # Taken together with the name of the new folder: from here on the move can be finished by anybody.
        update(ctx, lambda registry: registry.extra.__setitem__(MOVING, {**_moves(registry), str(old): str(new)}))
        new.parent.mkdir(parents=True, exist_ok=True)
        if os.name == 'nt':
            _release(held)                      # Windows does not rename a folder with open files
        try:
            os.rename(old, new)
        except OSError as ex:
            if ex.errno != errno.EXDEV:         # only another disk needs a copy
                raise
            if not held:
                held = _hold(old)
            _copy(old, new)
        settle(ctx, old, new)
    except BaseException:
        if not new.exists():                    # it never moved
            update(ctx, lambda registry: registry.extra.__setitem__(
                MOVING, {k: v for k, v in _moves(registry).items() if k != str(old)}))
        raise
    finally:
        _release(held)
        if old.exists() and new.exists() and not (old / 'project.json').exists():
            shutil.rmtree(old, ignore_errors=True)      # Windows: only the lock files were left
    return new


def _relative_outside(instance, folder):
    value = _object(instance / 'project.json')['storage']['project_dir']
    return not Path(os.path.expanduser(value)).is_absolute() and not core.inside(folder, instance)


def _tree(folder):
    """{relative name: content} of a whole folder, to compare a copy with its original."""
    out = {}

    def failed(ex):
        raise ex
    for base, folders, files in os.walk(folder, onerror=failed):
        for name in [*folders, *files]:
            path = Path(base) / name
            rel = path.relative_to(folder).as_posix()
            if path.is_symlink():
                out[rel] = 'link ' + os.readlink(path)
            elif name in folders:
                out[rel] = 'folder'
            elif rel not in LOCK_FILES:         # empty, and Windows does not read a file that is locked
                digest = hashlib.sha256()
                with open(path, 'rb') as f:
                    for block in iter(lambda: f.read(1 << 20), b''):
                        digest.update(block)
                out[rel] = digest.hexdigest()
    return out


def _copy(old, new):
    """To another disk: the new folder gets its name only when it is equal to the old one."""
    from .commands import Stop
    if not old.is_dir():
        raise FileNotFoundError(2, 'Not found', str(old))
    part = new.with_name(MOVE_FOLDER + new.name)
    shutil.rmtree(part, ignore_errors=True)     # only this module uses this name: an interrupted copy
    try:
        shutil.copytree(old, part, symlinks=True,
                        ignore=lambda base, names: [n for n in names if (Path(base) / n) in
                                                    [old / x for x in LOCK_FILES]])
        if _tree(part) != _tree(old):
            raise Stop('The copy was not equal to the original, so the original was kept.', 1)
        write_json(part / COPY_OF, {'folder': str(old)})
        os.rename(part, new)
    except BaseException:
        shutil.rmtree(part, ignore_errors=True)
        raise


def _whole_copy(old, new):
    """``new`` is the complete copy of ``old`` made by ``_copy``, not another project with the same name."""
    return _object(new / COPY_OF).get('folder') == str(old)


def _moves(registry):
    value = registry.extra.get(MOVING)
    return {k: v for k, v in value.items() if isinstance(v, str)} if isinstance(value, dict) else {}


def settle(ctx, old, new):
    """The files are in ``new``: correct what names the old folder. It can be repeated after an interruption."""
    correct_paths(old, new)
    default = home.default_instance(ctx.settings)
    if default and core.same_path(_real(default) or default, old):
        try:
            home.set_default_instance(ctx.settings, new)
        except home.UnknownSettings:            # changed in this moment: the list says where the project is
            pass

    def change(registry):
        project = registry.find_instance(old)
        if project is not None:
            twin = registry.find_instance(new)  # added because the default project already is the new folder
            if twin is not None:
                last = registry.last_used == twin.name
                registry.remove(twin.name)
                registry.last_used = project.name if last else registry.last_used
            project.instance = str(new)
            project.project_dir = project_folder(new)
        registry.extra[FORGOTTEN] = [*(p for p in _forgotten(registry) if p != str(old)), str(old)]
        registry.extra[MOVING] = {k: v for k, v in _moves(registry).items() if k != str(old)}
    update(ctx, change)
    if _whole_copy(old, new):                   # the new folder is complete and in use: only now the original goes
        shutil.rmtree(old, ignore_errors=True)
        if (old / 'project.json').exists():
            ctx.write(f'The project now is in {new}. The old copy in {old} could not be removed: you can delete it.',
                      'WARN')
        (new / COPY_OF).unlink(missing_ok=True)


def finish_moves(ctx):
    """Finish the moves that were interrupted. Called before a project is started and by ``ork projects``."""
    if not registry_file(ctx).is_file():
        return
    try:
        moves = _moves(core.load_registry(registry_file(ctx), family(ctx.platform)))
        for old, new in moves.items():
            old, new = Path(old), Path(new)
            if not (new / 'project.json').is_file() or (old / 'project.json').exists() and not _whole_copy(old, new):
                # It never moved (``new`` can be another project, created later with the same name).
                update(ctx, lambda registry, old=old: registry.extra.__setitem__(
                    MOVING, {k: v for k, v in _moves(registry).items() if k != str(old)}))
                continue
            lock = ProcessLock(new / 'state' / 'launcher.lock')
            if not lock.try_acquire():
                continue                        # another command is finishing it, or the project is starting
            try:
                settle(ctx, old, new)
            finally:
                lock.release()
    except (core.ProjectsError, OSError) as ex:
        ctx.write(f'A project that was being moved could not be completed: {_reason(ex)} It is tried again with the '
                  'next command.', 'WARN')


def correct_paths(old, new):
    """Everything Orkestrator saved with the full path of the old folder: keys, settings, state, addresses of the
    working copies. The plan in use is never touched: it is protected by its own checksum."""
    for suffix in ('.key', '.smtp'):            # they are filed under the path of the project
        before, after = (controlauth.key_path(p).with_suffix(suffix) for p in (old, new))
        if before.is_file() and not after.exists():
            after.write_bytes(b'')
            os.chmod(after, 0o600)
            after.write_bytes(before.read_bytes())
    marks = {}
    for config in _configs(new):
        # Both marks come from the text, so an interruption between the settings and the state is repaired too.
        now = config.read_bytes()
        before, after = _exchanged(now, new, old), _exchanged(now, old, new)
        if before == after:
            continue
        repo = config.parent.parent
        marks[git_config_fingerprint(repo, now if after != now else before)] = git_config_fingerprint(repo, after)
        if after != now:
            tmp = config.with_name('config.orkestrator')
            tmp.write_bytes(after)
            os.replace(tmp, config)
    files = [new / 'project.json', new / 'questions' / 'questions.json']
    files += [p for p in sorted((new / 'state').rglob('*.json')) if (new / 'state' / 'plan') not in p.parents]
    for path in files:
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError, RecursionError):
            continue                            # the engine explains a damaged file better
        corrected = _replaced(data, str(old), str(new), marks)
        if corrected != data:
            write_json(path, corrected)


def _configs(instance):
    """git settings of the working copies (worktrees/<task>/repo, _integration/<name>, _reports/<name>)."""
    base = instance / 'worktrees'
    return sorted(p for pattern in ('*/.git/config', '*/*/.git/config') for p in base.glob(pattern) if p.is_file())


def _exchanged(raw, old, new):
    """Git settings with the addresses inside ``old`` changed to ``new``. git doubles every backslash there."""
    text = raw.decode('utf-8', 'surrogateescape')
    for before, after in dict.fromkeys(((str(old), str(new)), (old.as_posix(), new.as_posix()))):
        for escape in (lambda s: s.replace('\\', '\\\\'), str):
            for end in ('/', '\\'):
                text = text.replace(escape(before) + end, escape(after) + end)
    return text.encode('utf-8', 'surrogateescape')


def _replaced(value, old, new, marks):
    """``value`` with the paths inside ``old`` changed to ``new``; the recorded marks of the git settings follow the
    settings only when they were the right ones, so that a change made by somebody else is still found."""
    if isinstance(value, dict):
        return {k: marks.get(v, v) if k == 'git_config_fp' and isinstance(v, str) else _replaced(v, old, new, marks)
                for k, v in value.items()}
    if isinstance(value, list):
        return [_replaced(v, old, new, marks) for v in value]
    if isinstance(value, str) and value.startswith(old) and value[len(old):len(old) + 1] in ('', '/', '\\'):
        return new + value[len(old):]
    return value
