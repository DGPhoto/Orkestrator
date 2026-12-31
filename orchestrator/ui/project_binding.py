"""One menu window, one project (4.1 M02, decision D23).

- ``load_choices(ctx)``: what the menu asks when it opens. Create a project, launch one that is stopped, attach to one
  that is already working. The last two list only the projects they suit.
- ``created``, ``launch``, ``attach``: turn the answer into a ``Selection``. Only ``Selection.start`` allows the menu to
  start an engine, and it is never true after ``attach``. Nothing here starts, stops or writes anything.
- ``Binding``: the project of the window. It cannot be changed, and it never reads which project is the default or the
  last used one: other windows cannot move it.

Before each view and each action call ``binding.require(ctx)``, or run the command with ``binding.run(...)``:

- ``BindingLost``: the project was moved, deleted or replaced. Show the message, then ask the first question again.
- another ``Stop``: the project cannot be used at this moment. Show the message; the window stays on its project.
"""
import argparse
import os
from dataclasses import dataclass
from pathlib import Path

from ..core import projects as core
from ..core.util import is_locked
from . import projects
from .commands import Stop, _read, computer_reason, start_in_progress
from .term import set_title

CREATE, LAUNCH, ATTACH = 'create', 'launch', 'attach'

# Result of a check of the binding.
OK = 'ok'
MOVED = 'moved'
MISSING = 'missing'             # deleted, or moved by hand to a place that is not known
REPLACED = 'replaced'           # something else is now in the same folder
UNAVAILABLE = 'unavailable'     # not now: it is being moved, or its folder cannot be read
LOST = (MOVED, MISSING, REPLACED)

CHOOSE_AGAIN = 'This window does not go to another project by itself: choose the project to work on.'
NAME_SHOWN = 80
LOCKS = ('instance.lock', 'supervisor.lock')


class BindingLost(Stop):
    """The project of this window is no longer where it was: back to the first question."""

    def __init__(self, check):
        super().__init__(f'{check.message} {CHOOSE_AGAIN}', 1)
        self.check = check


@dataclass(frozen=True)
class Check:
    state: str
    message: str = ''
    moved_to: Path = None


@dataclass(frozen=True)
class Binding:
    """The project of one window: its identity and its folder, as they were when the person chose it."""
    name: str                   # shown to the person
    folder: Path                # full path, without links
    project_id: str = None      # "id" in project.json; None: it could not be read
    mark: int = None            # number the disk gives to the folder; None: the disk has none
    listed: str = None          # name in the list of the projects, only to find where it was moved

    def check(self, ctx):
        """Is the project still there? Only looks."""
        registry = _registry(ctx)
        if registry and any(core.same_path(old, self.folder, registry.platform) for old in projects._moves(registry)):
            return Check(UNAVAILABLE, f'The project "{self.name}" is being moved to another folder. Wait a moment, then '
                                      'try again. If this message stays, finish the move with: ork projects')
        try:
            os.stat(self.folder / 'project.json')
            mark, there = _mark(self.folder), True
        except (FileNotFoundError, NotADirectoryError):
            mark, there = None, False
        except OSError as ex:
            return Check(UNAVAILABLE, f'The folder of the project "{self.name}" cannot be read now '
                                      f'({computer_reason(ex)}): {self.folder}')
        new = self._new_place(registry, there)
        if new:
            return Check(MOVED, f'The project "{self.name}" was moved from {self.folder} to {new}.', new)
        if not there:
            return Check(MISSING, f'The project "{self.name}" is no longer in {self.folder}: it was moved or deleted. If '
                                  'it is on a disk that is not connected, connect it first.')
        found = _project_id(self.folder)        # None while the settings are damaged: the commands explain that better
        if (_differ(found, self.project_id)) or _differ(mark, self.mark):
            return Check(REPLACED, f'The folder {self.folder} no longer contains the project "{self.name}" that this '
                                   'window was opened on: something else was put in its place.')
        return Check(OK)

    def _new_place(self, registry, there):
        """Where ``ork projects --move`` put it, or None. While the old folder is still there (a copy to another disk
        leaves it for a moment) the list must also say that the old folder is no longer used."""
        if registry is None or not self.listed or self.listed not in registry or not self.project_id:
            return None
        new = registry.get(self.listed).instance
        if core.same_path(new, self.folder, registry.platform) or _project_id(new) != self.project_id:
            return None
        if there and not any(core.same_path(p, self.folder, registry.platform) for p in projects._forgotten(registry)):
            return None
        return Path(new)

    def require(self, ctx):
        """The folder of the project, after the check. ``BindingLost`` or ``Stop`` if it cannot be used."""
        check = self.check(ctx)
        if check.state in LOST:
            raise BindingLost(check)
        if check.state != OK:
            raise Stop(check.message, 1)
        return self.folder

    def args(self, **values):
        """Options of a command for this project. The folder is explicit, so neither the last used project, nor the
        current folder, nor ORCH_INSTANCE counts. New at each call: a command may change what it receives."""
        return argparse.Namespace(**{**values, 'instance': str(self.folder), 'project': None})

    def run(self, command, ctx, **values):
        """Check, then run a command of ``commands.py`` (a view or an action) on this project."""
        self.require(ctx)
        return command(self.args(**values), ctx)

    def title(self):
        return f'Orkestrator - {self.name}'

    def header(self):
        return f'Orkestrator menu - project: {self.name}'

    def show_title(self, ctx):
        """Write the title on the window. Again after each view: some of them write their own."""
        return set_title(self.title(), ctx.stdout)


@dataclass(frozen=True)
class Entry:
    """A project in the first question."""
    binding: Binding
    state: str                  # 'running', 'starting' or 'stopped'; 'unknown' only in Choices.unclear
    problem: str = ''

    @property
    def name(self):
        return self.binding.name


@dataclass(frozen=True)
class Choice:
    key: str
    title: str
    explanation: str
    entries: tuple = ()
    empty: str = ''             # what to say when there is no project to choose

    @property
    def available(self):
        return self.key == CREATE or bool(self.entries)


@dataclass(frozen=True)
class Choices:
    create: Choice
    launch: Choice
    attach: Choice
    unclear: tuple = ()         # projects that could not be examined, with the reason: shown, never offered

    def __iter__(self):
        return iter((self.create, self.launch, self.attach))


@dataclass(frozen=True)
class Selection:
    binding: Binding
    start: bool                 # True only after LAUNCH: the menu may start the engine


# --- the first question ---------------------------------------------------------------------------

def load_choices(ctx):
    stopped, active, unclear = [], [], []
    for binding in _bindings(projects.everywhere(ctx)):
        try:
            state = _engine_state(binding.folder, ctx)
        except OSError as ex:
            unclear.append(Entry(binding, 'unknown', f'"{binding.name}" could not be examined ({computer_reason(ex)}): '
                                                     f'{binding.folder}'))
            continue
        (stopped if state == 'stopped' else active).append(Entry(binding, state))
    return Choices(
        Choice(CREATE, 'Create a new project', 'Answer a few questions to set it up.'),
        Choice(LAUNCH, 'Launch a project', 'Start working on a project that is stopped.', tuple(stopped),
               'No project is stopped.'),
        Choice(ATTACH, 'Attach to a project', 'Follow and guide a project that is already working. Nothing is started.',
               tuple(active), 'No project is working now.'),
        tuple(unclear))


def attach(ctx, entry):
    """The person chose a project that is working. It is looked at again: time has passed since the list."""
    folder = entry.binding.require(ctx)
    if _state_now(entry, ctx) == 'stopped':
        raise Stop(f'The project "{entry.name}" has stopped in the meantime: {folder}. Nothing was started. To start it, '
                   'choose to launch it.', 1)
    return Selection(entry.binding, False)


def launch(ctx, entry):
    """The person chose a project that is stopped. The menu starts it, on this binding."""
    entry.binding.require(ctx)
    if _state_now(entry, ctx) != 'stopped':
        raise Stop(f'The project "{entry.name}" is already working: it was started in the meantime. Choose to attach to '
                   'it.', 1)
    return Selection(entry.binding, True)


def created(ctx, folder):
    """After the guided creation: ``folder`` is the one it reports, or None if nothing was created (then None: ask the
    first question again). The creation itself offers to start the project."""
    if not folder:
        return None
    folder = _real(folder)
    known = projects.everywhere(ctx)
    if not any(core.same_path(path, folder, projects.family(ctx.platform)) for _, path in known):
        known.append((None, folder))            # the list could not be saved: the project exists all the same
    binding = next(b for b in _bindings(known) if core.same_path(b.folder, folder, projects.family(ctx.platform)))
    binding.require(ctx)
    return Selection(binding, False)


# --- reading --------------------------------------------------------------------------------------

def _state_now(entry, ctx):
    try:
        return _engine_state(entry.binding.folder, ctx)
    except OSError as ex:
        raise Stop(f'The project "{entry.name}" could not be examined ({computer_reason(ex)}).', 1) from ex


def _engine_state(folder, ctx):
    """Like ``commands.engine_state``, without creating the files of the locks: looking at a project, perhaps deleted a
    moment ago, must not make its folder again."""
    for name in LOCKS:
        path = folder / name
        try:
            os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            continue
        if is_locked(path):
            return 'running'
    return 'starting' if start_in_progress(folder, ctx) else 'stopped'


def _bindings(known):
    """Bindings of [(name in the list, folder)]. Two projects shown with the same name also get the one of the list."""
    found = [(listed, _real(folder)) for listed, folder in known]
    shown = [_shown_name(folder) for _, folder in found]
    keys = [core.name_key(name) for name in shown]
    return [Binding(f'{name} ({listed or folder.name})' if keys.count(key) > 1 else name,
                    folder, _project_id(folder), _mark(folder), listed)
            for (listed, folder), name, key in zip(found, shown, keys)]


def _shown_name(folder):
    """The name the person gave, on one line and without control characters: it goes into the title of a window."""
    project = _read(folder / 'project.json', {}).get('project')
    for name in (_read(folder / 'state' / 'service.json', {}).get('project_name'),
                 project.get('name') if isinstance(project, dict) else None, folder.name):
        if isinstance(name, str):
            name = ''.join(c for c in ' '.join(name.split()) if c.isprintable()).strip()
            if name:
                return name if len(name) <= NAME_SHOWN else name[:NAME_SHOWN - 3] + '...'
    return 'project'


def _project_id(folder):
    project = _read(Path(folder) / 'project.json', {}).get('project')
    value = project.get('id') if isinstance(project, dict) else None
    return value if isinstance(value, str) and value else None


def _mark(folder):
    try:
        return os.stat(folder).st_ino or None
    except OSError:
        return None


def _differ(now, before):
    return now is not None and before is not None and now != before


def _real(folder):
    folder = Path(folder).expanduser()
    try:
        return folder.resolve()
    except (OSError, RuntimeError):
        return Path(os.path.abspath(folder))


def _registry(ctx):
    """The list of the projects as it is on the disk, or None: the binding does not depend on it."""
    try:
        return core.load_registry(projects.registry_file(ctx), projects.family(ctx.platform))
    except (core.ProjectsError, OSError):
        return None
