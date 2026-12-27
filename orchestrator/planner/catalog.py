"""Read local tool metadata. Never pass server settings or skill bodies to a reviewer."""
import os
import re
from pathlib import Path

from ..adapters.protocol import strict_json
from ..core.projects import inside, same_path
from . import context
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
                if not value.startswith(('"', "'")):
                    value = re.split(r'\s+#', value, maxsplit=1)[0]
                block = key == 'description' and value in ('', '>', '|', '>-', '|-', '>+', '|+')
                fields[key] = '' if block else value.strip('"\'')
    return {}


def _skills(folder, plugins=False):
    if not context.direct_path(folder) or not folder.is_dir():
        return
    for directory, dirs, files in os.walk(folder):
        base = Path(directory)
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and not context.is_link(base / d))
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


def _files(command, root, folders, home):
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
                    if (base / path).is_file():
                        yield base / path
                        break


def server_files(config, folders, home):
    for agent in config.agents.values():
        for cmd in (agent['command'], *agent.get('commands', {}).values()):
            yield from _files(cmd, config.root, folders, home)


class Catalog:
    def __init__(self, config, folders, manual=None):
        self.entries = {}
        self.disabled = set()
        self.allowed = None
        home = Path.home()
        folders = list(dict.fromkeys(folder for folder in folders if folder))
        self.private_files = set(server_files(config, folders, home))
        author = config.agents[config.role_agent('author')]
        cmd = author.get('commands', {}).get('code') or author['command']
        for folder in folders:
            self._claude(folder / '.claude', 'project')
            self._servers(_json(folder / '.mcp.json').get('mcpServers'), 'project')
        self._claude(home / '.claude', 'Claude')
        self._plugins(home / '.claude/plugins')
        self._load_skills(home / '.codex/skills', 'Codex')
        for filename in ('.claude.json', '.claude/settings.json', '.claude/.mcp.json', '.claude/mcp.json'):
            settings = _json(home / filename)
            self._claude_servers(settings, 'Claude')
            projects = settings.get('projects')
            if isinstance(projects, dict):
                for folder in folders:
                    project = projects.get(str(folder))
                    if isinstance(project, dict):
                        self._claude_servers(project, 'Claude project')
        codex = self._servers(_codex(home / '.codex/config.toml'), 'Codex')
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
            names = self._servers(servers, 'project agent', author=path in active)
            if path in active and isinstance(servers, dict):
                if self.allowed is not None:
                    self.allowed.update(names)
                elif not servers and len(active) == 1:
                    self.allowed = set()
        if manual:
            self.private_files.add(manual.absolute())
            self._manual(manual)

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

    def _claude_servers(self, settings, source):
        self._servers(settings.get('mcpServers'), source)
        disabled = settings.get('disabledMcpServers')
        if isinstance(disabled, list):
            self.disabled.update(name for name in disabled if valid_name(name))

    def _claude(self, folder, source):
        for kind in ('skills', 'agents', 'commands'):
            self._load_skills(folder / kind, source + ' ' + kind)

    def _load_skills(self, folder, source, plugins=False):
        for path, fallback in _skills(folder, plugins):
            try:
                if context.is_link(path) or not context._regular_file(path):
                    continue
                fields = _frontmatter(path)
            except (OSError, ValueError):
                continue
            name = fields.get('name') or fallback
            if valid_name(name):
                self._add('skill', name, fields.get('description', ''), source)

    def _servers(self, servers, source, author=False):
        names = set()
        if isinstance(servers, dict):
            for name, settings in servers.items():
                if not valid_name(name) or not isinstance(settings, dict):
                    continue
                self._add('mcp', name, public_text(settings.get('description')), source)
                if settings.get('enabled') is False or settings.get('disabled') is True:
                    if source != 'project agent' or author:
                        self.disabled.add(name)
                else:
                    names.add(name)
                    if author:
                        self.disabled.discard(name)
        return names

    def _add(self, kind, name, description, source, installed=True):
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
        except (OSError, ValueError, AttributeError, KeyError, RecursionError) as exc:
            raise DraftError('Check --catalog. Supply a JSON list of tools with type and name.') from exc

    def protected(self, target):
        home = Path.home()
        return (inside(target, home / '.claude') or inside(target, home / '.codex')
                or any(same_path(target, path) for path in self.private_files))

    def unavailable(self, name):
        return name in self.disabled or self.allowed is not None and name not in self.allowed
