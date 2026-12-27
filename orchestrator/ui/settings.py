"""``ork settings`` (V10): the settings of the project that the menu and the project wizard offer, as options.

The menu uses the same function (``change_project``), so a choice there and an option here write the same file.
The automatic updates belong to the whole installation: they stay in ``updates.py``.
"""
import copy
import json
import re

from ..core.config import (SESSION_FILE, STRUCTURE_ERRORS, ConfigError, load_config, room_for, session_record)
from ..core.roles import AUTHOR, EARLIER_AUTHOR
from ..core.util import write_json
from . import sessions, updates
from .commands import Stop, computer_reason, engine_state, find_instance, settings_problem

PROJECT_OPTIONS = ('autonomy', 'authors', 'author', 'reviewer', 'validation')
HOW_TO = ('Change them with: ork settings --autonomy LEVEL --authors N --author ASSISTANT --reviewer ASSISTANT '
          '--validation "COMMAND" (see: ork settings --help)')


def add_options(sp):
    from ..core.plan import AUTONOMY_LEVELS
    from .wizard import SameOption
    sp.add_argument('--autonomy', choices=AUTONOMY_LEVELS, help='how often your permission is asked')
    sp.add_argument('--authors', '--coders', action=SameOption, type=int, metavar='N',
                    help='how many tasks can be written at the same time (--coders is the earlier name)')
    sp.add_argument('--author', '--coder', action=SameOption, metavar='ASSISTANT',
                    help='AI assistant that writes the code (--coder is the earlier name)')
    sp.add_argument('--reviewer', metavar='ASSISTANT',
                    help='AI assistant that checks the code; for both: codex, claude, or a name of your project settings')
    sp.add_argument('--validation', metavar='COMMAND', help='command run on every change, in quotes')
    sp.add_argument('--auto-update', choices=('on', 'off'), help='install the new versions automatically, or not')
    sp.add_argument('--update-channel', choices=('stable', 'preview'),
                    help='which versions: only finished ones, or also previews')
    sp.add_argument('--yes', action='store_true', help='confirm that several automatic checks are replaced by one')


# --- assistants ------------------------------------------------------------------------------------

def program_of(agent):
    """The program behind an assistant: "claude" for C:\\tools\\claude.cmd."""
    command = agent.get('command') if isinstance(agent, dict) else None
    program = re.split(r'[\\/]', str(command[0]))[-1].lower() if isinstance(command, list) and command else ''
    return re.sub(r'\.(exe|cmd|bat)$', '', program)


def _role_key(roles):
    return EARLIER_AUTHOR if EARLIER_AUTHOR in roles and AUTHOR not in roles else AUTHOR


def _fits(agent, role):
    from .wizard import AGENT_COMMANDS
    abilities = agent.get('capabilities', ['code', 'review'])
    if role == 'reviewer':
        return 'review' in abilities
    # The assistant that the wizard makes for the reviews cannot change files.
    return 'code' in abilities and agent.get('command') not in [read for _, read in AGENT_COMMANDS.values()]


def _find_agent(ctx, agents, role, wanted, now, taken):
    """The name in ``agents`` to use for ``role``. An assistant is added when no present one can do that work."""
    from .wizard import AGENT_ORDER, AGENTS, agent_config
    if wanted not in AGENT_ORDER:
        if wanted not in agents:
            names = list(dict.fromkeys([*AGENT_ORDER, *agents]))
            raise Stop(f'There is no AI assistant "{wanted}". Use one of: {", ".join(names)}.')
        if not isinstance(agents[wanted], dict) or not _fits(agents[wanted], role):
            raise Stop(f'The AI assistant "{wanted}" is not set to {"write" if role == AUTHOR else "check"} the work.')
        return wanted
    for name in dict.fromkeys([now, f'{wanted}-{role}', wanted, *agents]):
        if name in agents and name != taken and program_of(agents[name]) == wanted and _fits(agents[name], role):
            return name
    if not ctx.which(wanted):
        raise Stop(f'{AGENTS[wanted]["label"]} was not found on this computer. Install it from '
                   f'{AGENTS[wanted]["install"]}, then sign in once.', 1)
    name, n = f'{wanted}-{role}', 1
    while name in agents:
        n += 1
        name = f'{wanted}-{role}-{n}'
    agents[name] = agent_config(wanted, role, 1, templates=False)
    return name


def change_agents(ctx, raw, author, reviewer):
    """Give the two roles in ``raw`` (project.json) to the assistants asked for. None: as it is now."""
    agents, roles = raw.setdefault('agents', {}), raw.setdefault('roles', {})
    key = _role_key(roles)
    before = {AUTHOR: roles.get(key), 'reviewer': roles.get('reviewer')}
    after = dict(before)
    if author:
        after[AUTHOR] = _find_agent(ctx, agents, AUTHOR, author, before[AUTHOR],
                                    None if reviewer else before['reviewer'])
    if reviewer:
        after['reviewer'] = _find_agent(ctx, agents, 'reviewer', reviewer, before['reviewer'], after[AUTHOR])
    if after[AUTHOR] == after['reviewer']:
        raise Stop('The assistant that writes the code and the one that checks it must be two different ones.')
    for role, kind in ((AUTHOR, 'code'), ('reviewer', 'review')):
        # The instructions of the project for this work go with the role, not with the assistant.
        old, new = agents.get(before[role]), agents.get(after[role])
        if old is not new and isinstance(old, dict) and isinstance(new, dict):
            text = (old.get('instructions') or {}).get(kind)
            if text and not (new.get('instructions') or {}).get(kind):
                new['instructions'] = {**(new.get('instructions') or {}), kind: text}
    roles[key], roles['reviewer'] = after[AUTHOR], after['reviewer']


# --- the change --------------------------------------------------------------------------------------

def _values(data):
    """The settings as the person knows them, from the complete settings of a project."""
    roles = data['roles']
    return {'autonomy': data.get('autonomy'), 'authors': data['workers']['development'], 'author': roles.get(AUTHOR),
            'reviewer': roles.get('reviewer'), 'validation': data['validation']['steps']}


def _problem(ex):
    return Stop(f'The project settings have a problem. {settings_problem(ex)} Check your computer with: ork doctor')


def change_project(ctx, instance, wanted, confirm=None):
    """Write in project.json the settings in ``wanted`` ({'autonomy', 'authors', 'author', 'reviewer',
    'validation' (a list of words)}). Returns {name: [before, after]} of what changed, {} for nothing.

    A setting given here also takes the place of the same option of the session in progress. ``confirm``:
    called with a question before several automatic checks are replaced by one."""
    from .wizard import CHECK_NAME
    path = instance / 'project.json'
    try:
        before = _values(load_config(instance).data)
        source = path.read_bytes()
        raw = json.loads(source.decode('utf-8-sig'))
        new = copy.deepcopy(raw)
        if wanted.get('autonomy'):
            new['autonomy'] = wanted['autonomy']
        if wanted.get('author') or wanted.get('reviewer'):
            change_agents(ctx, new, wanted.get('author'), wanted.get('reviewer'))
        if wanted.get('authors') is not None:
            new['workers'] = {**new.get('workers', {}), 'development': wanted['authors']}
        if wanted.get('authors') is not None or wanted.get('author'):
            count = new.get('workers', {}).get('development', 1)
            new['agents'] = room_for(new, count) if type(count) is int else new['agents']
        if wanted.get('validation'):
            steps = before['validation']
            same = len(steps) == 1 and steps[0].get('command') == wanted['validation']
            if not same:
                if len(steps) > 1 and confirm is not None:
                    confirm(f'This command takes the place of the {len(steps)} automatic checks of the project.')
                new['validation'] = {**new.get('validation', {}),
                                     'steps': [{'name': CHECK_NAME, 'command': list(wanted['validation'])}]}
        after = _values(load_config(instance, json.dumps(new).encode('utf-8')).data)    # it must stay valid
    except (ConfigError, *STRUCTURE_ERRORS) as ex:
        raise _problem(ex) from ex
    changes = {k: [_shown(k, before[k]), _shown(k, after[k])] for k in before if before[k] != after[k]}
    record = session_record(instance)
    options = record.get('options') if isinstance(record.get('options'), dict) else {}
    over = [k for k in ('autonomy', 'authors') if k in options and wanted.get(k) is not None]
    if over:
        # First: the engine reads the session again only when project.json changes.
        write_json(instance / 'state' / SESSION_FILE,
                   {**record, 'options': {k: v for k, v in options.items() if k not in over}})
        for k in over:
            if options[k] != after[k]:
                changes[k] = [options[k], after[k]]
    try:
        if new != raw:
            write_json(path, new)
        elif over:
            with open(path, 'ab') as f:         # the same settings: only to make the engine read them again
                f.write(b'\n')
    except OSError:
        if over:
            write_json(instance / 'state' / SESSION_FILE, record)
        raise
    # Also what stays the same is recorded: the person chose it, so ork --resume must not change it.
    noted = {**{k: _shown(k, after[k]) for k in before if wanted.get(k) is not None}, **changes}
    if noted:
        sessions.note(ctx, instance, 'settings', changes=noted)
    return changes


def _shown(name, value):
    if name == 'validation':
        return [' '.join(map(str, s.get('command') or [s.get('name')])) for s in value if isinstance(s, dict)]
    return value


def tell(ctx, instance, changes):
    from .activity import short_command
    running = engine_state(instance, ctx) != 'stopped'
    for name, (_, value) in changes.items():
        if name == 'autonomy':
            ctx.write(f'Saved: "{value}". It applies to the tasks that have not started yet'
                      + ('; Orkestrator uses it as soon as the steps running now end.' if running
                         else '; Orkestrator uses it when it starts.'), 'OK')
            continue
        text = {'authors': f'authors at the same time: {value}', 'author': f'the code is written by {value}',
                'reviewer': f'the code is checked by {value}'}.get(name)
        if text is None:
            text = 'automatic check: ' + '; '.join(map(short_command, value))
        ctx.write(f'Saved: {text}.' + (' Orkestrator uses it as soon as the steps running now end.' if running else ''),
                  'OK')


def cmd_settings(a, ctx):
    from .menu import Menu, interactive
    from .wizard import split_command
    wanted = {'autonomy': a.autonomy, 'authors': a.authors, 'author': a.author, 'reviewer': a.reviewer}
    wanted = {k: v for k, v in wanted.items() if v is not None}
    updating = a.auto_update is not None or a.update_channel is not None
    if a.authors is not None and not 1 <= a.authors <= sessions.MAX_AUTHORS:
        raise Stop(f'--authors: write a number from 1 to {sessions.MAX_AUTHORS}.')
    if a.validation is not None:
        wanted['validation'] = split_command(a.validation, ctx.platform)
        if not wanted['validation']:
            raise Stop('--validation: write the command to run, for example "python -m pytest". Every quote must be '
                       'closed.')
    if not wanted:
        if updating:
            return updates.cmd_settings(a, ctx)
        return show(a, ctx)
    if updating and updates.read_policy(ctx.engine) is None:
        raise Stop(updates.NOT_INSTALLED + ' Nothing was changed.', 1)
    instance = find_instance(a, ctx)

    def confirm(question):
        if a.yes:
            return
        if not interactive(ctx):
            raise Stop(question + ' Add --yes to confirm. Nothing was changed.', 1)
        ctx.write(question, 'WARN')
        if not Menu(a, ctx).confirm('Go on?'):
            raise Stop('The settings stay as they are.', 1)
    try:
        changes = change_project(ctx, instance, wanted, confirm)
    except EOFError:
        raise Stop('No answer was given. Nothing was changed.', 1) from None
    except OSError as ex:
        raise Stop(f'The settings could not be saved in {instance / "project.json"}: {computer_reason(ex)}.', 1) from ex
    if changes:
        tell(ctx, instance, changes)
    else:
        ctx.write('Nothing was changed: the project already has these settings.')
    return updates.cmd_settings(a, ctx) if updating else 0


def show(a, ctx):
    from .menu import Menu
    try:
        instance = find_instance(a, ctx)
    except Stop:
        if getattr(a, 'instance', None) or ctx.env.get('ORCH_INSTANCE'):
            raise
        return updates.cmd_settings(a, ctx)     # no project yet: only the automatic updates
    Menu(a, ctx).describe_project(instance)
    ctx.write(HOW_TO)
    if updates.read_policy(ctx.engine) is not None:
        return updates.cmd_settings(a, ctx)
    return 0
