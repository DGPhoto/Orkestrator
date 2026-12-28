"""Read local tool metadata. Never pass server settings or skill bodies to a reviewer."""
import os
import re
from pathlib import Path

from ..adapters.protocol import strict_json
from ..core.projects import inside, same_path
from . import context
from .evidence import BranchFiles, local_folders
from .reviewer import DraftError

try:
    import tomllib
except ImportError:  # Python 3.10
    tomllib = None


_NAME = re.compile(r'[\w@][\w.:@/+\-]{0,127}')
# Omit the whole field if it looks like connection data, even in a description.
_PRIVATE = re.compile(
    r'://|\$\{?|%\w+%|\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b|'
    r'(?i:bearer\s|token|password|secret|api[-_ ]?key|authorization|headers?|\benv\b|'
    r'\b[A-Za-z0-9_-]+\s*=[^=]|\b\w+:[^\s]+@|\b(?:sk|ghp)[-_])')


def valid_name(value):
    return (isinstance(value, str) and _NAME.fullmatch(value)
            and '://' not in value and not re.search(r':[^/]+@', value))


def public_text(value):
    if not isinstance(value, str) or _PRIVATE.search(value) or '\0' in value:
        return ''
    return ' '.join(value.split())


def _read(path):
    if context.direct_path(path) and context._regular_file(path):
        with path.open('rb') as stream:
            raw = stream.read(4 * 1024 * 1024 + 1)
        if len(raw) <= 4 * 1024 * 1024:
            return raw.decode('utf-8-sig')
    raise ValueError


def _json(path):
    try:
        value = strict_json(_read(path))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _frontmatter(path):
    """Read only top-level name and description scalars, including block descriptions."""
    fields = {}
    with path.open('rb') as stream:
        if stream.readline(256).decode('utf-8-sig').strip() != '---':
            return fields
        block = False
        while stream.tell() < context.REQUEST_BYTES:
            raw = stream.readline(context.REQUEST_BYTES)
            if not raw:
                break
            line = raw.decode('utf-8').rstrip()
            if line in ('---', '...'):
                return fields
            if not line:
                continue
            if block and line[0].isspace():
                fields['description'] += ' ' + line.strip()
                continue
            key, sep, value = line.partition(':')
            block = False
            if sep and key in ('name', 'description'):
                value = value.strip()
                if value.startswith(('"', "'")):
                    quoted = re.fullmatch(r'''("(?:[^"\\]|\\.)*"|'(?:[^']|'')*')(?:\s+#.*)?''', value)
                    if quoted:
                        scalar = quoted[1]
                        fields[key] = (strict_json(scalar) if scalar.startswith('"')
                                       else scalar[1:-1].replace("''", "'"))
                    continue
                value = re.split(r'(?:^|\s+)#', value, maxsplit=1)[0]
                block = key == 'description' and value in ('', '>', '|', '>-', '|-', '>+', '|+')
                fields[key] = '' if block else value
    return {}


def _skills(folder, plugins, warn_link):
    if not context.direct_path(folder):
        warn_link()
        return
    if not folder.is_dir():
        return
    for directory, dirs, files in os.walk(folder):
        base = Path(directory)
        children = []
        for name in dirs:
            if name.startswith('.'):
                continue
            if context.is_link(base / name):
                warn_link()
            else:
                children.append(name)
        dirs[:] = sorted(children)
        if plugins and base == folder and 'marketplaces' in dirs:
            dirs.remove('marketplaces')  # Contains uninstalled plugins too.
        if plugins or folder.name == 'skills':
            if base.parent.name == 'skills' and 'SKILL.md' in files:
                yield base / 'SKILL.md', base.name
                dirs.clear()
            if not plugins and base != folder:
                dirs.clear()
        else:
            for name in sorted(files):
                if name.endswith('.md'):
                    yield base / name, Path(name).stem


def _codex(path):
    try:
        text = _read(path)
        if tomllib:
            return tomllib.loads(text).get('mcp_servers', {})
    except (OSError, ValueError, RecursionError):
        return {}
    # On 3.10 recognize only ordinary server tables and simple literal fields.
    servers = {}
    server = None
    for line in text.splitlines():
        if line.lstrip().startswith('['):
            table = re.fullmatch(r'''\s*\[mcp_servers\.["']?([\w-]+)["']?\]\s*(?:#.*)?''', line)
            server = servers.setdefault(table[1], {}) if table else None
        elif server is not None:
            match = re.fullmatch(r'''\s*description\s*=\s*(["'])(.*?)\1\s*(?:#.*)?''', line)
            if match:
                server['description'] = match[2]
            if re.fullmatch(r'\s*enabled\s*=\s*false\s*(?:#.*)?', line):
                server['enabled'] = False
    return servers


def _files(command, root, folders, home, *, include_missing=False):
    for i, arg in enumerate(command):
        if arg == '--mcp-config':
            values = command[i + 1:]
        elif arg.startswith('--mcp-config='):
            values = [arg.partition('=')[2]]
        else:
            continue
        for value in values:
            if value.startswith('-'):
                break
            if value.startswith('~/'):
                path = home / value[2:]
            else:
                path = Path(value)
            if (not value or value.startswith('{') or '..' in path.parts
                    or '://' in value or value.startswith(('//', '\\\\'))):
                continue
            if path.is_absolute():
                yield path
            else:
                for base in (root, *folders):
                    if include_missing:
                        yield base / path
                    elif (base / path).is_file():
                        yield base / path
                        break


def server_files(config, folders, home, *, include_missing=False):
    for agent in config.agents.values():
        for cmd in (agent['command'], *agent.get('commands', {}).values()):
            yield from _files(cmd, config.root, folders, home, include_missing=include_missing)


class Catalog:
    def __init__(self, config, locations, manual=None):
        self.entries = {}
        self.folders = set()
        self.warnings = []
        self.warned_link = False
        self.disabled = set()
        self.allowed = None
        home = Path.home()
        paths = [src.checkout if isinstance(src, BranchFiles) else src for src in locations.values()]
        folders = list(dict.fromkeys(path for path in paths if path))
        originals = local_folders(config)
        project_paths = set(folders)
        for rid, branch in locations:
            project_paths.update(originals[rid])
        self.private_files = set(server_files(config, folders, home))
        author = config.agents[config.role_agent('author')]
        self.provider = author['adapter']
        self.configured = set()
        cmd = author.get('commands', {}).get('code') or author['command']
        for folder in folders:
            self._claude(folder / '.claude', 'project')
            self._claude_servers(_json(folder / '.mcp.json'), 'project', 'project/')
        self._claude(home / '.claude', 'Claude')
        self._plugins(home / '.claude/plugins')
        self._load_skills(home / '.codex/skills', 'Codex')
        for filename in ('.claude.json', '.claude/settings.json', '.claude/.mcp.json', '.claude/mcp.json'):
            settings = _json(home / filename)
            origin = '~/.claude' if '/' in filename else '~/'
            self._claude_servers(settings, 'Claude', origin)
            projects = settings.get('projects')
            if isinstance(projects, dict):
                for path, project in projects.items():
                    if isinstance(project, dict) and any(same_path(path, folder) for folder in project_paths):
                        self._claude_servers(project, 'Claude project', origin)
        codex = self._servers(_codex(home / '.codex/config.toml'), 'Codex', self.provider != 'claude-code', '~/.codex')
        if '--ignore-user-config' in cmd:
            self.disabled.update(codex)
        for arg in cmd:
            disabled = re.fullmatch(r'(?:--config=)?mcp_servers\.([\w-]+)\.enabled\s*=\s*false', arg)
            if disabled:
                self.disabled.add(disabled[1])
        active = set(_files(cmd, config.root, folders, home))
        if '--strict-mcp-config' in cmd:
            self.allowed = set()
        for path in sorted(self.private_files):
            servers = _json(path).get('mcpServers', {})
            names = self._servers(servers, 'project agent', path in active, 'agent settings')
            if path in active and isinstance(servers, dict):
                self.disabled.difference_update(names)
                if self.allowed is not None:
                    self.allowed.update(names)
                elif not servers and len(active) == 1:
                    self.allowed = set()
        # A name can be present in several providers or agent commands.
        if self.provider in ('codex', 'claude-code'):
            self.disabled.update(name for kind, name in self.entries if kind == 'mcp' and name not in self.configured)
        if manual:
            self.private_files.add(manual.absolute())
            self._manual(manual)
        # A settings file may exist only on the integration branch.
        branches = [src.folder for src in locations.values() if isinstance(src, BranchFiles)]
        if branches:
            self.private_files.update(server_files(config, branches, home, include_missing=True))

    def summary(self):
        return dict(count=len(self.entries), folders=sorted(self.folders), warnings=self.warnings)

    def show_summary(self):
        count = len(self.entries)
        origins = ', '.join(sorted(self.folders)) or 'none'
        print(f"Catalog  {count} {'tool' if count == 1 else 'tools'}  |  Sources  {origins}")
        if count <= 1:
            self.warn('The catalog is almost empty. An empty suggestion list may mean tools are missing. '
                      'Check your tool folders or add a catalog with --catalog.')

    def warn(self, message):
        self.warnings.append(message)
        print(f'Warning  {message}')

    def _plugins(self, root):
        registered = _json(root / 'installed_plugins.json').get('plugins')
        if not isinstance(registered, dict):
            self._load_skills(root, 'Claude plugin', plugins=True)
            return
        for versions in registered.values():
            for record in versions if isinstance(versions, list) else [versions]:
                location = record.get('installPath') if isinstance(record, dict) else None
                if isinstance(location, str) and inside(Path(location), root):
                    self._load_skills(Path(location) / 'skills', 'Claude plugin')

    def _claude_servers(self, settings, source, origin):
        self._servers(settings.get('mcpServers'), source, self.provider != 'codex', origin)
        disabled = settings.get('disabledMcpServers')
        if self.provider != 'codex' and isinstance(disabled, list):
            self.disabled.update(name for name in disabled if valid_name(name))

    def _claude(self, folder, source):
        for kind in ('skills', 'agents', 'commands'):
            self._load_skills(folder / kind, source + ' ' + kind)

    def _warn_link(self):
        if not self.warned_link:
            self.warn('Skipped linked skill files or folders. Use --catalog to list them manually.')
            self.warned_link = True

    def _load_skills(self, folder, source, plugins=False):
        for path, fallback in _skills(folder, plugins, self._warn_link):
            try:
                if context.is_link(path):
                    self._warn_link()
                    continue
                if not context._regular_file(path):
                    continue
                fields = _frontmatter(path)
            except (OSError, ValueError):
                continue
            name = fields.get('name') or fallback
            if valid_name(name):
                self._add('skill', name, fields.get('description', ''), source)
                if source.startswith('project '):
                    self.folders.add('project/.claude/' + folder.name)
                elif source == 'Claude plugin':
                    self.folders.add('~/.claude/plugins')
                else:
                    self.folders.add('~/' + folder.relative_to(Path.home()).as_posix())

    def _servers(self, servers, source, for_author, origin):
        names = set()
        if isinstance(servers, dict):
            for name, settings in servers.items():
                if not valid_name(name) or not isinstance(settings, dict):
                    continue
                self._add('mcp', name, public_text(settings.get('description')), source)
                self.folders.add(origin)
                if not for_author:
                    continue
                self.configured.add(name)
                if settings.get('enabled') is False or settings.get('disabled') is True:
                    self.disabled.add(name)
                else:
                    names.add(name)
        return names

    def _add(self, kind, name, description, source, installed=True):
        if context.server_definition(description):
            description = ''
        self.entries.setdefault((kind, name), dict(type=kind, name=name, description=description.strip(),
                                                  installed=installed, source=source))

    def _manual(self, path):
        try:
            rows = strict_json(_read(path))
            if isinstance(rows, dict):
                rows = rows.get('tools')
            if not isinstance(rows, list):
                raise ValueError
            for item in rows:
                if not isinstance(item, dict):
                    raise ValueError
                kind = item['type'].lower()
                name = item['name']
                source = item.get('source', 'manual')
                if not isinstance(source, str) or not re.fullmatch(r'https?://[\w./+-]+', source):
                    source = public_text(source)
                installed = item.get('installed', False)
                description = item.get('description', '')
                if (kind not in ('skill', 'mcp') or not valid_name(name) or not source
                        or not isinstance(installed, bool) or not isinstance(description, str)):
                    raise ValueError
                self._add(kind, name, public_text(description) if kind == 'mcp' else description, source, installed)
                self.folders.add('--catalog')
        except (OSError, ValueError, AttributeError, KeyError, RecursionError) as exc:
            raise DraftError('Check --catalog. Supply a JSON list of tools with type and name.') from exc

    def protected(self, target):
        home = Path.home()
        return (inside(target, home / '.claude') or inside(target, home / '.codex')
                or any(same_path(target, path) for path in self.private_files))

    def unavailable(self, name):
        return name in self.disabled or self.allowed is not None and name not in self.allowed
