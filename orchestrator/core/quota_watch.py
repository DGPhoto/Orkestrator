"""V15: the usage limits of the AI subscriptions, connected to the engine.

``quota_policy`` decides; this module gives it the readings, the settings and the clock, and carries out what it says:
warnings in the log, the fallback of a role, a question to the person, the wait until the quota resets. Nothing here
stops a step that is running: a decision counts for the steps that start after it.

Without limits in project.json (no section ``quota`` and none in an agent) nothing is read, written or decided.

What is in force is in ``state/service.json`` under ``quota``, for the commands too::

    {'pools': {pool: {'label', 'agents', 'warn_at', 'stop_at', 'windows': {'week': {'used_percent', 'resets_at'}}}},
     'roles': {'author': {'action': 'switch' | 'hold' | 'wait', 'agent', 'use_agent', 'pool', 'until', 'message'}},
     'told': [...], 'problem': None | 'unreadable' | 'not_saved'}
"""
import dataclasses

from ..adapters.provider_limits import quota_pool
from . import quota_policy as qp
from .plan import AUTONOMY_LEVELS
from .questions import OPEN, QUOTA_RAISE, QUOTA_SWITCH, QUOTA_WAIT, assistant
from .roles import ROLE_NAMES
from .services import AVAILABLE, DISABLED, REQUIRES_HUMAN
from .state import DONE

STATE_FILE = 'quota-policy.json'
CHECK_SECONDS = 300         # between two readings while nothing happens; also read after every step of an AI
RETRY_SECONDS = 60          # after a state file that could not be read or written
ACTIONS = {qp.CHOICE_SWITCH: QUOTA_SWITCH, qp.CHOICE_WAIT: QUOTA_WAIT, qp.CHOICE_RAISE: QUOTA_RAISE}
CHOICES = {action: choice for choice, action in ACTIONS.items()}
PROBLEMS = {
    'unreadable': 'The saved record of the AI usage limits cannot be read, so your earlier answers about them are not '
                  'known. What was decided before stays in force; Orkestrator tries again every minute.',
    'not_saved': 'The record of the AI usage limits cannot be saved (disk full, or a folder that cannot be written). '
                 'The limits are still respected; Orkestrator tries again every minute.',
}


def pool_labels(agents, cfgs):
    """{pool: name for the person}. ``agents``: {agent: pool}. Two accounts of one service also show the agent."""
    names = {}
    for aid, pool in agents.items():
        names.setdefault(pool, (assistant(aid, cfgs.get(aid))['who'], aid))
    shown = [who for who, _ in names.values()]
    return {pool: f'{who} ({aid})' if shown.count(who) > 1 else who for pool, (who, aid) in names.items()}


def shares_service(cfgs, a, b):
    """The service that two agents both use, or None: a review by the same AI is less independent."""
    pools = {aid: quota_pool(aid, cfgs[aid]) for aid in (a, b) if aid in cfgs}
    if len(pools) < 2 or a == b or pools[a].split(':')[0] != pools[b].split(':')[0] or cfgs[a].get('adapter') in (
            None, 'command'):
        return None
    return assistant(a, cfgs[a])['who']


def state_lines(record, now, tz=None):
    """[(service, sentence without the service, level)] for the commands, from what the engine saved. A damaged record
    shows nothing."""
    out, limited = [], set()
    try:
        pools = record.get('pools') or {}
        for role, r in (record.get('roles') or {}).items():
            if r['until'] <= now:
                continue
            limited.add(r['pool'])
            when = qp.format_reset(r['until'], now, tz)
            text = (f'the {role} is now "{r["use_agent"]}", until the quota resets {when}' if r['action'] == qp.SWITCH else
                    f'no new work starts with "{r["agent"]}" until the quota resets {when}'
                    + (', unless you answer the open question (ork questions)' if r['action'] == qp.HOLD else ''))
            out.append((pools[r['pool']]['label'], f'usage limit of the project reached: {text}', 'WARN'))
        for pool, p in pools.items():
            for window in p['limited'] if pool not in limited else ():
                w = p['windows'].get(window)
                if w and w['resets_at'] > now and any(w['used_percent'] >= t for t in p['warn_at']):
                    name = 'weekly' if window == 'week' else window
                    out.append((p['label'], f"{w['used_percent']:g}% of its {name} quota used, resets "
                                            f"{qp.format_reset(w['resets_at'], now, tz)}", 'WARN'))
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError):
        return []
    return out


def waiting_until(record, now):
    """Times when the work held by the limits of the project goes on."""
    roles = record.get('roles') if isinstance(record, dict) else None
    return [r['until'] for r in (roles.values() if isinstance(roles, dict) else ())
            if isinstance(r, dict) and r.get('action') in (qp.HOLD, qp.WAIT)
            and isinstance(r.get('until'), (int, float)) and r['until'] > now]


class QuotaWatch:
    def __init__(self, service):
        self.service = service
        self.path = service.store.state_dir / STATE_FILE
        self.due = 0.0      # time of the next look; 0: at the next turn
        self.tz = None      # time zone of the texts; None: the one of this computer

    # --- what is in force
    @property
    def record(self):
        found = self.service.svc.get('quota')
        return found if isinstance(found, dict) else {}

    def _in_force(self):
        """{role: decision} still valid now, for the agents that have the roles in the settings."""
        now, cfg = self.service.clock.now(), self.service.config
        return {role: r for role, r in (self.record.get('roles') or {}).items()
                if r['until'] > now and r['agent'] == cfg.role_agent(role)}

    def roles(self):
        """{role: agent} for the steps that start now: a fallback takes the place of an agent at its limit."""
        cfg = self.service.config
        out = {role: cfg.role_agent(role) for role in ROLE_NAMES}
        for role, r in self._in_force().items():
            if r['action'] == qp.SWITCH and r['use_agent'] in cfg.agents:
                out[role] = r['use_agent']
        return out

    def hold(self, agent):
        """The decision that keeps ``agent`` from starting a step, or None."""
        return next((r for r in self._in_force().values()
                     if r['agent'] == agent and r['action'] in (qp.HOLD, qp.WAIT)), None)

    @property
    def holding(self):
        return any(r['action'] != qp.SWITCH for r in self._in_force().values())

    def when(self, record):
        return qp.format_reset(record['until'], self.service.clock.now(), self.tz)

    # --- one look
    def check(self):
        svc = self.service
        settings = svc.config.quota_settings()
        if settings is None:
            self._forget()
            return
        now = svc.clock.now()
        if now < self.due:
            return
        settings = svc.config.quota_settings(self._others()) if self._offers_others() else settings
        roles = {role: svc.config.role_agent(role) for role in ROLE_NAMES}
        reserve = {role: settings.fallback(role) for role in ROLE_NAMES}
        out = {role for role, aid in reserve.items() if aid and self._status(aid) in (REQUIRES_HUMAN, DISABLED)}
        if out:     # it could not work either
            settings = dataclasses.replace(settings, **{qp.FALLBACK_KEYS[role]: None for role in out})
        used = [aid for aid in dict.fromkeys([*roles.values(), *reserve.values()]) if aid in svc.config.agents]
        env = svc.config.data['env']
        agents = {aid: quota_pool(aid, svc.config.agents[aid], env) for aid in used}
        labels = pool_labels(agents, svc.config.agents)
        usage = self._read(agents) if self._work_left() else {}
        result = qp.evaluate(self.path, usage=usage, agents=agents, roles=roles, settings=settings,
                             autonomy=svc.config.data.get('autonomy'), now=now, tz=self.tz, labels=labels)
        record = svc.svc['quota'] = dict(self.record)
        record['pools'] = self._pools(usage, agents, labels, settings, now)
        self._tell_problem(result)
        in_force = self._in_force()
        if result.state_read:
            self._warn(result.notices, now)
            record['roles'] = {role: r for role, r in ((role, self._carry_out(d, in_force.get(role), labels))
                                                       for role, d in result.decisions.items()) if r}
        else:
            # The answers of the person are not known: keep what was decided, and start nothing that is over the limit.
            for role, d in result.decisions.items():
                if role not in in_force and d.action != qp.CONTINUE:
                    in_force[role] = self._entry(d, qp.WAIT if d.action in (qp.ASK, qp.HOLD) else d.action)
            record['roles'] = in_force
        resets = [w['resets_at'] for p in record['pools'].values() for w in p['windows'].values()]
        resets += [r['until'] for r in record['roles'].values()]
        wait = CHECK_SECONDS if result.saved and result.state_read else RETRY_SECONDS
        self.due = min([now + wait, *(t for t in resets if t > now)])

    def _status(self, aid):
        return (self.service.services.data.get(aid) or {}).get('status', AVAILABLE)

    def _offers_others(self):
        # In autonomous mode a change without a question happens only to the fallback that the person chose.
        return self.service.config.data.get('autonomy') != AUTONOMY_LEVELS[0]

    def _others(self):
        """{role: agent}: an agent without a job that the question can offer where no fallback is set."""
        cfg = self.service.config
        taken, found = {aid for aid in cfg.data['roles'].values() if aid}, {}
        for role, ability in zip(ROLE_NAMES, ('code', 'review')):
            for aid, a in cfg.agents.items():
                commands = a.get('commands') or {}
                only_reads = 'code' not in commands and a['command'] == commands.get('review')
                if (aid not in taken and ability in a['capabilities'] and self._status(aid) == AVAILABLE
                        and not (role == ROLE_NAMES[0] and only_reads)):
                    found[role] = aid
                    taken.add(aid)
                    break
        return found

    def _work_left(self):
        """A project without work asks nothing to the AI services."""
        svc = self.service
        states = svc.store.tasks()
        return bool(svc.jobs) or any(t.get('status', 'approved') == 'approved'
                                     and (states.get(t['id']) or {}).get('status') != DONE for t in svc.tasks())

    def _read(self, agents):
        usage = {}
        for aid, pool in agents.items():
            if pool not in usage:
                usage[pool] = self.service.adapter(aid).limits(self.service.clock.now())
        return usage

    def _pools(self, usage, agents, labels, settings, now):
        """The last known readings, for the commands."""
        fresh, before, out = qp.normalize_usage(usage, now), self.record.get('pools') or {}, {}
        for pool, label in labels.items():
            ids = [aid for aid, p in agents.items() if p == pool]
            stops = [s for s in map(settings.stop_at, ids) if s is not None]
            windows = {w: v for w, v in ((before.get(pool) or {}).get('windows') or {}).items() if v['resets_at'] > now}
            windows.update({w: {'used_percent': used, 'resets_at': reset}
                            for w, (used, reset) in (fresh.get(pool) or {}).items()})
            out[pool] = {'label': label, 'agents': ids, 'warn_at': list(settings.warn_at(ids)),
                         'stop_at': min(stops) if stops else None, 'limited': list(settings.windows), 'windows': windows}
        return out

    # --- what the person sees
    def _tell_problem(self, result):
        problem = None if result.saved else 'not_saved' if result.state_read else 'unreadable'
        if problem and problem != self.record.get('problem'):
            self.service.log.warn('QUOTA', PROBLEMS[problem], event='quota_record', summary=PROBLEMS[problem])
        self.record['problem'] = problem

    def _warn(self, notices, now):
        """One line for each threshold and period, also when the policy could not save that it was given."""
        told = [t for t in self.record.get('told') or [] if t['resets_at'] > now]
        for n in notices:
            if any(t['pool'] == n.provider and t['window'] == n.window and t['threshold'] >= n.threshold
                   and abs(t['resets_at'] - n.resets_at) <= qp.PERIOD_TOLERANCE for t in told):
                continue
            told.append({'pool': n.provider, 'window': n.window, 'threshold': n.threshold, 'resets_at': n.resets_at})
            self.service.log.warn('QUOTA', n.text, event='quota_warning', summary=n.text + '.')
            self.service.notify('quota', f'quota:{n.provider}:{n.window}:{n.threshold:g}:{n.resets_at:.0f}', n.text)
        self.record['told'] = told

    @staticmethod
    def _entry(d, action):
        return {'action': action, 'agent': d.agent, 'use_agent': d.use_agent, 'pool': d.provider, 'until': d.resume_at,
                'message': d.message}

    def _carry_out(self, d, before, labels):
        """Apply the decision for a role. Returns the record of what is in force, None for "work normally"."""
        log = self.service.log
        if d.action == qp.CONTINUE:
            self._close(d.role, 'The agent can work again, so no answer is needed')
            earlier = (self.record.get('roles') or {}).get(d.role)
            if earlier and earlier['agent'] == d.agent:
                text = f'The {d.role} works again with {d.agent}.'
                log.info('QUOTA', text, agent=d.agent, event='quota_resumed', summary=text)
            return None
        if d.action in (qp.ASK, qp.HOLD):
            self._ask(d, labels)
            return self._entry(d, qp.HOLD)
        self._close(d.role, 'Decided: ' + d.message)
        entry = self._entry(d, d.action)
        if not (before and all(before[k] == entry[k] for k in ('action', 'use_agent', 'pool'))
                and abs(before['until'] - entry['until']) <= qp.PERIOD_TOLERANCE):
            text = ' '.join([d.message, *d.warnings])
            if d.action == qp.SWITCH:
                log.warn('QUOTA', text, agent=d.agent, event='quota_switch', summary=text)
            else:
                log.warn('QUOTA', text, agent=d.agent, event='quota_wait', summary=text)
            self.service.notify('quota', f'quota:{d.role}:{d.action}:{d.use_agent}:{d.resume_at:.0f}', text)
        return entry

    def _question(self, role):
        return next((q for q in self.service.questions.items(OPEN) if (q.get('quota') or {}).get('role') == role), None)

    def _close(self, role, why):
        q = self._question(role)
        if q:
            self.service.questions.withdraw(q['id'], why)

    def _ask(self, d, labels):
        """One open question for a role, with the choices that are possible now. When they change the question is
        replaced: the number typed by the person must never mean something else."""
        about = {'role': d.role, 'pool': d.provider, 'agent': d.agent,
                 'choices': [o['label'] if o['id'] == qp.CHOICE_SWITCH else o['id'] for o in d.options]}
        q = self._question(d.role)
        if q and all(q['quota'].get(k) == v for k, v in about.items()) \
                and abs(q['quota']['until'] - d.resume_at) <= qp.PERIOD_TOLERANCE:
            return
        self._close(d.role, 'The possible choices changed: see the new question')
        usage, _, _ = d.message.partition('. What should')
        self.service.ask_quota(d, usage, qp.format_reset(d.resume_at, self.service.clock.now(), self.tz),
                               [(o['label'] + '.', ACTIONS[o['id']]) for o in d.options],
                               {**about, 'until': d.resume_at})

    def answer(self, q, action):
        """Save the choice of the person before the question is closed. Returns a refusal in English, or None."""
        try:
            qp.record_choice(self.path, q['quota']['role'], CHOICES[action], now=self.service.clock.now())
        except ValueError as ex:
            self.due = 0.0
            return f'This choice is not possible now: {ex}.'
        except OSError as ex:
            if self.service._disk_error(ex):
                raise       # the answer stays in its folder and is carried out when there is space
            return 'Your answer could not be saved, so the question is still open. Try again in a minute.'
        self.due = 0.0
        return None

    def _forget(self):
        if 'quota' in self.service.svc:
            for role in ROLE_NAMES:
                self._close(role, 'This project has no usage limits any more')
            self.service.svc.pop('quota')
        self.due = 0.0
