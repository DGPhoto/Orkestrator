"""Servizio permanente: scheduler deterministico, esecuzione dei passi, comandi dell'operatore.

Il ciclo non termina al completamento del piano, al blocco dei task, all'esaurimento delle
quote o al raggiungimento dei limiti: cambia stato e attende. Termina solo con STOP.
Nessuna chiamata a modelli IA per scegliere i task, valutare dipendenze, quote o risposte.
"""
import copy
import hashlib
import json
import os
import queue
import re
import threading
import traceback
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from ..adapters import make_adapter
from ..adapters.provider_limits import describe, quota_pool
from . import diskspace
from . import external, modes
from .config import SECOND_OFF, ConfigError, ReloadBlocked, load_config
from .diskspace import is_disk_full
from .email_notify import EmailNotices
from .eventlog import LEVELS, EventLog, read_events
from .gitops import GitError, IntegrityError, StopRequested, git_config_fingerprint
from .integration_batch import Batches
from .pipeline import (STEP_AUDIT, BranchQuarantine, CloneBusy, Interrupted, Pipeline, ServiceHuman, ServiceWait, TaskBlocked,
                       resume_checks)
from .plan import (ancestors, autonomy_role, compare_revisions, conflict_text, delta, plan_hash, plan_text,
                   priority_rank, task_approvals, task_conflicts, tasks_by_id, validate_plan, with_scope_added)
from .questions import (ACCEPT, CHECK, HOLD, LIFT, OPEN, PAUSE, RESTART, REWORK, STEP_WORDS, WITHDRAWN, Questions,
                        asked, assistant, block_reason, english_reason, QUOTA_RAISE, QUOTA_SWITCH, QUOTA_WAIT, resolve)
from .procs import (CommandNotFound, ProcessRegistryError, confirm_ended, process_scope, residual_processes, scan_processes)
from . import quota_policy
from .quota_watch import CHECK_SECONDS, QuotaWatch, pool_labels
from .reports import dashboard_html, progress_md, write_tolerant
from .services import (AVAILABLE, DISABLED, REQUIRES_HUMAN, WAITING, WAITING_QUOTA, WAITING_RATE_LIMIT,
                       TEMPORARILY_UNAVAILABLE, Services)
from .storage import Storage, StorageError, parse_choice
from .roles import ROLE_NAMES, canonical_role
from .state import (BLOCKED_DEPENDENCY, BLOCKED_HUMAN, BLOCKED_TECHNICAL, DONE, FIXING, PENDING, READY,
                    RUNNING_STATUS, STEP_DEVELOP, STEP_INTEGRATE, STEP_PUBLISH, STEP_REVIEW, SUSPENDED,
                    SVC_DEGRADED, SVC_IDLE, SVC_PAUSED, SVC_RUNNING, SVC_SAFE_MODE, SVC_STOPPED,
                    SVC_WAITING_BUDGET, SVC_WAITING_HUMAN, SVC_WAITING_QUOTA, SVC_WAITING_TASKS,
                    WAITING_BUDGET, WAITING_SERVICE, Store, new_task_state)
from . import controlauth
from .util import (Clock, LockBusy, OrchestratorError, ProcessLock, iso, pid_alive, read_json, sha256_bytes, stamp,
                   write_json)

EXIT_STOPPED, EXIT_CRASH, EXIT_CONFIG, EXIT_BUSY = 0, 1, 2, 3
CARRIED_OUT = '.carried-out.json'  # end of the name of a stop carried out that no saved state records (V43)
AGENT_STEPS = {STEP_DEVELOP: 'author', STEP_REVIEW: 'reviewer', STEP_AUDIT: 'reviewer'}
REVIEWS = (STEP_REVIEW, STEP_AUDIT)
SECONDS_KEY = {STEP_DEVELOP: 'development_seconds', STEP_PUBLISH: 'validation_seconds',
               STEP_REVIEW: 'review_seconds', STEP_INTEGRATE: 'integration_seconds', STEP_AUDIT: 'review_seconds'}


class InstanceBusy(OrchestratorError):
    pass


class RoleDenied(PermissionError):
    """The selected identity lacks a required role."""


class StartupRefused(OrchestratorError):
    """Avvio rifiutato per configurazione o piano: nessun riavvio automatico ha senso."""


@dataclass
class Job:
    tid: str
    step: str
    task: dict
    state: dict
    started: float
    cancel: threading.Event
    thread: threading.Thread = None
    outcome: tuple = None
    pid: int = 0
    agent: str = None
    extra: dict = field(default_factory=dict)


class Hold(NamedTuple):
    """Why the scheduler does not start a task now.

    ``message`` (plain English, for the user) only when the task is ready and something else holds it:
    a conflict or a limit. Dependencies, approvals and questions are shown in their own place."""
    kind: str
    text: str
    message: str = None
    delay: dict = None


class _LeadView:
    """The service as ``QuotaWatch`` must see it while the work of a role is shared (V35): the settings name, for each
    role, the agent that the limits are about now."""

    def __init__(self, service, watch):
        self._service, self._watch = service, watch

    def __getattr__(self, name):
        return getattr(self._service, name)

    @property
    def config(self):
        return self._watch.view()


class BalancedQuota(QuotaWatch):
    """V35: the agents of a role share its work, according to the weekly quota that each one has left.

    The limits, the warnings, the questions and the reserves are those of V15: they look at one agent for each role,
    its *lead*, the one that ``quota_policy.pick`` would choose now. So a limit is a matter for the person only when no
    agent of the role is below it. Without ``quota.balancing``, or with one agent for each role, this is ``QuotaWatch``.

    ``state/service.json``, under ``balancing``: ``{'leads': {role: agent}, 'agents': quota_policy.standings(...),
    'chosen': {role: {'agent', 'task', 'text', 'at'}}}``. In the state of a task, ``balance``: ``{'author': who keeps
    it, 'authors': [who worked on it], 'reviewer': the last one}``.

    V36: the agent of the second review has no role, so its limits have no question and no fallback. It gets the same
    warnings, and ``second_quota`` in ``state/service.json`` says until when it may not start: ``{agent: time}``."""

    def __init__(self, service):
        super().__init__(service)
        self.real, self.service = service, _LeadView(service, self)
        self._seen, self._fresh, self._members, self._got = None, {}, {}, {}

    @property
    def on(self):
        return self.real.config.balancing

    @property
    def shared(self):
        found = self.real.svc.get('balancing')
        return found if isinstance(found, dict) else {}

    @property
    def table(self):
        found = self.shared.get('agents')
        return found if isinstance(found, dict) else {}

    def members(self):
        return dict.fromkeys(aid for pool in self.real.config.pools.values() for aid in pool)

    def leads(self):
        cfg, found = self.real.config, self.shared.get('leads') or {}
        if all(found.get(role) in cfg.pools[role] for role in ROLE_NAMES) and len(set(found.values())) == len(ROLE_NAMES):
            return {role: found[role] for role in ROLE_NAMES}
        return {role: cfg.role_agent(role) for role in ROLE_NAMES}      # after a change of the settings

    def view(self):
        cfg = self.real.config
        second = cfg.second_review
        second = second.agent if second.mode != SECOND_OFF else None
        if not cfg.balancing and not second:
            return cfg
        leads = self.leads()
        others = {**({f'shared_{aid}': aid for aid in self.members()} if cfg.balancing else {}),
                  **({'second_review': second} if second else {})}
        if self._seen is None or self._seen[0] is not cfg or self._seen[1] != leads:
            changed = copy.copy(cfg)
            # The others have a job too: they are never proposed as a reserve.
            changed.data = {**cfg.data, 'roles': {**cfg.data['roles'], **others, **leads}}
            self._seen = (cfg, leads, changed)
        return self._seen[2]

    # --- one look
    def check(self):
        now, before, self._got = self.real.clock.now(), dict(self.record.get('pools') or {}), {}
        look = now >= self.due
        self._check_roles()
        if look:
            self._check_second(now, before)

    def _check_second(self, now, before):
        """The limits of the agents that review a second time (V36), after the look at the roles."""
        svc, cfg = self.real, self.real.config
        settings = cfg.quota_settings()
        agents = {} if settings is None else {
            aid: quota_pool(aid, cfg.agents[aid], cfg.data['env']) for aid in sorted(svc.second_agents())}
        if not agents:
            svc.svc.pop('second_quota', None)
            return
        if self._work_left():
            self._got.update(super()._read({aid: pool for aid, pool in agents.items() if pool not in self._got}))
        usage = {pool: self._got[pool] for pool in agents.values() if pool in self._got}
        labels = pool_labels(agents, cfg.agents)
        result = quota_policy.evaluate(self.path, usage=usage, agents=agents, roles={}, settings=settings, now=now,
                                       tz=self.tz, labels=labels)
        record = svc.svc['quota'] = dict(self.record)
        pools = record.get('pools') or {}
        record['pools'] = {**before, **pools}  # the last reading of a service that did not answer now
        record['pools'] = {**super()._pools(usage, agents, labels, settings, now), **pools}
        if not result.state_read:
            return  # what was decided before stays in force
        self._warn(result.notices, now)
        table = quota_policy.standings(quota_policy.load_state(self.path), usage, agents, settings, now)
        svc.svc['second_quota'] = held = {aid: s['limit_until'] for aid, s in table.items() if s['limit_until']}
        self.due = min([self.due, *(t for t in held.values() if t > now)])

    def _check_roles(self):
        svc, cfg, self._fresh, self._members = self.real, self.real.config, {}, {}
        if not self.on:
            svc.svc.pop('balancing', None)
            return super().check()
        now = svc.clock.now()
        if now < self.due:
            return
        self._members = {aid: quota_pool(aid, cfg.agents[aid], cfg.data['env']) for aid in self.members()}
        limits = cfg.quota_settings()
        settings = limits or quota_policy.QuotaSettings(warn_at_percent=(), windows=('week',))
        if self._work_left():
            self._fresh = super()._read(self._members)
        result = quota_policy.evaluate(self.path, usage=self._fresh, agents=self._members, roles={}, settings=settings,
                                       now=now, tz=self.tz, labels=pool_labels(self._members, cfg.agents))
        shared = svc.svc['balancing'] = dict(self.shared)
        if result.state_read or not self.table:     # else an answer already given is not known: as before
            minimums = {aid: cfg.agents[aid]['quota'].get('min_remaining_percent') for aid in self._members}
            shared['agents'] = quota_policy.standings(quota_policy.load_state(self.path), self._fresh, self._members,
                                                      settings, now, minimums)
        away, leads = self._away(), {}
        for role in ROLE_NAMES:
            ids = [aid for aid in cfg.pools[role] if aid not in leads.values()]
            leads[role] = quota_policy.pick(ids, self.table, now, away)[0]
        shared['leads'] = leads
        if limits is not None and result.state_read:
            svc.svc['quota'] = dict(self.record)
            self._warn(result.notices, now)
        super().check()
        if limits is None:
            resets = [s['resets_at'] for s in self.table.values() if s['resets_at'] and s['resets_at'] > now]
            self.due = min([now + CHECK_SECONDS, *resets])

    def _read(self, agents):
        new = {aid: pool for aid, pool in agents.items() if pool not in self._fresh}
        out = {**{pool: self._fresh[pool] for pool in agents.values() if pool in self._fresh}, **super()._read(new)}
        self._got.update(out)
        return out

    def _work_left(self):
        return super()._work_left() or any(t.get('audit_request') for t in self.real.store.tasks().values())

    def _pools(self, usage, agents, labels, settings, now):
        agents = {**self._members, **agents}
        labels = pool_labels(agents, self.real.config.agents) if self._members else labels
        return super()._pools({**self._fresh, **usage}, agents, labels, settings, now)

    # --- who can work
    def _away(self):
        """{agent: time} for the agents whose service cannot be used now, whatever the reason."""
        out = {}
        for aid in self.members():
            s = self.real.services.data.get(aid) or {}
            if s.get('status', AVAILABLE) != AVAILABLE and not self.real.services.usable(aid):
                out[aid] = s.get('next_attempt') or float('inf')
        return out

    def _quota_over(self, aid, now):
        return (quota_policy.avoided_until(aid, self.table, now) is not None
                or (self.real.services.data.get(aid) or {}).get('status') == WAITING_QUOTA
                and not self.real.services.usable(aid))

    def hold(self, agent):
        held = super().hold(agent)
        until = (self.table.get(agent) or {}).get('limit_until') if self.on and held is None else None
        if until and until > self.real.clock.now():
            return {'action': quota_policy.WAIT, 'agent': agent, 'until': until}
        until = self._second_held().get(agent) if held is None else None
        return {'action': quota_policy.WAIT, 'agent': agent, 'until': until} if until else held

    def _second_held(self):
        found, now = self.real.svc.get('second_quota'), self.real.clock.now()
        return {aid: t for aid, t in (found if isinstance(found, dict) else {}).items() if t > now}

    def over(self, agent):
        """``agent`` cannot start because of its quota, for a limit of the project or of the service itself."""
        return self.hold(agent) is not None or ((self.real.services.data.get(agent) or {}).get('status') == WAITING_QUOTA
                                                and not self.real.services.usable(agent))

    @property
    def holding(self):
        return super().holding or bool(self._second_held()) or self.on and any(map(self.hold, self.members()))

    # --- who gets a step
    def team(self, task, s, step):
        """({role: agent}, {role: why}) for a step of ``task`` that starts now. It changes nothing."""
        if not self.on:
            return self.roles(), {}
        s = s or {}
        now, cfg, away = self.real.clock.now(), self.real.config, self._away()
        running = [j.agent for j in self.real.jobs.values()]
        busy = {aid for aid in self.members() if running.count(aid) >= int(cfg.agents[aid].get('max_sessions', 1))}
        usual, why, mine = self.roles(), {}, s.get('balance') or {}
        outside = external.is_external(task)

        def choose(role, ids, first=''):
            aid, can = quota_policy.pick(ids, self.table, now, away, busy)
            if can:
                why[role] = f'The {role} is "{aid}"{first}: ' + quota_policy.why_picked(
                    aid, ids, self.table, now, self.tz, away, busy)
            elif usual[role] not in cfg.pools[role]:
                aid = usual[role]
                why[role] = f'The {role} is "{aid}", the reserve{first}: nobody else can take this work now'
            return aid, can

        team, pool = dict(usual), cfg.pools['author']
        owner = next((aid for aid in (mine.get('author'), s.get('developed_by')) if aid in pool), None)
        if len(pool) > 1 and not outside:
            if owner and (step != STEP_DEVELOP or not self._quota_over(owner, now)):
                team['author'] = owner
                why['author'] = f'The author is still "{owner}": a task keeps its author for the corrections'
            else:
                first = f' instead of "{owner}", which is at its usage limit' if owner else ''
                aid, can = choose('author', pool, first)
                team['author'] = owner if owner and not can and aid in pool else aid
        pool = cfg.pools['reviewer']
        if len(pool) > 1:
            last = None if outside else s.get('developed_by') or team['author']
            wrote = set() if outside else {last, team['author'], *mine.get('authors', ())}
            # Nobody who worked on the task; if that is everybody, at least not who wrote the present version.
            ids = [aid for aid in pool if aid not in wrote] or [aid for aid in pool if aid != last]
            before = mine.get('reviewer')
            if s.get('protocol_recovery') is not None and before in ids and not self._quota_over(before, now):
                team['reviewer'] = before
                why['reviewer'] = f'The reviewer is still "{before}": it is asked again for its last reply'
            else:
                team['reviewer'] = choose('reviewer', ids)[0]
        return team, why

    def note(self, s, step, agent, team, why):
        """Record who takes the step that starts now, and tell why."""
        role = AGENT_STEPS.get(step)
        if not self.on or not agent or team.get(role) != agent or role not in why:
            return
        mine = s['balance'] = dict(s.get('balance') or {})
        if role == 'reviewer':
            mine['reviewer'] = agent
        else:
            mine['authors'] = list(dict.fromkeys([*mine.get('authors', ()), agent]))
            if agent in self.real.config.pools[role]:       # a reserve gives the task back
                mine['author'] = agent
        shared = self.real.svc['balancing'] = dict(self.shared)
        shared['chosen'] = {**(shared.get('chosen') or {}),
                            role: {'agent': agent, 'task': s['id'], 'text': why[role] + '.', 'at': self.real.clock.now()}}
        self.real.log.info('SCHEDULER', f"{s['id']}: {why[role]}", task=s['id'], agent=agent, event='agent_chosen',
                           summary=why[role] + '.')


class Service:
    def __init__(self, instance, clock=None, inline=False, echo=True):
        self.instance = Path(instance).resolve()
        self.clock = clock or Clock()
        self.echo = echo
        self._load()  # provvisorio: `acquire` rilegge tutto con il lock in mano
        self.inline = inline
        self._step = threading.local()  # roles of the step that runs in this thread (V15)
        self.jobs = {}
        self.lock = threading.RLock()
        self.cancel_all = threading.Event()
        self._last_report = 0.0
        self._last_tick = None
        self.stopping = False
        self.manager_token = None
        self._branch_cache = {}
        self._held = set()  # task con una modifica del piano in attesa del punto sicuro
        self._acct = queue.SimpleQueue()  # contatori dai thread dei passi: li applica solo il thread principale
        self._plock = ProcessLock(self.instance / 'instance.lock')
        self.process_registry = self.store.state_dir / 'processes'
        self._process_holds = {}
        self._redevelop_skipped = set()
        self._unknown_processes = []
        self.disk_free = diskspace.free_bytes  # function(path) -> bytes or None; the tests replace it
        self._disk_retry = None   # after a refused write: time of the next attempt
        self._disk_dirty = False  # a refused write may have left memory and disk different
        self._unsaved = []        # finished steps whose result could not be saved
        self.cleanup = diskspace.Cleanup(      # A02
            self.instance, self.clock, lambda: diskspace.cleanup_settings(self.config.data), self._cleanup_holds,
            self._copy_is_merged, self._cleanup_done)
        self._cleanup_told = None  # last warning of the cleanup: not repeated every hour
        self._carried_out = {}    # requests carried out but still in control/inbox: {file: (request, result, denied)}

    def _load(self):
        """Settings and saved state, as they are on disk now.

        What is read without `instance.lock` can belong to a project that is being replaced (V34), so
        `acquire` calls this again: nothing read before the lock is written or used to decide."""
        config = load_config(self.instance)
        lc = config.data['logging']
        log = EventLog(self.instance / 'logs', config.project_id, self.clock, lc.get('max_bytes'),
                       lc.get('keep_archives'), lc.get('level', 'INFO'), self.echo)
        store = Store(self.instance)
        services = Services(store, self.clock, log)
        questions = Questions(self.instance, self.clock, config.project_id)
        svc = store.service()
        plan = store.get('plan/current.json', None)
        mode = config.mode_for(plan)  # V51: ConfigError if the mode chosen cannot be used
        used = self._mode_choice(svc.get('mode'))
        if used != config.chosen_mode(plan) and self._half_way(store, plan):
            mode = config.find_mode(used) if used else None     # changed while stopped: see ``settle_mode``
        # Everything was readable: replace the old values all together.
        self.config, self._checked_source, self._read_error = config, config.source, None
        self.mode = mode         # the one in use, or None (Coding as before V51)
        self._mode_waits = None  # the choice already reported as waiting
        self._rejected = None  # last refusal written in the log: (content of project.json, reason)
        self.log, self.store, self.services, self.questions = log, store, services, questions
        self.svc, self.plan, self._adapters = svc, plan, {}
        self.pipeline = Pipeline(self)
        self.mail = EmailNotices(self)       # V53: inactive without notifications.email
        self.log.listeners.append(self.mail.listen)
        self.batches = Batches(self)         # B01: inactive unless integration.batch is on
        self.quota = BalancedQuota(self)     # V15, V35: inactive without usage limits or balancing in project.json
        # V05: inattivo senza `storage` in project.json. The way to find Google Drive belongs to this
        # computer, not to the project: a second read keeps it.
        self.storage = Storage(self, getattr(getattr(self, 'storage', None), 'detector', None))
        self.svc.pop('config_reload_pending', None)
        self.svc.pop('waiting_tasks', None)
        self.svc['project_name'] = self.config.project_name
        self.publish_identity()

    def publish_identity(self):
        """Default identity of the settings in use: the CLI signs stop/pause/resume with it when
        project.json is being edited and cannot be read. The roles are always checked here."""
        self.svc['default_human'] = self.config.data['governance'].get('default_human', 'human')

    def save_svc(self):
        # Solo il thread principale modifica self.svc; i thread dei passi accodano i contatori (review rc2).
        self.store.save_service(copy.deepcopy(self.svc))

    def drain_accounting(self):
        changed = False
        while True:
            try:
                fn = self._acct.get_nowait()
            except queue.Empty:
                break
            fn()
            changed = True
        if changed:
            self.save_svc()

    # ------------------------------------------------------------------ modalità (V51)
    @staticmethod
    def _mode_choice(value):
        """{"name", "version"} of the mode recorded in the state, or None."""
        return {k: value.get(k) for k in ('name', 'version')} if isinstance(value, dict) else None

    @staticmethod
    def _half_way(store, plan, jobs=()):
        """Tasks of the plan started and not merged yet. A state that cannot be read counts as one."""
        states = store.tasks()
        return [t['id'] for t in (plan or {}).get('tasks', [])
                if t['id'] in jobs or store.task_path(t['id']).name in store.corrupt
                or (states.get(t['id'], {}).get('started') and states[t['id']].get('status') != DONE)]

    def _mode_refusal(self, half_way):
        used = f'{self.mode.name} {self.mode.version}' if self.mode else 'the instructions it had'
        more = f' and {len(half_way) - 8} more' if len(half_way) > 8 else ''
        return ('The mode cannot be changed while tasks are started and not merged yet. Finish the running tasks first '
                f'({", ".join(half_way[:8])}{more}) and pause the ones not started yet. Until then the project goes on '
                f'with {used}.')

    def settle_mode(self):
        """Use the mode chosen in the settings or in the plan, but only while no task is half way: the work, the
        checks, the review and the approval of a task always follow the same mode. Until then the choice waits.
        True if the mode changed."""
        chosen = self.config.chosen_mode(self.plan)
        if chosen == self._mode_choice(self.svc.get('mode')):
            self._mode_waits = None
            return False
        half_way = self._half_way(self.store, self.plan, self.jobs)
        if half_way:
            if self._mode_waits != chosen:
                self._mode_waits = chosen
                text = self._mode_refusal(half_way) + ' The new choice is then used by itself.'
                self.log.warn('CONFIG', text, event='mode_note', summary=text)
            return False
        self._use_mode(self.config.mode_for(self.plan))
        self._mode_waits = None
        return True

    def _use_mode(self, mode):
        """Keep a copy of the mode before it is used: its files can then change without changing this project. The
        choice is saved before any step follows it."""
        if mode is not None:
            modes.accept(self.store.state_dir, mode)
        self.mode = mode
        if mode is None:
            self.svc.pop('mode', None)
        else:
            self.svc['mode'] = mode.words()
        self.log.task_word = mode.words()['task'] if mode else 'task'
        self.save_svc()

    def mode_notes(self):
        """One line for each thing a person should know about the mode: changed files, newer version, own texts."""
        mode = self.mode
        if mode is None:
            return
        found = modes.notes(mode, self.instance)
        for role, kind in (('author', 'code'), ('reviewer', 'review')):
            path = self.config.instructions_path(role, kind)
            try:
                own = path is not None and not modes.standard(role, modes.read_own(path))
            except (OSError, modes.ModeProblem):
                continue        # the step itself reports it
            if own:
                found.append(('WARN', f'The {mode.role_name(role)} follows the instructions of the project in {path}, '
                                      f'not the ones of the mode {mode.label}. The skills of the mode are still '
                                      'added. To use its instructions, remove "instructions" from project.json.'))
        for level, text in found:
            self.log.emit(level, 'CONFIG', text, event='mode_note', summary=text)

    # ------------------------------------------------------------------ contesto per la pipeline
    @property
    def instance_dir(self):
        return self.instance

    def stop_requested(self):
        return self.stopping or self.cancel_all.is_set()

    def role_agent(self, role):
        """Agent that has ``role`` now (V15): the one in the settings, or its fallback while it is at its usage limit.
        A step keeps until its end the agents it started with."""
        roles = getattr(self._step, 'roles', None) or self.quota.roles()
        return roles[canonical_role(role)]

    @contextmanager
    def _as_team(self, roles):
        """Inside, the roles are those of one step (V35), as while it runs."""
        before = getattr(self._step, 'roles', None)
        self._step.roles = roles
        try:
            yield
        finally:
            self._step.roles = before

    def adapter(self, agent_id):
        if agent_id not in self._adapters:
            self._adapters[agent_id] = make_adapter(agent_id, self.config.agents[agent_id], self.config.data['env'], self.clock)
            self._adapters[agent_id].quota_checked_at_dispatch = True
        return self._adapters[agent_id]

    def save_task(self, t):
        # Worker checkpoints and operator requests share the same task file.
        with self.store.lock:
            pending = (self.store.task(t['id']) or {}).get('redevelop_pending')
            if pending:
                t['redevelop_pending'] = pending
            self.store.save_task(t)

    def job_pid(self, tid, pid):
        # File dedicato al task: nessuno stato condiviso con il thread principale.
        job = self.jobs.get(tid)
        if job:
            job.pid = pid
        try:
            write_json(self.store.state_dir / 'pids' / f'{tid}.json', {'pid': pid, 'utc': iso(self.clock.now())})
        except OSError:
            pass

    def account(self, agent_id, role, res):
        if res.kind in ('quota', 'rate_limit', 'auth', 'credit'):
            return  # tentativo respinto dal servizio: non è una sessione di lavoro (review rc1, M4)
        self._acct.put(lambda: self._account(agent_id, res))

    def _account(self, agent_id, res):
        if True:
            c = self.svc.setdefault('counters', {})
            c.setdefault('sessions', {})[agent_id] = c.get('sessions', {}).get(agent_id, 0) + 1
            if res.cost_usd:
                c['cost_usd'] = c.get('cost_usd', 0.0) + float(res.cost_usd)
            w = self.window()
            w['sessions'] = w.get('sessions', 0) + 1
            if res.cost_usd:
                w['cost_usd'] = w.get('cost_usd', 0.0) + float(res.cost_usd)
            self.save_svc()

    def count(self, name, n=1):
        self._acct.put(lambda: self._count(name, n))

    def _count(self, name, n):
        if True:
            c = self.svc.setdefault('counters', {})
            c[name] = c.get(name, 0) + n
            w = self.window()
            w[name] = w.get(name, 0) + n
            self.save_svc()

    def window(self):
        c = self.svc.setdefault('counters', {})
        hours = self.limits().get('window_hours')
        w = c.setdefault('window', {'start': self.clock.now()})
        if hours and self.clock.now() - w.get('start', 0) >= hours * 3600:
            self.log.info('BUDGET', 'New budget period: its counters start from zero (the totals are kept)', event='budget_window')
            w.clear()
            w['start'] = self.clock.now()
        return w

    def approval_key(self, task, approval):
        rev = (self.svc.get('plan') or {}).get('rev')
        return json.dumps([rev, task['id'], approval['id'], approval.get('stage', 'start')], separators=(',', ':'))

    def task_approvals(self, task, state=None):
        """Approvazioni effettive (V06): `approval_required` esplicito, altrimenti il livello di autonomia
        (quello fissato all'avvio del task, o quello attuale per un task non ancora avviato)."""
        if state is None and 'approval_required' not in task:
            state = self.store.task(task['id'])
        return task_approvals(task, self.config.data.get('autonomy'), autonomy_role(self.config.data), state)

    def missing_approvals(self, task, stage):
        got = self.store.get('approvals.json', {})
        return [a['id'] for a in self.task_approvals(task) if a.get('stage', 'start') == stage
                and self.approval_key(task, a) not in got]

    def announce_approvals(self):
        """Una riga QUESTION nel log attività per ogni approvazione in attesa (una volta per revisione del
        piano), con le stesse regole del menu: l'approvazione di integrazione è in attesa solo quando il
        lavoro è pronto per entrare nel progetto."""
        if not self.plan:
            return
        got = self.store.get('approvals.json', {})
        states = self.store.tasks()
        announced = set(self.svc.get('approvals_announced') or [])
        pending = []
        for task in self.tasks():
            if task.get('status', 'approved') != 'approved':
                continue
            s = states.get(task['id']) or {}
            if s.get('status') == DONE:
                continue
            for ap in self.task_approvals(task, s):
                stage = ap.get('stage', 'start')
                key = self.approval_key(task, ap)
                if key in got or (stage == 'integrate' and s.get('step') != STEP_INTEGRATE):
                    continue
                pending.append(key)
                if key not in announced:
                    self.log.warn('GOVERNANCE', f"{task['id']}: approval {ap['id']} ({stage}) is waiting",
                                  task=task['id'], event='blocked', title=task.get('title') or '',
                                  approval=ap['id'], stage=stage)
        if pending or 'approvals_announced' in self.svc:
            self.svc['approvals_announced'] = pending

    def record_progress(self, task, t):
        self._last_report = 0.0

    # ------------------------------------------------------------------ piano
    def tasks(self):
        return self.plan.get('tasks', []) if self.plan else []

    def task(self, tid):
        return tasks_by_id(self.plan or {'tasks': []}).get(tid)

    def install_plan(self, new_plan, who, reason):
        """Installazione con journal: revisione, hash, delta, autorizzazione; recuperabile."""
        old = self.plan
        old_rev = (self.svc.get('plan') or {}).get('rev', 0)
        journal = {'old_rev': old_rev, 'new_rev': old_rev + 1, 'old_sha': plan_hash(old) if old else None,
                   'new_sha': plan_hash(new_plan), 'by': who, 'reason': reason, 'utc': iso(self.clock.now()),
                   'delta': delta(old, new_plan), 'text': plan_text(new_plan)}
        self.store.put('plan/journal.json', journal)
        self._complete_plan_journal(journal)

    def _complete_plan_journal(self, j):
        new_plan = json.loads(j['text'])
        meta = self.svc.get('plan') or {'rev': 0, 'sha': None}
        if j['new_rev'] != j['old_rev'] + 1 or (meta.get('rev'), meta.get('sha')) not in ((j['old_rev'], j['old_sha']), (j['new_rev'], j['new_sha'])):
            raise OrchestratorError('The record of the plan has an inconsistent revision')
        errors, _ = validate_plan(new_plan, self.config)
        if errors:
            raise OrchestratorError('The recorded plan is not valid: ' + '; '.join(errors))
        if j['old_rev']:
            old = self.store.get(f"plan/revisions/{j['old_rev']:04d}.json", None)
            if not old or old.get('new_sha') != j['old_sha'] or plan_hash(old.get('plan')) != j['old_sha']:
                raise OrchestratorError('The record of the plan has an inconsistent earlier revision')
            previous = old['plan']
        else:
            previous = None
        if delta(previous, new_plan) != j['delta']:
            raise OrchestratorError('The record of the plan lists the wrong changes')
        if plan_hash(new_plan) != j['new_sha']:
            raise OrchestratorError('The record of the plan does not match the plan')
        cur = self.store.get('plan/current.json', None)
        cur_sha = plan_hash(cur) if cur else None
        if cur_sha not in (j['old_sha'], j['new_sha']):
            raise OrchestratorError('The installed plan is not the one expected by the record')
        write_json(self.store.state_dir / 'plan' / 'revisions' / f"{j['new_rev']:04d}.json",
                   {k: v for k, v in j.items() if k != 'text'} | {'plan': new_plan})
        if cur_sha != j['new_sha']:
            self.store.put('plan/current.json', new_plan)
        # Replay is idempotent: invalidate evidence before committing the new revision.
        for tid, fields in j['delta']['changed'].items():
            if set(fields) <= {'priority', 'status', 'stream'}:
                continue
            t = self.store.task(tid)
            if t and t.get('started') and t.get('status') != DONE:
                if t.get('integration_journal'):
                    raise OrchestratorError(f'{tid}: an interrupted merge must be completed before the task can change')
                t.update(verdict=None, last_review=None, validation=[], validation_ok=False,
                         gate_mandate=None, validation_mandate=None, agent_status=None,
                         step=STEP_DEVELOP, mandate_changed=True, feedback='Mandato modificato: rivalutare il lavoro esistente secondo i nuovi requisiti.')
                # A genuinely changed, operator-approved mandate requires new
                # work, not reinterpretation of an old answer. Evidence and
                # partial files remain on disk.
                t.pop('protocol_recovery', None)
                t['counters']['protocol_errors'] = 0
                if t.get('blocked'):
                    t['blocked']['resume_step'] = STEP_DEVELOP
                self.store.save_task(t)
        self.plan = new_plan
        self.svc['plan'] = {'rev': j['new_rev'], 'sha': j['new_sha'], 'installed': j['utc'], 'by': j['by']}
        self.save_svc()
        self.settle_mode()
        (self.store.state_dir / 'plan' / 'journal.json').unlink(missing_ok=True)
        d = j['delta']
        self.log.info('PLAN', f"Plan revision {j['new_rev']} installed by {j['by']} ({(j['old_sha'] or '-')[:12]} -> {j['new_sha'][:12]}); "
                      f"new {d['added']}, changed {list(d['changed'])}, removed {d['removed']}. Reason: {j['reason'][:200]}",
                      event='plan_installed', delta=d, old_sha=j['old_sha'], new_sha=j['new_sha'])
        self._last_report = 0.0

    def check_plan(self, new_plan):
        done = [tid for tid, s in self.store.tasks().items() if s.get('status') == DONE]
        errors, warnings = validate_plan(new_plan, self.config, self.config.data['workers']['development'],
                                         previous=self.plan, done=done)
        if self.plan:
            errors += compare_revisions(self.plan, new_plan, done)
            # Un task avviato non può cambiare repository o branch: il lavoro parziale vive lì.
            old = tasks_by_id(self.plan)
            for tid, s in self.store.tasks().items():
                if tid in old and s.get('started') and tid in tasks_by_id(new_plan):
                    n = tasks_by_id(new_plan)[tid]
                    for f in ('repository', 'integration_branch', 'development_branch'):
                        if old[tid].get(f) != n.get(f):
                            errors.append(f'{tid} has started: {f} cannot change')
                    if external.is_external(old[tid]) != external.is_external(n) and s.get('status') != DONE:
                        errors.append(f'{tid} has started: it cannot change between an AI author and an outside source (add a new task)')
                    removed = set(old[tid].get('allowed_paths', [])) - set(n.get('allowed_paths', []))
                    if removed and s.get('status') != DONE:
                        errors.append(f"{tid} has started: its allowed paths can only grow (removed {sorted(removed)}), or partial work would be discarded")
            for tid, fields in delta(self.plan, new_plan)['changed'].items():
                if set(fields) - {'priority', 'status', 'stream'} and (self.store.task(tid) or {}).get('integration_journal'):
                    errors.append(f'{tid}: an interrupted merge must be completed before the task can change')
            chosen = self.config.chosen_mode(new_plan)
            if chosen not in (self.config.chosen_mode(self.plan), self._mode_choice(self.svc.get('mode'))):
                half_way = self._half_way(self.store, self.plan, self.jobs)     # V51
                if half_way:
                    errors.append(self._mode_refusal(half_way))
        return errors, warnings

    def verify_installed_plan(self):
        meta = self.svc.get('plan')
        disk = self.store.get('plan/current.json', None)
        if not meta or not isinstance(meta.get('rev'), int) or meta['rev'] < 1 or disk is None:
            raise StartupRefused('The data of the installed plan is missing or not valid')
        rev = self.store.get(f"plan/revisions/{meta['rev']:04d}.json", None)
        if (self.store.service().get('plan') != meta or plan_hash(disk) != meta.get('sha') or plan_hash(self.plan) != meta.get('sha')
                or not rev or rev.get('new_rev') != meta['rev'] or rev.get('new_sha') != meta['sha']
                or plan_hash(rev.get('plan')) != meta['sha']):
            raise StartupRefused('The installed plan does not match its recorded revision')
        errors, _ = validate_plan(disk, self.config)
        if errors:
            raise StartupRefused('The installed plan is not valid: ' + '; '.join(errors))

    # ------------------------------------------------------------------ avvio e recupero
    def acquire(self):
        """Un solo processo per istanza: lock del sistema operativo, rilasciato da sé se il processo muore.

        Con il lock in mano, un RUNNING.lock rimasto da un crash o da un riavvio è per definizione
        residuo (niente controlli sui PID, che Windows riutilizza). I processi degli agenti ancora vivi
        di una sessione precedente bloccano solo il loro task (recover).

        Impostazioni e stato si rileggono con il lock in mano: quelli letti prima possono essere di un
        progetto sostituito nel frattempo (V34)."""
        if not self._plock.try_acquire():
            raise InstanceBusy('This project is already running (its lock is in use)')
        try:
            self._load()
        except (ConfigError, ValueError, TypeError, KeyError) as ex:
            self._plock.release()
            raise StartupRefused(f'Settings or saved state not readable: {ex}') from ex
        except BaseException:
            self._plock.release()
            raise
        lock = self.instance / 'RUNNING.lock'
        if lock.exists():
            try:
                info = json.loads(lock.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                info = {}
            self.log.warn('ORCHESTRATOR', f"Lock left by an ended session (pid {info.get('pid')}): replaced", event='stale_lock')
        write_json(lock, {'pid': os.getpid(), 'started': iso(self.clock.now())})

    def release(self):
        if self._plock.fd is not None:
            (self.instance / 'RUNNING.lock').unlink(missing_ok=True)
            self._plock.release()

    def recover(self):
        j = self.store.get('plan/journal.json', None)
        if j:
            self.log.warn('PLAN', 'Interrupted plan installation: completed from its record', event='plan_recover')
            self._complete_plan_journal(j)
        if self.questions.upgraded:
            self.questions.save()  # V29: open questions of an earlier version, now in plain English
        self.recover_tasks()

    def recover_tasks(self, only=None):
        for tid, t in self.store.tasks().items():
            if tid in self.jobs or tid in self._process_holds or self._unknown_processes or (only is not None and tid not in only):
                continue
            pidf = self.store.state_dir / 'pids' / f'{tid}.json'
            if t.get('job'):
                pid = None
                if not t['job'].get('process_registry'):
                    pid = read_json(pidf, {}).get('pid') if pidf.exists() else t['job'].get('pid')
                if pid and pid_alive(pid):
                    self.block(t, 'technical', f"A process of the agent (pid {pid}) from an interrupted session is still running",
                               {'topic': 'process_alive'})
                    continue
                step = t['job'].get('step')
                t['job'] = None
                t['counters']['interrupted'] = t['counters'].get('interrupted', 0) + 1
                if t.get('status') not in (DONE, BLOCKED_HUMAN, BLOCKED_TECHNICAL, SUSPENDED):
                    t['status'] = READY
                self.store.save_task(t)
                self.log.warn('TASK', f'{tid}: step {step} interrupted by a sudden end; work goes on from the last safe point (partial work kept)',
                              task=tid, event='recovered')

    def refresh_process_holds(self, recover=False):
        old = set(self._process_holds)
        previous = self.svc.get('process_holds')
        had_unknown = bool(self._unknown_processes)
        records = scan_processes(self.process_registry, set(self.jobs), recover=recover)
        holds, unknown = {}, []
        for rec in records:
            if rec['owner'] and self.task(rec['owner']):
                holds.setdefault(rec['owner'], []).append(rec)
            else:
                unknown.append(rec)
        self._process_holds, self._unknown_processes = holds, unknown
        self.svc['process_holds'] = records
        for tid, recs in holds.items():
            if not any(q.get('kind') == 'process_recovery' for q in self.questions.open_for(tid)):
                q, new = self.questions.ask(task=tid, recipient=self.config.route_question('technical'),
                    kind='process_recovery', topic='process_recovery', problem=f'{tid}: earlier processes may still be running',
                    context='; '.join(r['marker'] + ': ' + r['reason'] for r in recs),
                    recommendation='Wait until they end; do not change the state files.',
                    consequences='The task, and those that touch the same files, wait; they go on by themselves when the processes have ended.')
                if new:
                    self.log.warn('PROCESS', f'{tid}: waiting for earlier processes to end ({q["id"]})', task=tid, event='process_hold',
                                  question=q['id'])
        for q in self.questions.items(OPEN):
            if q.get('kind') == 'process_recovery' and q.get('task') not in holds:
                self.questions.withdraw(q['id'], 'The earlier processes have ended')
        if unknown:
            self.enter_safe_mode('Earlier processes of an unknown task may still be running: ' + '; '.join(r['marker'] for r in unknown), cause='processes')
        mode = self.svc.get('safe_mode') or {}
        if not unknown and mode.get('cause') == 'processes':
            self.svc['safe_mode'] = None
            self.log.info('PROCESS', 'The earlier processes have ended: protected mode ended', event='safe_mode_cleared')
        if not unknown and (old - set(holds) or had_unknown):
            self.recover_tasks(None if had_unknown else old - set(holds))
        # Never clear unrelated audit/plan/answer failures as a side effect.
        if records != previous or old != set(holds) or had_unknown != bool(unknown):
            self.save_svc()

    def process_conflict(self, task):
        return self.process_blocker(task) is not None

    def process_blocker(self, task):
        """Task (anche lo stesso) i cui processi residui impediscono di avviare `task`, o None."""
        if task['id'] in self._process_holds:
            return task['id']
        for tid, recs in self._process_holds.items():
            other = self.task(tid)
            if not other or other['repository'] != task['repository']:
                continue
            if task_conflicts(task, other):
                return tid
            # A residual on an integration/reports clone can affect all tasks
            # in the repository. Unknown legacy cwd is treated conservatively.
            root = self.pipeline.task_dir(tid).resolve()
            for rec in recs:
                if not rec.get('cwd') or not Path(rec['cwd']).resolve().is_relative_to(root):
                    return tid
        return None

    def replay_answer(self):
        if self.svc.get('answer_journal_error') or self._unknown_processes:
            return None
        try:
            pending = self.store.get('answer-journal.json', None)
            if not pending:
                return
            q = self.questions.get(pending['args']['question'])
            if q and any(self.task(tid) and self.process_conflict(self.task(tid)) for tid in q.get('blocked_tasks') or []):
                return
            return self._complete_answer(pending['who'], pending['args'])
        except Exception as ex:
            if self._disk_error(ex):
                raise  # the journal stays and is completed when there is space
            self.svc['answer_journal_error'] = str(ex) or type(ex).__name__
            self.enter_safe_mode('The record of an answer must be reconciled: ' + self.svc['answer_journal_error'], cause='answer')
            self.save_svc()

    def start(self, approve_plan_by=None, recover_only=False, managed_token=None):
        """Avvio del servizio. Il primo piano si installa solo con l'approvazione esplicita di un responsabile."""
        seen = self.config.source
        self.acquire()
        try:
            if approve_plan_by and self.config.source != seen:
                # The approval was given for the project as it was before the lock.
                raise StartupRefused('The project changed while it was starting. Check the plan, then run start again.')
            if managed_token:
                from .managed import preflight
                if approve_plan_by or recover_only or not preflight(self, managed_token):
                    raise StartupRefused('Managed preflight aborted')
            elif (self.instance / 'manager' / 'state.json').exists():
                from .util import is_locked
                if is_locked(self.instance / 'supervisor.lock'):
                    raise StartupRefused('Managed supervisor active; direct start refused')
            if recover_only:
                from .recovery import recovery_denial
                denial = recovery_denial(self.instance)
                if denial:
                    raise StartupRefused('Automatic restart refused: ' + denial)
            self.svc.update(pid=os.getpid(), started=self.clock.now(), stop_requested=False, stopped_by_operator=False,
                            status=SVC_IDLE, shutdown_reason=None)
            self.svc.setdefault('counters', {})
            self.save_svc()
            if not managed_token:  # a managed start has just obeyed them; an automatic one was refused above
                self._discard_carried_out()
            self.log.info('ORCHESTRATOR', f'Service started, project {self.config.project_id}, pid {os.getpid()}', event='start',
                          config=self.config.redacted())
            if not self.settle_mode():
                self._use_mode(self.mode)   # its copy may have been deleted
            controlauth.control_key(self.instance)  # chiave delle richieste dell'operatore, fuori dall'istanza
            self.refresh_process_holds(recover=True)
            with process_scope(self.process_registry, '_recovery'):
                self.recover()
            if self.storage.enabled:
                try:
                    with process_scope(self.process_registry, '_storage'):
                        self.storage.prepare()
                except (StorageError, OSError) as ex:
                    raise StartupRefused(f'Project folder: {ex}')
            if self.plan is not None:
                self.verify_installed_plan()
            elif self.svc.get('plan'):
                raise StartupRefused('The installed plan is missing: restore the state folder, do not install the plan again')
            with process_scope(self.process_registry, '_answer'):
                self.replay_answer()
            if self.plan is None:
                source = self.instance / 'plan.json'
                if not approve_plan_by:
                    raise StartupRefused('No plan installed. Run start with --approve-plan.')
                if not self.config.can_approve_plan(approve_plan_by):
                    raise StartupRefused(self.config.role_error(approve_plan_by, self.config.data['governance']['plan_approvers']))
                new = read_json(source)
                errors, warnings = self.check_plan(new)
                for w in warnings:
                    self.log.warn('PLAN', w, event='plan_warning')
                if errors:
                    raise StartupRefused('The plan is not valid:\n- ' + '\n- '.join(errors))
                self.batches.first_start()
                self.install_plan(new, approve_plan_by, 'first installation')
            else:
                self.verify_installed_plan()
                self.log.info('PLAN', f"Revision {self.svc['plan']['rev']} verified ({self.svc['plan']['sha'][:12]})", event='plan_verified')
                disk = self.instance / 'plan.json'
                if disk.exists():
                    try:
                        if plan_hash(read_json(disk)) != self.svc['plan']['sha']:
                            self.log.warn('PLAN', 'plan.json on the disk differs from the installed revision: it is ignored until it is applied with "plan apply"',
                                          event='plan_drift')
                    except (ValueError, OSError):
                        pass
            self.services.repair_waits({
                sid: (agent.get('quota') or {}).get('backoff_seconds')
                for sid, agent in self.config.agents.items()
            })
            self.release_agents()
            if managed_token:
                from .managed import probation
                if not probation(self, managed_token):
                    raise StartupRefused('Managed probation aborted')
            self.pipeline.git_logs.sweep(self.inline)
            if not self._mode_waits:
                self.mode_notes()
        except Exception:
            self.release()
            raise

    # ------------------------------------------------------------------ ciclo principale
    def run_forever(self):
        interrupted = False
        try:
            while True:
                self.tick()
                if self.stopping and not self.jobs:
                    break
                self.clock.sleep(float(self.config.data['monitoring']['loop_seconds']))
        except KeyboardInterrupt:
            # An OS/console interrupt is not an authenticated operator STOP.
            # Cancel safely and preserve work; allow the supervisor to recover.
            interrupted = not self.stopping
            self.log.warn('ORCHESTRATOR', 'Interrupted from the keyboard, not by an authorized stop', event='keyboard_interrupt')
        finally:
            self.shutdown()
        return EXIT_CRASH if interrupted else EXIT_STOPPED

    def shutdown(self):
        # Do not release the instance lock while worker threads still own clones.
        for job in list(self.jobs.values()):
            job.cancel.set()
            if job.thread:
                job.thread.join()
        self.pipeline.git_logs.close()
        self.cleanup.close()
        self._if_space(self.reap)
        if self._unsaved:
            self._if_space(self._save_finished)
        self._if_space(self.drain_accounting)
        self.mail.close()
        # A stopped engine holds nothing back: the lines about waiting tasks would no longer be true.
        self.svc.pop('waiting_tasks', None)
        self.svc.pop('disk_low', None)
        self.svc['status_reason'] = (self.svc.get('status_reason') or '').split('\n', 1)[0]
        self.svc.update(status=SVC_STOPPED, stopped_by_operator=bool(self.svc.get('stop_requested')), stopped_at=self.clock.now())
        saved = self._if_space(self.save_svc)
        if self.svc.get('stop_requested'):
            self._settle_stops(saved)
        self.heartbeat()
        self.reports(force=True)
        self.log.info('ORCHESTRATOR', 'Service stopped', event='stopped')
        self.log.flush()  # activity.log lines still queued, within a time limit
        self.release()

    def heartbeat(self):
        try:
            self.store.put('heartbeat.json', {'utc': iso(self.clock.now()), 'epoch': self.clock.now(), 'pid': os.getpid(),
                                              'status': self.svc.get('status'), 'jobs': sorted(self.jobs),
                                              'config_reload_pending': self.svc.get('config_reload_pending'),
                                              'managed_nonce': self.manager_token})
        except OSError:
            pass

    def _reload_config(self):
        """False sospende nuovi avvii finché terminano i passi in corso."""
        previous = self.svc.pop('config_reload_pending', None)
        last_report = self._last_report
        if previous:
            self._last_report = 0.0
        try:
            source = (self.instance / 'project.json').read_bytes()
        except OSError as ex:
            if self._read_error != str(ex):
                self.log.error('CONFIG', f'project.json not readable: {ex}', event='config_reload_rejected')
            self._read_error = str(ex)
            return True
        self._read_error = None
        if source == self._checked_source:
            return True
        try:
            candidate = load_config(self.instance, source)
            changes = self.config.reload_changes(candidate)
            if changes:
                self.check_reload(candidate)
        except (ConfigError, ValueError, TypeError, AttributeError, KeyError, OverflowError, RecursionError) as ex:
            if not isinstance(ex, ReloadBlocked):
                self._checked_source = source
            if self._rejected != (source, str(ex)):
                self._rejected = (source, str(ex))
                self.log.error('CONFIG', f'project.json refused: {ex}', event='config_reload_rejected',
                               restart=sorted(getattr(ex, 'restart', ())),
                               summary=getattr(ex, 'summary', 'The new settings have a problem and were not applied. '
                                               'The previous settings remain in use. The reason is in '
                                               'logs/orchestrator.log'))
            return True
        if changes and self.jobs:
            digest = hashlib.sha256(source).hexdigest()
            jobs = [f'{tid} ({job.step})' for tid, job in sorted(self.jobs.items())]
            message = 'project.json will be read again after: ' + ', '.join(jobs)
            now = self.clock.now()
            if not previous or previous['digest'] != digest:
                if not previous:
                    previous = dict(since=now, warned=False)
                previous['digest'] = digest
                self.log.info('CONFIG', message, event='config_reload_pending', digest=digest, jobs=jobs)
            delay = self.config.data['monitoring'].get('config_reload_warn_seconds', 300)
            if delay and not previous['warned'] and now - previous['since'] >= delay:
                self.log.warn('CONFIG', message, event='config_reload_warning', digest=digest, jobs=jobs)
                previous['warned'] = True
            message = ('WARNING: ' if previous['warned'] else '') + message
            self._last_report = last_report if previous.get('message') == message else 0.0
            previous.update(jobs=jobs, message=message)
            self.svc['config_reload_pending'] = previous
            return False
        if changes:
            old = self.config
            try:
                self.apply_config(candidate)
            except Exception:
                # For example a full disk: the whole edit is applied again at the next attempt.
                self.config = self.pipeline.cfg = old
                raise
        self._checked_source, self._rejected = source, None
        if changes:
            self.log.info('CONFIG', 'project.json updated: ' + ', '.join(changes),
                          event='config_reloaded', changes=changes)
        return True

    def check_reload(self, candidate):
        """Checks that need more than project.json: the installed plan, the adapters, the instructions files."""
        if self.plan is not None:
            done = [tid for tid, s in self.store.tasks().items() if s.get('status') == DONE]
            errors, _ = validate_plan(self.plan, candidate, candidate.data['workers']['development'], done=done)
            if errors:
                raise ReloadBlocked('The installed plan does not fit these settings: ' + '; '.join(errors))
        for aid, agent in candidate.agents.items():
            if agent != self.config.agents.get(aid):
                make_adapter(aid, agent, candidate.data['env'], self.clock)
        for role, mode in (('author', 'code'), ('reviewer', 'review')):
            path = candidate.instructions_path(role, mode)
            if path is None or path == self.config.instructions_path(role, mode):
                continue
            try:
                modes.read_own(path)
            except (OSError, modes.ModeProblem) as ex:
                why = str(ex) if isinstance(ex, modes.ModeProblem) else type(ex).__name__
                raise ReloadBlocked(f'Instructions file not readable for roles.{role}: {path} ({why})') from ex

    def apply_config(self, candidate):
        """Adopt valid settings while no step is running; the waiting work goes to the agents now in charge (V12)."""
        old = self.config
        roles_changed = old.data['roles'] != candidate.data['roles']
        shared_changed = (old.pools, old.balancing) != (candidate.pools, candidate.balancing)      # V35
        replaced = {aid for aid, agent in old.agents.items()
                    if aid in candidate.agents and agent['adapter'] != candidate.agents[aid]['adapter']}
        if roles_changed:
            for t in self.store.tasks().values():
                # Work of an earlier version has no author recorded: until now it was of the author in charge.
                if (t.get('started') and t.get('status') != DONE and not t.get('developed_by')
                        and not external.is_external(self.task(t['id']))):
                    t['developed_by'] = (t.get('balance') or {}).get('author') or old.role_agent('author')
                    self.store.save_task(t)
        self.config = candidate
        self.pipeline.cfg = candidate
        self._adapters.clear()
        self.publish_identity()
        self.svc['project_name'] = candidate.project_name
        if old.data['limits'] != candidate.data['limits']:
            self.svc['budget_notified'] = None
        lc = candidate.data['logging']
        if old.data['logging'] != lc:
            self.log.max_bytes, self.log.keep_archives = lc.get('max_bytes'), lc.get('keep_archives')
            self.log.min_level = LEVELS.get(lc.get('level'), LEVELS['INFO'])
        self.quota.due = 0.0
        self.release_agents(replaced)
        self._requeue_waiting(roles_changed or shared_changed or bool(replaced))
        self._reroute_questions()
        self.save_svc()

    def agents_in_charge(self):
        """Agents with a role in the settings, as a fallback too, because of a usage limit (V15), shared (V35), or for a
        second review (V36)."""
        return {aid for aid in (*self.config.data['roles'].values(), *self.quota.roles().values(),
                                *(self.quota.members() if self.config.balancing else ()), *self.second_agents()) if aid}

    def second_agents(self):
        """Agents that review a second time: the one of the settings and those of the requests not carried out yet (V36)."""
        settings = self.config.second_review
        found = [settings.agent] if settings.mode != SECOND_OFF else []
        for t in self.store.tasks().values():
            req = t.get('audit_request') if t.get('status') == DONE else t.get('second_asked')
            found.append(req['agent'] if req else None)
        return {aid for aid in found if aid in self.config.agents}

    def quota_over(self, agent):
        return self.quota.over(agent)

    def release_agents(self, replaced=()):
        """Forget what was waiting for an agent that is no longer in charge. Also at start: the settings may have
        changed while Orkestrator was stopped. The usage limit of an agent still listed is kept: it is still true."""
        active = self.agents_in_charge() - set(replaced)
        for q in self.questions.items(OPEN):
            sid = q.get('service')
            if sid and not sid.startswith('network:') and sid not in active:
                self.questions.withdraw(q['id'], f'{sid} no longer has to do this work')
        gone = [sid for sid, s in self.services.data.items() if not sid.startswith('network:') and (
            sid not in self.config.agents
            or (sid in replaced and s['status'] != DISABLED)
            or (sid not in active and s['status'] == REQUIRES_HUMAN))]
        for sid in gone:
            del self.services.data[sid]
        if gone:
            self.services.save()

    def _requeue_waiting(self, agents_changed):
        """The scheduler decides again, with the new settings, for the tasks that were waiting."""
        for t in self.store.tasks().values():
            if t.get('status') == DONE:
                continue
            before = copy.deepcopy(t)
            if t.get('status') in (WAITING_SERVICE, WAITING_BUDGET):
                t['status'] = READY
                t.pop('waiting_reason', None)
                t.pop('development_wait', None)
            if agents_changed:
                t['counters'].update(agent_errors=0, protocol_errors=0)  # they were about the agents before
            pending, task = t.get('protocol_recovery'), self.task(t['id'])
            if pending and task:
                try:
                    same = pending.get('mandate') == self.pipeline.mandate(task, t)
                except TaskBlocked:
                    same = True  # instructions already missing before this edit: the step itself reports it
                if not same:
                    # A reply given for other instructions is not repaired: the step is done again on the same work.
                    self.pipeline.clear_protocol(t)
            if t != before:
                self.store.save_task(t)

    def _reroute_questions(self):
        """An open question for a role that nobody has any more goes to the role now in charge of its category."""
        humans, moved = self.config.data['governance']['humans'], False
        for q in self.questions.items(OPEN):
            if q['recipient'] not in humans and not self.config.humans_with_role(q['recipient']):
                to = self.config.route_question(q.get('category'))
                moved = moved or to != q['recipient']
                q['recipient'] = to
        if moved:
            self.questions.save()

    def tick(self):
        with process_scope(self.process_registry, '_coordinator', self.cancel_all):
            try:
                return self._tick()
            except Exception as ex:
                if not self._disk_error(ex):
                    raise
                self._disk_refused()

    # ------------------------------------------------------------------ spazio su disco (V43)
    @staticmethod
    def _disk_error(ex):
        """The disk is full. The words of an error count only when the engine wrote them from the output of
        Git, never in a question of an agent."""
        words = isinstance(ex, (GitError, IntegrityError)) or (isinstance(ex, TaskBlocked) and ex.kind == 'technical')
        return is_disk_full(ex, text=words)

    def _if_space(self, action):
        """Do what can be done on a full disk: what is not saved is recovered later, as after a crash.
        False if the disk refused it."""
        try:
            action()
        except Exception as ex:
            if not self._disk_error(ex):
                raise
            return False
        return True

    def _disk_refused(self):
        """The system refused a write. Every file is replaced only when complete, so the saved state is
        valid: wait, then start again from it."""
        self._disk_retry = self.clock.now() + diskspace.RETRY_SECONDS
        self._disk_dirty = True
        self._check_disk()
        self._wait_for_space()

    def _wait_for_space(self):
        """A turn of the loop when even the state cannot be saved. Only a stop is carried out: the other
        requests stay in their folder and are read when there is space again."""
        self._if_space(lambda: self.process_control(only_stop=True))
        self._if_space(self.reap)
        self._if_space(self.update_status)
        self.cleanup.check(self.inline)
        self.mail.flush()
        self.heartbeat()
        self._if_space(self.save_svc)

    def _check_disk(self):
        """True while no new step may start for lack of space. Steps already running go on. Independent of
        the pause of the operator: when the space returns, that one is still in force."""
        minimum = diskspace.min_free(self.config.data)
        low = self.svc.get('disk_low')
        needed = minimum * diskspace.RESUME_FACTOR
        free = self.disk_free(self.instance)
        refused = self._disk_retry is not None and self.clock.now() < self._disk_retry
        if refused or (minimum and free is not None and free < (needed if low else minimum)):
            left = 'the space left is not known' if free is None else f'{diskspace.size_text(free)} free'
            if refused and (free is None or free >= needed):
                text = f'Disk full: a file could not be saved ({left}). {diskspace.WHAT_TO_DO}'
            else:
                text = diskspace.low_text(free, minimum)
            self.svc['disk_low'] = {'since': iso(self.clock.now()), **(low or {}), 'message': text}
            return True
        if self._disk_dirty:
            self._reconcile_disk()
        self._disk_retry = None
        if low:
            self.svc.pop('disk_low', None)
            self.log.info('ORCHESTRATOR', 'Disk space is available again: work continues.', event='resumed')
        return False

    # Automatic cleanup (A02): these methods run in its thread.
    def _cleanup_holds(self):
        """Tasks that the cleanup must leave alone, or None when nothing may be removed."""
        if (self.stopping or self.svc.get('safe_mode') or self.svc.get('answer_journal_error')
                or self._unknown_processes or self.store.corrupt):
            return None
        return {*list(self.jobs), *list(self._process_holds), *list(self._held)}

    def _copy_is_merged(self, tid):
        """True only if the working copy of a finished task holds nothing that is not in the integration
        branch. The list of its changed files, which the reports read from the copy, is saved in its state."""
        task, p = self.task(tid), self.pipeline
        try:
            t = self.store.task(tid)
            if not task or not t:
                return False                    # no longer in the plan: its branch is not known
            rid, ib, sha = task['repository'], task['integration_branch'], t['integrated_sha']
            repo, d = p.repo_dir(tid), p.integration_dir(rid, ib)
            if (self.quarantined(rid, ib) or not (repo / '.git').is_dir() or not d.is_dir()
                    or (repo / '.git' / 'worktrees').exists()
                    or git_config_fingerprint(repo) != t.get('git_config_fp')):     # before any git command
                return False
            with process_scope(self.process_registry, '_cleanup', self.cleanup.stop):
                g = p.git(tid)
                if (g.incomplete_operation(repo) or not g.clean(repo) or not g.ancestor(repo, 'HEAD', sha)
                        or g.run(repo, 'for-each-ref', f'--no-merged={sha}', '--format=%(refname)', 'refs/heads', 'refs/stash')):
                    return False
                with p.clone_lock(d):
                    if not p.git('_integration').ancestor(d, sha, f'refs/heads/{ib}'):
                        return False
                files = sorted(g.diff_paths(repo, t['base'], sha)) if t.get('base') else None
        except (OrchestratorError, OSError, ValueError, KeyError):
            return False
        try:
            with self.store.lock:
                t = self.store.task(tid)        # an operator can have asked something in the meantime
                if t.get('status') != DONE or t.get('audit_request') or t.get('job'):
                    return False
                if files is not None and not isinstance(t.get('changed_files'), list):
                    t['changed_files'] = files
                    self.store.save_task(t)
        except (OSError, ValueError, AttributeError) as ex:
            return is_disk_full(ex)             # space matters more than the list of files in the reports
        return True

    def _cleanup_done(self, result):
        note = diskspace.cleanup_text(result)
        level, text = note or (None, None)
        # The sizes change all the time: the same warning is news only once.
        told = (result['limit'], result['kept'], result['problem']) if level == 'WARN' else None
        if note and (told != self._cleanup_told or result['copies'] or result['logs']):
            self.log.emit(level, 'CLEANUP', text, event='mode_note', summary=text)  # shown as it is in activity.log
        if result['stopped']:
            return                              # interrupted: nothing is known about the limit
        self._cleanup_told = told
        now = iso(self.clock.now())

        def record():
            old = self.svc.pop('disk_cleanup', None)
            if told:
                self.svc['disk_cleanup'] = {'since': (old or {}).get('since', now), 'message': text}
            if told or old:
                self.save_svc()
        self._acct.put(record)

    @contextmanager
    def _saves_kept(self):
        """While the result of a step is applied, a full disk does not interrupt it halfway: questions and
        services change in memory, and the refused writes go in the list given to the caller, which must
        raise them at the end. Only the main thread saves these two files."""
        refused = []

        def kept(save):
            def attempt():
                try:
                    save()
                except Exception as ex:
                    if not self._disk_error(ex):
                        raise
                    refused.append(ex)
            return attempt
        records = [(record, vars(record).get('save')) for record in (self.questions, self.services)]
        for record, _ in records:
            record.save = kept(record.save)
        try:
            yield refused
        finally:
            for record, own in records:
                if own is None:
                    del record.save  # the method of the class again
                else:
                    record.save = own

    def _save_finished(self):
        """Questions first: a saved task never waits for a question that is not saved."""
        self.questions.save()
        self.services.save()
        while self._unsaved:
            self.store.save_task(self._unsaved[0])
            self._unsaved.pop(0)

    def _reconcile_disk(self):
        """Same rules as the start after a crash, without a restart. Raises again if the disk is still full."""
        self._save_finished()
        journal = self.store.get('plan/journal.json', None)
        if journal:
            self._complete_plan_journal(journal)
        self.save_svc()
        self.recover_tasks()
        self._disk_dirty = False

    def _tick(self):
        if self._disk_dirty and self._check_disk():
            return self._wait_for_space()
        now = self.clock.now()
        if self._last_tick is not None:
            self.account_waits(now - self._last_tick)
        self._last_tick = now
        self.drain_accounting()
        self.reap()  # prima gli esiti, poi i comandi: le modifiche del piano trovano il punto sicuro (review rc1, M1)
        self.drain_accounting()
        self.refresh_process_holds()
        self.replay_answer()
        self._publish_quarantines()
        self.process_control()
        from .managed import check_drain
        check_drain(self)
        self.refresh_process_holds()
        self.store.tasks()  # aggiorna l'elenco dei file illeggibili prima di qualsiasi decisione
        if self.store.corrupt:
            self.enter_safe_mode('State files not readable: ' + ', '.join(sorted(self.store.corrupt))[:300])
        if not self.log.audit_ok:
            self.enter_safe_mode('The technical log cannot be written: the required records are not guaranteed', automatic=True)
            for job in self.jobs.values():
                job.cancel.set()
        elif (self.svc.get('safe_mode') or {}).get('automatic') and self.svc['safe_mode'].get('audit'):
            self.svc['safe_mode'] = None
            self.log.info('ORCHESTRATOR', 'The technical log can be written again: automatic protected mode ended', event='safe_mode_cleared')
        if self._check_disk():
            pass  # no new step, nothing written in the project folder
        elif not self.stopping and not self.svc.get('paused') and not self.svc.get('safe_mode') and not self.svc.get('answer_journal_error') and not self._unknown_processes:
            try:
                self.verify_installed_plan()
            except (OrchestratorError, OSError, ValueError, TypeError) as ex:
                self.enter_safe_mode(str(ex))
            else:
                if self.storage.ready:
                    self.storage.sync()
                settled = self._reload_config()
                self.quota.check()
                if settled:
                    if self.settle_mode():
                        self.mode_notes()
                    self.dispatch()
        self.drain_accounting()
        try:
            self.announce_approvals()
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            # Solo una riga del log attività: non ferma mai il coordinatore; si riprova al giro dopo
            # (le approvazioni restano visibili nel menu e in `ork questions`).
            pass
        self.update_status()
        self.cleanup.check(self.inline)
        self.mail.flush()
        self.heartbeat()
        self.reports()
        self.save_svc()

    def account_waits(self, dt):
        c = self.svc.setdefault('counters', {})
        st = self.svc.get('status')
        if st == SVC_WAITING_QUOTA:
            c['wait_quota_seconds'] = c.get('wait_quota_seconds', 0.0) + dt
        elif st == SVC_WAITING_HUMAN:
            c['wait_human_seconds'] = c.get('wait_human_seconds', 0.0) + dt

    # ------------------------------------------------------------------ scheduler
    def limits(self):
        lim = dict(self.config.data['limits'])
        lim.update(self.svc.get('budget_overrides') or {})
        return lim

    @staticmethod
    def _acquires(job):
        """The step only takes a version of outside work: no AI and no author slot (V52)."""
        return job.step == STEP_DEVELOP and external.is_external(job.task)

    def budget_reason(self, step):
        """Limite raggiunto per un passo che consuma agenti (None se si può procedere)."""
        found = self._budget(step)
        return found[0] if found else None

    def _budget(self, step):
        """(testo, frase inglese per l'utente) del limite raggiunto, o None."""
        if step not in AGENT_STEPS:
            return None
        lim = self.limits()
        w = self.window()
        c = self.svc.get('counters', {})
        scope = w if lim.get('window_hours') else c
        if lim.get('development_hours') is not None and step == STEP_DEVELOP and scope.get('development_seconds', 0) >= lim['development_hours'] * 3600:
            return (f"development time limit of {lim['development_hours']} h reached",
                    f"the development time limit of {lim['development_hours']} h is reached")
        if lim.get('reviews') is not None and step in REVIEWS and scope.get('reviews', 0) + sum(j.step in REVIEWS for j in self.jobs.values()) >= lim['reviews']:
            return f"limit of {lim['reviews']} reviews reached", f"the limit of {lim['reviews']} reviews is reached"
        sessions = scope.get('sessions', 0) if scope is w else sum((c.get('sessions') or {}).values())
        if lim.get('agent_sessions') is not None and sessions + sum(j.step in AGENT_STEPS and not self._acquires(j) for j in self.jobs.values()) >= lim['agent_sessions']:
            return (f"limit of {lim['agent_sessions']} sessions reached",
                    f"the limit of {lim['agent_sessions']} AI sessions is reached")
        if lim.get('cost_usd') is not None and scope.get('cost_usd', 0.0) >= lim['cost_usd']:
            return f"spending limit of {lim['cost_usd']} USD reached", f"the spending limit of {lim['cost_usd']} USD is reached"
        if lim.get('session_wall_hours') is not None and self.clock.now() - self.svc.get('started', self.clock.now()) >= lim['session_wall_hours'] * 3600:
            return (f"session time limit of {lim['session_wall_hours']} h reached",
                    f"the engine has run for the {lim['session_wall_hours']} h allowed")
        return None

    def quarantined(self, rid, branch):
        return (self.svc.get('quarantined') or {}).get(f'{rid}:{branch}')

    def _branch_hold(self, rid, branch):
        hold = self.quarantined(rid, branch)
        if not hold:
            return None
        if hold.get('pending_tasks') and not hold.get('question'):
            return Hold(WAITING_SERVICE, f'checking branch {branch}',
                        f'waits for the version of branch {branch} to be checked automatically')
        return Hold(WAITING_SERVICE, f'branch {branch} in quarantine',
                    f'waits: branch {branch} must be checked first, see the open questions')

    @staticmethod
    def _branch_version(g, d, branch, online, *, fetch=False):
        """Use the same source as Pipeline.integration_head, including local-only projects."""
        if not online:
            return g.sha(d)
        if fetch:
            g.fetch(d)
        return g.remote_ref(d, branch)

    def _quarantine_head(self, rid, branch):
        """Snapshot the clone for the question without fetching another version."""
        d = self.pipeline.integration_dir(rid, branch)
        lock = self.pipeline.clone_lock(d)
        if not lock.acquire(blocking=False):
            raise CloneBusy('The integration clone is in use')
        try:
            if not d.exists():
                return None
            online = self.config.repo(rid).get('push', True)
            return self._branch_version(self.pipeline.git('_integration'), d, branch, online)
        finally:
            lock.release()

    def _publish_quarantines(self):
        """Retry pending reports once per turn, including after a restart."""
        if self._unknown_processes or self.svc.get('answer_journal_error'):
            return
        for key, hold in (self.svc.get('quarantined') or {}).items():
            blocked = hold.get('pending_tasks')
            if not blocked and 'head' in hold and hold['head'] is None:
                # Earlier builds could publish a question during contention. Give a verified
                # version a fresh number so an answer already in the inbox cannot accept it.
                old = self.questions.get(hold.get('question'))
                # The replacement may already be saved if the service stopped before save_svc.
                if old and old['status'] in (OPEN, WITHDRAWN) and not old.get('sha'):
                    blocked = old.get('blocked_tasks')
            if not blocked:
                continue
            rid, branch = key.split(':', 1)
            if any(self.task(tid)['repository'] == rid for tid in self._process_holds):
                continue
            try:
                head = self._quarantine_head(rid, branch)
            except (OrchestratorError, OSError) as ex:
                if self._disk_error(ex):
                    raise
                continue  # Another step owns the clone or the read failed. Keep any open question.
            # A failure during initial setup can require a person before a branch even exists.
            # For a tracked branch a missing reference must never create a versionless question.
            if not head and (hold.get('question') or self.store.integration(rid, branch)):
                continue
            version = f', version {head[:12]}' if head else ''
            q, _ = self.questions.ask(task=None, recipient=self.config.route_question('technical'), kind='quarantine',
                                      topic='quarantine', values={'branch': f'{branch} ({rid}{version})'},
                                      problem=f'Branch {branch} ({rid}) in quarantine: {hold["reason"]}',
                                      blocked=blocked, category='technical', branch=branch, sha=head, quarantine=key)
            # The activity and email alerts direct the operator to the open question.
            announce = hold.get('question') != q['id']
            hold.update(question=q['id'], head=q['sha'])
            hold.pop('pending_tasks', None)
            self.save_svc()
            if announce:
                self.log.critical('INTEGRATOR', f'Branch {branch} of {rid} is on hold. {hold["reason"]}',
                                  task=blocked[0], event='quarantine', question=q['id'])
                self.announce(q)
                self.notify('safe_mode', f'quarantine:{key}:{q["id"]}', f'{q["id"]}: {q["summary"]}')

    def deps_state(self, task, states, probe=True):
        """(soddisfatte, motivo). Il codice delle dipendenze deve essere nella base del task."""
        kind, why = self._deps(task, states, probe)
        return kind is None, why

    def _deps(self, task, states, probe):
        """(None | 'dep' | 'unchecked', motivo). 'unchecked': dipendenze completate, base non ancora verificata."""
        reasons, unchecked = [], None
        for d in task.get('depends_on', []):
            if d in self._process_holds:
                reasons.append(f'{d}: earlier processes may still be running')
                continue
            ds = states.get(d)
            dt = self.task(d)
            if dt and dt.get('status') == 'manual':
                if not (ds and ds.get('status') == DONE):
                    reasons.append(f'{d} (manual task) not completed')
                continue
            # The merge step changes the state in memory before its result is collected and saved. Until then the step
            # of this task could not see the merge, and would go on with its old base (F06).
            merging = d in self.jobs and self.jobs[d].step != STEP_AUDIT
            if not ds or ds.get('status') != DONE or merging:
                reasons.append(f'{d} not completed')
                continue
            sha = ds.get('integrated_sha')
            if dt and (dt['repository'] != task['repository']):
                continue
            key = (task['repository'], task['integration_branch'], sha)
            if key not in self._branch_cache:
                if not probe:
                    unchecked = unchecked or f'the starting version for {d} is not checked yet'
                    continue
                try:
                    self._branch_cache[key] = bool(sha) and self.pipeline.contains(task['repository'], task['integration_branch'], sha)
                except Exception as ex:
                    self.log.debug('SCHEDULER', f"{task['id']}: check of the starting version failed ({ex})", task=task['id'])
                    return 'dep', f'check of the starting version for {d} failed'
            if not self._branch_cache[key]:
                reasons.append(f"the code of {d} ({(sha or '-')[:12]}) is missing from {task['integration_branch']}")
        if reasons:
            return 'dep', '; '.join(reasons)
        return ('unchecked', unchecked) if unchecked else (None, '')

    def display_status(self, task, states):
        """Stato leggibile e motivo per ogni task, anche non avviato."""
        s = states.get(task['id'])
        st = task.get('status', 'approved')
        if task['id'] in self._process_holds:
            return BLOCKED_TECHNICAL, 'Earlier processes may still be running (goes on by itself)'
        if s and s.get('status') == DONE:
            return DONE, f"merged {(s.get('integrated_sha') or '')[:12]}"
        if st == 'suspended' or (s and s.get('status') == SUSPENDED):
            return SUSPENDED, (s or {}).get('suspended_reason') or 'suspended in the plan'
        if st == 'manual':
            return PENDING, 'manual task, done by a person'
        if st == 'proposed':
            return PENDING, 'proposal not approved: it cannot start'
        if s and s.get('status') in (BLOCKED_HUMAN, BLOCKED_TECHNICAL):
            b = s.get('blocked') or {}
            q = self.questions.get(b.get('question'))
            return s['status'], f"{b.get('question') or ''} {block_reason(b, q and self.questions.for_file(q))}".strip()
        if task['id'] in self.jobs:
            others = [x for x in ((s or {}).get('batch') or {}).get('tasks') or [] if x != task['id']]
            grouped = self.jobs[task['id']].step == STEP_INTEGRATE and s.get('batch') if s else None
            return RUNNING_STATUS[self.jobs[task['id']].step], 'running' if not grouped else (
                f"running in group {s['batch']['n']}" + (f" with {', '.join(others)}" if others else ''))
        if s and s.get('status') in (WAITING_SERVICE, WAITING_BUDGET):
            return s['status'], english_reason(s.get('waiting_reason'))
        ok, why = self.deps_state(task, states, probe=False)
        if not ok:
            blocked_dep = any((states.get(d) or {}).get('status') in (BLOCKED_HUMAN, BLOCKED_TECHNICAL, SUSPENDED)
                              for d in task.get('depends_on', []))
            return (BLOCKED_DEPENDENCY if blocked_dep or 'is missing from' in why else PENDING), why
        missing = self.missing_approvals(task, 'start')
        if missing:
            return BLOCKED_HUMAN, 'approvals missing: ' + ', '.join(missing)
        if s:
            if s.get('step') == STEP_DEVELOP and (s.get('verdict') in ('CHANGES_REQUIRED', 'VERIFICATION_PENDING') or s['counters'].get('validation_failures') or s.get('validation_progress')):
                return FIXING, 'corrections after the review or the checks'
            return READY, f"next step: {s.get('step')}"
        return READY, 'ready to start'

    def _parked(self, task):
        """Not approved to run (suspended, back to a proposal, no longer in the plan): no new step will
        start, so only a step still running counts for the other tasks."""
        return task is None or (task['id'] not in self.jobs and task.get('status', 'approved') != 'approved')

    def candidates(self, states):
        """Task avviabili per stato proprio, nell'ordine dello scheduler: [(tid, task, stato, passo)]."""
        order = self.config.data['scheduling']['step_order']
        cands = []
        for task in self.tasks():
            tid = task['id']
            if task.get('status', 'approved') != 'approved' or tid in self.jobs or tid in self._held:
                continue
            s = states.get(tid)
            if s and s.get('redevelop_pending') and not self._git_pending(s):
                continue
            if s and s.get('status') in (DONE, BLOCKED_HUMAN, BLOCKED_TECHNICAL, SUSPENDED):
                continue
            if any(q.get('task') == tid for q in self.questions.items(OPEN)) and s and s.get('status') != READY:
                continue
            step = s['step'] if s else STEP_DEVELOP
            started = bool(s and s.get('started'))
            cands.append(((order.index(step) if step in order else 9, priority_rank(self.plan, task), 0 if started else 1, tid),
                          task, s, step))
        cands.sort(key=lambda x: x[0])
        return [(key[-1], task, s, step) for key, task, s, step in cands]

    def selection(self, states, probe=True):
        """The one place that decides what can start now: (tid, task, state, step, Hold or None), in order.

        `dispatch` starts the tasks without a Hold while it iterates, so each decision sees the steps just
        started. Status and progress read the same decisions with ``probe=False``: no Git, no AI service."""
        anc = self.plan_ancestors()
        workers = self.config.data['workers']
        for tid, task, s, step in self.candidates(states):
            if self.stopping:
                return
            if tid in self.jobs:
                continue  # started a moment ago in the group of another task (B01)
            running_steps = [j.step for j in self.jobs.values()]
            with self._as_team(self.quota.team(task, s, step)[0]):
                hold = (self.blocking_reason(task, s, step, states, anc, running_steps, workers, probe)
                        or (None if external.is_external(task) else self.quota_hold(s, step, probe)))
            yield tid, task, s, step, hold

    def plan_ancestors(self):
        return ancestors(self.plan) if self.plan else {}

    def waiting_tasks(self, states=None):
        """{task: 'waits ...'} for the ready tasks held by a conflict or by a limit, in scheduler order.
        Empty when the engine starts nothing for another reason (pause, protection, stop)."""
        if (self.stopping or self.svc.get('status') == SVC_STOPPED or self.svc.get('paused') or self.svc.get('safe_mode')
                or self.svc.get('disk_low') or self.svc.get('answer_journal_error') or self._unknown_processes):
            return {}
        states = self.store.tasks() if states is None else states
        return {tid: hold.message for tid, _, _, _, hold in self.selection(states, probe=False)
                if hold and hold.message}

    def _apply_redevelops(self, states):
        for task in self.tasks():
            tid = task['id']
            if task.get('status', 'approved') != 'approved' or tid in self.jobs or tid in self._held:
                continue
            s = states.get(tid)
            # Il passo proprietario deve prima riconciliare il journal Git.
            if s and s.get('redevelop_pending') and not self._git_pending(s):
                result = self.cmd_redevelop(tid, s['redevelop_pending']['reason'])
                if result['ok']:
                    states[tid] = self.store.task(tid)
                elif tid not in self._redevelop_skipped:
                    self.log.warn('TASK', f"{tid}: redevelop is waiting, {result['error']}",
                                  task=tid, event='redevelop_skipped')
                    self._redevelop_skipped.add(tid)

    def dispatch(self):
        states = self.store.tasks()
        self._branch_cache = {}
        self._apply_redevelops(states)
        for tid, task, s, step, hold in self.selection(states):
            if hold:
                if hold.kind == WAITING_BUDGET and self.svc.get('budget_notified') != hold.text:
                    self.svc['budget_notified'] = hold.text
                    self.log.warn('BUDGET', f'Authorized limit reached: {hold.text}; work waits', event='budget_reached')
                    self.notify('budget', f'budget:{hold.text}', f'Limit reached: {hold.text}. The AI assistants wait, the service is running.')
                if hold.kind in (WAITING_SERVICE, WAITING_BUDGET) and (not s or s.get('status') != hold.kind or s.get('waiting_reason') != hold.text):
                    s = s or new_task_state(tid)
                    s.update(status=hold.kind, waiting_reason=hold.text)
                    if hold.delay:
                        s['development_wait'] = hold.delay
                    self.store.save_task(s)
                    states[tid] = s
                continue
            if s is None:
                s = new_task_state(tid)
                self.log.info('SCHEDULER', f"{tid}: selected ({task.get('priority')}, {task.get('stream')}): dependencies done, no conflict",
                              task=tid, event='selected')
            elif s.get('status') in (WAITING_SERVICE, WAITING_BUDGET):
                self.log.info('SCHEDULER', f'{tid}: resumed by itself ({step})', task=tid, event='resumed')
            group = self.batches.form(task, s, states) if step == STEP_INTEGRATE else None
            if group:
                states.update(self.launch_group(group))
                continue
            self.launch(task, s, step)
            states[tid] = s
        self._dispatch_audits(states)

    def _dispatch_audits(self, states):
        """Reviews of merged tasks (V36), with what the other tasks leave free: they hold nothing back."""
        for tid, s in states.items():
            req, task = s.get('audit_request'), self.task(tid)
            if not req or s.get('status') != DONE or tid in self.jobs or tid in self._held or self.stopping:
                continue
            aid = req['agent']
            if not task or 'review' not in (self.config.agents.get(aid) or {}).get('capabilities', ()):
                self._audit_failed(s, 'the task is no longer in the plan' if not task else f'"{aid}" can no longer review')
                self.store.save_task(s)
                continue
            hold = self._audit_hold(task, aid)
            if hold is None:
                self.launch(task, s, STEP_AUDIT)
            elif req.get('waiting') != hold.message:
                req['waiting'] = hold.message
                self.store.save_task(s)

    def _audit_hold(self, task, agent):
        rid, ib = task['repository'], task['integration_branch']
        if self.process_blocker(task) is not None:
            return Hold('conflict', 'process', 'waits: an earlier process has not ended yet')
        branch_hold = self._branch_hold(rid, ib)
        if branch_hold:
            return branch_hold
        if not self.services.usable(f'network:{rid}'):
            return Hold(WAITING_SERVICE, 'network', f'waits: the repository {rid} cannot be reached')
        return self._agent_hold(agent, STEP_AUDIT, self._agent_lane(agent))

    def _audit_failed(self, s, why):
        self.pipeline.audit_over(s, error=why[:500])
        text = f"{s['id']}: the review after the merge could not be done: {why[:500]}. The merge was not changed."
        self.log.warn('REVIEW', text, task=s['id'], agent=s['audits'][-1]['agent'], event='audit_failed', summary=text)

    def quota_hold(self, s, step, probe=True):
        """Hold while the author has less than `min_remaining_percent` left.
        ``probe=False``: only a wait already recorded, no question to the AI service."""
        if step != STEP_DEVELOP or (s or {}).get('protocol_recovery') is not None:
            return None
        agent = self.role_agent(AGENT_STEPS[step])
        minimum = (self.config.agents[agent].get('quota') or {}).get('min_remaining_percent')
        if not minimum:
            return None
        now = self.clock.now()
        delay = (s or {}).get('development_wait') or {}
        if (delay.get('agent') != agent or delay.get('minimum') != minimum
                or delay.get('next_attempt', 0) <= now):
            wait = self.adapter(agent).development_wait(now) if probe else None
            delay = None
            if wait:
                delay = dict(agent=agent, minimum=minimum, next_attempt=float(wait.reset_at) + 60,
                             detail=f'{agent} {wait.detail} · {describe(wait.reset_at.windows)}')
        if not delay:
            return None
        when = iso(delay['next_attempt'])
        return Hold(WAITING_SERVICE, f"{delay['detail']} · next attempt {when}",
                    f'waits: {agent} is close to its usage limit; next attempt at {when}', delay)

    def _step_lane(self, task, step, running_steps, workers, s=None):
        """Hold se i posti per questo tipo di passo sono occupati."""
        if step == STEP_DEVELOP and external.is_external(task):
            if any(self._acquires(j) for j in self.jobs.values()):
                return Hold('busy', 'another version is being taken', 'waits: the version of another task is being taken')
        elif step == STEP_DEVELOP:
            limit = int(workers.get('development', 1))
            if running_steps.count(step) - sum(self._acquires(j) for j in self.jobs.values()) >= limit:
                return Hold('busy', 'development workers busy', f'waits for a free development slot (limit: {limit})')
        elif step == STEP_PUBLISH:
            limit = int(workers.get('validation', 1))
            if self.batches.slots(running_steps) >= limit:
                return Hold('busy', 'checks busy', f'waits for a free test slot (limit: {limit})')
        elif step == STEP_INTEGRATE:
            for j in self.jobs.values():
                if j.step == step and j.task['repository'] == task['repository']:
                    return Hold('busy', 'one merge at a time in each repository', self.batches.waits(j) or
                                f"waits for {j.tid}: only one task at a time is merged into {task['repository']}")
            held = self.batches.hold(task, s, running_steps, workers)
            if held:
                return Hold('busy', *held)
        return None

    def _agent_lane(self, agent):
        """Hold se l'agente ha già tutte le sessioni occupate."""
        if agent is None:
            return None
        limit = int(self.config.agents[agent].get('max_sessions', 1))
        if sum(j.agent == agent for j in self.jobs.values()) < limit:
            return None
        return Hold('busy', f'{agent} busy', f'waits: {agent} is busy with other tasks (limit: {limit} at a time)')

    def blocking_reason(self, task, s, step, states, anc, running_steps, workers, probe=True):
        """Hold se il task non può partire ora, altrimenti None. Non modifica nulla."""
        tid = task['id']
        rid, ib = task['repository'], task['integration_branch']
        holder = self.process_blocker(task)
        if holder is not None:
            whose = 'an earlier step of this task' if holder == tid else holder
            return Hold('conflict', 'Earlier processes may still be running',
                        f'waits: a process left by {whose} has not ended yet')
        branch_hold = self._branch_hold(rid, ib)
        if branch_hold:
            return branch_hold
        agent = self.pipeline.agent_for(step, s, task)
        role = AGENT_STEPS.get(step) if agent else None
        step_lane = self._step_lane(task, step, running_steps, workers, s)
        agent_lane = self._agent_lane(agent)
        unverified = None
        if not (s and s.get('integration_journal')):
            # A dependency Git probe may launch several durably tracked
            # subprocesses. Do not start it simply to learn that no worker
            # can accept this candidate. The cache is still tick-scoped and
            # a real probe is mandatory before dispatch when capacity returns.
            lane = agent_lane or step_lane
            kind, why = self._deps(task, states, probe and not lane)
            if kind == 'unchecked' and lane:
                unverified = lane
            elif kind:
                return Hold('dep', why)
            if self.missing_approvals(task, 'start'):
                return Hold('approval', 'missing approvals')
        if not (s and s.get('started')):
            if any(q.get('task') == tid for q in self.questions.items(OPEN)):
                return Hold('question', 'open question')
            # limite di candidati in attesa di review quando il reviewer non è disponibile
            pending_review = {x['id'] for x in states.values() if x.get('step') in (STEP_PUBLISH, STEP_REVIEW)
                              and x.get('status') not in (DONE, SUSPENDED) and not self._parked(self.task(x['id']))}
            pending_review.update(j.tid for j in self.jobs.values() if j.step in (STEP_DEVELOP, STEP_PUBLISH, STEP_REVIEW))
            reviewer = self.role_agent('reviewer')
            if (unverified is None and len(pending_review) >= workers.get('max_unreviewed_candidates', 1)
                    and (not self.services.usable(reviewer) or self.quota.hold(reviewer))):
                return Hold(WAITING_SERVICE, 'too many candidates waiting for a review',
                            f"waits: {', '.join(sorted(pending_review))} must be reviewed first and {reviewer} is not available")
        # conflitti con i task attivi (avviati e non completati), salvo dipendenza esplicita
        blockers = []
        for other_id, o in states.items():
            if other_id == tid or (not o.get('started') and other_id not in self.jobs) or o.get('status') == DONE:
                continue
            ot = self.task(other_id)
            if not ot or other_id in anc.get(tid, set()) or tid in anc.get(other_id, set()):
                continue
            # A suspended task keeps its work but does not reserve its scope (V34). A process left
            # by its last step still does: see process_blocker above.
            if self._parked(ot) or (o.get('status') == SUSPENDED and other_id not in self.jobs):
                continue
            # Running jobs always reserve their scope. Between previously started idle
            # tasks, choose the scheduler's first candidate, not a mutual deadlock.
            if (other_id in self.jobs or not (s and s.get('started'))) and task_conflicts(task, ot):
                blockers.append(ot)
        if blockers:
            return Hold('conflict',
                        '; '.join(f"conflict with active task {ot['id']}: " + '; '.join(task_conflicts(task, ot)) for ot in blockers),
                        'waits ' + '; and '.join(f"for {ot['id']}: {conflict_text(task, ot)}" for ot in blockers))
        if unverified:
            return unverified
        net = f'network:{rid}'
        if not self.services.usable(net):
            return Hold(WAITING_SERVICE, f'the network to {rid} is not available', f'waits: the repository {rid} cannot be reached')
        held = self._agent_hold(agent, step, agent_lane) if role else None
        if held:
            return held
        if step_lane:
            return step_lane
        if step == STEP_INTEGRATE and self.missing_approvals(task, 'integrate'):
            return Hold('approval', 'approvals for the merge are missing')
        return None

    def _agent_hold(self, agent, step, agent_lane):
        """Hold if this agent cannot start a step now: its service, its usage limit, its sessions, the budget."""
        if not self.services.usable(agent):
            why = {WAITING_QUOTA: 'has reached its usage limit',
                   REQUIRES_HUMAN: 'needs your attention, see the open questions',
                   }.get(self.services.get(agent)['status'], 'is not available')
            return Hold(WAITING_SERVICE, f'{agent} {self.services.status(agent)}', f'waits: {agent} {why}')
        held = self.quota.hold(agent)
        if held:
            return Hold(WAITING_SERVICE, f'{agent}: usage limit of the project reached',
                        f'waits: {agent} has reached the usage limit set for this project; its quota resets '
                        f'{self.quota.when(held)}')
        if agent_lane:
            return agent_lane
        limit = self._budget(step)
        return Hold(WAITING_BUDGET, limit[0], f'waits: {limit[1]}') if limit else None

    # ------------------------------------------------------------------ esecuzione
    def launch_group(self, group):
        """Start the merge of a group (B01). Each task has its own running step, so that every request, a stop and a
        restart treat it like any other; the step of the first one does the work for all. {task: state}."""
        ids = group.ids
        for _, s in group.members:
            s['batch'] = {'n': group.n, 'tasks': ids, 'phase': group.phase}
            s.pop('batch_left', None)
        self.batches.started(group)
        for task, s in group.members[1:]:
            self.launch(task, s, STEP_INTEGRATE, lead=ids[0])
        self.launch(*group.members[0], STEP_INTEGRATE, group=group)     # last: its thread finds the others ready
        return {task['id']: s for task, s in group.members}

    def launch(self, task, s, step, group=None, lead=None):
        tid = task['id']
        audit = step == STEP_AUDIT      # V36: the task stays completed
        if audit:
            team, why, agent = self.quota.roles(), {}, s['audit_request']['agent']
            s['audit_request'].pop('waiting', None)
        else:
            if step == STEP_REVIEW:
                self.pipeline.settle_second(s)
            team, why = self.quota.team(task, s, step)
            with self._as_team(team):
                agent = self.pipeline.agent_for(step, s, task)
        if agent:
            self.services.note_attempt(agent)
        self.quota.note(s, step, agent, team, why)
        if not s.get('started') and 'autonomy' not in s:
            # V06: il livello in vigore all'avvio resta per questo task anche se cambia dopo.
            s['autonomy'] = self.config.data.get('autonomy')
        if not audit:
            s.update(status=RUNNING_STATUS[step], step=step)
        s.pop('waiting_reason', None)
        s.pop('development_wait', None)
        s['job'] = {'step': step, 'started': self.clock.now(), 'pid': None, 'process_registry': True}
        self.store.save_task(s)
        job = Job(tid, step, task, s, self.clock.monotonic(), threading.Event(), agent=agent)
        job.extra['service_generations'] = {sid: self.services.get(sid).get('generation', 0)
                                            for sid in (agent, f"network:{task['repository']}") if sid}
        job.extra['roles'] = team
        if group:
            job.extra['group'] = group
        elif lead:
            job.extra['lead'] = lead
        self.jobs[tid] = job
        self.log.info('SCHEDULER', f'{tid}: step {step} started' + (f' with {agent}' if agent else ''), task=tid, agent=agent, event='step_start',
                      step='acquire' if self._acquires(job) else step)
        if lead:
            pass  # done by the step of ``lead``, see ``_end_group``
        elif self.inline:
            self._run_job(job)
        else:
            job.thread = threading.Thread(target=self._run_job, args=(job,), name=f'job-{tid}', daemon=True)
            job.thread.start()

    def _run_job(self, job):
        cancel = job.cancel
        if self.cancel_all.is_set():
            cancel.set()
        self._step.roles = job.extra.get('roles')
        group = job.extra.get('group')
        try:
            with process_scope(self.process_registry, job.tid, cancel):
                if group:
                    group.run(self.pipeline, cancel)
                else:
                    self.pipeline.run_step(job.task, job.state, job.step, cancel)
            job.outcome = ('ok', None) if group is None else group.outcomes.get(job.tid, ('ok', None))
        except (Interrupted, StopRequested) as ex:
            job.outcome = ('interrupted', ex)
        except ProcessRegistryError as ex:
            job.outcome = ('process_registry', ex)
        except (TaskBlocked, ServiceWait, ServiceHuman, BranchQuarantine) as ex:
            job.outcome = (type(ex).__name__, ex)
        except Exception as ex:  # nessun errore di un passo diventa un arresto del coordinatore
            job.outcome = ('unexpected', ex)
            job.extra['traceback'] = traceback.format_exc()
        finally:
            self._step.roles = None  # without threads the next step runs in this one
        if job.outcome[0] not in ('ok', 'interrupted') and self._disk_error(job.outcome[1]):
            job.outcome = ('disk_full', job.outcome[1])
        if group:
            self._end_group(group, job)

    def _end_group(self, group, lead):
        """The step of the first task ended: so do those of the others. A problem that is not of one task (a stop, the
        network, the branch) is told once, and the others go back to the queue."""
        for task, t in group.members:
            tid = task['id']
            if tid not in group.outcomes and not t.get('integration_journal'):
                t.pop('batch', None)
            if tid != lead.tid:
                self.jobs[tid].outcome = group.outcomes.get(tid) or (
                    'interrupted', Interrupted(f'group {group.n} did not finish; the task is in the queue again'))

    def reap(self):
        for tid, job in list(self.jobs.items()):
            if job.thread is not None and job.thread.is_alive():
                if self.cancel_all.is_set():
                    job.cancel.set()
                continue
            if job.outcome is None:
                continue
            del self.jobs[tid]
            if job.agent:
                self.quota.due = 0.0  # it has just used some of its quota: look before the next step
            if job.extra.get('group'):
                self.batches.finished(job.extra['group'])
            if job.outcome[0] == 'disk_full':
                self._disk_retry = self.clock.now() + diskspace.RETRY_SECONDS
            self.apply_outcome(job)

    def apply_outcome(self, job):
        with self._saves_kept() as refused:
            self._apply_outcome(job, refused)

    def _apply_outcome(self, job, refused):
        t, task = job.state, job.task
        tid = task['id']
        kind, ex = job.outcome
        merged = {k: t.get(k) for k in ('status', 'step', 'blocked')} if job.step == STEP_AUDIT else {}
        if merged and kind not in ('ok', 'interrupted', 'disk_full', 'ServiceWait', 'ServiceHuman'):
            # No question for work already merged: the request ends with its reason.
            if t.get('audit_request'):
                self._audit_failed(t, str(ex) or type(ex).__name__)
            kind, ex = 'ok', None
        dur = self.clock.monotonic() - job.started
        key = None if self._acquires(job) or job.extra.get('lead') else SECONDS_KEY.get(job.step)
        if key:
            self.count(key, dur)
        t['job'] = None
        agent_ok = True
        if kind == 'ok':
            t['counters']['errors'] = 0
            if t.get('status') != DONE:
                t['status'] = READY
        elif kind == 'disk_full':
            # Not a fault of the task: no error counted, no question. The step starts again from what was
            # saved, as after a crash; the files already written by the agent are kept.
            agent_ok = False
            saved = self.store.task(tid)
            if saved and saved.get('started') == t.get('started'):
                t = saved  # otherwise the clone was created, but its record was not saved
            t.update(job=None, status=READY)
            self.log.warn('TASK', f'{tid}: the disk is full, the step {job.step} will be repeated ({str(ex)[:500]})',
                          task=tid, event='interrupted')
        elif kind == 'interrupted':
            t['status'] = READY
            self.log.info('TASK', f'{tid}: {ex}', task=tid, event='interrupted')
        elif kind == 'process_registry':
            # Residual records hold the affected clone; if no record remains,
            # repeated registry setup failures have a finite retry budget.
            agent_ok = False
            t['counters']['errors'] = t['counters'].get('errors', 0) + 1
            self.log.warn('PROCESS', f'{tid}: {ex}', task=tid, event='process_registry_error')
            if t['counters']['errors'] >= 3:
                self.block(t, 'technical', str(ex), {'topic': 'process_registry'}, save=False)
            else:
                t['status'] = READY
        elif kind == 'TaskBlocked':
            self.block(t, ex.kind, ex.reason, ex.question, ex.category, save=False)
        elif kind == 'ServiceWait':
            agent_ok = ex.sid != job.agent
            status = {'quota': WAITING_QUOTA, 'rate_limit': WAITING_RATE_LIMIT}.get(ex.kind, TEMPORARILY_UNAVAILABLE)
            backoff = (self.config.agents.get(ex.sid, {}).get('quota') or {}).get('backoff_seconds') if ex.sid in self.config.agents \
                else self.config.data.get('network', {}).get('outage_backoff_seconds', [600, 1200, 1800, 3600])
            self.services.temporary(ex.sid, status, ex.reason, ex.reset_at, backoff, tid)
            t.update(status=WAITING_SERVICE, waiting_reason=f'{ex.sid}: {ex.kind}')
        elif kind == 'ServiceHuman':
            agent_ok = ex.sid != job.agent
            if self.services.requires_human(ex.sid, ex.reason, tid):
                words = assistant(ex.sid, self.config.agents.get(ex.sid))
                missing = re.search(r'Program not found: (.+?)\. Check', ex.reason)
                if missing:
                    words['program'] = missing.group(1)
                q, new = self.questions.ask(task=None, recipient=self.config.route_question('technical'), kind='service',
                                            topic=f'service_{ex.kind}', values=words,
                                            problem=f'The service {ex.sid} needs a person: {ex.reason}',
                                            blocked=[tid], category='technical')
                q['service'] = ex.sid
                self.questions.save()
                if new:
                    self.announce(q)
                    self.notify('service_requires_human', f'svc:{ex.sid}:{q["id"]}', f'{q["id"]}: {q["summary"]}')
            t.update(status=WAITING_SERVICE, waiting_reason=f'{ex.sid}: needs a person')
        elif kind == 'BranchQuarantine':
            qkey = f'{ex.repo}:{ex.branch}'
            # Protect the branch before saving the finished step. A concurrent step can still
            # own the clone, so keep the previous question and its version until we can read it.
            hold = self.svc.setdefault('quarantined', {}).setdefault(qkey, {'since': iso(self.clock.now())})
            hold['reason'] = ex.reason
            if tid not in hold.setdefault('pending_tasks', []):
                hold['pending_tasks'].append(tid)
            self.save_svc()
            t['status'] = READY if t.get('status') != DONE else DONE
        else:
            t['counters']['errors'] = t['counters'].get('errors', 0) + 1
            detail = job.extra.get('traceback') or str(ex)
            self.log.error('TASK', f'{tid}: error in the step {job.step}: {ex}', task=tid, event='step_error', detail=detail[-4000:])
            if kind == 'unexpected' or t['counters']['errors'] >= 3:
                self.block(t, 'technical', f'Error in the step {job.step}: {type(ex).__name__}: {ex}', {
                    'context': detail[-3000:], 'topic': 'missing_program' if isinstance(ex, CommandNotFound) else 'step_error',
                    'values': {'program': str(ex).removeprefix('Program not found: ').split('. Check', 1)[0],
                               'step': 'while a version of the outside work was being taken' if self._acquires(job)
                               else STEP_WORDS.get(job.step)}}, save=False)
            else:
                t['status'] = READY
        if job.agent and agent_ok and kind not in ('interrupted',):
            self.services.success(job.agent, job.extra.get('service_generations', {}).get(job.agent))
        if kind not in ('ServiceWait',) or (ex and not ex.sid.startswith('network:')):
            net = f"network:{task['repository']}"
            if self.services.get(net)['status'] != AVAILABLE and kind == 'ok':
                self.services.success(net, job.extra.get('service_generations', {}).get(net))
        pending = (self.store.task(tid) or {}).get('redevelop_pending')
        applied = False
        if pending and t.get('status') == DONE:
            t.pop('redevelop_pending', None)
            self.log.warn('TASK', f'{tid}: already merged, redevelop does not apply',
                          task=tid, event='redevelop_superseded')
        elif pending:
            t['redevelop_pending'] = pending
            if not self._git_pending(t):
                self._reset_development(t, pending['reason'])
                applied = True
        if merged:
            t.update(merged)
            t.pop('waiting_reason', None)
        try:
            if refused:
                raise refused[0]  # the task is never saved before its question
            self.store.save_task(t)
        except OSError as save_error:
            if is_disk_full(save_error):
                self._unsaved.append(t)  # the work of an agent is not repeated for this
            raise
        if applied:
            self._redevelop_applied(tid)
        if t.get('status') == DONE:
            self.cleanup.request()
        self._last_report = 0.0

    def _redevelop_applied(self, tid):
        self._redevelop_skipped.discard(tid)
        self.log.info('TASK', f'{tid}: waiting request applied, back to development',
                      task=tid, event='redevelop_applied')

    def block(self, t, kind, reason, question=None, category='technical', save=True):
        tid = t['id']
        task = self.task(tid) or {}
        question = question or {}
        recipient = self.config.route_question(category if kind == 'human' else 'technical')
        q, new = self.questions.ask(task=tid, recipient=recipient, kind=question.get('kind', 'decision' if kind == 'human' else 'technical_block'),
                                    problem=reason, context=question.get('context', ''), alternatives=question.get('alternatives'),
                                    recommendation=question.get('recommendation', ''), consequences=question.get('consequences', f'{tid} is on hold; independent tasks continue.'),
                                    phase=t.get('step'), branch=t.get('branch'), sha=t.get('expected_head'), category=category,
                                    topic=question.get('topic') or question.get('kind'), values=question.get('values'),
                                    choices=question.get('choices'))
        status = BLOCKED_HUMAN if kind == 'human' else BLOCKED_TECHNICAL
        resume = t.get('step') or STEP_DEVELOP
        if question.get('kind') in ('agent_stop', 'reviewer_stop', 'review_loop', 'regate_exhausted'):
            resume = STEP_DEVELOP
        t.update(status=status, blocked={'kind': kind, 'reason': reason[:2000], 'question': q['id'], 'since': iso(self.clock.now()), 'resume_step': resume})
        self.log.warn('TASK', f'{tid}: {"a decision is needed" if kind == "human" else "technical problem of this task only"}; question {q["id"]} recorded for {recipient}. Partial work kept',
                      task=tid, event='blocked', **self.shown(q))
        if new:
            self.notify('question', f"q:{q['id']}", f"{q['id']} (task {tid}): {q['summary']} See the choices with: ork questions")
        if save:
            self.store.save_task(t)

    @staticmethod
    def shown(q):
        """Fields of a log record that let the log window tell the question itself (ui/activity.py)."""
        return {'question': q['id'], 'summary': q.get('summary'), 'choices': q.get('alternatives') or []}

    def announce(self, q):
        """One line in the log window for a question about the whole project."""
        self.log.warn('QUESTIONS', f"{q['id']}: question recorded for {q['recipient']}", event='question_open', **self.shown(q))

    def ask_quota(self, decision, usage, when, choices, about):
        """The question about an agent at the usage limit of the project (V15, see ``QuotaWatch``)."""
        q, new = self.questions.ask(task=None, recipient=self.config.route_question('technical'), kind='quota_limit',
                                    topic='quota_limit', problem=decision.message, choices=choices,
                                    values={'usage': usage, 'agent': decision.agent, 'when': when}, category='technical')
        q['quota'] = about
        self.questions.save()
        if new:
            self.announce(q)
            self.notify('question', f"q:{q['id']}", f"{q['id']}: {q['summary']} See the choices with: ork questions")

    # ------------------------------------------------------------------ stato generale
    def update_status(self):
        prev = self.svc.get('status')
        services = self.used_services()
        degraded = bool(self._process_holds) or any(s['status'] in (REQUIRES_HUMAN, DISABLED) for s in services) or bool(self.svc.get('quarantined'))
        reason = ''
        if self.svc.get('safe_mode'):
            st, reason = SVC_SAFE_MODE, english_reason(self.svc['safe_mode'].get('reason'))
        elif self.stopping:
            st, reason = SVC_STOPPED, 'stopping: waiting for the running steps to end'
        elif self.svc.get('paused'):
            st, reason = SVC_PAUSED, f"pause requested by {self.svc.get('paused_by')}"
        elif self.svc.get('disk_low'):
            st, reason = SVC_PAUSED, self.svc['disk_low']['message']
        elif self.jobs:
            st = SVC_DEGRADED if degraded else SVC_RUNNING
            reason = ', '.join(f'{j.tid}:{j.step}' for j in self.jobs.values())
        else:
            states = self.store.tasks()
            approved = [t for t in self.tasks() if t.get('status', 'approved') == 'approved']
            remaining = [t for t in approved if t['id'] in self._process_holds or (states.get(t['id']) or {}).get('status') != DONE]
            if not remaining:
                st, reason = SVC_WAITING_TASKS, 'all approved tasks are completed'
                rev = (self.svc.get('plan') or {}).get('rev')
                if self.svc.get('complete_notified') != rev and approved:
                    self.svc['complete_notified'] = rev
                    self.log.info('ORCHESTRATOR', 'All the tasks of the plan are completed: waiting for new tasks', event='plan_complete')
                    self.notify('plan_complete', f'complete:{rev}', 'All the approved tasks of the plan are completed. The service keeps running and waits for new tasks.')
            else:
                st_list = [(states.get(t['id']) or {}).get('status') for t in remaining]
                if any(x == WAITING_BUDGET for x in st_list):
                    st, reason = SVC_WAITING_BUDGET, self.svc.get('budget_notified') or 'limit reached'
                elif (any(s['status'] == REQUIRES_HUMAN for s in services)
                      and (WAITING_SERVICE in st_list or self.questions.items(OPEN))):
                    # V29: a sign-in, a missing program or an ended subscription never end by waiting.
                    st, reason = SVC_WAITING_HUMAN, 'an AI assistant needs your attention'
                elif any(x == WAITING_SERVICE for x in st_list) or any(s['status'] in WAITING for s in services):
                    st, reason = self.service_wait(states, remaining)
                elif self.questions.items(OPEN) or any(self.missing_approvals(t, 'start') or ((states.get(t['id']) or {}).get('step') == STEP_INTEGRATE and self.missing_approvals(t, 'integrate')) for t in remaining):
                    st, reason = SVC_WAITING_HUMAN, f'{len(self.questions.items(OPEN))} open questions or missing approvals'
                else:
                    st, reason = SVC_IDLE, 'no task can start now'
        waiting = [f'{tid} {why}' for tid, why in self.waiting_tasks().items()]
        self.svc['status'] = st
        notes = self.batches.lines() + waiting + ([self.mail.problem] if self.mail.problem else [])
        self.svc['status_reason'] = '\n  '.join([reason] + notes)  # `status` prints it: one line per task
        # An engine that stays idle writes again only when what it waits for has changed.
        news = st == SVC_IDLE and waiting and waiting != self.svc.get('waiting_tasks')
        # The person can end their own pause while the disk is still full: say why work does not continue.
        disk = self.svc.get('disk_low') if st == SVC_PAUSED else None
        if disk and self.svc.get('paused'):
            disk.pop('told', None)
            disk = None
        news = news or (disk and not disk.get('told'))
        if waiting:
            self.svc['waiting_tasks'] = waiting
        else:
            self.svc.pop('waiting_tasks', None)
        self.svc['degraded'] = degraded
        if st != prev or news:
            lvl = 'WARN' if st in (SVC_SAFE_MODE, SVC_DEGRADED) or disk else 'INFO'
            if waiting and st == SVC_IDLE:
                reason += ': ' + '; '.join(waiting)
            self.log.emit(lvl, 'ORCHESTRATOR', f'Status: {st}' + (f' ({reason})' if reason else ''), event='status', status=st,
                          **({'disk': disk['message']} if disk else {}))
            if disk:
                disk['told'] = True
        for sid, s in self.services.data.items():
            alarm_h = (self.config.agents.get(sid, {}).get('quota') or {}).get('alarm_after_hours')
            # A real retry is already in flight; report a prolonged wait only
            # when no useful session is attempting recovery.
            if (not any(job.agent == sid for job in self.jobs.values())
                    and self.services.waiting_alarm(sid, alarm_h)
                    and s.get('alarmed_since') != s.get('since')):
                s['alarmed_since'] = s.get('since')
                self.services.save()
                self.mail.add('service_long_wait', agent=sid)
                self.notify('service_requires_human', f"wait:{sid}:{s.get('since')}", f'{sid} has been waiting for more than {alarm_h} hours. Check it with: ork status')

    def used_services(self):
        """State of the agents that have a role, and of the network. The others hold nothing back."""
        idle = self.config.agents.keys() - self.agents_in_charge()
        return [s for sid, s in self.services.data.items() if sid not in idle]

    def service_wait(self, states, remaining):
        """(status, reason) while tasks wait for a service: a usage limit, or something that is not a limit."""
        waits = {s['status'] for s in self.used_services() if s['status'] in WAITING}
        limited = waits & {WAITING_QUOTA, WAITING_RATE_LIMIT}
        if limited or self.quota.holding or any((states.get(t['id']) or {}).get('development_wait') for t in remaining):
            return SVC_WAITING_QUOTA, 'waiting for the usage limit of an AI service to end'
        if self.svc.get('quarantined'):
            if all(h.get('pending_tasks') and not h.get('question') for h in self.svc['quarantined'].values()):
                return SVC_DEGRADED, 'the branch version will be checked automatically'
            return SVC_WAITING_HUMAN, 'a branch of the project must be checked'
        return SVC_DEGRADED, 'a service cannot be reached; it is tried again automatically' if waits \
            else 'a service needed by the next tasks is not available'

    def enter_safe_mode(self, reason, automatic=False, cause=None):
        if self.svc.get('safe_mode'):
            return
        for job in self.jobs.values():
            job.cancel.set()
        self.svc['safe_mode'] = {'reason': reason, 'since': iso(self.clock.now()), 'automatic': automatic, 'audit': automatic, 'cause': cause}
        self.log.critical('ORCHESTRATOR', f'PROTECTED MODE: {reason}. No new operation on the repositories', event='safe_mode')
        self.notify('safe_mode', f'safe:{reason}', f'Protected mode: {reason}')

    # ------------------------------------------------------------------ notifiche
    def notify(self, event, key, message):
        if event not in self.config.data['notifications'].get('events', []):
            return
        sent = self.svc.setdefault('notified', {})
        if key in sent:
            return
        sent[key] = iso(self.clock.now())
        rec = {'ts': iso(self.clock.now()), 'event': event, 'project': self.config.project_id, 'message': message}
        try:
            with open(self.instance / 'notifications.jsonl', 'a', encoding='utf-8') as f:
                f.write(json.dumps(rec, ensure_ascii=False) + '\n')
        except OSError:
            pass
        cmd = self.config.data['notifications'].get('command')
        if cmd:
            try:
                from .procs import build_env, run_process
                run_process(cmd, self.instance, self.instance / 'logs' / 'notifications', 'notify', stdin_text=json.dumps(rec, ensure_ascii=False),
                            timeout=60, env=build_env(self.config.data['env'], extra={'ORCH_EVENT': event}))
            except Exception as ex:
                self.log.warn('NOTIFY', f'Notification not sent: {ex}', event='notify_failed')
        self.log.info('NOTIFY', f'Notification {event}: {message[:200]}', event='notify')

    # ------------------------------------------------------------------ report
    def display(self):
        states = self.store.tasks()
        self._branch_cache = getattr(self, '_branch_cache', {})
        disp = {t['id']: self.display_status(t, states) for t in self.tasks()}
        for tid, why in self.waiting_tasks(states).items():
            if disp[tid][0] in (READY, FIXING):
                disp[tid] = (disp[tid][0], why)
        return states, disp

    def reports(self, force=False):
        every = float(self.config.data['monitoring']['report_every_seconds'])
        now = self.clock.now()
        if not force and now - self._last_report < every:
            return
        self._last_report = now
        try:
            states, disp = self.display()
            q = self.questions.items()
            write_tolerant(self.instance / 'PROGRESS.md', progress_md(self.svc, self.plan or {'tasks': []}, states, disp, q, self.services.data, now), self.log)
            events = list(read_events(self.instance / 'logs'))[-40:]
            write_tolerant(self.instance / 'dashboard.html', dashboard_html(self.svc, self.plan or {'tasks': []}, states, disp, q, self.services.data,
                                                                            list(reversed(events)), now, set(self.jobs)), self.log)
        except Exception as ex:  # accessorio: mai fatale
            self.log.warn('REPORT', f'Reports not written: {ex}', event='report_failed')

    # ------------------------------------------------------------------ comandi dell'operatore
    def request_stop(self, who, now=False):
        # First what needs no disk: a stop is carried out even when nothing can be written.
        self.stopping = True
        if now:
            self.cancel_all.set()
            for j in self.jobs.values():
                j.cancel.set()
        self.svc['stop_requested'] = True
        self.svc['shutdown_reason'] = 'OPERATOR_STOP'
        self.svc['managed_stop_nonce'] = self.manager_token
        self.svc['stop_by'] = who
        self._if_space(self.save_svc)  # if refused, process_control keeps the request until this is saved
        self.log.info('ORCHESTRATOR', f'STOP requested by {who}' + (' (now: the running steps are interrupted, partial work kept)' if now else ' (after the running steps)'),
                      event='stop_requested')

    def _settle_stops(self, saved):
        """The engine is ending after a stop. On a full disk its request can still be in the folder: it is
        removed if the saved state says that the person stopped the engine. If not, the request is the only
        trace of it: it stays, so nothing restarts the engine by itself (`recovery_denial`), with a name that
        tells the next explicit start that it is already carried out. Neither needs space on the disk."""
        for name, (req, _, _) in list(self._carried_out.items()):
            if not isinstance(req, dict) or req.get('cmd') != 'stop':
                continue
            path = self.instance / 'control' / 'inbox' / name
            try:
                if saved:
                    path.unlink(missing_ok=True)
                elif not name.endswith(CARRIED_OUT):
                    path.replace(path.with_name(path.stem + CARRIED_OUT))
                del self._carried_out[name]
            except OSError as ex:
                self.log.warn('OPERATOR', f'Stop request {name} could not be updated: {ex}', event='operator_command')
        if not saved:
            self.log.warn('ORCHESTRATOR', 'The disk is full: the stop could not be saved. Work continues only after a new start.',
                          event='stop_not_saved')

    def _discard_carried_out(self):
        """An explicit start overrides the stops of earlier sessions, not one sent while it was starting."""
        for path in (self.instance / 'control' / 'inbox').glob('*' + CARRIED_OUT):
            try:
                path.unlink(missing_ok=True)
            except OSError as ex:
                self.log.warn('OPERATOR', f'Stop request {path.name} could not be removed: {ex}', event='operator_command')

    def process_control(self, only_stop=False):
        if not only_stop:  # la sola lettura degli arresti non libera i task trattenuti in questo giro
            self._held = set()
        inbox = self.instance / 'control' / 'inbox'
        if not inbox.exists():
            return
        refused = None
        for f in sorted(inbox.glob('*.json')):
            try:
                req = json.loads(f.read_text(encoding='utf-8'))
                if only_stop and (not isinstance(req, dict) or req.get('cmd') != 'stop'):
                    continue
            except (OSError, ValueError):
                continue
            done = self._carried_out.get(f.name)
            if done and done[0] == req:
                _, result, denied = done  # already carried out: only its record is missing
            else:
                denied = False
                try:
                    if not controlauth.verify(self.instance, req):
                        result = {'ok': False, 'error': 'request without a valid signature: ignored (only the command line of the operator can send commands)'}
                        self.log.critical('OPERATOR', f'Unsigned request in control/inbox ({f.name}, cmd {req.get("cmd")}, by {req.get("by")}): refused',
                                          event='unsigned_request')
                    else:
                        result = self.handle(req)
                except RoleDenied as ex:
                    denied = True
                    result = {'ok': False, 'error': str(ex)}
                except Exception as ex:
                    if self._disk_error(ex):
                        raise  # the request stays in its folder and is carried out when there is space
                    result = {'ok': False, 'error': f'{type(ex).__name__}: {ex}'}
                if result.get('deferred'):
                    continue
                result.update(processed=iso(self.clock.now()))
                self._carried_out[f.name] = (req, result, denied)
            try:
                if self.stopping:
                    self.save_svc()  # a stop leaves the folder only when the state says it
                out = self.instance / 'control' / 'processed' / f.name
                out.parent.mkdir(parents=True, exist_ok=True)
                write_json(out, {'request': req, 'result': result})
                f.unlink(missing_ok=True)
            except OSError as ex:
                if not only_stop or not self._disk_error(ex):
                    raise
                refused = ex
                continue  # another stop in the folder can ask for more (--now)
            del self._carried_out[f.name]
            lvl = 'INFO' if result.get('ok') else 'WARN'
            self.log.emit(lvl, 'OPERATOR', f"Command {req.get('cmd')} from {req.get('by')}: {'done' if result.get('ok') else 'refused'}"
                          + (' (not authorized)' if denied else '')
                          + (f" ({result.get('error') or result.get('message')})" if result.get('error') or result.get('message') else ''),
                          event='operator_command', cmd=req.get('cmd'))
        if refused:
            raise refused

    def handle(self, req):
        cmd, who, a = req.get('cmd'), req.get('by'), req.get('args') or {}
        cfg = self.config
        if who not in cfg.data['governance']['humans']:
            return {'ok': False, 'error': f"Unknown identity {who!r}. Use --as with an ID from governance.humans."}
        if (self.svc.get('safe_mode') or self._unknown_processes or self.svc.get('answer_journal_error')) and cmd not in ('pause', 'resume', 'stop', 'safe-mode-clear', 'answer', 'processes-reconcile', 'answer-journal-reconcile'):
            return {'ok': False, 'error': 'protected mode: only the commands to stop and to reconcile are accepted'}
        op = cfg.is_operator(who)

        def need(cond, roles=None):
            if not cond:
                raise RoleDenied(cfg.role_error(who, cfg.data['governance']['operator_roles'] if roles is None else roles))
        if cmd == 'pause':
            need(op)
            self.svc.update(paused=True, paused_by=who)
            return {'ok': True}
        if cmd == 'resume':
            need(op)
            self.svc.update(paused=False, paused_by=None)
            self.svc.pop('storage_paused', None)
            self.storage.resumed()
            return {'ok': True}
        if cmd == 'stop':
            need(op)
            self.request_stop(who, bool(a.get('now')))
            return {'ok': True}
        if cmd == 'processes-reconcile':
            need(op)
            # Reconciliation never scans/terminates active worker trees.
            if self.jobs:
                return {'ok': False, 'error': 'Wait for the running steps to end'}
            if a.get('marker'):
                confirm_ended(self.process_registry, a['marker'], self.store.state_dir / 'processes-reconciled', who, a.get('reason', ''))
            self.refresh_process_holds(recover=True)
            return {'ok': True, 'message': f"{len(self.svc.get('process_holds', []))} records still to be reconciled"}
        if cmd == 'answer-journal-reconcile':
            need(op)
            if not self.svc.get('answer_journal_error') or self.jobs or self._unknown_processes:
                return {'ok': False, 'error': 'No answer record with an error, or processes still running'}
            if not (a.get('reason') or '').strip():
                return {'ok': False, 'error': 'a reason is required'}
            path = self.store.state_dir / 'answer-journal.json'
            if a.get('action') == 'archive':
                dst = self.store.state_dir / 'answer-journal-reconciled' / f'{stamp()}.json'
                dst.parent.mkdir(parents=True, exist_ok=True)
                if path.exists():
                    os.replace(path, dst)
            elif a.get('action') != 'retry':
                return {'ok': False, 'error': 'the action is not valid'}
            self.svc.pop('answer_journal_error', None)
            if (self.svc.get('safe_mode') or {}).get('cause') == 'answer':
                self.svc['safe_mode'] = None
            self.log.warn('QUESTIONS', f"Answer record reconciled by {who}: {a['action']} ({a['reason']})", event='answer_reconcile')
            self.save_svc()
            if a.get('action') == 'retry':
                self.replay_answer()
            return {'ok': not bool(self.svc.get('answer_journal_error')), 'message': 'Answer record reconciled' if not self.svc.get('answer_journal_error') else 'The answer record still has an error'}
        if cmd == 'safe-mode-clear':
            need(op)
            if self.jobs or residual_processes(self.process_registry) or self.svc.get('answer_journal_error'):
                return {'ok': False, 'error': 'Processes are running or must be reconciled'}
            self.svc['safe_mode'] = None
            self.log.info('ORCHESTRATOR', f'Protected mode ended by {who}', event='safe_mode_cleared')
            return {'ok': True}
        if cmd == 'answer':
            return self.cmd_answer(who, a)
        if cmd == 'approve':
            ap_id = a['id']
            matches = [(t, ap) for t in self.tasks() for ap in self.task_approvals(t)
                       if ap['id'] == ap_id and (not a.get('task') or t['id'] == a['task'])
                       and (not a.get('stage') or ap.get('stage', 'start') == a['stage'])]
            if len(matches) != 1:
                return {'ok': False, 'error': 'This approval does not exist or is not clear: add --task and --stage'}
            t, ap = matches[0]
            need(cfg.human_has_role(who, ap['role']), [ap['role']])
            got = self.store.get('approvals.json', {})
            key = self.approval_key(t, ap)
            got[key] = {'by': who, 'at': iso(self.clock.now()), 'note': a.get('note', ''),
                        'task': t['id'], 'stage': ap.get('stage', 'start'), 'revision': self.svc['plan']['rev']}
            self.store.put('approvals.json', got)
            self.log.info('GOVERNANCE', f'Approval {ap_id} for {t["id"]} recorded, given by {who}', event='approval')
            self.notify('question', f'approval:{key}', f'Approval {ap_id} for {t["id"]} recorded in the name of {who}')
            return {'ok': True}
        if cmd in ('plan-apply', 'scope-add', 'priority-set', 'task-suspend', 'task-reactivate'):
            need(cfg.can_approve_plan(who), cfg.data['governance']['plan_approvers'])
            return self.cmd_plan_change(who, cmd, a)
        if cmd == 'task-redevelop':
            need(op)
            return self.cmd_redevelop(a['task'], a.get('reason'), who)
        if cmd == 'task-deliver':
            need(op)
            return self.cmd_deliver(a['task'], who)
        if cmd == 'review-again':
            need(op)
            return self.cmd_review_again(a['task'], a.get('agent'), who)
        if cmd == 'task-complete-manual':
            need(op)
            t = self.task(a['task'])
            if not t or t.get('status') != 'manual':
                return {'ok': False, 'error': 'only for manual tasks'}
            s = self.store.task(t['id']) or new_task_state(t['id'])
            s.update(status=DONE, step=None, done_at=iso(self.clock.now()), manual_by=who, note=a.get('note', ''))
            self.store.save_task(s)
            return {'ok': True}
        if cmd == 'budget-set':
            need(op)
            key = a['key']
            if key not in self.config.data['limits']:
                return {'ok': False, 'error': f'unknown limit {key}'}
            self.svc.setdefault('budget_overrides', {})[key] = a.get('value')
            self.svc['budget_notified'] = None
            for tid, s in self.store.tasks().items():
                if s.get('status') == WAITING_BUDGET:
                    s['status'] = READY
                    self.store.save_task(s)
            self.log.info('BUDGET', f'Limit {key} set to {a.get("value")} by {who}', event='budget_set')
            return {'ok': True}
        if cmd in ('service-enable', 'service-disable', 'service-retry'):
            need(op)
            sid = a['service']
            if cmd == 'service-retry':
                self.retry_service(sid)
            else:
                self.services.set_enabled(sid, cmd == 'service-enable', who)
            return {'ok': True}
        if cmd == 'integration-accept':
            need(op)
            return self.cmd_integration_accept(who, a)
        return {'ok': False, 'error': f'unknown command {cmd}'}

    def cmd_answer(self, who, a):
        q = self.questions.get(a['question'])
        if q is None:
            return {'ok': False, 'error': 'the question does not exist'}
        try:
            text, action = resolve(q, a['text'])
        except ValueError as ex:
            return {'ok': False, 'error': str(ex)}
        a = {**a, 'text': text, 'action': action}
        if q['status'] != OPEN:
            if action == ACCEPT and q.get('sha'):
                text = self._accepted_text(q['sha'])
            if q.get('answered_by') == who and q.get('answer') == text and not self.store.get('answer-journal.json', None):
                return {'ok': True, 'message': 'The answer was already recorded'}
            return {'ok': False, 'error': f"the question is already {q['status']}"}
        if not (self.config.human_has_role(who, q['recipient']) or who == q['recipient'] or self.config.is_operator(who)):
            return {'ok': False, 'error': f"{who!r} cannot answer this question. Use --as with the recipient ({q['recipient']}), an identity with that role, or an operator."}
        if q.get('storage') and parse_choice(a.get('text')) is None:
            return {'ok': False, 'error': 'Answer with 1 (import my changes), 2 (discard my changes) or 3 (pause).'}
        if q.get('kind') in external.QUESTIONS and action is None:
            # Other words could mean "not yet": a version is taken only when a person clearly asks for it.
            return {'ok': False, 'error': 'The answer to this question must be the number of one of the choices.'}
        if q.get('kind') == 'quarantine' and (not q.get('quarantine') or action not in (ACCEPT, LIFT)):
            return {'ok': False, 'error': 'Choose 1 to accept the version or 2 to check the branch again.'}
        if action == PAUSE and not self.config.is_operator(who):
            raise RoleDenied(self.config.role_error(who, self.config.data['governance']['operator_roles']))
        affected = set(q.get('blocked_tasks') or [])
        if q.get('kind') == 'process_recovery' and action in (CHECK, PAUSE):
            return self.answer_process(q, who, action)
        if q.get('kind') == 'process_recovery' or self._unknown_processes or any(self.task(tid) and self.process_conflict(self.task(tid)) for tid in affected):
            return {'ok': False, 'error': 'Earlier processes must end before the answer'}
        if affected & set(self.jobs):
            self._held |= affected
            return {'ok': True, 'deferred': True}
        if self.store.get('answer-journal.json', None):
            return {'ok': False, 'error': 'An earlier answer is still being saved: restart'}
        if action == ACCEPT:
            return self.accept_branch(q, who)
        if action in (QUOTA_SWITCH, QUOTA_WAIT, QUOTA_RAISE):
            # First: after a crash the request is read again, and a choice already saved is not changed.
            refused = self.quota.answer(q, action)
            if refused:
                return {'ok': False, 'error': refused}
        return self._record_answer(who, a)

    def _record_answer(self, who, a):
        self.store.put('answer-journal.json', {'who': who, 'args': a})
        result = self.replay_answer()
        if self.svc.get('answer_journal_error'):
            return {'ok': False, 'error': self.svc['answer_journal_error']}
        return result or {'ok': True, 'message': 'The answer waits until earlier processes have ended'}

    def answer_process(self, q, who, action):
        """The question closes by itself when the process has ended: a choice only looks again, or pauses."""
        if action == PAUSE:
            self.svc.update(paused=True, paused_by=who)
            self.save_svc()
            return {'ok': True, 'message': 'Work is paused.'}
        self.refresh_process_holds()
        if self.questions.get(q['id'])['status'] == OPEN:
            return {'ok': False, 'error': 'The earlier program is still running. This task goes on by itself when it has ended.'}
        return {'ok': True, 'message': 'The earlier program has ended.'}

    def accept_branch(self, q, who):
        """Choice of a quarantine question: same rules and checks as the command `integration accept`."""
        if not self.config.is_operator(who):
            raise RoleDenied(self.config.role_error(who, self.config.data['governance']['operator_roles']))
        rid, branch = q['quarantine'].split(':', 1)
        try:
            result = self.cmd_integration_accept(who, {'repo': rid, 'branch': branch}, question=q)
        except (OrchestratorError, OSError, KeyError) as ex:
            if self._disk_error(ex):
                raise  # not a refusal: the answer stays in its folder and is carried out when there is space
            result = {'ok': False, 'error': str(ex)}
        if not result['ok']:
            self.log.warn('INTEGRATOR', f"{branch}: not accepted ({result['error']})", event='branch_not_accepted')
            return {'ok': False, 'error': f'The branch {branch} could not be accepted. '
                                          'Try again in a few minutes. If the branch changed, choose 2 to check it again.'}
        return result

    def retry_service(self, sid):
        """Try again now. A service that needed a person was not waiting for a usage limit (V29)."""
        human = self.services.get(sid)['status'] == REQUIRES_HUMAN
        self.services.retry_now(sid)
        if human:
            self.services.get(sid)['status'] = TEMPORARILY_UNAVAILABLE
            self.services.save()

    def _complete_answer(self, who, a):
        q = self.questions.get(a['question'])
        if q is None:
            raise OrchestratorError(f'The recorded answer is about a question that does not exist: {a["question"]}')
        if q['status'] == OPEN:
            self.questions.answer(q['id'], who, a['text'])
        self.log.info('QUESTIONS', f"Answer to {q['id']} recorded, given by {who}", task=q.get('task'), event='answer')
        action = a.get('action')  # absent in a journal written by an earlier version
        if action == PAUSE:
            self.svc.update(paused=True, paused_by=who)
        if q.get('service'):
            self.retry_service(q['service'])
        if q.get('quarantine') and (a.get('lift_quarantine') or action in (ACCEPT, LIFT)):
            holds = self.svc.get('quarantined') or {}
            if holds.get(q['quarantine'], {}).get('question', q['id']) == q['id']:
                holds.pop(q['quarantine'], None)
        if q.get('storage') and self.storage.ready:
            self.storage.record_decision(q, parse_choice(a['text']), who)
        resumed = []
        for tid in q.get('blocked_tasks') or []:
            t = self.store.task(tid)
            if not t:
                continue
            if not any(d.get('id') == q['id'] for d in t.get('decisions', [])):
                t.setdefault('decisions', []).append({'question': asked(q), 'answer': a['text'][:4000], 'by': who, 'at': q['answered_at'], 'id': q['id']})
            if (t.get('status') in (BLOCKED_HUMAN, BLOCKED_TECHNICAL, SUSPENDED)
                    and (t.get('blocked') or {}).get('question') == q['id']):
                task = self.task(tid)
                if action == HOLD:
                    self.hold_task(t)
                    continue
                if q.get('kind') in external.QUESTIONS and action in external.TAKES_VERSION:
                    external.request(t, who, q['answered_at'])
                    self.drop_merge_approvals(tid)
                t['last_block'] = t.get('blocked')
                t['step'] = (t.get('blocked') or {}).get('resume_step') or t.get('step') or STEP_DEVELOP
                t['blocked'] = None
                t.pop('suspended_reason', None)
                for k in ('stalls', 'no_change', 'validation_failures', 'agent_errors', 'protocol_errors', 'fix_rounds', 'regates', 'errors',
                          'conflict_rounds'):
                    t['counters'][k] = 0
                try:
                    if task:
                        resume_checks(self.pipeline, task, t)
                    if action == REWORK and self._git_pending(t):
                        # As for a redevelop during a step: the interrupted Git operation is finished first.
                        t['redevelop_pending'] = dict(reason=a['text'], by=who, at=iso(self.clock.now()))
                    elif action == REWORK:
                        self._reset_development(t, a['text'])
                    elif action == RESTART:
                        # Done by the engine at the next development step, which can be repeated after a stop.
                        self._reset_development(t, a['text'])
                        t.pop('feedback', None)
                        t['restart_pending'] = dict(by=who, at=iso(self.clock.now()))
                    t['status'] = READY
                    resumed.append(tid)
                except TaskBlocked as ex:
                    self.block(t, 'technical', f'Going on after the answer is not safe: {ex.reason}', {'topic': 'resume_unsafe'})
                    continue
                except Exception as ex:
                    self.block(t, 'technical', f'It could not be checked if going on after the answer is safe: {ex}', {'topic': 'resume_unsafe'})
                    continue
            elif t.get('status') == WAITING_SERVICE:
                t['status'] = READY
            self.store.save_task(t)
        for tid in resumed:
            self.log.info('TASK', f'{tid}: answer received, back in the queue for the step {self.store.task(tid)["step"]}', task=tid, event='requeued')
        self.save_svc()
        (self.store.state_dir / 'answer-journal.json').unlink(missing_ok=True)
        return {'ok': True, 'message': f"resumed: {', '.join(resumed) or 'none'}"}

    def hold_task(self, t):
        """Only this task waits (V23). Its new question is the way to continue; its files are free for the others."""
        self.block(t, 'technical', 'Task put on hold as requested: ' + str((t.get('blocked') or {}).get('reason') or '')[:1500],
                   {'kind': 'task_on_hold'}, save=False)
        t.update(status=SUSPENDED, suspended_reason=f"on hold, as you asked: {t['blocked']['question']}")
        self.store.save_task(t)

    def conflict_question(self, t):
        """The open question about a merge conflict that holds this task, or None."""
        q = self.questions.get((t.get('blocked') or {}).get('question'))
        held = t.get('status') in (BLOCKED_HUMAN, BLOCKED_TECHNICAL)
        return q if held and q and q['status'] == OPEN and q.get('kind') == 'integration_conflict' else None

    def drop_merge_approvals(self, tid):
        """An approval of the merge was given for the version seen then, never for the next one (V52)."""
        got = self.store.get('approvals.json', {})
        kept = {k: v for k, v in got.items() if not (v.get('task') == tid and v.get('stage') == 'integrate')}
        if kept != got:
            self.store.put('approvals.json', kept)
        return kept != got

    def cmd_deliver(self, tid, who):
        """Take the present version of the source branch of an outside task (V52). While a step is running the
        request stays in its folder, so that neither a stop nor a restart can lose it."""
        task = self.task(tid)
        if not task:
            return {'ok': False, 'error': 'the task does not exist'}
        if not external.is_external(task):
            return {'ok': False, 'error': f'{tid} has no outside source: its work is done by the AI author'}
        if task.get('status', 'approved') != 'approved':
            return {'ok': False, 'error': f'{tid} is not approved to run: reactivate the task first'}
        t = self.store.task(tid) or new_task_state(tid)
        if t.get('status') == DONE:
            return {'ok': False, 'error': f'{tid} is already completed'}
        if tid in self._process_holds:
            return {'ok': False, 'error': 'Earlier processes of this task have not ended yet: try again later'}
        if tid in self.jobs:
            self._held.add(tid)
            return {'ok': True, 'deferred': True}
        if t.get('integration_journal'):
            return {'ok': False, 'error': f'{tid} is being merged'}
        q = self.questions.get((t.get('blocked') or {}).get('question'))
        blocked = t.get('status') in (BLOCKED_HUMAN, BLOCKED_TECHNICAL, SUSPENDED)
        if blocked and not external.replaced_by_delivery(q, tid):
            return {'ok': False, 'error': f"{tid} waits for the answer to {q['id'] if q else 'a question'}: answer that question first"}
        external.request(t, who, iso(self.clock.now()))
        t.update(status=READY, step=STEP_DEVELOP, blocked=None)
        t.pop('waiting_reason', None)
        for k in ('errors', 'agent_errors', 'protocol_errors'):
            t['counters'][k] = 0
        dropped = self.drop_merge_approvals(tid)
        self.store.save_task(t)
        if blocked and q['status'] == OPEN:
            self.questions.withdraw(q['id'], f'A new version was asked by {who}')
        return {'ok': True, 'message': f"the present version of {external.source_branch(task)} will be taken for {tid}"
                + ('. The approval of its merge must be given again' if dropped else '')}

    def cmd_review_again(self, tid, agent, who):
        """One more review by another AI (V36): needed for the merge if the task is not merged yet, else only an opinion.
        While a step is running the request stays in its folder, so that neither a stop nor a restart can lose it."""
        task, cfg = self.task(tid), self.config
        if not task:
            return {'ok': False, 'error': 'the task does not exist'}
        t = self.store.task(tid)
        merged = bool(t) and t.get('status') == DONE
        if task.get('status') == 'manual' or not t or not t.get('started') or merged and not (t.get('integrated_sha') and t.get('base')):
            return {'ok': False, 'error': f'{tid} has no work of an AI to review'}
        agent = agent or cfg.second_review.agent
        if not agent:
            return {'ok': False, 'error': 'choose who reviews: add --with and the name of an AI assistant'}
        if agent not in cfg.agents:
            return {'ok': False, 'error': f'the AI assistant "{agent}" is not in the settings of this project'}
        if 'review' not in cfg.agents[agent]['capabilities']:
            return {'ok': False, 'error': f'"{agent}" cannot review: it has not the capability "review"'}
        for author in self.pipeline.writers(task, t):
            if cfg.provider(author) == cfg.provider(agent):
                return {'ok': False, 'error': f'"{agent}" uses the same AI as "{author}", which wrote this work: choose another one'}
        if not merged and agent == (t.get('reviewed_by') or cfg.role_agent('reviewer')):
            return {'ok': False, 'error': f'"{agent}" is already the reviewer of {tid}: choose another one'}
        if tid in self._process_holds:
            return {'ok': False, 'error': 'Earlier processes of this task have not ended yet: try again later'}
        if tid in self.jobs:
            self._held.add(tid)
            return {'ok': True, 'deferred': True}
        if t.get('integration_journal'):
            return {'ok': False, 'error': f'{tid} is being merged: ask again when it is completed'}
        request = {'agent': agent, 'by': who, 'at': iso(self.clock.now())}
        if merged:
            if t.get('audit_request'):
                return {'ok': False, 'error': f"{tid} already waits for a review by \"{t['audit_request']['agent']}\""}
            t['audit_request'] = {**request, 'n': max((x['n'] for x in t.get('audits') or []), default=0) + 1}
            text = f'"{agent}" will review {tid} as it was merged. The merge is not changed.'
        else:
            t['second_asked'] = {**request, 'n': (t.get('second_asked') or {}).get('n', 0) + 1}
            waiting = self.pipeline.second_turn(t)
            if waiting:
                if waiting['agent'] != agent:
                    self.pipeline.clear_protocol(t)     # a reply of the agent chosen before
                waiting.update(agent=agent, asked=t['second_asked']['n'])
            else:
                self.pipeline.ask_second(task, t)
            text = f'"{agent}" must approve {tid} too before it is merged.'
        self.store.save_task(t)
        self.quota.due = 0.0
        return {'ok': True, 'message': text}

    @staticmethod
    def _git_pending(t):
        return any(t.get(key) for key in ('publish_journal', 'refresh_journal', 'integration_journal'))

    def cmd_redevelop(self, tid, reason, who=None):
        task = self.task(tid)
        if not task:
            return {'ok': False, 'error': 'the task does not exist'}
        if not isinstance(reason, str) or not reason.strip():
            return {'ok': False, 'error': 'a reason is required'}
        if task.get('status') in ('manual', 'proposed'):
            return {'ok': False, 'error': 'this task cannot be run'}
        if who and external.is_external(task):
            return {'ok': False, 'error': f'the work of {tid} is done outside: when its new version is ready, use task deliver'}
        if tid in self._process_holds:
            return {'ok': False, 'error': 'earlier processes may still be running'}
        t = self.store.task(tid) or new_task_state(tid)
        job = self.jobs.get(tid)
        if t.get('status') == DONE or t.get('integrated_sha'):
            return {'ok': False, 'error': f'{tid} is already completed'}
        conflict = self.conflict_question(t)
        if ((t.get('step') == STEP_INTEGRATE and not t.get('redevelop_pending') and not conflict) or t.get('status') == RUNNING_STATUS[STEP_INTEGRATE]
                or t.get('integration_journal') or (job and job.step == STEP_INTEGRATE)):
            return {'ok': False, 'error': f'{tid} is being merged'}
        pending = t.get('redevelop_pending')
        if pending and (pending['reason'] != reason.strip() or (who and pending.get('by') != who)):
            return {'ok': False, 'error': f"{tid}: redevelop is already waiting: {pending['reason']}"}
        if job:
            if not pending:
                with self.store.lock:
                    t = self.store.task(tid)
                    t['redevelop_pending'] = dict(reason=reason.strip(), by=who, at=iso(self.clock.now()))
                    self.store.save_task(t)
            self._held.add(tid)
            return {'ok': True, 'deferred': True, 'reason': reason.strip()}
        if t.get('publish_journal') or t.get('refresh_journal'):
            return {'ok': False, 'error': 'an interrupted git operation must be completed first'}

        self._reset_development(t, reason)
        if conflict:
            # The request replaces the answer (V23): the task goes on, with the new base first.
            t['last_block'], t['blocked'] = t['blocked'], None
            t.update(status=READY)
            t['counters']['conflict_rounds'] = 0
            if not t.get('conflict_journal'):
                t['refresh_needed'] = True
        self.store.save_task(t)
        if conflict:
            self.questions.withdraw(conflict['id'], f'Task sent back to the AI: {reason.strip()}'[:300])
        if pending:
            self._redevelop_applied(tid)
        return {'ok': True, 'message': f'{tid} sent back to development: {reason.strip()}'}

    @staticmethod
    def _reset_development(t, reason):
        if t.get('redevelop_pending'):
            t['last_redevelop'] = t.pop('redevelop_pending')
        # Preserve the clone, expected HEAD, decisions and pending human controls.
        t.update(step=STEP_DEVELOP, mandate_changed=True, candidate=None, agent_status=None,
                 validation=[], validation_ok=False, validation_mandate=None, verdict=None,
                 last_review=None, gate_mandate=None, report='', regate=False,
                 feedback='Mandato modificato: rivalutare il lavoro esistente. ' + reason.strip())
        for key in ('protocol_recovery', 'failed_test_retry', 'validation_progress', 'gate_file',
                    'gate_publish_error', 'regate_sha', 'summary', 'second_review'):
            t.pop(key, None)
        t['counters'].update(protocol_errors=0, validation_failures=0, fix_rounds=0,
                             no_change=0, stalls=0, regates=0)
        if t.get('blocked'):
            t['blocked']['resume_step'] = STEP_DEVELOP
        if t.get('status') not in (BLOCKED_HUMAN, BLOCKED_TECHNICAL, SUSPENDED):
            t.update(status=READY)
            t.pop('waiting_reason', None)

    def cmd_plan_change(self, who, cmd, a):
        if cmd == 'plan-apply':
            new = a['plan']
        elif cmd == 'scope-add':
            new = with_scope_added(self.plan, a['task'], a['paths'])
        else:
            new = json.loads(plan_text(self.plan))
            t = tasks_by_id(new).get(a['task'])
            if not t:
                return {'ok': False, 'error': 'the task does not exist'}
            if cmd == 'priority-set':
                t['priority'] = a['priority']
            elif cmd == 'task-suspend':
                t['status'] = 'suspended'
            elif cmd == 'task-reactivate':
                t['status'] = 'approved'
        if a.get('expected_sha') and a['expected_sha'] != (self.svc.get('plan') or {}).get('sha'):
            return {'ok': False, 'error': 'the plan is not the expected one: read the present plan again'}
        if not (a.get('reason') or '').strip():
            return {'ok': False, 'error': 'a reason is required'}
        errors, warnings = self.check_plan(new)
        if errors:
            return {'ok': False, 'error': '; '.join(errors)[:3000]}
        d = delta(self.plan, new)
        touched = set(d['changed']) | set(d['removed'])
        if touched & set(self._process_holds):
            return {'ok': False, 'error': 'Earlier processes must end before their tasks can change'}
        if touched & set(self.jobs):
            self._held |= touched  # nessun nuovo passo per questi task finché la modifica non è applicata
            return {'ok': True, 'deferred': True}
        self.install_plan(new, who, a['reason'])
        for w in warnings:
            self.log.warn('PLAN', w, event='plan_warning')
        if cmd == 'scope-add':
            s = self.store.task(a['task'])
            if s:
                s.setdefault('decisions', []).append({'question': 'Estensione del perimetro', 'answer': f"Aggiunti {', '.join(a['paths'])}. {a['reason']}",
                                                      'by': who, 'at': iso(self.clock.now()), 'id': f"plan-{self.svc['plan']['rev']}"})
                self.store.save_task(s)
        self._branch_cache = {}
        if 'mode' in d['top_level']:
            self.mode_notes()
        return {'ok': True, 'message': f"revision {self.svc['plan']['rev']}", 'warnings': warnings}

    def cmd_integration_accept(self, who, a, *, question=None):
        if any(self.task(tid)['repository'] == a['repo'] for tid in self._process_holds):
            return {'ok': False, 'error': 'Earlier processes of this repository may still be running'}
        lk = self.pipeline.clone_lock(self.pipeline.integration_dir(a['repo'], a['branch']))
        if not lk.acquire(blocking=False):
            if question:
                return {'ok': True, 'deferred': True}
            return {'ok': False, 'error': 'the integration clone is in use by a running step: try again'}
        try:
            return self._integration_accept(who, a, question)
        finally:
            lk.release()

    @staticmethod
    def _accepted_text(version):
        return f'The present content of the branch was accepted ({version[:12]}).'

    def _pin_earlier_version(self, q, hold, g, d, branch, online):
        """Recover the version in an rc2 question before a fetch can change the local reference."""
        reason = hold.get('reason', '')
        shown = re.search(r'local ([0-9a-f]{12}), remote ([0-9a-f]{12}|-)\)$', reason)
        if not shown or not (q.get('technical') or q)['problem'].endswith(reason):
            return False
        previous = self._branch_version(g, d, branch, online)
        if not previous or not previous.startswith(shown.group(2 if online else 1)):
            return False
        q.update(branch=branch, sha=previous)
        self.questions.save()
        return True

    def _integration_accept(self, who, a, q=None):
        rid, branch = a['repo'], a['branch']
        hold = self.quarantined(rid, branch)
        if q and (q['status'] != OPEN or q.get('quarantine') != f'{rid}:{branch}'
                  or not hold or hold.get('question', q['id']) != q['id']):
            return {'ok': False, 'error': 'This question no longer matches the branch.'}
        if not self.pipeline.integration_dir(rid, branch).exists():
            return {'ok': False, 'error': 'the integration clone is missing'}
        d, rec = self.pipeline.ensure_integration(rid, branch)
        g = self.pipeline.git('_integration')
        online = self.config.repo(rid).get('push', True)
        if q:
            if not q.get('sha') and 'head' not in hold and not self._pin_earlier_version(q, hold, g, d, branch, online):
                return {'ok': False, 'error': 'The earlier version could not be verified.'}
            expected = q.get('sha')
            if not expected or expected != hold.get('head', expected):
                return {'ok': False, 'error': 'The version in the question could not be verified.'}
            answer = {'question': q['id'], 'text': self._accepted_text(expected), 'action': ACCEPT}
            # A crash can leave the signed request in the inbox between these two saves.
            if (rec.get('accepted_question'), rec.get('accepted_by'), rec['head']) == (q['id'], who, expected):
                return self._record_answer(who, answer)
        version = self._branch_version(g, d, branch, online, fetch=True)
        if q and version != expected:
            return {'ok': False, 'error': 'The branch no longer matches the version in the question.'}
        old = rec['head']
        if not version or not g.ancestor(d, old, version):
            return {'ok': False, 'error': 'The branch version does not descend from the recorded one.'}
        if online:
            g.run(d, 'merge', '--ff-only', version)
            if self._branch_version(g, d, branch, online, fetch=True) != version:
                return {'ok': False, 'error': 'The online branch changed while the version was being checked.'}
        g.require_branch(d, branch)
        if g.sha(d) != version:
            return {'ok': False, 'error': 'The branch changed while the version was being checked.'}
        rec.update(head=version, accepted_by=who, accepted_at=iso(self.clock.now()))
        if q:
            rec['accepted_question'] = q['id']
        else:
            rec.pop('accepted_question', None)
        self.store.save_integration(rid, branch, rec)
        self.log.info('INTEGRATOR', f'{branch}: new version {version[:12]} accepted by {who} (it was {old[:12]})', event='integration_accept')
        if q:
            # Replay only the acknowledgement. It must never fetch and accept another version.
            return self._record_answer(who, answer)
        (self.svc.get('quarantined') or {}).pop(f'{rid}:{branch}', None)
        for q in self.questions.items(OPEN):
            if q.get('quarantine') == f'{rid}:{branch}':
                self.questions.answer(q['id'], who, self._accepted_text(version))
        return {'ok': True}
