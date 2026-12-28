"""Bound the local data shared with the planning reviewer."""
import codecs
import os
import re
import stat
from pathlib import Path, PureWindowsPath

from ..core.gitops import GitError, Perimeter
from ..core.projects import same_path
from ..core.storage import Exclusions, GITIGNORE_MAX_BYTES, _read_gitignore
from ..core.util import canonical_json, safe_name
from .evidence import BranchFiles, cited_files, local_folders
from .reviewer import DraftError

REQUEST_BYTES = 32 * 1024
EXCERPT_BYTES = 8 * 1024
INPUT_BYTES = 128 * 1024
_PRIVATE = re.compile(r'(^|[._-])(secrets?|credentials?|passwords?|tokens?|id_rsa|id_ed25519|id_dsa|'
                      r'id_ecdsa|api[_-]?key|private[_-]?key|p12|pfx|keystore)([._-]|$)', re.I)


def is_link(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0)
                                             & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def direct_path(path):
    """Check user paths from the top down, before resolving any links."""
    return '..' not in path.parts and not any(is_link(part) for part in (*reversed(path.parents), path))


def _regular_file(path):
    # A hard link can give an excluded file a harmless-looking second name.
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def check_path(folder, name):
    """Check each existing component, including dangling links and Windows junctions."""
    if isinstance(folder, BranchFiles):
        if any(part.as_posix() in folder.links for part in (Path(name), *Path(name).parents)):
            raise DraftError('A file path crosses a link. Choose a file directly inside the repository.')
        folder = folder.checkout
    path = folder
    for part in name.split('/'):
        if (part in ('', '.', '..') or part.endswith((' ', '.')) or PureWindowsPath(part).is_reserved()
                or re.search(r'[\x00-\x1f\\:*?"<>|\[]', part)):
            raise DraftError('Use exact, repository-relative file paths without wildcards or parent folders.')
        if path is None:
            continue
        path = path / part
        if is_link(path):
            raise DraftError('A file path crosses a link. Choose a file directly inside the repository.')
    return path


def is_directory(folder, name):
    """Validate a proposed path even when only the branch inventory is available."""
    path = check_path(folder, name)
    return ((isinstance(folder, BranchFiles) and name in folder.directories)
            or (path is not None and path.is_dir()))


_SERVER_SETTINGS = re.compile(
    r'"(?:mcpServers|mcp_servers)"\s*:'
    r'''|^[ \t]*\[[ \t]*["']?mcp_servers["']?[ \t]*[.\]]'''
    r'''|^[ \t]*["']?mcp_servers["']?[ \t]*(?:\.[^=\n]*)?=''', re.M)


def server_definition(value):
    """Recognize server settings in text excerpts and decoded JSON proposals."""
    if isinstance(value, dict):
        return ('mcpServers' in value or 'mcp_servers' in value
                or any(server_definition(item) for item in value.values()))
    if isinstance(value, list):
        return any(server_definition(item) for item in value)
    return isinstance(value, str) and _SERVER_SETTINGS.search(value) is not None


def check_proposal(value):
    if server_definition(value):
        raise DraftError('Remove server settings from the plan or proposal before continuing.')


def settings_file(path):
    name = path.name.lower()
    return (name in ('.mcp.json', '.claude.json', 'project.json')
            or name == 'config.toml' and path.parent.name == '.codex'
            or name in ('settings.json', 'mcp.json') and path.parent.name == '.claude')


def read_request(path):
    if settings_file(path) or Exclusions().fixed(path.name) or _PRIVATE.search(path.name):
        raise DraftError('Choose a request file that is safe to share with the reviewer.')
    if not direct_path(path) or not _regular_file(path):
        raise DraftError('Choose a text file for --request without links or parent folder references.')
    with path.open('rb') as stream:
        raw = stream.read(REQUEST_BYTES + 1)
    if len(raw) > REQUEST_BYTES or not raw.strip() or b'\0' in raw:
        raise DraftError('Use a nonempty UTF-8 request of at most 32 KiB.')
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        raise DraftError('Save the request as UTF-8 text and try again.') from exc
    _check_text(text)
    return text


def _check_text(text):
    if server_definition(text):
        raise DraftError('Choose an assignment that does not contain server settings.')
    if not text.strip() or '\0' in text or re.search(r'(?<![\w.])\.\.[/\\]', text):
        raise DraftError('Describe the work and use paths inside the repository without ../ in the request.')


def copies(config):
    """Prefer the integration copy, then a local repository or exported project."""
    folders = local_folders(config)
    root = config.root
    for rid, repo in config.data['repositories'].items():
        for branch in repo['integration_branches']:
            integration = check_path(root, 'worktrees/_integration/' + safe_name(f'{rid}__{branch}'))
            for folder in (integration, *folders[rid]):
                if not folder.is_dir():
                    continue
                folder = folder.resolve(strict=True)
                if folder == root:
                    continue
                bare = (folder / 'HEAD').is_file() and (folder / 'objects').is_dir()
                if bare or (folder == integration and (folder / '.git').exists()):
                    try:
                        yield rid, branch, BranchFiles(root, folder, branch, bare)
                        break
                    except GitError:
                        if bare:
                            continue
                yield rid, branch, folder
                break
            else:
                yield rid, branch, None


def _branch_names(branch, patterns, perimeter, top_only):
    """Apply ignore files from the same branch, including nested rules."""
    sources = []
    excluded = set()
    rules = Exclusions(patterns)
    names = branch.files.keys() | branch.links
    for name in sorted(names, key=lambda n: (n.rpartition('/')[2] != '.gitignore', n)):
        parts = name.split('/')
        if top_only and len(parts) != 1:
            continue
        if any(p.startswith('.') or _PRIVATE.search(p) for p in parts[:-1]):
            continue
        if any('/'.join(parts[:i]) in excluded for i in range(len(parts))):
            continue
        if name == '.gitignore' or name.endswith('/.gitignore'):
            base = name.rpartition('/')[0]
            if base and rules.excluded(base, True):
                continue
            raw = branch.read(name, GITIGNORE_MAX_BYTES)
            if raw is None or len(raw) > GITIGNORE_MAX_BYTES:
                excluded.add(base)
            else:
                sources.append((base, raw.decode('utf-8', 'replace').splitlines()))
                rules = Exclusions(patterns, sources=sources)
            continue
        if (name in branch.files and not parts[-1].startswith('.') and not _PRIVATE.search(parts[-1])
                and not rules.excluded(name) and perimeter.allowed(name)):
            yield name


def _visible(folder, config, perimeter, *, top_only=False):
    patterns = (config.data.get('storage') or {}).get('ignore', [])
    if isinstance(folder, BranchFiles):
        yield from _branch_names(folder, patterns, perimeter, top_only)
        return
    exclusions = Exclusions(patterns)
    sources = []
    for directory, dirs, files in os.walk(folder):
        here = Path(directory)
        base = here.relative_to(folder)
        if '.gitignore' in files:
            ignore = here / '.gitignore'
            lines = _read_gitignore(ignore) if not is_link(ignore) and _regular_file(ignore) else None
            if lines is None:
                dirs.clear()
                continue
            sources.append(('' if here == folder else base.as_posix(), lines))
            exclusions = Exclusions(patterns, sources=sources)

        def visible(name, directory):
            path = here / name
            rel = (base / name).as_posix()
            return (not name.startswith('.') and not _PRIVATE.search(name)
                    and not exclusions.excluded(rel, directory, parents=False)
                    and not (directory and same_path(path, config.root)) and not is_link(path)
                    and (directory or (perimeter.allowed(rel) and _regular_file(path))))

        dirs[:] = [] if top_only else sorted(d for d in dirs if visible(d, True))
        for name in sorted(files):
            if visible(name, False):
                yield (base / name).as_posix()


def _size(value):
    return len(canonical_json(value).encode('utf-8'))


def assignment(config, task, private=()):
    """Share just the assignment after checking its text and any external file."""
    data = {field: task[field] for field in ('id', 'title', 'objective', 'description',
                                             'allowed_paths', 'acceptance_criteria')}
    ref = task.get('description_file')
    if ref:
        path = check_path(config.root, ref)
        if path in private or any(part.startswith('.') or _PRIVATE.search(part) for part in ref.split('/')):
            raise DraftError('Choose a description file that is safe to share with the reviewer.')
        # Match the universal newlines used when analysis reads the assignment.
        data['description'] += '\n' + read_request(path).replace('\r\n', '\n').replace('\r', '\n')
    if _size(data) > REQUEST_BYTES:
        raise DraftError('Use a text assignment of at most 32 KiB for review.')
    for text in (data['title'], data['objective'], data['description'], *data['acceptance_criteria']):
        _check_text(text)
    return data


def split_inputs(config, task, folder, perimeter, extra=None, private=()):
    data = assignment(config, task, private)
    data.update(extra or {}, files=[], excerpts={}, truncated=False)
    if folder:
        names = set(_visible(folder, config, perimeter))
        add_excerpts(data, folder, names, private, INPUT_BYTES)
        remaining = INPUT_BYTES - _size(data)
        for name in sorted(names):
            remaining -= _size(name) + 1
            if remaining < 0:
                data['truncated'] = True
                break
            data['files'].append(name)
    return data


def excerpt(folder, name, private):
    if isinstance(folder, BranchFiles):
        path = folder.folder / name
        check_path(None, name)
    else:
        path = check_path(folder, name)
    if settings_file(path) or path in private:
        return None, False
    if isinstance(folder, BranchFiles):
        raw = folder.read(name, 8 * 1024 * 1024)
        if raw is None:
            return None, False
        raw = raw[:EXCERPT_BYTES + 1]
    else:
        with path.open('rb') as stream:
            raw = stream.read(EXCERPT_BYTES + 1)
    if b'\0' in raw:
        return None, False
    truncated = len(raw) > EXCERPT_BYTES
    try:
        # A byte limit can split the last character of a valid UTF-8 file.
        decoder = codecs.getincrementaldecoder('utf-8-sig')()
        text = decoder.decode(raw[:EXCERPT_BYTES], final=not truncated)
        return (None, False) if server_definition(text) else (text, truncated)
    except UnicodeDecodeError:
        return None, False


def _include(entry, folder, selected, private, remaining, data):
    for name in sorted(selected):
        text, truncated = excerpt(folder, name, private)
        if text is None:
            continue
        cost = _size({name: text})
        if cost > remaining:
            data['truncated'] = True
            break
        entry['excerpts'][name] = text
        remaining -= cost
        if truncated:
            data['truncated'] = True
    return remaining


def add_excerpts(data, folder, names, private, budget):
    text = '\n'.join([data['title'], data['objective'], data['description'], *data['acceptance_criteria']])
    selected = names.intersection(cited_files(text, names, data['allowed_paths']))
    data.update(excerpts={}, truncated=False)
    _include(data, folder, selected, private, budget - _size(data), data)


def inputs(config, request, locations, extra=None, private=()):
    data = {'request': request, 'repositories': [], 'truncated': False}
    data.update(extra or {})
    for rid, branch in locations:
        data['repositories'].append({'repository': rid, 'integration_branch': branch,
                                     'files': [], 'excerpts': {}})
    remaining = INPUT_BYTES - _size(data) - 1
    if remaining < 0:
        raise DraftError('Shorten the request or reduce the number of repositories and branches.')
    # Share the name budget among local copies. Keep the rest for the
    # requested text, even when the file sorts after the end of the list.
    per_copy = remaining // (2 * max(1, sum(bool(folder) for folder in locations.values())))
    remaining //= 2
    cited = set(cited_files(request, ()))
    for entry, folder in zip(data['repositories'], locations.values()):
        if not folder:
            continue
        perimeter = Perimeter(config.repo(entry['repository']))
        files = entry['files']
        budget = per_copy
        for name in sorted(cited):
            check_path(None if isinstance(folder, BranchFiles) else folder, name)
        selected = set()
        for name in _visible(folder, config, perimeter):
            if name in cited:
                selected.add(name)
            cost = _size(name) + 1
            if cost > budget:
                data['truncated'] = True
                if selected == cited:
                    break
                continue
            files.append(name)
            budget -= cost
        known = set(files)
        selected.update(known.intersection(cited_files(request, known)))
        remaining = _include(entry, folder, selected, private, remaining, data)
    return data
