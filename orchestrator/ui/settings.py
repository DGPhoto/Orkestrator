"""``ork settings`` (V10): the settings of the project that the menu and the project wizard offer, as options.

The menu uses the same function (``change_project``), so a choice there and an option here write the same file.
The automatic updates belong to the whole installation: they stay in ``updates.py``.
"""
import copy
import json
import re

from ..core.config import (EARLIER_FALLBACK, FALLBACKS, SECOND_MODES, SECOND_OFF, SECOND_ON_DEMAND, SECOND_ON_QUOTA,
                           SECOND_SAMPLED, SESSION_FILE, STRUCTURE_ERRORS, ConfigError, load_config, room_for,
                           session_record)
from ..core.questions import assistant
from ..core.roles import AUTHOR, EARLIER_AUTHOR
from ..core.util import write_json
from . import projects, sessions, updates
from .commands import Stop, computer_reason, engine_state, find_instance, settings_problem

PROJECT_OPTIONS = ('autonomy', 'authors', 'author', 'reviewer', 'validation', 'warn_at', 'stop_at', 'session_limits',
                   'authors_pool', 'reviewers_pool', 'balancing', 'second_review', 'second_reviewer', 'second_percent',
                   'second_on_quota')
SECOND_FIELDS = {'second_review': 'second_mode', 'second_reviewer': 'second_reviewer', 'second_percent': 'second_percent',
                 'second_on_quota': 'second_on_quota'}      # V36: option -> name in the section review
SECOND_TEXT = {'off': 'never', 'always': 'for every task',
               'when_same_llm': 'when the author and the first reviewer use the same AI',
               'sampled': 'for a part of the tasks', 'on_demand': 'only when you ask, with: ork review again TASK'}
POOLS = {AUTHOR: 'authors_pool', 'reviewer': 'reviewers_pool'}     # V35: several assistants for one role
NONE = 'none'       # typed to take a fallback away
OFF, USUAL = 'off', 'default'       # typed for a limit
HOW_TO = ('Change them with: ork settings --autonomy LEVEL --authors N --author ASSISTANT --reviewer ASSISTANT '
          '--validation "COMMAND" (see: ork settings --help)')
LIMITS_HOW_TO = 'Warnings and limit for the quota of the AI assistants: ork settings --warn-at 50,75 --stop-at 90'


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
    add_limit_options(sp)
    sp.add_argument('--agent', metavar='NAME',
                    help='with --warn-at or --stop-at: only for this AI assistant (default: as the whole project again)')
    sp.add_argument('--session-limits', choices=('on', 'off'),
                    help='use the warnings and the limit also for the quota of a few hours, not only for the weekly one')
    add_sharing_options(sp)
    add_second_options(sp)
    sp.add_argument('--auto-update', choices=('on', 'off'), help='install the new versions automatically, or not')
    sp.add_argument('--update-channel', choices=('stable', 'preview'),
                    help='which versions: only finished ones, or also previews')
    sp.add_argument('--yes', action='store_true', help='confirm that several automatic checks are replaced by one')


def add_limit_options(sp):
    """Also for ``ork new-project``."""
    sp.add_argument('--warn-at', metavar='PERCENTS',
                    help='warn when this part of the weekly quota of an AI is used, for example 50,75 (off: never)')
    sp.add_argument('--stop-at', metavar='PERCENT',
                    help='start no new work with an AI that has used this part of its weekly quota, for example 90 '
                         '(off: no limit)')


def add_sharing_options(sp):
    """Also for ``ork new-project`` (V35)."""
    from .wizard import SameOption
    sp.add_argument('--balancing', choices=('on', 'off'),
                    help='on: each new step goes to the assistant with the most weekly quota left for the time until its '
                         'reset, among those of --authors-pool and --reviewers-pool. off: only the first one works')
    sp.add_argument('--authors-pool', f'--{EARLIER_AUTHOR}s-pool', action=SameOption, metavar='A,B',
                    help='AI assistants that can write the code, the first one first (one name: only that one)')
    sp.add_argument('--reviewers-pool', metavar='A,B',
                    help='AI assistants that can check the code; nobody checks a change that it wrote')


def _word(text):
    return text.strip().lower().replace('-', '_')


def add_second_options(sp, programs=None):
    """Also for ``ork new-project`` (V36), where an assistant is one of ``programs``."""
    sp.add_argument('--second-review', type=_word, choices=SECOND_MODES,
                    help='when another AI must approve the work too, before it is merged: off (used without this option); '
                         'always; when_same_llm: if the author and the reviewer use the same AI; sampled: for a part of the '
                         'tasks; on_demand: only with ork review again')
    sp.add_argument('--second-reviewer', metavar='ASSISTANT', choices=programs,
                    help='AI assistant for the second review: not the same AI as the author')
    sp.add_argument('--second-percent', metavar='N', help='with sampled: percentage of the tasks (without it: 25)')
    sp.add_argument('--second-on-quota', choices=SECOND_ON_QUOTA,
                    help='when the second reviewer is at its usage limit: wait for it, or skip its review; a review that is '
                         'skipped is always shown')


def second_typed(a):
    """What was typed about the second review; the rest is left out."""
    wanted = {k: getattr(a, k) for k in SECOND_FIELDS if getattr(a, k, None) is not None}
    if 'second_percent' in wanted:
        wanted['second_percent'] = _percent(wanted['second_percent'], '--second-percent')
    return wanted


def second_text(second):
    """The second review of the settings, for a person."""
    text = SECOND_TEXT[second.mode]
    if second.mode == SECOND_SAMPLED:
        text += f' ({second.percent:g}%)'
    if second.mode != SECOND_OFF:
        text += (f', by {second.agent}' if second.agent else '') + '. At its usage limit: ' + (
            'the work waits for it' if second.on_quota == 'wait' else 'its review is skipped')
    return text


def change_second(ctx, raw, wanted):
    """Write the second review in ``raw`` (project.json). Without a name, an assistant of another AI is found."""
    review, agents, roles = dict(raw.get('review') or {}), raw.setdefault('agents', {}), raw.get('roles') or {}
    review.update({field: wanted[k] for k, field in SECOND_FIELDS.items() if k in wanted and k != 'second_reviewer'})
    mode, typed, now = review.get('second_mode', SECOND_OFF), wanted.get('second_reviewer'), review.get('second_reviewer')
    if typed == NONE:
        review.pop('second_reviewer', None)
        now = typed = None
    author = (_listed(roles.get(_role_key(roles))) or [None])[0]
    taken = [aid for key, value in roles.items() for aid in _listed(value)]

    def ai(aid):
        return assistant(aid, agents.get(aid))['who']
    if typed:
        found = _find_agent(ctx, agents, 'reviewer', typed, now, taken)
        if found in taken:
            raise Stop(f'"{found}" already has another job in this project. Choose another assistant for the second review, or '
                       'add one with: ork agents add')
        if ai(found) == ai(author):
            raise Stop(f'"{found}" uses the same AI as the author, "{author}": its review would not be independent. Choose an '
                       'assistant of another AI.')
        review['second_reviewer'] = found
    elif mode != SECOND_OFF and not now:
        review['second_reviewer'] = _another_ai(ctx, agents, taken, ai, author)
        if review['second_reviewer'] is None:
            review.pop('second_reviewer')
            if mode != SECOND_ON_DEMAND:
                raise Stop('A second review needs an AI assistant of another AI than the author, and none was found on this '
                           'computer. Install one, sign in once, then try again.', 1)
    raw['review'] = review


def check_second(raw):
    """A change of the other jobs must leave the second reviewer free, and of another AI than the author."""
    review, agents, roles = raw.get('review') or {}, raw.get('agents') or {}, raw.get('roles') or {}
    second = review.get('second_reviewer')
    if review.get('second_mode', SECOND_OFF) == SECOND_OFF or second not in agents:
        return
    writers = [*_listed(roles.get(_role_key(roles))), *_listed(roles.get(FALLBACKS[AUTHOR]))]
    same = next((aid for aid in writers if aid in agents and aid != second
                 and assistant(aid, agents[aid])['who'] == assistant(second, agents[second])['who']), None)
    if same or second in [aid for value in roles.values() for aid in _listed(value)]:
        why = f'"{same}" would write the work with the same AI' if same else 'it would have two jobs'
        raise Stop(f'"{second}" gives the second review, and {why}. Choose another one with --second-reviewer, or turn the '
                   'second review off with --second-review off, in the same command.')


def _another_ai(ctx, agents, taken, ai, author):
    """An assistant that can review and is not the AI of the author, added if its program is here. None: there is none."""
    from .wizard import AGENT_ORDER
    for aid, agent in agents.items():
        if aid not in taken and isinstance(agent, dict) and _fits(agent, 'reviewer') and ai(aid) != ai(author) \
                and ctx.which(str((agent.get('command') or [''])[0])):
            return aid
    for cli in AGENT_ORDER:
        if cli != program_of(agents.get(author)) and ctx.which(cli):
            return _find_agent(ctx, agents, 'reviewer', cli, None, taken)
    return None


def names_typed(text, option):
    names = [x for x in re.split(r'[,;\s]+', text) if x]
    if not names:
        raise Stop(f'{option}: write one or more assistants, for example codex,claude.')
    if len(set(names)) != len(names):
        raise Stop(f'{option}: the same assistant is written twice.')
    return names


def pools_typed(a):
    """{role: [names]} from the options; what was not typed is left out."""
    return {role: names_typed(getattr(a, field), '--' + field.replace('_', '-')) for role, field in POOLS.items()
            if getattr(a, field, None) is not None}


# --- usage limits (V15) -----------------------------------------------------------------------------

def _percent(text, option):
    try:
        value = float(text.strip().removesuffix('%'))
    except ValueError:
        value = 0
    if not 1 <= value <= 100:       # also what is not a number (nan)
        raise Stop(f'{option}: "{text.strip()}" is not a percentage from 1 to 100.')
    return int(value) if value == int(value) else value


def limits_typed(warn_at, stop_at, usual=False):
    """{'warn_at': [..], 'stop_at': N or OFF} from what the person typed; what was not typed is left out."""
    out, words = {}, (OFF, USUAL) if usual else (OFF,)
    if warn_at is not None:
        text = warn_at.strip().lower()
        if text in words:
            out['warn_at'] = [] if text == OFF else USUAL
        else:
            parts = [x for x in re.split(r'[,;\s]+', text) if x]
            if not parts:
                raise Stop('--warn-at: write one or more percentages, for example 50,75, or off.')
            out['warn_at'] = sorted({_percent(x, '--warn-at') for x in parts})
    if stop_at is not None:
        text = stop_at.strip().lower()
        out['stop_at'] = text if text in words else _percent(text, '--stop-at')
    return out


def warn_text(marks):
    return ', '.join(f'{m:g}%' for m in marks) or 'none'


def stop_text(limit):
    return 'none' if limit in (None, OFF) else f'{limit:g}%'


def limits_text(marks, limit):
    return ('warnings at ' + warn_text(marks) if marks else 'no warnings') + (
        ', no limit' if limit in (None, OFF) else f', no new work from {stop_text(limit)}')


def _limits_of(settings, aid):
    """How the limits of one assistant are shown, None if they are the ones of the project."""
    own = (settings.agents or {}).get(aid) if settings else None
    return own and limits_text(settings.warn_at([aid]), settings.stop_at(aid))


def change_limits(raw, wanted, agent=None):
    """Write the limits in ``wanted`` in ``raw`` (project.json), for the whole project or for one ``agent``."""
    given = {}
    if 'warn_at' in wanted:
        given['warn_at_percent'] = wanted['warn_at']
    if 'stop_at' in wanted:
        given['stop_at_percent'] = None if wanted['stop_at'] == OFF else wanted['stop_at']
    if agent is not None:
        agents = raw.get('agents') or {}
        if not isinstance(agents.get(agent), dict):
            raise Stop(f'There is no AI assistant "{agent}". Use one of: {", ".join(agents)}.')
        quota = {**(agents[agent].get('quota') or {}), **given}
        quota = {k: v for k, v in quota.items() if v != USUAL}
        agents[agent] = {**{k: v for k, v in agents[agent].items() if k != 'quota'}, **({'quota': quota} if quota else {})}
        return
    section = {**(raw.get('quota') or {}), **given}
    if 'session_limits' in wanted:
        section['include_session'] = wanted['session_limits'] == 'on'
    if section.get('warn_at_percent') == [] and section.get('stop_at_percent') is None:
        # No warning and no limit: as a project that never had them, so nobody asks the AI services for their quota.
        section = {k: v for k, v in section.items() if k == 'balancing'}       # V35: not a limit
    if section:
        raw['quota'] = section
    else:
        raw.pop('quota', None)


def change_balancing(raw, value):
    section = {k: v for k, v in (raw.get('quota') or {}).items() if k != 'balancing'}
    if value == 'on':
        section['balancing'] = value
    if section:
        raw['quota'] = section
    else:
        raw.pop('quota', None)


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


def _find_agent(ctx, agents, role, wanted, now, taken=()):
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
        if name in agents and name not in taken and program_of(agents[name]) == wanted and _fits(agents[name], role):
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


def _listed(value):
    return list(value) if isinstance(value, list) else [value] if value else []


def _shared(ctx, agents, role, first, typed, before, after):
    """All the assistants of a role (V35), ``first`` first. ``typed``: the names asked for, None: those there are."""
    if typed is None:
        other = 'reviewer' if role == AUTHOR else AUTHOR
        new = after[other] if after[other] != before[other][:1] else None
        gone = (first, new) if first in before[role] else (first, new, *before[role][:1])
        return [first, *(aid for aid in before[role] if aid not in gone)]
    names = [first]
    for name in typed[1:]:
        found = _find_agent(ctx, agents, role, name, None, (*names, *after.values()))
        if found in names:
            raise Stop(f'"{found}" is already one of the assistants of the {role}.')
        names.append(found)
    return names


def change_agents(ctx, raw, author, reviewer, fallbacks=None, pools=None):
    """Give the two roles in ``raw`` (project.json) to the assistants asked for. None: as it is now.
    ``fallbacks``: {role: assistant or NONE}, who takes over at the usage limit (V15).
    ``pools``: {role: [assistants]}, who shares the work of a role (V35)."""
    agents, roles = raw.setdefault('agents', {}), raw.setdefault('roles', {})
    key = _role_key(roles)
    present = {AUTHOR: _listed(roles.get(key)), 'reviewer': _listed(roles.get('reviewer'))}
    before = {role: names[0] if names else None for role, names in present.items()}
    after, pools = dict(before), dict(pools or {})
    # The assistant given with --author or --reviewer is the first of its list.
    for role, one in ((AUTHOR, author), ('reviewer', reviewer)):
        if one and role in pools:
            pools[role] = [one, *(name for name in pools[role] if name != one)]
    author = author or (pools[AUTHOR][0] if AUTHOR in pools else None)
    reviewer = reviewer or (pools['reviewer'][0] if 'reviewer' in pools else None)
    if author:
        after[AUTHOR] = _find_agent(ctx, agents, AUTHOR, author, before[AUTHOR],
                                    () if reviewer else (before['reviewer'],))
    if reviewer:
        after['reviewer'] = _find_agent(ctx, agents, 'reviewer', reviewer, before['reviewer'], (after[AUTHOR],))
    if after[AUTHOR] == after['reviewer']:
        raise Stop('The assistant that writes the code and the one that checks it must be two different ones.')
    for role, kind in ((AUTHOR, 'code'), ('reviewer', 'review')):
        # The instructions of the project for this work go with the role, not with the assistant.
        old, new = agents.get(before[role]), agents.get(after[role])
        if old is not new and isinstance(old, dict) and isinstance(new, dict):
            text = (old.get('instructions') or {}).get(kind)
            if text and not (new.get('instructions') or {}).get(kind):
                new['instructions'] = {**(new.get('instructions') or {}), kind: text}
    lists = {role: _shared(ctx, agents, role, after[role], pools.get(role), present, after) for role in present}
    for aid in lists[AUTHOR]:
        if lists['reviewer'] == [aid]:
            raise Stop(f'"{aid}" would write the work and be the only one that checks it. Add another assistant with '
                       '--reviewers-pool, or take it off --authors-pool.')
    for role, names in lists.items():
        roles[key if role == AUTHOR else role] = names if len(names) > 1 else names[0]
    change_fallbacks(ctx, agents, roles, before, after, fallbacks or {})
    sharing = {aid for names in lists.values() for aid in names[1:]}
    for role, field in FALLBACKS.items():
        if roles.get(field) in sharing:
            if (fallbacks or {}).get(role) not in (None, NONE):
                raise Stop(f'"{roles[field]}" already shares the work of a role: it cannot also be the reserve.')
            roles.pop(field)


def change_fallbacks(ctx, agents, roles, before, after, wanted):
    earlier = roles.pop(EARLIER_FALLBACK, None)
    now = {role: roles.get(field) or (earlier if role == AUTHOR else None) for role, field in FALLBACKS.items()}
    kept = {role: aid for role, aid in now.items() if aid and role not in wanted and aid not in after.values()}
    for role, aid in now.items():
        old = before[role]
        # The assistant that had the role becomes the reserve of the one that takes its place.
        if aid and role not in wanted and role not in kept and old not in (None, *after.values(), *kept.values()) \
                and isinstance(agents.get(old), dict) and _fits(agents[old], role):
            kept[role] = old
    for role, typed in wanted.items():
        if typed == NONE:
            continue
        others = {**after, **{f'reserve {r}': a for r, a in kept.items() if r != role}}
        found = _find_agent(ctx, agents, role, typed, now[role], tuple(others.values()))
        if found in others.values():
            raise Stop(f'"{found}" already has another job in this project. The assistant that takes over for the '
                       f'{role} must be a different one from the author, the reviewer and the other reserve.')
        kept[role] = found
    for role, field in FALLBACKS.items():
        roles.pop(field, None)
        if role in kept:
            roles[field] = kept[role]


# --- the change --------------------------------------------------------------------------------------

def _values(cfg):
    """The settings as the person knows them, from the complete settings of a project."""
    data, settings = cfg.data, cfg.quota_settings()
    roles, own = data['roles'], {aid: _limits_of(settings, aid) for aid in cfg.agents}
    return {'autonomy': data.get('autonomy'), 'authors': data['workers']['development'], 'author': roles.get(AUTHOR),
            'reviewer': roles.get('reviewer'), 'validation': data['validation']['steps'],
            **{field: roles.get(field) or NONE for field in FALLBACKS.values()},
            'warn_at': warn_text(settings.warn_at_percent if settings else ()),
            'stop_at': stop_text(settings.stop_at_percent if settings else None),
            'session_limits': 'on' if settings and 'session' in settings.windows else 'off',
            **{field: ', '.join(cfg.pools[role]) if len(cfg.pools[role]) > 1 else NONE for role, field in POOLS.items()},
            'balancing': (data.get('quota') or {}).get('balancing', 'off'),
            'second_review': cfg.second_review.mode, 'second_reviewer': cfg.second_review.agent or NONE,
            'second_percent': cfg.second_review.percent, 'second_on_quota': cfg.second_review.on_quota,
            **{f'limits of {aid}': text for aid, text in own.items() if text}}


def _problem(ex):
    return Stop(f'The project settings have a problem. {settings_problem(ex)} Check your computer with: ork doctor')


def change_project(ctx, instance, wanted, confirm=None):
    """Write in project.json the settings in ``wanted`` ({'autonomy', 'authors', 'author', 'reviewer',
    'validation' (a list of words), 'author_fallback', 'reviewer_fallback', and 'warn_at', 'stop_at',
    'session_limits' for the assistant 'agent' or for all, and 'authors_pool', 'reviewers_pool' (lists of names),
    'balancing' (V35), and 'second_review', 'second_reviewer', 'second_percent', 'second_on_quota' (V36)}). Returns {name: [before, after]} of what changed, {} for
    nothing.

    A setting given here also takes the place of the same option of the session in progress. ``confirm``:
    called with a question before several automatic checks are replaced by one."""
    from .wizard import CHECK_NAME
    path = instance / 'project.json'
    try:
        before = _values(load_config(instance))
        source = path.read_bytes()
        raw = json.loads(source.decode('utf-8-sig'))
        new = copy.deepcopy(raw)
        if wanted.get('autonomy'):
            new['autonomy'] = wanted['autonomy']
        fallbacks = {role: wanted[field] for role, field in FALLBACKS.items() if wanted.get(field)}
        pools = {role: wanted[field] for role, field in POOLS.items() if wanted.get(field)}
        if wanted.get('author') or wanted.get('reviewer') or fallbacks or pools:
            change_agents(ctx, new, wanted.get('author'), wanted.get('reviewer'), fallbacks, pools)
        if any(k in wanted for k in ('warn_at', 'stop_at', 'session_limits')):
            change_limits(new, wanted, wanted.get('agent'))
        if wanted.get('balancing'):
            change_balancing(new, wanted['balancing'])
        if any(k in wanted for k in SECOND_FIELDS):
            change_second(ctx, new, wanted)
        check_second(new)
        if wanted.get('authors') is not None:
            new['workers'] = {**new.get('workers', {}), 'development': wanted['authors']}
        if wanted.get('authors') is not None or wanted.get('author') or wanted.get('authors_pool'):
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
        after = _values(load_config(instance, json.dumps(new).encode('utf-8')))    # it must stay valid
    except (ConfigError, *STRUCTURE_ERRORS) as ex:
        raise _problem(ex) from ex
    names = dict.fromkeys([*before, *after])
    changes = {k: [_shown(k, before.get(k, USUAL)), _shown(k, after.get(k, USUAL))] for k in names
               if before.get(k) != after.get(k)}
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
    noted = {**{k: _shown(k, after[k]) for k in before
                if wanted.get(k) is not None and not (wanted.get('agent') and k in ('warn_at', 'stop_at'))}, **changes}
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
                'reviewer': f'the code is checked by {value}',
                'author_fallback': _reserve_text('author', value), 'reviewer_fallback': _reserve_text('reviewer', value),
                'warn_at': f'warnings when this part of the quota is used: {value}',
                'stop_at': f'limit on the quota used: {value}' + (
                    '' if value == 'none' else '. Beyond it no new work starts with that assistant'),
                'authors_pool': _pool_text('writes the work', value),
                'reviewers_pool': _pool_text('checks the work', value),
                'balancing': 'each new step goes to the assistant with the most weekly quota to spare' if value == 'on'
                else 'the work is not shared according to the quota: the first assistant of each role does it',
                'second_review': f'a second review by another AI: {SECOND_TEXT.get(str(value), value)}',
                'second_reviewer': 'no assistant is chosen for the second review' if value == NONE
                else f'the second review is done by {value}',
                'second_percent': f'part of the tasks with a second review: {value}%',
                'second_on_quota': 'when the second reviewer is at its usage limit, ' + (
                    'the work waits for it' if value == 'wait' else 'its review is skipped, and this is always shown'),
                'session_limits': 'the limits are used ' + ('also for the quota of a few hours' if value == 'on'
                                                             else 'only for the weekly quota'),
                }.get(name) or (name.startswith('limits of ') and f'{name}: {value}') or None
        if text is None:
            text = 'automatic check: ' + '; '.join(map(short_command, value))
        ctx.write(f'Saved: {text}.' + (' Orkestrator uses it as soon as the steps running now end.' if running else ''),
                  'OK')
    if any(name in changes for name in ('author', 'reviewer', *FALLBACKS.values(), *POOLS.values(), 'balancing')):
        from .agents import doubts
        for text in doubts(load_config(instance)):
            ctx.write(text, 'WARN')


def _pool_text(what, value):
    return f'only one assistant {what}' if value == NONE else f'assistants that can do this job ({what}): {value}'


def _reserve_text(role, value):
    return (f'nobody takes over for the {role} at the usage limit' if value == NONE
            else f'{value} takes over for the {role} at the usage limit')


def cmd_settings(a, ctx):
    from .menu import Menu, interactive
    from .wizard import split_command
    wanted = {'autonomy': a.autonomy, 'authors': a.authors, 'author': a.author, 'reviewer': a.reviewer}
    wanted = {k: v for k, v in wanted.items() if v is not None}
    wanted.update(limits_typed(a.warn_at, a.stop_at, usual=a.agent is not None))
    if a.agent is not None:
        if 'warn_at' not in wanted and 'stop_at' not in wanted:
            raise Stop('--agent goes with --warn-at or --stop-at, for example: ork settings --agent claude --stop-at 80')
        if a.session_limits is not None:
            raise Stop('--session-limits is for the whole project: give it without --agent.')
        wanted['agent'] = a.agent
    if a.session_limits is not None:
        wanted['session_limits'] = a.session_limits
    if a.balancing is not None:
        wanted['balancing'] = a.balancing
    wanted.update(second_typed(a))
    wanted.update({POOLS[role]: names for role, names in pools_typed(a).items()})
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
        if projects.explicit(a, ctx):
            raise
        return updates.cmd_settings(a, ctx)     # no project yet: only the automatic updates
    Menu(a, ctx).describe_project(instance)
    ctx.write(HOW_TO)
    ctx.write(LIMITS_HOW_TO)
    if updates.read_policy(ctx.engine) is not None:
        return updates.cmd_settings(a, ctx)
    return 0
