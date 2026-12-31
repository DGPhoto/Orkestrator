"""Project checkpoints with a preview of the restore (M15, rest of R11).

A checkpoint is a folder in ``checkpoints/`` of the instance: the engine state saved by ``checkpoint.py`` (U02) and a
manifest with the code version of each integration branch, the plan revision and the settings without secret values.

A restore never goes back in the Git history: it adds a commit with the files of the checkpoint on top of the present
one, and installs the plan of the checkpoint as a new revision. Before the first change it saves a checkpoint of the
present state and a record of every step. The record takes the place of the plan journal, with content that the engine
refuses: an engine cannot start on a project that is half restored. ``resume_restore`` completes it.
"""
import json
import os
import re
import tempfile
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from . import multiproject
from .checkpoint import CheckpointError, create_checkpoint, read_checkpoint
from .clock import Clock
from .config import STORAGE_LIVE, ConfigError, load_config
from .eventlog import redact
from .gitops import Git, GitError
from .plan import delta, plan_hash, tasks_by_id, validate_plan
from .procs import build_env, secret_like_name
from .state import DONE, Store
from .storage import ENGINE_IDENTITY
from .util import (OrchestratorError, ProcessLock, canonical_json, iso, read_json, safe_name, sha256_bytes, sha256_file,
                   stamp, write_json)

KIND = 'orkestrator-project-checkpoint'
FORMAT_VERSION = 1
FOLDER = 'checkpoints'
MANIFEST, ENGINE_STATE = 'checkpoint.json', 'engine.json'
JOURNAL = 'plan/journal.json'
WITHHELD = '(enter this value again)'

LIMITS = (
    'External databases and other outside services: their data stays as it is now.',
    'Releases, packages and deployments already published: they are not withdrawn or changed.',
    'Git history: nothing is removed. A restore adds a new commit, and other branches stay as they are.',
    'Secret values: they are never saved in a checkpoint.',
    'Files that the settings or the plan refer to, such as instructions: they stay as they are now.',
    'Logs, answers, counters and costs: they stay as they are now.',
)

# Values of ``ProjectCheckpointError.reason``.
NOT_FOUND, DAMAGED, NOT_READY = 'not_found', 'damaged', 'not_ready'
BUSY = 'busy'                       # the engine is running, or it is not certain that it has stopped
REFUSED = 'refused'                 # unsaved work or another obstacle: see ``obstacles``
NOT_CONFIRMED = 'not_confirmed'     # not the preview of this restore, or something changed after it
NOTHING = 'nothing'                 # the project already is as in the checkpoint
INTERRUPTED = 'interrupted'         # the restore began and is not complete
NO_RESTORE = 'no_restore'           # there is nothing to resume or abandon

_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}')
_URL_PASSWORD = re.compile(r'://[^\s/?#@:]*:[^\s/?#@]+@')
_WEB_USER = re.compile(r'(?i)https?://[^\s/?#@]+@')
_AUTHORIZATION = re.compile(r'(?i)authorization\s*[:=]\s*\S')
_REFERENCE = re.compile(r'\$\{?\w+\}?')
_ASSIGNMENT = re.compile(r'-*([\w-]+)=(.+)', re.DOTALL)
_OTHER_SECRET_NAMES = re.compile(r'(?i)(?:passwd|passphrase|credentials?|authorization)$')


class ProjectCheckpointError(OrchestratorError):
    def __init__(self, reason, message, obstacles=()):
        super().__init__(message)
        self.reason = reason
        self.obstacles = tuple(obstacles)


@dataclass(frozen=True)
class Summary:
    """One line of the list. ``problem``: why the checkpoint cannot be used, '' if it can."""
    id: str
    created: str = ''
    label: str = ''
    automatic: bool = False         # made by a restore, before it changed anything
    engine_version: str = ''
    code: tuple = ()                # {'repository', 'branch', 'commit'}; commit None: the branch did not exist
    plan: dict = None               # {'rev', 'sha', 'tasks'}
    settings: dict = None           # without secret values
    enter_again: tuple = ()         # names of the settings whose value was not saved
    problem: str = ''


@dataclass(frozen=True)
class Preview:
    """What a restore changes. ``token`` confirms exactly this preview."""
    id: str
    created: str
    code: tuple                     # {'repository', 'branch', 'now', 'then', 'files', 'online'}
    kept_branches: tuple            # {'repository', 'branch', 'why'}
    plan: dict                      # {'now', 'from', 'new', 'added', 'removed', 'changed', 'top_level'} or None
    settings: tuple                 # names of the settings that change
    enter_again: tuple              # settings to enter again after the restore
    kept_secrets: tuple             # secret values not in the checkpoint: the present ones stay
    removed_secrets: tuple          # secret values that disappear from the settings
    tasks_again: tuple              # merged after the checkpoint: to be done again
    tasks_done: tuple               # not completed now, completed in the checkpoint
    tasks_removed: tuple            # not in the plan of the checkpoint
    not_covered: tuple
    obstacles: tuple                # why the restore would be refused now
    token: str

    @property
    def changes(self):
        return bool(self.code or self.plan or self.settings or self.tasks_again or self.tasks_done
                    or self.tasks_removed)

    def as_dict(self):
        return asdict(self)

    def lines(self):
        """The preview in plain English, for the terminal."""
        out = [f'Checkpoint {self.id} of {self.created}']
        for c in self.code:
            where = 'a new commit, also in the online copy' if c['online'] else 'a new commit'
            out.append(f"Code: {c['repository']}, branch {c['branch']}: from {c['now'][:12]} back to the files of "
                       f"{c['then'][:12]}, with {where}. Files changed: {len(c['files'])}")
            out += [f'  {name}' for name in c['files']]
        out += [f"Code: {b['repository']}, branch {b['branch']} stays as it is: {b['why']}" for b in self.kept_branches]
        if self.plan:
            p = self.plan
            out.append(f"Plan: the content of revision {p['from']} replaces revision {p['now']}, as new revision "
                       f"{p['new']}. Approvals already given are asked again")
            out += [f'  {word}: {", ".join(p[key])}' for key, word in (
                ('added', 'tasks that come back'), ('removed', 'tasks removed'), ('changed', 'tasks changed'),
                ('top_level', 'other fields changed')) if p[key]]
        for names, text in ((self.tasks_again, 'Tasks to be done again'), (self.tasks_done, 'Tasks completed again'),
                            (self.tasks_removed, 'Tasks whose progress is removed'),
                            (self.settings, 'Settings that change'),
                            (self.enter_again, 'Settings to enter again after the restore'),
                            (self.kept_secrets, 'Secret settings that keep their present value'),
                            (self.removed_secrets, 'Secret settings that are removed')):
            if names:
                out.append(f"{text}: {', '.join(names)}")
        if self.tasks_again:
            out.append('  If the development branch of one of these tasks is still online, Orkestrator asks you what '
                       'to do with it.')
        if not self.changes:
            out.append('Nothing changes: the project already is as in this checkpoint.')
        out += ['Not covered:', *(f'  {text}' for text in self.not_covered)]
        if self.obstacles:
            out += ['The restore is not possible now:', *(f'  {text}' for text in self.obstacles)]
        return out


# --- values that are never saved -----------------------------------------------------------------

def _hide_text(text):
    for _ in range(5):              # hiding one part can bring another one into view
        hidden = _URL_PASSWORD.sub('://***@', redact(text))
        if hidden == text:
            break
        text = hidden
    return text


def _hide_state(value):
    """A copy of engine state where the text that looks like a credential is hidden."""
    if isinstance(value, str):
        return _hide_text(value)
    if isinstance(value, dict):
        return {_hide_text(k): '' if secret_like_name(k) and isinstance(v, str) else _hide_state(v)
                for k, v in value.items()}
    if isinstance(value, list):
        return [_hide_state(v) for v in value]
    return value


def _secret_name(name):
    name = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', str(name)).replace('-', '_')
    return secret_like_name(name) or bool(_OTHER_SECRET_NAMES.search(name))


def _secret_text(text):
    found = _ASSIGNMENT.fullmatch(text)
    if found and _secret_name(found[1]):
        return not _REFERENCE.fullmatch(found[2])
    return (text == WITHHELD or redact(text) != text
            or any(pattern.search(text) for pattern in (_URL_PASSWORD, _WEB_USER, _AUTHORIZATION)))


def _secret_value(value):
    """True for a value under a secret name: ``$NAME`` only says where the value is."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return False
    return value != '' and not (isinstance(value, str) and _REFERENCE.fullmatch(value))


def _hide_settings(value, where='', names=None):
    """(settings with ``WITHHELD`` in place of the secret values, names of those settings)."""
    names = [] if names is None else names

    def item(child, path, named):
        if (named and _secret_value(child)) or (isinstance(child, str) and _secret_text(child)):
            names.append(path)
            return WITHHELD
        return _hide_settings(child, path, names)[0]

    if isinstance(value, dict):
        out = {}
        for key, child in value.items():
            if _hide_text(key) != key:
                raise ProjectCheckpointError(NOT_READY, 'The name of a setting in project.json seems to hold a '
                                             f'credential ({where or "first level"}). Remove it, then try again.')
            out[key] = item(child, f'{where}.{key}' if where else key, _secret_name(key))
        return out, names
    if isinstance(value, list):
        out, named = [], False
        for number, child in enumerate(value):
            option = isinstance(child, str) and child.startswith('-')
            out.append(item(child, f'{where}[{number}]', named and not option))
            named = option and '=' not in child and _secret_name(child.lstrip('-'))
        return out, names
    return value, names


def _same(a, b):
    return canonical_json(a) == canonical_json(b)


def _with_present_secrets(saved, now, now_hidden):
    """The saved settings, with the secret values that are still in the same place in the present ones."""
    if _same(saved, now_hidden):
        return now
    if isinstance(saved, dict) and isinstance(now, dict):
        return {k: _with_present_secrets(v, now[k], now_hidden[k]) if k in now else v for k, v in saved.items()}
    return saved


def _to_enter(value, where=''):
    """Names of the settings that hold ``WITHHELD``."""
    if value == WITHHELD:
        return [where]
    if isinstance(value, dict):
        return [n for k, v in value.items() for n in _to_enter(v, f'{where}.{k}' if where else k)]
    if isinstance(value, list):
        return [n for i, v in enumerate(value) for n in _to_enter(v, f'{where}[{i}]')]
    return []


def _changed_names(old, new, where=''):
    if _same(old, new):
        return []
    if not isinstance(old, dict) or not isinstance(new, dict):
        return [where]
    out = []
    for key in sorted(old.keys() | new.keys()):
        path = f'{where}.{key}' if where else key
        out += _changed_names(old[key], new[key], path) if key in old and key in new else [path]
    return out


# --- the project as it is now --------------------------------------------------------------------

class _Now:
    """Settings, plan and tasks of the project on disk. Reading changes nothing."""

    def __init__(self, instance):
        self.root = Path(instance)
        if not (self.root / 'state' / 'plan' / 'current.json').is_file():
            raise ProjectCheckpointError(NOT_READY, 'This project has no installed plan yet, so there is nothing to '
                                                    'save or restore. Start the project first.')
        self.store = Store(self.root)
        try:
            self.config = load_config(self.root)
            self.settings = json.loads(self.config.source.decode('utf-8-sig'))
            self.svc = self.store.service()
            self.plan = self.store.get('plan/current.json', None)
            meta = self.svc.get('plan') or {}
            self.rev, self.plan_sha = meta.get('rev'), plan_hash(self.plan)
            valid = type(self.rev) is int and meta.get('sha') == self.plan_sha
            self.tasks = self.store.tasks()
        except (ConfigError, OSError, ValueError, TypeError, AttributeError) as ex:
            raise ProjectCheckpointError(NOT_READY, f'The settings or the saved state cannot be read: {ex}') from ex
        if not valid:
            raise ProjectCheckpointError(NOT_READY, 'The installed plan does not match its recorded revision.')
        if self.store.corrupt:
            raise ProjectCheckpointError(NOT_READY, 'The saved state of some tasks cannot be read: '
                                                    + ', '.join(sorted(self.store.corrupt)))
        self.hidden, self.secrets = _hide_settings(self.settings)

    def branches(self):
        return [(rid, branch) for rid, repo in self.config.data['repositories'].items()
                for branch in repo['integration_branches']]

    def clone(self, rid, branch):
        return self.root / 'worktrees' / '_integration' / safe_name(f'{rid}__{branch}')

    def online(self, rid):
        return self.config.repo(rid).get('push', True)

    def git(self, work, log_dir=None):
        """``work``: folder for the logs and the empty hooks. GIT_OPTIONAL_LOCKS: ``git status`` writes nothing."""
        env = {**build_env(self.config.data['env']), 'GIT_OPTIONAL_LOCKS': '0'}
        return Git(log_dir or Path(work) / 'logs', env, (), self.config.data['network'].get('git_timeout_seconds', 120),
                   hooks_dir=Path(work) / 'hooks', discard_dir=self.root / 'discarded' / '_checkpoint')


def _online_commit(git, cwd, address, branch):
    """Present commit of a branch of the online copy, None if it does not exist. Fetches nothing."""
    name = f'refs/heads/{branch}'
    for line in git.run(cwd, 'ls-remote', address, name).splitlines():
        commit, _, ref = line.partition('\t')
        if ref == name:
            return commit
    return None


def _code_versions(now, git, cwd):
    out = []
    for rid, branch in now.branches():
        record = now.store.integration(rid, branch)
        if record:
            commit = record.get('head')
        else:                       # no task has used this branch yet
            repo = now.config.repo(rid)
            commit = (_online_commit(git, cwd, repo['url'], branch)
                      or (repo['integration_branches'][branch] or {}).get('start'))
        out.append({'repository': rid, 'branch': branch, 'commit': commit})
    return out


# --- engine stopped ------------------------------------------------------------------------------

def _engine_obstacles(instance, clock):
    status = multiproject.project_status(instance, clock=clock)
    if status.engine != multiproject.STOPPED:
        return [f'The engine must be stopped first ({status.detail}).']
    if status.step_running is not False:
        return [f'Work may still be in progress ({status.detail}). Start and stop the project, then try again.']
    return []


@contextmanager
def _stopped(instance, clock):
    """The engine is stopped, and cannot start until the end."""
    instance = Path(instance)
    problems = _engine_obstacles(instance, clock)
    if problems:
        raise ProjectCheckpointError(BUSY, ' '.join(problems), problems)
    held = []
    try:
        for name in multiproject.ENGINE_LOCKS:
            lock = ProcessLock(instance / name)
            if not lock.try_acquire():
                raise ProjectCheckpointError(BUSY, 'The engine has just started. Stop it, then try again.')
            held.append(lock)
        if any((instance / 'state' / 'processes').glob('*.json')):      # it ran between the check and the lock
            raise ProjectCheckpointError(BUSY, 'Work may still be in progress. Try again in a moment.')
        yield
    finally:
        for lock in reversed(held):
            lock.release()


# --- create, list, read --------------------------------------------------------------------------

def _manifest_hash(doc):
    return sha256_bytes(canonical_json({k: v for k, v in doc.items() if k != 'sha256'}).encode('utf-8'))


def _create(now, clock, label='', automatic=False):
    with tempfile.TemporaryDirectory() as tmp:
        code = _code_versions(now, now.git(tmp), tmp)
    parent = now.root / FOLDER
    parent.mkdir(exist_ok=True)
    base = name = 'cp-' + stamp(clock=clock)
    number = 1
    while True:
        try:
            (parent / name).mkdir()
            break
        except FileExistsError:
            number += 1
            name = f'{base}-{number}'
    folder = parent / name
    state = create_checkpoint(folder / ENGINE_STATE, service=_hide_state(now.svc), tasks=_hide_state(now.tasks),
                              plan=_hide_state(now.plan), clock=clock)
    doc = {'kind': KIND, 'format_version': FORMAT_VERSION, 'id': name, 'created': state.created,
           'label': _hide_text(str(label or '')), 'automatic': automatic, 'engine_version': state.engine_version,
           'project': now.config.project_id, 'code': code,
           'plan': {'rev': now.rev, 'sha': now.plan_sha, 'tasks': len(now.plan['tasks'])},
           'settings': now.hidden, 'enter_again': now.secrets, 'engine_state_sha256': sha256_file(folder / ENGINE_STATE)}
    doc['sha256'] = _manifest_hash(doc)
    write_json(folder / MANIFEST, doc, clock=clock)     # last: without it the checkpoint does not count
    return _summary(_read(now.root, name)[0])


def create(instance, *, label='', clock=None):
    """Save a checkpoint of the project and return its ``Summary``. The engine must be stopped: only then do code,
    plan and settings belong to the same moment. Unfinished tasks are not an obstacle."""
    clock = clock or Clock()
    with _stopped(instance, clock):
        _no_pending_restore(instance)
        return _create(_Now(instance), clock, label)


def _read(instance, checkpoint_id):
    """(manifest, engine state) of a checkpoint that was not damaged."""
    if not isinstance(checkpoint_id, str) or not _ID.fullmatch(checkpoint_id):
        raise ProjectCheckpointError(NOT_FOUND, f'This is not the ID of a checkpoint: {checkpoint_id!r}.')
    folder = Path(instance) / FOLDER / checkpoint_id
    if not folder.is_dir():
        raise ProjectCheckpointError(NOT_FOUND, f'There is no checkpoint {checkpoint_id}.')
    try:
        doc = read_json(folder / MANIFEST)
        if not isinstance(doc, dict) or doc.get('kind') != KIND:
            raise ValueError('it is not a project checkpoint')
        if doc.get('format_version') != FORMAT_VERSION:
            raise ValueError(f"unknown format version {doc.get('format_version')!r}")
        if doc.get('id') != checkpoint_id or doc.get('sha256') != _manifest_hash(doc):
            raise ValueError('its content was altered')
        if doc['engine_state_sha256'] != sha256_file(folder / ENGINE_STATE):
            raise ValueError('its engine state was altered')
        return doc, read_checkpoint(folder / ENGINE_STATE)
    except FileNotFoundError as ex:
        raise ProjectCheckpointError(DAMAGED, f'The checkpoint {checkpoint_id} is incomplete.') from ex
    except (OSError, ValueError, KeyError, RecursionError, CheckpointError) as ex:
        raise ProjectCheckpointError(DAMAGED, f'The checkpoint {checkpoint_id} cannot be used: {ex}.') from ex


def _summary(doc):
    return Summary(doc['id'], doc['created'], doc['label'], doc['automatic'], doc['engine_version'],
                   tuple(doc['code']), doc['plan'], doc['settings'], tuple(doc['enter_again']))


def list_checkpoints(instance):
    """``Summary`` of every checkpoint, the latest first. Damaged ones are listed with their ``problem``."""
    folder = Path(instance) / FOLDER
    out = []
    for path in folder.iterdir() if folder.is_dir() else ():
        if path.is_dir() and _ID.fullmatch(path.name):
            try:
                out.append(_summary(_read(instance, path.name)[0]))
            except ProjectCheckpointError as ex:
                out.append(Summary(path.name, problem=str(ex)))
    # The number after the time is compared as a number: -10 comes after -9.
    return sorted(out, key=lambda s: [(len(part), part) for part in s.id.split('-')], reverse=True)


# --- what a restore would do ---------------------------------------------------------------------

@dataclass
class _Work:
    """The preview and what is needed to carry it out."""
    preview: Preview
    settings: object        # settings to write, without secret values; None if they stay
    plan: object            # content of the new plan revision, None if it stays
    tasks: dict             # {task ID: state to save, None to remove it}


def _saved_plan(now, doc, state):
    if plan_hash(state.plan) == doc['plan']['sha']:
        return state.plan
    # Something in it looked like a credential and was hidden: the engine keeps every revision.
    try:
        plan = now.store.get(f"plan/revisions/{doc['plan']['rev']:04d}.json", {}).get('plan')
        if plan is not None and plan_hash(plan) == doc['plan']['sha']:
            return plan
    except (OSError, ValueError, AttributeError):
        pass
    raise ProjectCheckpointError(DAMAGED, f"The plan revision {doc['plan']['rev']} of this checkpoint is no longer "
                                          'available.')


def _unsaved_work(now, git):
    out = []
    for tid, t in now.tasks.items():
        if t.get('job') or t.get('integration_journal') or (t.get('started') and t.get('status') != DONE):
            out.append(f'{tid} has started and is not merged yet: finish it first.')
    folder = now.root / 'worktrees'
    for path in sorted(folder.iterdir()) if folder.is_dir() else ():
        repo = path / 'repo'
        if (repo / '.git').exists() and (not git.clean(repo) or git.incomplete_operation(repo)):
            out.append(f'There are changes that are not saved in {repo}.')
    if now.svc.get('quarantined'):
        out.append('A branch is on hold because it changed outside Orkestrator: answer its question first.')
    if now.store.get('answer-journal.json', None) or now.store.get(JOURNAL, None):
        out.append('A plan or an answer is still being recorded: start and stop the project, then try again.')
    for path in sorted((now.root / 'state' / 'storage').glob('*.json')):
        saved = read_json(path)
        if saved.get('journal') or saved.get('changes'):
            out.append('The changes in the project folder are not all saved in the project yet: start the project and '
                       'complete them first.')
    return out


def _compare_code(now, git, doc):
    """(branches that go back, branches that stay with the reason, obstacles)."""
    back, kept, obstacles = [], [], []
    saved = {(c['repository'], c['branch']): c['commit'] for c in doc['code']}
    for rid, branch in sorted(set(saved) | set(now.branches())):
        then, name = saved.get((rid, branch)), {'repository': rid, 'branch': branch}
        record = now.store.integration(rid, branch)
        if not record:
            continue                # no work of Orkestrator to undo
        if not then:
            kept.append({**name, 'why': 'it did not exist yet in this checkpoint'})
            continue
        if (rid, branch) not in now.branches():
            kept.append({**name, 'why': 'the present settings no longer use it'})
            continue
        d, head, where = now.clone(rid, branch), record['head'], f'{branch} ({rid})'
        if not (d / '.git').exists():
            obstacles.append(f'{where}: its working copy is missing. Start and stop the project, then try again.')
            continue
        if git.branch(d) != branch or git.sha(d) != head or git.remote_url(d) != now.config.repo(rid)['url']:
            obstacles.append(f'{where}: its working copy changed outside Orkestrator.')
            continue
        if not git.clean(d) or git.incomplete_operation(d):
            obstacles.append(f'There are changes that are not saved in {d}.')
        if now.online(rid):
            try:
                if _online_commit(git, d, 'origin', branch) != head:
                    obstacles.append(f'{where}: the online copy changed outside Orkestrator.')
            except GitError:
                obstacles.append(f'{where}: the online copy cannot be reached.')
        if git.rc(d, 'cat-file', '-e', then + '^{commit}') != 0 or not git.ancestor(d, then, head):
            obstacles.append(f'{where}: the version {then[:12]} of the checkpoint is not in the history of the branch.')
            continue
        files = git.diff_paths(d, head, then)
        if files:
            back.append({**name, 'now': head, 'then': then, 'files': files, 'online': now.online(rid)})
    return back, kept, obstacles


def _compare_tasks(now, state, plan, back):
    """{task ID: state to save, or None to start again}. Tasks that are not listed stay as they are."""
    present, wanted = tasks_by_id(now.plan), tasks_by_id(plan)
    back = {(c['repository'], c['branch']) for c in back}
    out = {}
    for tid in sorted(set(now.tasks) | set(state.tasks)):
        current, saved = now.tasks.get(tid), state.tasks.get(tid) or {}
        if saved.get('status') == DONE:
            if not current or (current.get('status'), current.get('integrated_sha')) != (DONE, saved.get('integrated_sha')):
                out[tid] = saved
        elif current and tid not in wanted:
            out[tid] = None
        elif current and current.get('status') == DONE and current.get('integrated_sha'):
            task = present.get(tid) or wanted[tid]
            if (task.get('repository'), task.get('integration_branch')) in back:
                out[tid] = None     # its code goes away
    return out


def _check_target(now, plan, settings, tasks, enter_again):
    """The project must be able to start with the restored settings and plan."""
    out = []
    for rid in sorted({rid for rid, branch in now.branches() if now.store.integration(rid, branch)}):
        old, new = ((s.get('repositories') or {}).get(rid) or {} for s in (now.settings, settings))
        if any(not _same(old.get(k), new.get(k)) for k in ('url', 'push')):
            out.append(f'The address of the repository {rid} is not the one of the checkpoint: change it back in '
                       'project.json first.')
    old, new = ({k: v for k, v in (s.get('storage') or {}).items() if k not in STORAGE_LIVE}
                for s in (now.settings, settings))
    if not _same(old, new):
        out.append('The project folder is not the one of the checkpoint: change the group "storage" back in '
                   'project.json first.')
    if out:
        return out
    try:
        config = load_config(now.root, json.dumps(settings).encode('utf-8'))
    except ConfigError as ex:
        return [] if enter_again else [f'The settings of the checkpoint are not valid in this version: {ex}']
    done = [tid for tid, t in {**now.tasks, **tasks}.items() if t and t.get('status') == DONE]
    try:
        errors, _ = validate_plan(plan, config, config.data['workers']['development'], done=done)
    except OrchestratorError as ex:
        errors = [str(ex)]
    return ['The plan of the checkpoint is not valid with its settings: ' + '; '.join(errors)] if errors else []


def _open_questions(now, tasks):
    items = read_json(now.root / 'questions' / 'questions.json', {'items': []}).get('items') or []
    return [f"Answer the question {q.get('id')} first: it is about a task that the restore changes." for q in items
            if q.get('status') == 'open' and ({q.get('task')} | set(q.get('blocked_tasks') or [])) & set(tasks)]


def _plan_restore(now, checkpoint_id, git, extra=()):
    doc, state = _read(now.root, checkpoint_id)
    if doc['project'] != now.config.project_id:
        raise ProjectCheckpointError(DAMAGED, f'The checkpoint {checkpoint_id} belongs to another project.')
    obstacles = [*extra, *_unsaved_work(now, git)]
    code, kept, problems = _compare_code(now, git, doc)
    obstacles += problems
    plan = _saved_plan(now, doc, state)
    tasks = _compare_tasks(now, state, plan, code)
    obstacles += _open_questions(now, tasks)

    settings = _with_present_secrets(doc['settings'], now.settings, now.hidden)
    enter_again = _to_enter(settings)
    names = _changed_names(now.hidden, doc['settings'])
    obstacles += _check_target(now, plan, settings, tasks, enter_again)

    changes = None
    # Also for the same plan if tasks start again: approvals belong to a revision and must not be used twice.
    if plan_hash(plan) != now.plan_sha or tasks:
        d = delta(now.plan, plan)
        changes = {'now': now.rev, 'from': doc['plan']['rev'], 'new': now.rev + 1, 'added': tuple(d['added']),
                   'removed': tuple(d['removed']), 'changed': tuple(d['changed']), 'top_level': tuple(d['top_level'])}
    wanted = tasks_by_id(plan)
    shown = {
        'id': doc['id'], 'created': doc['created'], 'code': tuple(code), 'kept_branches': tuple(kept), 'plan': changes,
        'settings': tuple(names), 'enter_again': tuple(enter_again),
        'kept_secrets': tuple(n for n in doc['enter_again'] if n not in enter_again),
        'removed_secrets': tuple(n for n in now.secrets if n not in doc['enter_again']),
        'tasks_again': tuple(tid for tid, t in tasks.items() if t is None and tid in wanted),
        'tasks_done': tuple(tid for tid, t in tasks.items() if t is not None),
        'tasks_removed': tuple(tid for tid, t in tasks.items() if t is None and tid not in wanted),
        'not_covered': LIMITS}
    # What is confirmed: these changes, from this state of the project.
    token = sha256_bytes(canonical_json([shown, doc['sha256'], sha256_bytes(now.config.source), now.plan_sha, now.tasks])
                         .encode('utf-8'))
    return _Work(Preview(**shown, obstacles=tuple(obstacles), token=token), doc['settings'] if names else None,
                 plan if changes else None, tasks)


def preview(instance, checkpoint_id, *, clock=None):
    """``Preview`` of the restore. Changes nothing, and also works while the engine runs: ``obstacles`` then says
    why the restore would be refused."""
    clock = clock or Clock()
    _no_pending_restore(instance)
    now = _Now(instance)
    with tempfile.TemporaryDirectory() as tmp:
        return _plan_restore(now, checkpoint_id, now.git(tmp), _engine_obstacles(instance, clock)).preview


# --- restore -------------------------------------------------------------------------------------

def pending_restore(instance):
    """{'checkpoint', 'safety', 'phase', 'by', 'utc'} of a restore that was interrupted, or None."""
    try:
        record = read_json(Path(instance) / 'state' / JOURNAL).get('restore')
    except FileNotFoundError:
        return None
    except (OSError, ValueError, AttributeError) as ex:
        raise ProjectCheckpointError(NOT_READY, f'The record of the plan cannot be read: {ex}') from ex
    return {k: record[k] for k in ('checkpoint', 'safety', 'phase', 'by', 'utc')} if record else None


def _no_pending_restore(instance):
    pending = pending_restore(instance)
    if pending:
        raise ProjectCheckpointError(INTERRUPTED, f"The restore of {pending['checkpoint']} was interrupted: resume it "
                                                  'first.')


def _put_record(store, record):
    """The engine reads this file as a plan journal. The revision numbers make it refuse to start."""
    store.put(JOURNAL, {'old_rev': 0, 'new_rev': 0, 'old_sha': None, 'new_sha': None, 'delta': {}, 'text': '{}',
                        'by': record['by'], 'utc': record['utc'],
                        'reason': f"Restore of {record['checkpoint']} not complete: resume it", 'restore': record})


def _restore_git(now):
    return now.git(now.root / 'tmp' / 'checkpoint', now.root / 'logs' / 'git' / '_checkpoint')


def restore(instance, checkpoint_id, *, confirm, who=None, clock=None):
    """Restore the checkpoint. ``confirm``: ``token`` of the preview that the person accepted. ``who``: a person who
    may stop the project and approve its plan (default: the default identity of the settings).

    Returns {'safety': ID of the checkpoint of the state before the restore, 'enter_again', 'settings_kept',
    'preview'}. An error with reason ``interrupted`` means that the restore began: see ``resume_restore``."""
    clock = clock or Clock()
    with _stopped(instance, clock):
        _no_pending_restore(instance)
        now = _Now(instance)
        who = now.config.resolve_human(who, 'operator_roles')
        git = _restore_git(now)
        work = _plan_restore(now, checkpoint_id, git)
        shown = work.preview
        if work.plan:
            now.config.resolve_human(who, 'plan_approvers')
        if shown.obstacles:
            raise ProjectCheckpointError(REFUSED, 'The restore is not possible now:\n- ' + '\n- '.join(shown.obstacles),
                                         shown.obstacles)
        if confirm != shown.token:
            raise ProjectCheckpointError(NOT_CONFIRMED, 'The restore was not confirmed, or the project changed after '
                                                        'the preview. Look at the preview again.')
        if not shown.changes:
            raise ProjectCheckpointError(NOTHING, 'The project already is as in this checkpoint.')
        safety = _create(now, clock, f'Before the restore of {checkpoint_id}', automatic=True)
        utc = iso(clock=clock)
        branches = []
        for c in shown.code:
            d = now.clone(c['repository'], c['branch'])
            new = git.run(d, 'commit-tree', c['then'] + '^{tree}', '-p', c['now'], '-m',
                          f"Restore the files of {c['then'][:12]} (checkpoint {checkpoint_id})", identity=ENGINE_IDENTITY)
            branches.append({'repository': c['repository'], 'branch': c['branch'], 'old': c['now'], 'new': new})
        plan = None
        if work.plan:
            plan = {'old_rev': now.rev, 'new_rev': now.rev + 1, 'old_sha': now.plan_sha, 'new_sha': plan_hash(work.plan),
                    'by': who, 'reason': f'restore of checkpoint {checkpoint_id}', 'utc': utc,
                    'delta': delta(now.plan, work.plan), 'plan': work.plan}
        record = {'checkpoint': checkpoint_id, 'safety': safety.id, 'phase': 'publish', 'by': who, 'utc': utc,
                  'branches': branches, 'tasks': work.tasks, 'plan': plan, 'settings': work.settings,
                  'settings_before': now.hidden if work.settings is not None else None}
        _put_record(now.store, record)
        return {**_carry_out(now, git, record), 'preview': shown}


def resume_restore(instance, *, clock=None):
    """Complete a restore that was interrupted. Can be repeated. Same answer as ``restore``, without ``preview``."""
    with _stopped(instance, clock or Clock()):
        store, record = _open_record(instance)
        now = _Resumed(instance, store)
        return _carry_out(now, _restore_git(now), record, resumed=True)


def abandon_restore(instance, *, clock=None):
    """Give up an interrupted restore, only while nothing on this computer has changed yet (phase ``publish``).

    Returns the branches whose online copy already has the new commit, as 'repository:branch'. Published history is
    never taken back: at its next start the engine asks what to do with them."""
    with _stopped(instance, clock or Clock()):
        store, record = _open_record(instance)
        if record['phase'] != 'publish':
            raise ProjectCheckpointError(INTERRUPTED, 'This restore has already changed the project: resume it, then '
                                                      f"restore {record['safety']} to go back.")
        now = _Resumed(instance, store)
        git = _restore_git(now)
        published = [f"{b['repository']}:{b['branch']}" for b in record['branches'] if now.online(b['repository'])
                     and _online_commit(git, now.clone(b['repository'], b['branch']), 'origin', b['branch']) == b['new']]
        (store.state_dir / JOURNAL).unlink()
        return published


def _open_record(instance):
    if not pending_restore(instance):
        raise ProjectCheckpointError(NO_RESTORE, 'No restore was interrupted.')
    store = Store(instance)
    return store, store.get(JOURNAL, None)['restore']


class _Resumed(_Now):
    """The project in the middle of a restore: its settings may wait for a value to be entered again."""

    def __init__(self, instance, store):
        self.root, self.store = Path(instance), store
        try:
            self.settings = read_json(self.root / 'project.json')
            self.hidden, self.secrets = _hide_settings(self.settings)
        except (OSError, ValueError) as ex:
            raise ProjectCheckpointError(INTERRUPTED, f'project.json cannot be read: {ex}') from ex
        try:
            self.config = load_config(self.root)
        except ConfigError:
            self.config = None

    def online(self, rid):
        return self._repository(rid).get('push', True)

    def _repository(self, rid):
        source = self.config.data if self.config else self.settings
        return (source.get('repositories') or {}).get(rid) or {}

    def git(self, work, log_dir=None):
        if self.config:
            return super().git(work, log_dir)
        return Git(log_dir, {**build_env({}), 'GIT_OPTIONAL_LOCKS': '0'}, (), hooks_dir=Path(work) / 'hooks',
                   discard_dir=self.root / 'discarded' / '_checkpoint')


def _carry_out(now, git, record, resumed=False):
    """Every step finds out whether it was already done, so that all of them can be repeated."""
    try:
        if record['phase'] == 'publish':
            for b in record['branches']:
                _publish(now, git, b)
            record['phase'] = 'apply'
            _put_record(now.store, record)
        for b in record['branches']:
            _move_branch(now, git, b, record, resumed)
        for tid, state in record['tasks'].items():
            _put_task(now, tid, state, record)
        kept = _put_settings(now, record)
        if record['plan']:
            _put_plan(now, record['plan'])
        enter_again = _to_enter(read_json(now.root / 'project.json'))
        (now.store.state_dir / JOURNAL).unlink()        # last: the engine can start again
    except (OrchestratorError, OSError, ValueError) as ex:
        raise ProjectCheckpointError(INTERRUPTED, f'The restore is not complete: {ex}\nThe engine cannot start until '
                                     'the restore is resumed. The state before the restore is in the checkpoint '
                                     f"{record['safety']}.") from ex
    return {'safety': record['safety'], 'enter_again': tuple(enter_again), 'settings_kept': kept}


def _publish(now, git, b):
    """Add the new commit to the online branch. Never forced: Git refuses it if somebody else was faster."""
    if not now.online(b['repository']):
        return
    d, branch = now.clone(b['repository'], b['branch']), b['branch']
    online = _online_commit(git, d, 'origin', branch)
    if online == b['old']:
        git.run(d, 'push', 'origin', f"{b['new']}:refs/heads/{branch}")
        online = _online_commit(git, d, 'origin', branch)
    if online != b['new']:
        raise GitError(f"{branch} ({b['repository']}): the online copy changed in the meantime")


def _move_branch(now, git, b, record, resumed):
    d, branch = now.clone(b['repository'], b['branch']), b['branch']
    git.require_branch(d, branch)
    if resumed:                     # a Git command may have been stopped half way
        git.unlock(d)
    if git.sha(d) not in (b['old'], b['new']):
        raise GitError(f'{d} changed in the meantime')
    if not git.clean(d):
        if not resumed:
            raise GitError(f'There are changes that are not saved in {d}')
        git.restore(d)              # it was clean before the restore; a copy goes to discarded/
    if git.sha(d) == b['old']:
        git.run(d, 'merge', '--ff-only', b['new'])
    saved = now.store.integration(b['repository'], branch)
    if saved['head'] != b['new']:
        now.store.save_integration(b['repository'], branch, {**saved, 'head': b['new'], 'updated': record['utc'],
                                                             'restored_from': record['checkpoint']})


def _put_task(now, tid, state, record):
    # The next attempt of the task makes a new working copy. The present one is clean: it is only moved.
    folder = now.root / 'worktrees' / safe_name(tid)
    if folder.exists():
        aside = now.root / 'discarded' / safe_name(tid) / f"before-{record['safety']}"
        aside.parent.mkdir(parents=True, exist_ok=True)
        os.rename(folder, aside)
    if state is None:
        now.store.task_path(tid).unlink(missing_ok=True)
    else:
        now.store.save_task(state)


def _put_settings(now, record):
    """True if the file was left alone because a person changed it after the interruption."""
    wanted = record['settings']
    if wanted is None or _same(now.hidden, wanted):
        return False
    if not _same(now.hidden, record['settings_before']):
        return True
    path = now.root / 'project.json'
    mode = path.stat().st_mode
    write_json(path, _with_present_secrets(wanted, now.settings, now.hidden))
    os.chmod(path, mode)
    return False


def _put_plan(now, p):
    store, svc = now.store, now.store.service()
    if plan_hash(store.get('plan/current.json', None)) not in (p['old_sha'], p['new_sha']) or \
            (svc.get('plan') or {}).get('rev') not in (p['old_rev'], p['new_rev']):
        raise OrchestratorError('the installed plan changed in the meantime')
    store.put(f"plan/revisions/{p['new_rev']:04d}.json", p)
    store.put('plan/current.json', p['plan'])
    svc['plan'] = {'rev': p['new_rev'], 'sha': p['new_sha'], 'installed': p['utc'], 'by': p['by']}
    store.save_service(svc)
