"""Approved tasks enter the integration branch in groups, with one full validation of the combined result (B01, R04).

``Batches`` runs in the main thread: it chooses the tasks of a group and remembers how a failed group was split.
``GroupRun`` runs in the thread of the merge step: it builds the combined result in a temporary clone, checks it and
moves the branch.

``state/service.json``, under ``batches``, for each ``<repository>:<branch>``:
``{'n': last number, 'split': [[[task, candidate], ...], ...] parts of a failed group still to do, in order,
'red': [results that failed], 'history': [last groups with their outcome and evidence]}``.

In the state of a task, ``batch``: ``{'n', 'tasks', 'phase'}`` while it is in a group, and after it entered with one;
``batch_left``: ``{'candidate', 'reason'}`` if that candidate must take the path of a single task: merge with the
present branch, new checks, new review.
"""
import json
import tempfile
from dataclasses import dataclass, field

from .diskspace import DiskFull, full_text
from .gitops import GitError, IntegrityError, NetworkUnavailable
from .pipeline import BranchQuarantine, Interrupted, ServiceWait, TaskBlocked
from .state import DONE, STEP_INTEGRATE, STEP_PUBLISH
from .storage import _rmtree
from .util import iso, safe_name, sha256_bytes
from .validation import run_pre_steps, run_validation, validation_ok

HISTORY = 20
BUILDING, TESTING, ENTERING = PHASES = ('building', 'testing', 'entering')
# Outcomes of a group.
ENTERED, RED, MOVED, EMPTY, STOPPED = 'entered', 'failed', 'moved', 'empty', 'stopped'


def names(items):
    return ', '.join(items)


@dataclass
class GroupRun:
    n: int
    repo: str
    branch: str
    members: list                       # [(task, state)] in merge order
    red: tuple = ()                     # results that already failed in this split
    from_split: bool = False
    kept: list = field(default_factory=list)
    outcomes: dict = field(default_factory=dict)    # {task: outcome of its step}; absent: back in the queue
    result: str = STOPPED
    failed: str = None                  # key of the combined result that failed
    evidence: dict = field(default_factory=dict)
    checked: bool = False
    phase: str = BUILDING

    @property
    def ids(self):
        return [task['id'] for task, _ in self.members]

    def leave(self, tid, why, blocked=None):
        """The task is no longer in this group. Its state changes only here, in memory."""
        t = next(s for task, s in self.members if task['id'] == tid)
        t.pop('batch', None)
        self.outcomes[tid] = blocked or ('interrupted', Interrupted(f'out of group {self.n}: {why}'))

    def alone(self, task, t, why):
        """This candidate goes on by itself, as without groups."""
        t['batch_left'] = {'candidate': t['candidate'], 'reason': why[:1000]}
        self.leave(task['id'], why + '. It goes on alone: update, new checks and a new review')

    # --- in the thread of the step
    def run(self, p, cancel):
        """``p``: the Pipeline. Errors of one task stay with that task; those of the branch or the network are raised."""
        try:
            self._run(p, cancel)
        except NetworkUnavailable as ex:
            raise ServiceWait(f'network:{self.repo}', 'transient', str(ex))

    def _run(self, p, cancel):
        rid, ib = self.repo, self.branch
        ready = []
        for task, t in self.members:
            try:
                found = p.mergeable(task, t, cancel)
            except TaskBlocked as ex:
                self.leave(task['id'], ex.reason, ('TaskBlocked', ex))
            except IntegrityError as ex:
                self.leave(task['id'], str(ex), ('TaskBlocked', TaskBlocked('technical', str(ex), topic='working_copy')))
            else:
                if found is None:       # it needs another step first: ``mergeable`` chose it
                    self.leave(task['id'], '', ('ok', None))
                else:
                    ready.append((task, t, found[0]))
        if not ready:
            self.result = EMPTY
            return
        home = p.root / 'worktrees' / '_batch' / safe_name(f'{rid}__{ib}')
        if home.exists():
            _rmtree(home)               # left by an engine that ended suddenly; one group at a time uses it
        home.mkdir(parents=True)
        with tempfile.TemporaryDirectory(prefix=f'{self.n}-', dir=home, ignore_cleanup_errors=True) as tmp:
            try:
                g, ws, base, result = self._build(p, cancel, ready, tmp)
            except (NetworkUnavailable, DiskFull):
                raise
            except (GitError, IntegrityError) as ex:
                if full_text(str(ex)):
                    raise
                # Nobody knows whose fault it is: the path of a single task finds it and reports it.
                for task, t, _ in ready:
                    if task['id'] not in self.outcomes:
                        self.alone(task, t, f'the combined version could not be built ({str(ex)[:300]})')
                self.kept, self.result = [], EMPTY
                return
            if not self.kept:
                self.result = EMPTY
                return
            if self._check(p, g, ws, cancel, result):
                self._enter(p, g, ws, cancel, base, result)

    def _phase(self, p, phase):
        self.phase = phase
        for task, t in self.kept:
            t['batch'] = {'n': self.n, 'tasks': [x['id'] for x, _ in self.kept], 'phase': phase}
            p.ctx.save_task(t)

    # --- the combined result
    def _heads(self, p):
        """(clone, git, record, head) of the integration branch, only if everything agrees with the record."""
        rid, ib = self.repo, self.branch
        d, rec = p.ensure_integration(rid, ib)
        gi = p.git('_integration')
        push = p.cfg.repo(rid).get('push', True)
        if push:
            gi.fetch(d)
        current = gi.sha(d)
        remote = gi.remote_ref(d, ib) if push else current
        if not current == remote == rec['head']:
            raise BranchQuarantine(rid, ib, f"{ib}: changed from outside (recorded {rec['head'][:12]}, local {current[:12]}, "
                                            f"remote {(remote or '-')[:12]})")
        return d, gi, rec, current

    def _build(self, p, cancel, ready, tmp):
        """Merge the candidates one after the other. One that does not merge, or whose reviewed change would be
        different, leaves the group."""
        rid, ib = self.repo, self.branch
        g = p.git('_batch')
        ws = p.root.joinpath(tmp, 'repo')
        with p.clone_lock(p.integration_dir(rid, ib)):
            p.promotion_guard(cancel)
            d, _, _, base = self._heads(p)
            g.clone(tmp, str(d), ws)
        g.run(ws, 'remote', 'set-url', 'origin', p.cfg.repo(rid)['url'])
        g.switch_verified(ws, 'combined', base)
        tip = base
        for task, t, repo in ready:
            tid, candidate = task['id'], t['candidate']
            g.run(ws, 'fetch', '--no-tags', str(repo), t['branch'])
            if g.sha(ws, 'FETCH_HEAD') != candidate:
                self.leave(tid, 'its version changed')
                continue
            new, why = self._merge(p, g, ws, task, t, tip)
            if new:
                tip = new
                self.kept.append((task, t))
                continue
            if tip != base:
                # Is it the branch, or only another task of this group? The second case can be tried again later.
                g.run(ws, 'reset', '--hard', base)
                alone, _ = self._merge(p, g, ws, task, t, base)
                g.run(ws, 'reset', '--hard', tip)
                if alone:
                    self.leave(tid, f'{why} of {names([x["id"] for x, _ in self.kept])}. It is tried again after them')
                    continue
            self.alone(task, t, f'{why} already in {ib}')
        self._phase(p, BUILDING)
        return g, ws, base, tip

    def _merge(self, p, g, ws, task, t, tip):
        """(new tip, None), or (None, why) with the copy again at ``tip``."""
        candidate = t['candidate']
        if g.ancestor(ws, tip, candidate):
            g.run(ws, 'merge', '--ff-only', candidate)      # it was checked and reviewed on exactly this version
            return candidate, None
        ident = p.commit_identity(None, g, ws)
        options = ('-c', 'merge.conflictStyle=merge', '-c', 'rerere.enabled=false')
        r = g._run_result(ws, *options, 'merge', '--no-ff', '-m', f"merge: {task['id']} {candidate[:12]} into {self.branch}",
                          candidate, check=False, identity=ident)
        if r.returncode or r.timed_out:
            if full_text(r.stderr + r.stdout):
                raise DiskFull(f'git merge: disk full; log {r.stderr_path}')
            conflict = bool(g.run(ws, 'diff', '--name-only', '--diff-filter=U'))
            g.run(ws, 'reset', '--hard', tip)
            if not conflict:
                raise GitError(f"git merge of {task['id']}: exit {r.returncode}; log {r.stdout_path} / {r.stderr_path}")
            return None, 'its change conflicts with the work'
        if g.delta(ws, tip, 'HEAD') != g.delta(ws, t['base'], candidate):
            g.run(ws, 'reset', '--hard', tip)
            return None, 'its reviewed change would be different together with the work'
        return g.sha(ws), None

    # --- one validation for everybody
    def _check(self, p, g, ws, cancel, result):
        if len(self.kept) == 1 and self.kept[0][1]['candidate'] == result:
            return True                 # nothing was combined: its own checks were on this exact version
        vcfg, ids = p.cfg.data['validation'], [task['id'] for task, _ in self.kept]
        chosen = self._chosen(vcfg)
        key = sha256_bytes(json.dumps([g.sha(ws, 'HEAD^{tree}'), chosen, vcfg], sort_keys=True).encode('utf-8'))
        if key in self.red:
            return self._failed(p, key, {'why': 'the same combined version already failed'})
        self._phase(p, TESTING)
        self.checked = True
        self._note(p, 'INFO', f'Group {self.n}: full checks started on {names(ids)} combined ({result[:12]}, for {self.branch}).')
        log_dir = p.log_dir(f'_group-{self.branch}-{self.n}', 'validation')
        # A new copy has none of what the preparation makes: for it every file is new.
        files = [x for x in g.run(ws, 'ls-files', '-z').split('\0') if x]
        results = run_pre_steps(vcfg, ws, files, log_dir, p.cfg.data['env'], cancel=cancel)
        ok = not results or results[-1]['exit'] == 0
        if ok and not (cancel is not None and cancel.is_set()):
            results, steps = run_validation(vcfg, ws, log_dir, p.cfg.data['env'], chosen, cancel)
            ok = validation_ok(results, steps)
        if cancel is not None and cancel.is_set():
            raise Interrupted(f'group {self.n}: checks interrupted by a stop')
        if not ok:
            failed = results[-1] if results else {}
            return self._failed(p, key, {'why': f"the check \"{failed.get('name') or '-'}\" failed",
                                         'check': failed.get('name'), 'log': failed.get('log'),
                                         'tail': str(failed.get('tail') or '')[-1500:]})
        changed = p.changed_by_checks(ws, g, result)
        if changed:
            return self._failed(p, key, {'why': f'the checks changed or left files: {changed}'[:500]})
        return True

    def _chosen(self, vcfg):
        """The checks of the plan for these tasks together, or None: all of them."""
        chosen = set()
        for task, _ in self.kept:
            wanted = task.get('validation')
            if not isinstance(wanted, list):
                return None
            chosen.update(wanted)
        return [s['name'] for s in vcfg.get('steps', []) if s['name'] in chosen] or None

    def _failed(self, p, key, evidence):
        self.result, self.failed, self.evidence = RED, key, evidence
        where = f" Log {evidence['log']}" if evidence.get('log') else ''
        if len(self.kept) == 1:
            task, t = self.kept[0]
            self.alone(task, t, f"{evidence['why']} together with the work already in {self.branch}.{where}".rstrip('.'))
        else:
            for task, _ in self.kept:
                self.leave(task['id'], f'{evidence["why"]}; the group is split in two')
        return False

    # --- the branch moves
    def _enter(self, p, g, ws, cancel, base, result):
        rid, ib, rc = self.repo, self.branch, p.cfg.repo(self.repo)
        with p.clone_lock(p.integration_dir(rid, ib)):
            p.promotion_guard(cancel)
            d, gi, rec, current = self._heads(p)
            stale = [task['id'] for task, t in self.kept if p.mandate(task, t) != t.get('gate_mandate')]
            if current != base or stale:
                self.result = MOVED
                for task, _ in self.kept:
                    self.leave(task['id'], f'{names(stale)} changed during the checks' if stale else
                               f'{ib} moved during the checks; nothing was overwritten and a new group follows')
                return
            gi.run(d, 'fetch', '--no-tags', str(ws), 'combined')
            if gi.sha(d, 'FETCH_HEAD') != result or not gi.ancestor(d, base, result):
                raise BranchQuarantine(rid, ib, 'The combined version is not the one that was checked')
            self._phase(p, ENTERING)
            for task, t in self.kept:   # all of them before the branch moves: afterwards the branch says what happened
                t['integration_journal'] = {'branch': ib, 'base': t['base'], 'candidate': t['candidate'],
                                            'started': iso(p.ctx.clock.now()),
                                            'group': {'n': self.n, 'base': base, 'result': result}}
                p.ctx.save_task(t)
            p.promotion_guard(cancel)
            if rc.get('push', True):
                self._push(p, d, gi, rc, base, result)
            gi.run(d, 'merge', '--ff-only', result)
            p.record_head(rid, ib, rec, result)
            self.result = ENTERED
            for task, t in self.kept:   # memory only: the service saves the end of each step
                t['batch'].update(result=result, phase=None)
                p.merged(task, t)
                self.outcomes[task['id']] = ('ok', None)

    def _push(self, p, d, gi, rc, base, result):
        rid, ib = self.repo, self.branch
        try:
            gi.push_commit(d, result, ib, base, list(rc['integration_branches']), rc.get('protected_branches', []))
        except NetworkUnavailable:
            raise                       # it may have arrived: the journals are settled when the network is back
        except GitError as ex:
            gi.fetch(d)
            remote = gi.remote_ref(d, ib)
            if remote == result:
                return
            for _, t in self.kept:
                t.pop('integration_journal', None)
                p.ctx.save_task(t)
            if remote != base:
                raise BranchQuarantine(rid, ib, f'{ib}: changed from outside during the merge of group {self.n} (it was {base[:12]}, '
                                                f"now {(remote or '-')[:12]}); nothing was overwritten")
            raise TaskBlocked('technical', f'{ib} could not be updated with group {self.n}: {str(ex)[:1000]}', topic='step_error',
                              step='while a group of tasks was being merged')

    @staticmethod
    def _note(p, level, text, **data):
        """One line for the log and for the activity window, with the names of the tasks."""
        note(p.ctx.log, level, text, **data)


def note(log, level, text, **data):
    log.emit(level, 'INTEGRATOR', text, event='mode_note', summary=text, **data)     # shown as it is in activity.log


class Batches:
    """Which tasks enter together, decided by the scheduler. Only the main thread uses it."""

    def __init__(self, service):
        self.svc = service

    @property
    def on(self):
        return self.svc.config.batching(self.svc.svc.get('batch_default'))

    def first_start(self):
        """The first plan of the project is about to be installed. The wizard always writes the mode of the project: a
        project made with it now is new. Every other project keeps the merge of one task at a time until told otherwise."""
        if 'mode' in self.svc.config.raw:
            self.svc.svc['batch_default'] = True

    def record(self, rid, ib):
        return (self.svc.svc.get('batches') or {}).get(f'{rid}:{ib}') or {}

    def running(self):
        return [j.extra['group'] for j in self.svc.jobs.values() if j.step == STEP_INTEGRATE and j.extra.get('group')]

    # --- scheduler
    def needs_checks(self, task, s):
        """The merge of this task starts with full checks of a combined version, as far as the saved state tells."""
        if not self.on or not s or s.get('integration_journal'):
            return False
        if self.record(task['repository'], task['integration_branch']).get('split'):
            return True                 # the next merge is a part of a failed group, whichever task comes first
        if self._alone(s):
            return False
        head = (self.svc.store.integration(task['repository'], task['integration_branch']) or {}).get('head')
        return s.get('base') != head

    def hold(self, task, s, running_steps, workers):
        """(short reason, message) while this merge cannot start, or None."""
        if not (s and s.get('integration_journal')):
            branch = task['repository'], task['integration_branch']
            for tid, other in self.svc.store.tasks().items():
                o = self.svc.task(tid)
                if (((other.get('integration_journal') or {}).get('group')) and other.get('status') != DONE and o
                        and tid != task['id'] and not self.svc._parked(o) and (o['repository'], o['integration_branch']) == branch):
                    return 'an interrupted merge comes first', f'waits for {tid}: its interrupted merge must be completed first'
        if self.needs_checks(task, s):
            limit = int(workers.get('validation', 1))
            if self.slots(running_steps) >= limit:
                return 'checks busy', f'waits for a free test slot (limit: {limit})'
        return None

    def slots(self, running_steps):
        """Test slots in use: the checks of single tasks and of the groups."""
        return running_steps.count(STEP_PUBLISH) + len(self.running())

    def waits(self, job):
        """Message for a task that waits for the merge that ``job`` does, or None if it is not a group."""
        lead = self.svc.jobs.get(job.extra.get('lead') or job.tid)
        group = lead and lead.extra.get('group')
        return group and f'waits for group {group.n}: {names(group.ids)} are being merged into {group.branch}'

    @staticmethod
    def _alone(s):
        left = s.get('batch_left')
        return bool(left) and left.get('candidate') == s.get('candidate')

    def form(self, task, s, states):
        """The group to merge now that ``task`` is the first in the queue, or None: it is merged by itself, as without
        groups. While a failed group is being split its parts come first, one after the other."""
        if not self.on or s.get('integration_journal'):
            return None
        rid, ib = task['repository'], task['integration_branch']
        svc = self.svc
        queue = [(task, s)]
        anc, workers = svc.plan_ancestors(), svc.config.data['workers']
        steps = [j.step for j in svc.jobs.values()]
        for tid, other, o, step in svc.candidates(states):
            if (tid != task['id'] and step == STEP_INTEGRATE and o and (other['repository'], other['integration_branch']) == (rid, ib)
                    and not o.get('integration_journal') and svc.blocking_reason(other, o, step, states, anc, steps, workers) is None):
                queue.append((other, o))
        rec = dict(self.record(rid, ib))
        size = svc.config.data['integration']['batch_size']
        by_key = {(x['id'], o['candidate']): (x, o) for x, o in queue if not self._alone(o)}
        parts = [[by_key[tuple(key)] for key in part if tuple(key) in by_key] for part in rec.get('split') or []]
        parts = [part for part in parts if part]
        if parts:
            members = parts[0]
        elif self._alone(s):
            return None
        else:
            members = [(x, o) for x, o in queue if not self._alone(o)][:size]
            head = (svc.store.integration(rid, ib) or {}).get('head')
            if s.get('base') == head and (len(members) == 1 or self.slots(steps) >= int(workers.get('validation', 1))):
                return None             # nothing to combine: its own checks were on this exact version
        rec.update(n=rec.get('n', 0) + 1, split=[[[x['id'], o['candidate']] for x, o in part] for part in parts])
        if not parts:
            rec['red'] = []
        self._save(rid, ib, rec)
        return GroupRun(rec['n'], rid, ib, members, tuple(rec.get('red') or ()), bool(parts))

    def _save(self, rid, ib, rec):
        self.svc.svc['batches'] = {**(self.svc.svc.get('batches') or {}), f'{rid}:{ib}': rec}

    def started(self, group):
        note(self.svc.log, 'INFO', f"Group {group.n} for {group.branch}: {names(group.ids)}"
             + (', part of a group that failed.' if group.from_split else '.'), group=group.n, tasks=group.ids, branch=group.branch)

    def finished(self, group):
        """Record what happened, before anything else starts on the branch."""
        rec = dict(self.record(group.repo, group.branch))
        ids = [task['id'] for task, _ in group.kept]
        split = list(rec.get('split') or [])
        if group.from_split and group.result in (ENTERED, RED, EMPTY):
            split = split[1:]
        text, level = None, 'INFO'
        if group.result == ENTERED:
            text = f'Group {group.n} entered {group.branch}: {names(ids)}, ' + (
                'with one full check of the combined version.' if group.checked else 'already checked on this version.')
        elif group.result == RED:
            level = 'WARN'
            rec['red'] = [*(rec.get('red') or []), group.failed]
            why = group.evidence['why']
            if len(ids) > 1:
                keys = [[task['id'], t['candidate']] for task, t in group.kept]
                half = (len(keys) + 1) // 2
                split = [keys[:half], keys[half:], *split]
                text = (f'Group {group.n} did not enter {group.branch}: {why}. To find the cause it is split in two: '
                        f'{names(ids[:half])}, then {names(ids[half:])}.')
            else:
                text = (f'{ids[0]} did not enter {group.branch} with group {group.n}: {why}. '
                        'It goes on alone, with new checks and a new review.')
        elif group.result == MOVED:
            text = f'Group {group.n} did not enter {group.branch}, which moved during its checks. A new group follows.'
        rec['split'] = split
        if not split:
            rec['red'] = []
        rec['history'] = [*(rec.get('history') or []), {
            'n': group.n, 'tasks': group.ids, 'merged' if group.result == ENTERED else 'combined': ids, 'outcome': group.result,
            'checked': group.checked, 'at': iso(self.svc.clock.now()), **group.evidence}][-HISTORY:]
        self._save(group.repo, group.branch, rec)
        if text:
            note(self.svc.log, level, text, group=group.n, tasks=ids, branch=group.branch, outcome=group.result,
                 check=group.evidence.get('check'), log_file=group.evidence.get('log'))
        self.svc.save_svc()

    def lines(self):
        """What ``ork status`` says of the groups."""
        out = []
        words = {BUILDING: 'being combined', TESTING: 'full checks of the combined version', ENTERING: 'entering the branch'}
        for group in self.running():
            out.append(f'Group {group.n} for {group.branch}: {names([x["id"] for x, _ in group.kept] or group.ids)} ({words[group.phase]})')
        for key, rec in (self.svc.svc.get('batches') or {}).items():
            if rec.get('split'):
                out.append(f"Looking for the task that makes the checks fail in {key.split(':', 1)[1]}: "
                           + ' | '.join(names([tid for tid, _ in part]) for part in rec['split']))
        return out
