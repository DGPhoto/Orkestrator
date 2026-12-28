"""``ork agents`` (V15): who writes, who checks, who takes over at a usage limit, and how much of the quota is used.

The changes go through ``settings.change_project``, as those of ``ork settings``: the menu, this command and that one
write the same file, and Orkestrator uses it as soon as the steps running now end (V12).
"""
import copy
import json
import re

from ..adapters.provider_limits import quota_pool
from ..core import quota_policy
from ..core.config import (FALLBACKS, SECOND_MODES, SECOND_OFF, SECOND_ON_DEMAND, SECOND_ON_QUOTA, SECOND_SAMPLED,
                           STRUCTURE_ERRORS, ConfigError, load_config)
from ..core.quota_watch import pool_labels, shares_service, state_lines
from ..core.roles import AUTHOR
from ..core.util import write_json
from . import sessions
from .commands import Stop, _available, _read, computer_reason, find_instance, project_name, settings_problem

ACTIONS = ('list', 'set', 'add')
REVIEWER = 'reviewer'
JOBS = {AUTHOR: 'writes the work', REVIEWER: 'checks the work',
        'author_fallback': 'takes over for the author at the usage limit',
        'reviewer_fallback': 'takes over for the reviewer at the usage limit'}
ABILITY = {AUTHOR: 'it can change files, only in the working copy of a task',
           REVIEWER: 'it can only read files, never change them'}
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}')
TYPE_SET = 'Change them with: ork agents set --author ASSISTANT --reviewer ASSISTANT (see: ork agents --help)'


def add_options(sp):
    from .wizard import AGENT_ORDER, SameOption
    sp.add_argument('action', nargs='?', choices=ACTIONS, default='list',
                    help='list: show the assistants (also without a word); set: change who does what, with the options '
                         'below; add: add an assistant')
    sp.add_argument('program', nargs='?', choices=AGENT_ORDER,
                    help='add: program of the new assistant (without it: you choose among those on this computer)')
    sp.add_argument('--author', '--coder', action=SameOption, metavar='ASSISTANT',
                    help='AI assistant that writes the code (--coder is the earlier name)')
    sp.add_argument('--reviewer', metavar='ASSISTANT',
                    help='set: who checks the work; for both: codex, claude, or a name shown by ork agents')
    sp.add_argument('--author-fallback', metavar='ASSISTANT',
                    help='set: who takes over for the author at the usage limit (none: nobody)')
    sp.add_argument('--reviewer-fallback', metavar='ASSISTANT',
                    help='set: who takes over for the reviewer at the usage limit (none: nobody)')
    sp.add_argument('--role', choices=(AUTHOR, REVIEWER),
                    help='add: author, it can change files; reviewer, it can only read them')
    sp.add_argument('--name', help='add: name of the new assistant (without it: program and role)')


def _load(instance):
    try:
        return load_config(instance)
    except (ConfigError, *STRUCTURE_ERRORS) as ex:
        raise Stop(f'The project settings have a problem. {settings_problem(ex)} Check your computer with: ork doctor') from ex


# --- what the settings say ------------------------------------------------------------------------

def jobs(cfg):
    """{assistant: [what it does]}, the ones with a role first."""
    out = {}
    for key, text in JOBS.items():
        aid = cfg.data['roles'].get(key)
        if aid in cfg.agents:
            out.setdefault(aid, []).append(text)
    for role, pool in cfg.pools.items():        # V35
        for aid in pool[1:]:
            out.setdefault(aid, []).append(JOBS[role] + ('' if cfg.balancing else ' only while the balancing is on'))
    second = cfg.second_review
    if second.mode != SECOND_OFF and second.agent in cfg.agents:        # V36
        out.setdefault(second.agent, []).append('checks the work a second time')
    return {**out, **{aid: [] for aid in cfg.agents if aid not in out}}


def doubts(cfg):
    """Warnings about the choice of the assistants: allowed, but worth knowing."""
    roles, settings, out = cfg.data['roles'], cfg.quota_settings(), []
    author, reviewer = roles.get(AUTHOR), roles.get(REVIEWER)
    same = shares_service(cfg.agents, author, reviewer)
    if same:
        out.append(f'The author and the reviewer both use {same}: the review is less independent, because the same AI '
                   'can miss its own mistakes. They also share one quota.')
    for role, other in ((AUTHOR, reviewer), (REVIEWER, author)):
        reserve = roles.get(FALLBACKS[role])
        if not reserve:
            continue
        if settings is None or settings.stop_at(roles.get(role)) is None:
            out.append(f'"{reserve}" takes over for the {role} only at a limit, and none is set. Set it with: '
                       'ork settings --stop-at 90')
        own = shares_service(cfg.agents, reserve, roles.get(role))
        if own and _pool(cfg, reserve) == _pool(cfg, roles[role]):
            out.append(f'"{reserve}" uses the same {own} quota as the {role}: at the usage limit it cannot take over.')
        elif shares_service(cfg.agents, reserve, other) and not same:
            out.append(f'While "{reserve}" takes over for the {role}, the author and the reviewer both use '
                       f'{shares_service(cfg.agents, reserve, other)}: the review is less independent.')
    return out + _sharing_doubts(cfg)


def _sharing_doubts(cfg):
    """V35: what makes sharing the work useless or the reviews less independent."""
    out, pools = [], cfg.pools
    wanted = (cfg.data.get('quota') or {}).get('balancing') == 'on'
    if wanted and not cfg.balancing:
        out.append('The balancing changes nothing yet: every role has only one assistant. Add one with: '
                   'ork settings --authors-pool A,B')
    if not wanted and any(len(pool) > 1 for pool in pools.values()):
        out.append('Only the first assistant of each role works. To share the work: ork settings --balancing on')
    if not cfg.balancing:
        return out
    for pool in pools.values():
        for n, aid in enumerate(pool):
            twin = next((other for other in pool[:n] if _pool(cfg, other) == _pool(cfg, aid)), None)
            if twin:
                out.append(f'"{twin}" and "{aid}" use the same quota: sharing the work between them saves nothing.')
    heads = (pools[AUTHOR][0], pools[REVIEWER][0])
    pair = next(((a, r) for a in pools[AUTHOR] for r in pools[REVIEWER]
                 if (a, r) != heads and shares_service(cfg.agents, a, r)), None)
    if pair:
        out.append(f'When "{pair[0]}" writes and "{pair[1]}" checks, both use {shares_service(cfg.agents, *pair)}: that '
                   'review is less independent.')
    return out


def _pool(cfg, aid):
    return quota_pool(aid, cfg.agents[aid], cfg.data['env'])


def settings_lines(cfg):
    """The usage limits and the reserves in a few lines (``ork settings`` and the menu). Nothing without them."""
    from .settings import _limits_of, limits_text
    settings, roles = cfg.quota_settings(), cfg.data['roles']
    lines = [f'Takes over for the {role} at the usage limit: {roles[field]}' for role, field in FALLBACKS.items()
             if roles.get(field)]
    lines += sharing_lines(cfg) + second_lines(cfg)
    if settings is None:
        return lines
    if cfg.data.get('quota') is not None:
        what = 'the weekly quota and of the quota of a few hours' if 'session' in settings.windows else 'the weekly quota'
        lines.append(f'Limits on the AI assistants, as part of {what}: '
                     + limits_text(settings.warn_at_percent, settings.stop_at_percent))
    return lines + [f'Limits of {aid}: {_limits_of(settings, aid)}' for aid in settings.agents or {}]


def sharing_lines(cfg):
    """V35. Nothing with one assistant for each role."""
    pools = [f'{JOBS[role]}: {", ".join(pool)}' for role, pool in cfg.pools.items() if len(pool) > 1]
    if not pools:
        return []
    return [f'Several assistants for one job ({"; ".join(pools)}). Balancing by quota: '
            + ('on' if cfg.balancing else 'off, only the first one works')]


def second_lines(cfg):
    """V36. Nothing while there is no second review."""
    from .settings import second_text
    return [] if cfg.second_review.mode == SECOND_OFF else [f'Second review: {second_text(cfg.second_review)}']


# --- the list -------------------------------------------------------------------------------------

def _quota_text(windows, now, tz):
    parts = [f"{'week' if w == 'week' else 'session'} {windows[w][0]:g}% used, resets "
             f"{quota_policy.format_reset(windows[w][1], now, tz)}" for w in ('week', 'session') if w in windows]
    return '; '.join(parts) or 'not known now'


def readings(ctx, instance, cfg):
    """{pool: {window: (used, resets_at)}}: asked now, once for each subscription; else what the engine saw last."""
    now, usage, asked = ctx.now(), {}, set()
    for aid, agent in cfg.agents.items():
        pool = _pool(cfg, aid)
        usage.setdefault(pool, {})
        # Without its program there is nobody to ask.
        if not usage[pool] and pool not in asked and _available(ctx, str((agent.get('command') or [''])[0])):
            asked.add(pool)
            usage[pool] = ctx.read_limits(aid, agent, cfg.data['env'], now)
    fresh = quota_policy.normalize_usage(usage, now)
    saved = _read(instance / 'state' / 'service.json', {}).get('quota')
    pools = saved.get('pools') if isinstance(saved, dict) else None
    known = quota_policy.normalize_usage({p: v.get('windows') for p, v in pools.items() if isinstance(v, dict)}
                                         if isinstance(pools, dict) else {}, now)
    return {pool: {**known.get(pool, {}), **fresh.get(pool, {})} for pool in usage}


def show(ctx, instance, cfg):
    from .menu import assistant_name
    from .settings import limits_text, program_of
    from .wizard import AGENTS, detect_agents
    ctx.write(f'AI assistants of the project {project_name(instance)}:')
    found, usage, settings, now = detect_agents(ctx), readings(ctx, instance, cfg), cfg.quota_settings(), ctx.now()
    for aid, what in jobs(cfg).items():
        agent, program = cfg.agents[aid], program_of(cfg.agents[aid])
        ctx.write(f"  {aid}: {', '.join(what) or 'no job now'}")
        info = found.get(program)
        level = None
        if program in AGENTS:
            text = assistant_name(cfg, aid).partition(', named')[0]
            if info is None:
                text, level = f'{text}, not found on this computer', 'WARN'
            elif not info['works']:
                text, level = f'{text}, installed but it does not answer', 'WARN'
            elif info['signed_in'] is False:
                text, level = f"{text}, not signed in (sign in with: {AGENTS[program]['login']})", 'WARN'
            else:
                text += ', installed' + (', signed in' if info['signed_in'] else
                                         f" (its sign-in cannot be checked from here: {AGENTS[program]['login']})")
        else:
            command = str((agent.get('command') or [''])[0])
            here = _available(ctx, command)
            text, level = f"{program or 'unknown program'}, {'installed' if here else 'not found on this computer'}", \
                None if here else 'WARN'
        ctx.write(f'      Program: {text}', level)
        ctx.write(f'      Quota: {_quota_text(usage[_pool(cfg, aid)], now, ctx.tz)}')
        if settings is not None:
            ctx.write(f'      Limits: {limits_text(settings.warn_at([aid]), settings.stop_at(aid))}')
    saved = _read(instance / 'state' / 'service.json', {})
    for label, text, level in state_lines(saved.get('quota') or {}, now, ctx.tz):
        ctx.write(f'{label}: {text}.', level)
    for line in [*second_lines(cfg), *sharing_lines(cfg), *(quota_policy.balance_lines(saved.get('balancing')) if cfg.balancing else ())]:
        ctx.write(line)
    for text in doubts(cfg):
        ctx.write(text, 'WARN')
    return 0


# --- changes -------------------------------------------------------------------------------------

def change(ctx, instance, wanted):
    from . import settings
    try:
        changes = settings.change_project(ctx, instance, wanted)
    except OSError as ex:
        raise Stop(f'The settings could not be saved in {instance / "project.json"}: {computer_reason(ex)}.', 1) from ex
    if changes:
        settings.tell(ctx, instance, changes)
    else:
        ctx.write('Nothing was changed: the project already has these settings.')
    return 0


def add_agent(ctx, instance, cli, role, name=None):
    """Write a new assistant in project.json, with the safe commands of the project wizard. Returns its name."""
    from .wizard import AGENTS, agent_config
    if not ctx.which(cli):
        raise Stop(f'{AGENTS[cli]["label"]} was not found on this computer. Install it from {AGENTS[cli]["install"]}, '
                   'then sign in once.', 1)
    path = instance / 'project.json'
    try:
        raw = json.loads(path.read_bytes().decode('utf-8-sig'))
        new = copy.deepcopy(raw)
        agents = new.setdefault('agents', {})
        if name is None:
            name, n = f'{cli}-{role}', 1
            while name in agents:
                n += 1
                name = f'{cli}-{role}-{n}'
        if not NAME.fullmatch(name):
            raise Stop('--name: use letters, digits, dots, - and _, without spaces, for example: claude-2')
        if name in agents:
            raise Stop(f'There is already an assistant named "{name}". Choose another name with --name.')
        agents[name] = agent_config(cli, role, 1, templates=False)
        load_config(instance, json.dumps(new).encode('utf-8'))      # it must stay valid
        write_json(path, new)
    except (ConfigError, *STRUCTURE_ERRORS) as ex:
        raise Stop(f'The project settings have a problem. {settings_problem(ex)} Check your computer with: ork doctor') from ex
    except OSError as ex:
        raise Stop(f'The settings could not be saved in {path}: {computer_reason(ex)}.', 1) from ex
    sessions.note(ctx, instance, 'settings', changes={'assistant added': name})
    ctx.write(f'Saved: the assistant "{name}" was added ({AGENTS[cli]["label"]}): {ABILITY[role]}. It has no job yet.', 'OK')
    return name


def guided_add(ctx, instance, io, cli=None, role=None, name=None):
    """``io``: the menu, to ask what is missing; None when nobody is typing."""
    from .wizard import AGENTS, detect_agents
    found = detect_agents(ctx)
    if cli is None:
        if not found:
            raise Stop('No AI program was found on this computer. Install one of: '
                       + '; '.join(f'{a["label"]}, {a["install"]}' for a in AGENTS.values()) + '.', 1)
        if len(found) > 1 and io is None:
            raise Stop(f'Write which program: ork agents add {" or ".join(found)}')
        cli = next(iter(found)) if len(found) == 1 else io.ask_choice(
            'Which program?', [(c, AGENTS[c]['label']) for c in found], next(iter(found)))
    if role is None:
        role = AUTHOR if io is None else io.ask_choice(
            'What must it be able to do?', [(AUTHOR, f'Write: {ABILITY[AUTHOR]}'), (REVIEWER, f'Check: {ABILITY[REVIEWER]}')],
            AUTHOR)
    info = found.get(cli)
    if info and info['signed_in'] is False:
        ctx.write(f"{AGENTS[cli]['label']} is not signed in. Sign in with: {AGENTS[cli]['login']}", 'WARN')
    name = add_agent(ctx, instance, cli, role, name)
    ctx.write(f'Give it a job with: ork agents set --{role} {name}, or --{role}-fallback {name} (it takes over at the usage '
              'limit)')
    return 0


def cmd_agents(a, ctx):
    from .menu import Menu, interactive
    from .settings import NONE
    given = {k: getattr(a, k) for k in JOBS if getattr(a, k) is not None}
    if given and a.action != 'set':
        raise Stop('To change who does what, type: ork agents set, followed by the options.')
    if a.action != 'add' and (a.program or a.role or a.name):
        raise Stop('A program, --role and --name go with: ork agents add')
    if a.action == 'set' and not given:
        raise Stop('Write who does what, for example: ork agents set --author claude --reviewer codex')
    if NONE in (given.get(AUTHOR), given.get(REVIEWER)):
        raise Stop('The project always needs an author and a reviewer. Write the name of an assistant.')
    instance = find_instance(a, ctx)
    if a.action == 'set':
        return change(ctx, instance, given)
    if a.action == 'add':
        return guided_add(ctx, instance, Menu(a, ctx) if interactive(ctx) else None, a.program, a.role, a.name)
    show(ctx, instance, _load(instance))
    ctx.write(TYPE_SET)
    return 0


# --- the menu ------------------------------------------------------------------------------------

def menu(io, instance):
    show(io.ctx, instance, _load(instance))
    choice = io.ask_choice('What do you want to change?', [
        ('', 'Nothing, go back'), (AUTHOR, 'Who writes the work'), (REVIEWER, 'Who checks the work'),
        ('author_fallback', 'Who takes over for the author at the usage limit'),
        ('reviewer_fallback', 'Who takes over for the reviewer at the usage limit'),
        ('limits', 'The warnings and the limit on the quota'), ('add', 'Add an assistant'),
        ('sharing', 'Several assistants for one job, according to their quota'),
        ('second', 'A second review by another AI')], '')
    if not choice:
        return 0
    if choice == 'add':
        return guided_add(io.ctx, instance, io)
    if choice == 'limits':
        return _menu_limits(io, instance)
    if choice == 'sharing':
        return _menu_sharing(io, instance)
    if choice == 'second':
        return _menu_second(io, instance)
    return _menu_role(io, instance, choice)


def _menu_role(io, instance, key):
    from .menu import assistant_name
    from .settings import NONE, _fits, program_of
    from .wizard import AGENT_ORDER, AGENTS
    cfg = _load(instance)
    roles, role = cfg.data['roles'], AUTHOR if key.startswith(AUTHOR) else REVIEWER
    now, reserve = roles.get(key), key in FALLBACKS.values()
    choices = [(aid, f'{aid} - {assistant_name(cfg, aid)}' if program_of(cfg.agents[aid]) in AGENTS else aid)
               for aid in cfg.agents if _fits(cfg.agents[aid], role)
               and not (reserve and aid in (roles.get(AUTHOR), roles.get(REVIEWER)))]
    present = {program_of(cfg.agents[aid]) for aid, _ in choices}
    choices += [(cli, f"{AGENTS[cli]['label']} (a new assistant)") for cli in AGENT_ORDER
                if cli not in present and cli not in dict(choices) and io.ctx.which(cli)
                # The same program as the one it replaces would be at the same limit.
                and not (reserve and cli == program_of(cfg.agents[roles[role]]))]
    if reserve:
        choices.append((NONE, 'Nobody: wait, or ask me'))
        now = now or NONE
    wanted = io.ask_choice(f'Which assistant {JOBS[key]}?', choices, now)
    if wanted == now:
        io.say('Nothing was changed.')
        return 0
    values = {key: wanted}
    other = REVIEWER if role == AUTHOR else AUTHOR
    if not reserve and wanted == roles.get(other):      # the two change place
        values[other] = now
        io.say(f'"{wanted}" is the {other} now: the two assistants change place.')
    if not io.confirm('Save this change?'):
        return 0
    return change(io.ctx, instance, values)


def _menu_sharing(io, instance):
    """V35. The question about the balancing comes only when a role has two assistants."""
    from .settings import POOLS, names_typed
    cfg = _load(instance)
    choices = [(role, f'Who {JOBS[role]}: {", ".join(cfg.pools[role])}') for role in POOLS]
    if any(len(pool) > 1 for pool in cfg.pools.values()):
        choices.append(('balancing', 'Turn the balancing ' + ('off' if cfg.balancing else 'on')))
    choice = io.ask_choice('What do you want to change?', [('', 'Nothing, go back'), *choices], '')
    if not choice:
        return 0
    if choice == 'balancing':
        return change(io.ctx, instance, {'balancing': 'off' if cfg.balancing else 'on'})
    while True:
        text = io.read('Type the assistants for this job with a comma between them, the first one first, for example '
                       'codex,claude (Enter: as now): ')
        if not text:
            io.say('Nothing was changed.')
            return 0
        try:
            wanted = {POOLS[choice]: names_typed(text, 'names')}
            break
        except Stop as ex:
            io.say(str(ex).partition(': ')[2], 'ERROR')
    if len(wanted[POOLS[choice]]) > 1 and not cfg.balancing:
        on = io.ask_choice('How must they work?', [('off', 'Only the first one works, the others are ready'),
                                                   ('on', 'Each new step goes to the one with the most weekly quota to '
                                                          'spare')], 'off')
        if on == 'on':
            wanted['balancing'] = on
    if not io.confirm('Save this change?'):
        return 0
    return change(io.ctx, instance, wanted)


def _menu_second(io, instance):
    """V36. After "never" there is nothing else to ask."""
    from .settings import SECOND_TEXT, _fits, _percent, program_of
    from .wizard import AGENT_ORDER, AGENTS
    cfg = _load(instance)
    now, author = cfg.second_review, cfg.role_agent(AUTHOR)
    mode = io.ask_choice('When must another AI approve the work too, before it is merged?',
                         [(m, SECOND_TEXT[m][:1].upper() + SECOND_TEXT[m][1:]) for m in SECOND_MODES], now.mode)
    if mode == SECOND_OFF:
        return change(io.ctx, instance, {'second_review': mode})
    busy = {*cfg.data['roles'].values(), *(aid for pool in cfg.pools.values() for aid in pool)}
    choices = [(aid, aid) for aid, agent in cfg.agents.items()
               if aid not in busy and _fits(agent, REVIEWER) and cfg.provider(aid) != cfg.provider(author)]
    present = {program_of(cfg.agents[aid]) for aid, _ in choices}
    choices += [(cli, f"{AGENTS[cli]['label']} (a new assistant)") for cli in AGENT_ORDER
                if cli not in present and cli != program_of(cfg.agents[author]) and io.ctx.which(cli)]
    wanted = {'second_review': mode}
    if choices:
        ids = [aid for aid, _ in choices]
        wanted['second_reviewer'] = io.ask_choice('Which assistant does the second review?', choices,
                                                  now.agent if now.agent in ids else ids[0])
    elif mode != SECOND_ON_DEMAND:
        raise Stop('A second review needs an AI assistant of another AI than the author, and none was found on this computer. '
                   'Install one, sign in once, then try again.', 1)
    while mode == SECOND_SAMPLED:
        text = io.read(f'Percentage of the tasks, from 1 to 100 (Enter: {now.percent:g}): ')
        try:
            wanted['second_percent'] = _percent(text, 'percentage') if text else now.percent
            break
        except Stop as ex:
            io.say(str(ex).partition(': ')[2], 'ERROR')
    wanted['second_on_quota'] = io.ask_choice('And when that assistant is at its usage limit?', list(zip(SECOND_ON_QUOTA, (
        'Wait until it can work again', 'Skip its review: the first one decides alone, and you see it in the status'))),
        now.on_quota)
    if not io.confirm('Save this change?'):
        return 0
    return change(io.ctx, instance, wanted)


def _menu_limits(io, instance):
    from .settings import limits_typed, stop_text, warn_text
    settings = _load(instance).quota_settings()
    io.say(f'Warnings now: {warn_text(settings.warn_at_percent if settings else ())}. '
           f'Limit now: {stop_text(settings.stop_at_percent if settings else None)}.')

    def ask(prompt, field):
        while True:
            text = io.read(prompt)
            if not text:
                return {}
            try:
                return limits_typed(**{'warn_at': None, 'stop_at': None, field: text})
            except Stop as ex:
                io.say(str(ex).partition(': ')[2], 'ERROR')
    wanted = {**ask('Warn when this part of the weekly quota is used, for example 50,75 (off: never; Enter: as now): ',
                    'warn_at'),
              **ask('Start no new work from this part, for example 90 (off: no limit; Enter: as now): ', 'stop_at')}
    if not wanted:
        io.say('Nothing was changed.')
        return 0
    return change(io.ctx, instance, wanted)
