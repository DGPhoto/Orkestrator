"""Local file names and past task sizes. Never fetch, check out a branch or create logs."""
import os
import re
import stat
import subprocess
from collections import defaultdict
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

from ..core.gitops import Git, GitError
from ..core.storage import storage_repository
from ..core.util import read_json, safe_name


@dataclass
class Integration:
    tid: str
    sha: str | None
    repository: str | None
    branch: str | None
    refreshed: bool = False
    base: str | None = None
    previous: str | None = None

    def read_base(self, state):
        base, head = state.get('base'), state.get('integrated_sha')
        if (isinstance(base, str) and re.fullmatch('[0-9a-fA-F]{7,64}', base)
                and isinstance(head, str) and re.fullmatch('[0-9a-fA-F]{7,64}', head)
                and head.lower().startswith(self.sha)):
            # A service log may abbreviate the commit. Resolve the saved ID
            # in the local copy before using this pair.
            self.sha = head.lower()
            self.base = base.lower()


class LocalGit(Git):
    """Keep Git.diff_paths, but capture output in memory even when a command fails."""

    def __init__(self, root):
        env = {k: os.environ[k] for k in ('PATH', 'SystemRoot', 'WINDIR', 'PATHEXT') if k in os.environ}
        env.update(GIT_OPTIONAL_LOCKS='0', GIT_ALLOW_PROTOCOL='', GIT_NO_LAZY_FETCH='1',
                   GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0')
        super().__init__(root, env)

    def run(self, cwd, *args):
        return self.read_bytes(cwd, *args).decode('utf-8', errors='replace')

    def read_bytes(self, cwd, *args):
        if args[0] not in ('ls-tree', 'log', 'diff', 'show'):
            raise ValueError('Only local file and history checks are supported.')
        cmd = ['git', *self.safe, '-c', 'log.showSignature=false', args[0]]
        if args[0] in ('diff', 'show'):
            cmd.extend(['--no-ext-diff', '--no-textconv'])
        cmd.extend(args[1:])
        try:
            result = subprocess.run(cmd, cwd=cwd, env=self.env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    check=True, timeout=self.timeout,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise GitError('Local history unavailable.') from exc
        return result.stdout


class BranchFiles:
    """Read a local integration branch without relying on what is checked out."""

    def __init__(self, root, folder, branch, bare):
        self.folder = folder
        self.checkout = None if bare else folder
        self.git = LocalGit(root)
        self.ref = f'refs/heads/{branch}'
        self.files = {}
        self.links = set()
        self.directories = set()
        tree = self.git.read_bytes(folder, 'ls-tree', '-r', '-l', '-z', self.ref, '--')
        for record in tree.split(b'\0'):
            meta, sep, raw = record.partition(b'\t')
            if not sep:
                continue
            try:
                name = raw.decode('utf-8')
            except UnicodeDecodeError:
                continue
            parent = name.rpartition('/')[0]
            while parent and parent not in self.directories:
                self.directories.add(parent)
                parent = parent.rpartition('/')[0]
            fields = meta.split()
            if len(fields) == 4 and fields[0] in (b'100644', b'100755') and fields[3].isdigit():
                self.files[name] = int(fields[3])
            else:
                self.links.add(name)

    def read(self, name, limit):
        # Git returns the whole blob. Check its size before buffering it.
        if name not in self.files or self.files[name] > limit:
            return None
        try:
            return self.git.read_bytes(self.folder, 'show', f'{self.ref}:{name}', '--')
        except GitError:
            return None


def local_folders(config):
    """Local repository locations from project.json, including the exported project folder."""
    folders = defaultdict(list)
    if not config:
        return folders
    for rid, repo in config.data['repositories'].items():
        url = repo['url']
        if not isinstance(url, str):
            continue
        if url.startswith('file://'):
            try:
                parsed = urlsplit(url)
            except ValueError:
                continue
            if parsed.netloc not in ('', 'localhost'):
                continue
            url = url2pathname(parsed.path)
        if url and '\0' not in url and '://' not in url and (':' not in url or Path(url).drive):
            folders[rid].append(config.path(url))
    project_dir = (config.data.get('storage') or {}).get('project_dir')
    if project_dir:
        folders[storage_repository(config.data)].append(config.path(os.path.expanduser(project_dir)))
    return folders


def _past_tasks(root):
    revisions = root / 'state' / 'plan' / 'revisions'
    try:
        paths = sorted(revisions.glob('*.json'))
    except OSError:
        return
    for path in paths:
        try:
            if not path.resolve().is_relative_to(root) or not path.is_file():
                continue
            revision = read_json(path)
        except (OSError, ValueError, RuntimeError):
            continue
        if isinstance(revision, dict):
            plan = revision.get('plan', revision)
            if isinstance(plan, dict) and isinstance(plan.get('tasks'), list):
                yield from (t for t in plan['tasks'] if isinstance(t, dict))


def _prefixes(plan, root, config):
    # Keep only assignments and prefixes, even when revisions have long descriptions.
    assignments = {t['id']: (t['repository'], t['integration_branch']) for t in plan['tasks']}
    prefixes = {key: defaultdict(set) for key in assignments.values()}
    if config:
        for rid, repo in config.data['repositories'].items():
            for branch in repo['integration_branches']:
                prefixes.setdefault((rid, branch), defaultdict(set))
    historical = defaultdict(set)
    for task in chain(plan['tasks'], _past_tasks(root)):
        key = (task.get('repository'), task.get('integration_branch'))
        if not all(isinstance(part, str) for part in key) or key not in prefixes:
            continue
        tid, prefix = task.get('id'), task.get('commit_prefix', 'feat')
        if not isinstance(tid, str):
            continue
        historical[tid].add(key)
        if isinstance(prefix, str) and prefix.strip():
            prefixes[key][prefix.strip()].add(tid)
    for tid, keys in historical.items():
        if len(keys) == 1:
            assignments.setdefault(tid, next(iter(keys)))
    return prefixes, assignments


def _owner(subject, prefixes):
    # The engine uses "<prefix>: <id> <title>". A unique custom prefix can stand alone.
    for prefix in prefixes:
        if not subject.startswith(prefix):
            continue
        rest = subject[len(prefix):]
        if rest and rest[0] not in ': \t' and prefix[-1].isalnum():
            continue
        ids = prefixes[prefix]
        first = rest.lstrip(': ').split(maxsplit=1)
        if first and first[0] in ids:
            return first[0]
        if prefix != 'feat' and len(ids) == 1:
            return next(iter(ids))
        return None


def _numstat(git, folder, base, head):
    stats = git.run(folder, 'diff', '--numstat', '-z', '--no-renames', base, head, '--')
    paths = set()
    lines = 0
    for entry in filter(None, stats.split('\0')):
        added, removed, path = entry.split('\t', 2)
        paths.add(path)
        if added.isdecimal() and removed.isdecimal():
            lines += int(added) + int(removed)
    return paths, lines


def _commits(git, folder, ref):
    log = git.run(folder, 'log', '--format=%H%x09%P%x09%s', ref, '--')
    commits = {}
    for line in log.splitlines():
        fields = line.split('\t', 2)
        if len(fields) != 3:
            continue
        head, parents, subject = fields
        parents = parents.split()
        if all(re.fullmatch('[0-9a-f]+', sha) for sha in [head, *parents]):
            commits[head] = parents, subject
    return commits


def _reachable(commits, head, target):
    stack, seen = [head], set()
    while stack:
        current = stack.pop()
        if current == target:
            return True
        if current in commits and current not in seen:
            seen.add(current)
            stack.extend(commits[current][0])
    return False


def _changes(git, folder, commits, lookup, need_lines, *, count_files):
    changed = defaultdict(set)
    lines = defaultdict(int)
    incomplete = set()
    for head, (parents, subject) in commits.items():
        if len(parents) != 1:
            continue
        base = parents[0]
        tid = _owner(subject, lookup)
        if not tid:
            continue
        tip = need_lines.get(tid)
        if tid in need_lines and tid not in incomplete and (not tip or _reachable(commits, tip, head)):
            # One diff gives both the names and the line counts. A binary
            # change still counts as a file, with no measurable text lines.
            try:
                paths, count = _numstat(git, folder, base, head)
            except GitError:
                incomplete.add(tid)
            else:
                changed[tid].update(paths)
                lines[tid] += count
                continue
        if count_files:
            changed[tid].update(git.diff_paths(folder, base, head))
    return ({tid: len(files) for tid, files in sorted(changed.items()) if files},
            {tid: count for tid, count in lines.items() if count and tid not in incomplete})


def _inventory(folder):
    """Use only directory metadata when the integration branch is unavailable."""
    names, sizes = set(), {}

    def unlinked(info):
        return not (stat.S_ISLNK(info.st_mode) or
                    getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)

    def failed(error):
        raise error

    try:
        for directory, dirs, files in os.walk(folder, onerror=failed):
            here = Path(directory)
            dirs[:] = [d for d in dirs if d.lower() != '.git' and unlinked((here / d).lstat())]
            for name in files:
                path = here / name
                rel = path.relative_to(folder).as_posix()
                names.add(rel)
                info = path.lstat()
                if unlinked(info) and stat.S_ISREG(info.st_mode):
                    sizes[rel] = info.st_size
    except OSError:
        return None, {}
    return names, sizes


def _branch_inventory(git, folder, ref):
    names, sizes = set(), {}
    listing = git.run(folder, 'ls-tree', '-r', '-l', '-z', ref, '--')
    for record in filter(None, listing.split('\0')):
        meta, sep, path = record.partition('\t')
        names.add(path if sep else record)
        fields = meta.split()
        if sep and len(fields) == 4 and fields[0] in ('100644', '100755') and fields[3].isdigit():
            sizes[path] = int(fields[3])
    return names, sizes


def _locations(root, folders, rid, branch):
    integration = root / 'worktrees' / '_integration' / safe_name(f'{rid}__{branch}')
    try:
        if integration.resolve().is_relative_to(root):
            yield integration
    except (RuntimeError, OSError):
        pass
    yield from folders[rid]


def _bare(folder):
    return (folder / 'HEAD').is_file() and (folder / 'objects').is_dir()


def _resolve(commits, sha):
    if not sha or sha in commits:
        return sha
    if len(sha) < 40:
        matches = [head for head in commits if head.startswith(sha)]
        if len(matches) == 1:
            return matches[0]


def _update_merge(item, parents, subject):
    # A refresh merges the new base INTO the task. Automatic Git titles
    # include the merged ID, and conflict resolutions start with "merge:".
    return (len(parents) == 2 and
            (item.refreshed or parents[1] in subject or subject.lower().startswith('merge')))


def _previous_base(item, head, commits, lookup):
    """Prove ancestry without crossing another integration or an unidentified gap."""
    previous = _resolve(commits, item.previous)
    if not previous or previous == head:
        return None
    tip = head
    while head in commits:
        parents, subject = commits[head]
        if head != tip and _owner(subject, lookup) != item.tid:
            if not (item.refreshed and len(parents) == 2):
                break
        if _update_merge(item, parents, subject):
            return previous if previous == parents[1] else None
        if previous in parents:
            return previous
        # Between integrations only this task's own corrections are safe.
        # A merge may bring in an entire unrecorded branch.
        if len(parents) != 1:
            break
        head = parents[0]


def _integration_lines(git, folder, commits, lookup, pending, *, count_files=True):
    measured, fallback = {}, {}
    by_title = {}
    for tid, item in pending.items():
        if not item.sha:
            by_title[tid] = None
            continue
        head = _resolve(commits, item.sha)
        if not head:
            # Do not substitute an unrelated title for a missing recorded commit.
            continue
        base = _resolve(commits, item.base)
        if not base or not _reachable(commits, head, base):
            base = _previous_base(item, head, commits, lookup)
        if base:
            try:
                _, measured[tid] = _numstat(git, folder, base, head)
                continue
            except GitError:
                pass
        by_title[tid] = head
        parents, subject = commits[head]
        if parents and not _update_merge(item, parents, subject):
            fallback[tid] = (parents[0], head)
    changes, lines = _changes(git, folder, commits, lookup, by_title, count_files=count_files)
    lines.update(measured)
    for tid, (base, head) in fallback.items():
        if tid not in lines:
            try:
                _, lines[tid] = _numstat(git, folder, base, head)
            except GitError:
                pass
    return changes, lines


def _histories(git, folder, ref, pending):
    """Prefer the branch. A moved or deleted branch can leave usable objects."""
    try:
        commits = _commits(git, folder, ref)
    except GitError:
        commits = {}
    else:
        yield commits, True
    missing = {item.sha for item in pending.values() if item.sha and not _resolve(commits, item.sha)}
    for item in reversed(pending.values()):
        if item.sha not in missing:
            continue
        try:
            detached = _commits(git, folder, item.sha)
        except GitError:
            continue
        yield detached, False
        missing = {sha for sha in missing if not _resolve(detached, sha)}


def _branch_history(git, locations, ref, prefixes, pending):
    names, sizes, changes, lines = None, {}, None, {}
    lookup = dict(sorted(prefixes.items(), key=lambda pair: -len(pair[0])))
    has_history = False
    for folder in locations:
        if not (folder / '.git').exists() and not _bare(folder):
            continue
        if names is None:
            try:
                names, sizes = _branch_inventory(git, folder, ref)
            except GitError:
                pass
        for commits, on_branch in _histories(git, folder, ref, pending):
            # Only the branch can supply a file baseline or identify a task
            # without a recorded commit.
            eligible = {tid: item for tid, item in pending.items()
                        if tid not in lines and (on_branch or item.sha)}
            try:
                files, counts = _integration_lines(git, folder, commits, lookup, eligible,
                                                   count_files=on_branch and changes is None)
            except GitError:
                continue
            if on_branch and changes is None:
                changes = files
            has_history = True
            lines.update(counts)
        if changes is not None and pending.keys() <= lines.keys():
            break
    if names is None:
        for folder in locations:
            if folder.is_dir() and not _bare(folder):
                names, sizes = _inventory(folder)
                if names is not None:
                    break
    return names, changes or {}, sizes, {tid: n for tid, n in lines.items() if n}, has_history


def _locate_integrations(integrations, assignments, branches):
    previous = {}
    for item in integrations:
        rid, branch = assignments.get(item.tid, (None, None))
        rid, branch = item.repository or rid, item.branch or branch
        keys = [key for key in branches if (not rid or key[0] == rid) and (not branch or key[1] == branch)]
        if len(keys) == 1:
            key = keys[0]
            item.repository, item.branch = key
            item.previous = previous.get(key)
            previous[key] = item.sha
        else:
            # An ambiguous event cannot be skipped when selecting the previous tip.
            for key in keys:
                previous.pop(key, None)


def evidence(root, plan, config, need_lines, integrations):
    """One inventory and one history scan per repository and integration branch."""
    folders = local_folders(config)
    result = {}
    git = LocalGit(root)
    selected = {(t['repository'], t['integration_branch']) for t in plan['tasks']}
    branches, assignments = _prefixes(plan, root, config)
    _locate_integrations(integrations, assignments, branches)
    remaining = dict(need_lines)
    for key, prefixes in branches.items():
        rid, branch = key
        pending = {tid: item for tid, item in remaining.items()
                   if item.repository in (None, rid) and item.branch in (None, branch)}
        if key not in selected and not pending:
            continue
        locations = list(_locations(root, folders, rid, branch))
        result[key] = _branch_history(git, locations, f'refs/heads/{branch}', prefixes, pending)
        for tid in result[key][3]:
            remaining.pop(tid)
    return result


# A slash between two words alone is ambiguous. Use directory names from the
# inventory and task scope as well as common folders for new projects.
_FOLDERS = frozenset("""
    app bin build cmd config data doc docs examples include lib packages public
    scripts source src static templates test tests tools
""".split())
_EXTENSIONS = frozenset("""
    c cc cpp cxx h hh hpp hxx cs fs go java kt kts scala swift m mm rs
    js jsx cjs mjs ts tsx vue svelte html htm css scss sass less
    py pyi pyw rb php pl lua r dart ex exs erl hs sql sh bash zsh fish ps1 cmd bat
    md mdx markdown rst txt adoc tex ipynb feature spec snap
    cfg conf config ext ini json jsonc json5 toml xml yaml yml properties
    env lock gradle cmake mk mod sum proto graphql
""".split())
_TOKEN = re.compile(r'(?<![\w./\\:@*?-])(?:\./)?[\w.+-]+(?:/[\w.+-]+)*(?![\w/\\*?\[])')
_QUOTED = re.compile(r"""([`"'])([^\n`"']+)\1""")


def cited_files(text, known, patterns=()):
    names = set()
    text = re.sub(r'\b[\w+.-]+://\S+', '', text)
    folders = {p.partition('/')[0] for p in chain(known, patterns) if '/' in p}

    def consider(name):
        explicit = name.startswith('./')
        name = name.removeprefix('./')
        if not name or '..' in name.split('/') or name.startswith('/') or name.endswith('/'):
            return
        folder, slash, rest = name.partition('/')
        base = name.rsplit('/', 1)[-1]
        extension = base.rpartition('.')[2].lower() if '.' in base else ''
        path = slash and (explicit or '/' in rest or folder in folders or folder.lower() in _FOLDERS)
        if name in known or path or extension in _EXTENSIONS:
            names.add(name)

    def quoted(match):
        name = match[2]
        if re.fullmatch(r'[\w.+ /-]+', name):
            consider(name)
            return ' '
        return match[0]

    for token in _TOKEN.findall(_QUOTED.sub(quoted, text)):
        consider(token.rstrip('.'))
    return sorted(names)
