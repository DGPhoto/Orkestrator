"""Find likely credentials and sensitive files among the changed files of a candidate (docs/V41-S05.md).

A result says where and what kind, never the value: no function here returns, logs or raises text taken from the
content of a file. Finding nothing is not a proof that there is nothing.
"""
import codecs
import os
import re
import stat
from pathlib import Path

MAX_BYTES = 1024 * 1024  # read from each file
_BINARY_PROBE = 8000     # characters searched for NUL, as Git does

# Types of finding about the name of the file (line is None)
ENV_FILE, KEY_FILE, STORE = 'environment-file', 'private-key-file', 'credential-store'
SECRET_NAME = 'secret-in-file-name'
# Types of finding about a line. The other ones are in _FORMATS.
PRIVATE_KEY, URL_PASSWORD, ASSIGNED = 'private-key', 'password-in-address', 'assigned-secret'

# Reasons for which a file was not read, or not completely
BINARY, TOO_LARGE, MISSING, LINK = 'binary', 'too-large', 'missing', 'link'
NOT_A_FILE, UNREADABLE, BAD_PATH = 'not-a-file', 'unreadable', 'invalid-path'


class Skipped(Exception):
    """Raised by a reader for a file that cannot be read; ``reason`` is one of the reasons above."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


# --- names
_BACKUP = re.compile(r'(?:\.(?:bak|backup|old|orig|save|swp|copy)|~)$')
_ENV_NAME = re.compile(r'\.env(?:rc|\..+)?|.+\.env')
_KEY_NAME = re.compile(r'id_(?:rsa|dsa|ecdsa|ed25519)(?:_sk)?|.+\.(?:pem|key|ppk|p12|pfx|p8)')
_STORE_NAME = re.compile(
    r'\.netrc|_netrc|\.pgpass|pgpass\.conf|\.pypirc|\.git-credentials|\.htpasswd|\.dockercfg|\.vault-token|\.my\.cnf|'
    r'credentials(?:\.(?:json|ya?ml|toml|ini|xml|csv|txt))?|secrets?\.(?:json|ya?ml|toml|ini|xml|txt)|'
    r'client_secret.*\.json|service[_-]?account.*\.json|.+\.(?:jks|keystore|kdbx?|tfstate|agilekeychain)')
_STORE_PATH = re.compile(r'(?:^|/)(?:\.docker/config\.json|\.kube/config|\.azure/[^/]+\.json|'
                         r'\.config/gh/hosts\.yml|\.gnupg/.+)$')


def name_type(path):
    """The type of sensitive file that a path (with "/") suggests, or None."""
    path = path.lower()
    while _BACKUP.search(path):
        path = _BACKUP.sub('', path)
    name = path.rsplit('/', 1)[-1]
    if _ENV_NAME.fullmatch(name):
        return ENV_FILE
    if _KEY_NAME.fullmatch(name):
        return KEY_FILE
    if _STORE_NAME.fullmatch(name) or _STORE_PATH.search(path):
        return STORE
    return None


# --- content. Repetitions are bounded or start only at the edge of a word: a file with one huge line stays fast.
_FORMATS = tuple((kind, re.compile(r'(?<![A-Za-z0-9])(?:' + pattern + ')')) for kind, pattern in (
    ('aws-access-key', r'(?:AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Za-z])'),
    ('github-token', r'gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}'),
    ('gitlab-token', r'glpat-[A-Za-z0-9_-]{20,}'),
    ('slack-token', r'xox[abeoprs]-[A-Za-z0-9-]{10,}|xapp-[A-Za-z0-9-]{20,}|'
                    r'hooks\.slack\.com/services/[A-Za-z0-9]{6,20}/[A-Za-z0-9]{6,20}/[A-Za-z0-9]{16,}'),
    ('google-key', r'AIza[A-Za-z0-9_-]{35}|GOCSPX-[A-Za-z0-9_-]{20,}'),
    ('stripe-key', r'[sr]k_live_[A-Za-z0-9]{16,}|whsec_[A-Za-z0-9]{24,}'),
    ('package-registry-token', r'npm_[A-Za-z0-9]{36}|pypi-AgE[A-Za-z0-9_-]{40,}|dckr_pat_[A-Za-z0-9_-]{20,}'),
    ('service-token', r'SG\.[A-Za-z0-9_-]{16,32}\.[A-Za-z0-9_-]{32,64}|hf_[A-Za-z0-9]{30,}|dop_v1_[a-f0-9]{40,}|'
                      r'[0-9]{8,10}:AA[A-Za-z0-9_-]{33}(?![A-Za-z0-9_-])'),
    ('azure-storage-key', r'AccountKey=[A-Za-z0-9+/]{60,100}={1,2}'),
    ('ai-service-key', r'sk-(?=[A-Za-z_-]{0,200}[0-9])[A-Za-z0-9_-]{20,}'),
    ('signed-web-token', r'(?<![\w-])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}'),
))
_PRIVATE_KEY = re.compile(r'-----BEGIN (?:[A-Z0-9]{1,20} ){0,4}PRIVATE KEY(?: BLOCK)?-----|'
                          r'---- BEGIN SSH2 (?:ENCRYPTED )?PRIVATE KEY ----|PuTTY-User-Key-File-[0-9]:')
_URL_LOGIN = re.compile(r'://[^\s:/@"\'<>]{0,200}:([^\s/@"\'<>]{3,500})@')
_AUTH_HEADER = re.compile(r'(?i)authorization["\']?\s{0,10}[:=,]\s{0,10}["\']?(?:bearer|basic|token)\s{1,10}'
                          r'([A-Za-z0-9+/._~=-]{12,})')

_WORDS = (r'(?P<word>passwords?|passwd|passphrase|pwd|secrets?|tokens?|api[_-]?key|access[_-]?key|private[_-]?key|'
          r'signing[_-]?key|encryption[_-]?key|account[_-]?key|credentials?)'
          r'(?:[_-]?(?:access[_-]?key|key|value|production|prod|staging|live|dev|test|[0-9]{1,3}))?')
# name = "value", "name": "value", name: type = "value", settings["name"] = "value"
_QUOTED = re.compile(r'(?i)' + _WORDS + r'["\']?\]?\s{0,20}(?::\s{0,5}[A-Za-z_.]{1,40}\s{0,5}=|:=|=>|=|:)\s{0,20}'
                     r'(?:"(?P<a>(?:[^"\\\s]|\\\S){8,2000})"|\'(?P<b>(?:[^\'\\\s]|\\\S){8,2000})\'|'
                     r'`(?P<c>[^`\s]{8,2000})`)')
# Settings files and scripts: the value has no quotes.
_PLAIN = re.compile(r'(?i)(?:(?:-|export|set|env|arg)\s{1,10})?[\w.:/@-]{0,200}?' + _WORDS +
                    r'\s{0,20}[=:]\s{0,20}(?P<a>[^\s"\'][^\s]{7,2000})(?:\s{1,20}#.*)?')
_XML = re.compile(r'(?i)<[\w.:-]{0,60}?' + _WORDS + r'>(?P<a>[^<\s]{8,2000})</')
_CONNECTION = re.compile(r'(?i)[;"\'](?P<word>password|pwd)=(?P<a>[^;"\'\s]{4,500})[;"\']')
_PLAIN_FILE = re.compile(r'(?:.*\.(?:ini|cfg|conf|config|cnf|properties|ya?ml|tfvars|sh|bash|zsh|bat|cmd|service|txt)|'
                         r'\.npmrc|\.yarnrc|(?:.*\.)?(?:docker|container)file(?:\..*)?)')

# Not a value: a reference to a variable, a template, a path, or a word that everybody writes in its place.
_REFERENCE = re.compile(r'[$!*&|>\[{(<%].*|.*(?:\$\{|\$\(|\{\{|<[\w -]+>).*|(?:~|\.{1,2})?(?:/[\w.-]+){2,}|'
                        r'(?:process\.env|os\.environ|os\.getenv|secrets|vars?|local|data|self|config|settings)[.(\[].*')
_CALL = re.compile(r'[A-Za-z_][\w.]*\([^()]*\).*')
_PLACEHOLDER = re.compile(r'(?i)(.)\1*|(?:your|my|insert|enter)[_-][a-z_-]*|change[_-]?(?:me|it|this)|replace[_-]?me|'
                          r'example|placeholder|redacted|undefined|required|optional|pass|passwd|password|secret|token')
_IDENTIFIER = re.compile(r'[a-z]+(?:[._:/-][a-z]+)*|[A-Z]+(?:_[A-Z]+)*')


def _is_value(value, word=''):
    if _REFERENCE.fullmatch(value) or _PLACEHOLDER.fullmatch(value):
        return False
    # Keys and tokens are random; a password can be made of plain words.
    return word.lower().startswith(('pass', 'pwd')) or not word or not _IDENTIFIER.fullmatch(value)


def _assigned(line, plain):
    for pattern in (_QUOTED, _XML, _CONNECTION):
        for m in pattern.finditer(line):
            groups = m.groupdict()
            if _is_value(groups.get('a') or groups.get('b') or groups.get('c'), groups['word']):
                return True
    m = _PLAIN.fullmatch(line.strip()) if plain else None
    return bool(m and not _CALL.fullmatch(m['a']) and _is_value(m['a'].rstrip(',;'), m['word']))


def _line_types(line, plain):
    found = [kind for kind, pattern in _FORMATS if pattern.search(line)]
    if _PRIVATE_KEY.search(line):
        found.append(PRIVATE_KEY)
    if any(_is_value(m[1]) for m in _URL_LOGIN.finditer(line)):
        found.append(URL_PASSWORD)
    # The general rule would only repeat what a precise format has said.
    if not found and (_assigned(line, plain) or any(_is_value(m[1]) for m in _AUTH_HEADER.finditer(line))):
        found.append(ASSIGNED)
    return found


def _decode(data):
    """The text of a file, or None if it is binary."""
    for mark, encoding in ((codecs.BOM_UTF8, 'utf-8'), (codecs.BOM_UTF32_LE, 'utf-32-le'),
                           (codecs.BOM_UTF32_BE, 'utf-32-be'), (codecs.BOM_UTF16_LE, 'utf-16-le'),
                           (codecs.BOM_UTF16_BE, 'utf-16-be')):
        if data.startswith(mark):
            text = data[len(mark):].decode(encoding, 'replace')
            break
    else:
        text = data.decode('utf-8', 'replace')
    return None if '\0' in text[:_BINARY_PROBE] else text


# --- files
def folder(root):
    """A reader for ``scan``: files below ``root``. Links are never followed, not even for a parent folder."""
    root = Path(root)

    def read(path, size):
        target = root
        info = None
        try:
            for part in path.split('/'):
                target = target / part
                info = os.lstat(target)
                if stat.S_ISLNK(info.st_mode) or (getattr(info, 'st_file_attributes', 0)
                                                  & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    raise Skipped(LINK)
            if not stat.S_ISREG(info.st_mode):
                raise Skipped(NOT_A_FILE)
            with open(target, 'rb') as f:
                return f.read(size)
        except (FileNotFoundError, NotADirectoryError):
            raise Skipped(MISSING) from None
    return read


def _normal(path):
    """The path with "/", or None if it is not a plain path inside the repository."""
    if not isinstance(path, str):
        return None
    if os.name == 'nt':
        path = path.replace('\\', '/')
        if ':' in path:
            return None
    if '\0' in path or any(part in ('', '.', '..') for part in path.split('/')):
        return None
    return path


def _shown(path):
    """The path for reports: a secret inside the name is hidden too, and so are control characters."""
    if not isinstance(path, str):
        return '(not a path)'
    for _, pattern in _FORMATS:
        path = pattern.sub('***', path)
    return ''.join(c if c.isprintable() else '?' for c in path)


def _exceptions(paths):
    if isinstance(paths, (str, bytes)):
        raise ValueError('Exceptions must be a list of file paths, not one text.')
    out = set()
    for number, path in enumerate(paths, 1):
        normal = _normal(path)
        if normal is None:
            raise ValueError(f'Exception number {number} is not a file path inside the repository.')
        out.add(normal)
    return out


def scan(paths, read, exceptions=(), max_bytes=MAX_BYTES):
    """Look at the changed files ``paths`` (relative to the repository, with "/").

    ``read(path, size)`` returns at most ``size`` bytes or raises ``Skipped``: use ``folder(root)`` for files on
    the disk. ``exceptions`` are exact paths: no patterns, and a folder does not cover its files.

    Returns {'findings': [...], 'excepted': [...], 'skipped': [...]}. The first two contain
    {'path', 'line', 'type'}; line is None when the name of the file is the problem. 'excepted' has what was found
    in the files named by an exception. 'skipped' contains {'path', 'reason'}.
    """
    if max_bytes < 1:
        raise ValueError('The size limit must be positive.')
    allowed = _exceptions(exceptions)
    out = {'findings': [], 'excepted': [], 'skipped': []}
    for given in paths:
        path, shown = _normal(given), _shown(given)
        if path is None:
            out['skipped'].append({'path': shown, 'reason': BAD_PATH})
            continue
        data, reason = None, None
        try:
            data = read(path, max_bytes + 1)
        except Skipped as e:
            reason = e.reason
        except (OSError, ValueError):
            reason = UNREADABLE
        found = []
        if reason != MISSING:  # a deleted file is not published
            kind = name_type(path)
            found += [(None, kind)] if kind else []
            found += [(None, SECRET_NAME)] if any(p.search(path) for _, p in _FORMATS) else []
        if data is not None:
            text = _decode(data[:max_bytes])
            if text is None:
                reason = BINARY
            else:
                reason = TOO_LARGE if len(data) > max_bytes else None
                name = path.rsplit('/', 1)[-1].lower()
                plain = bool(name_type(path) or _PLAIN_FILE.fullmatch(name))
                lines = text.replace('\r\n', '\n').replace('\r', '\n').split('\n')
                found += [(n, kind) for n, line in enumerate(lines, 1) for kind in _line_types(line, plain)]
        out['excepted' if path in allowed else 'findings'] += [
            {'path': shown, 'line': line, 'type': kind} for line, kind in found]
        if reason:
            out['skipped'].append({'path': shown, 'reason': reason})
    return out


# --- text for the user
_NAME_TEXT = {
    ENV_FILE: 'environment files usually contain passwords or keys',
    KEY_FILE: 'this kind of file usually contains a private key',
    STORE: 'this kind of file usually contains saved credentials',
    SECRET_NAME: 'the name of the file contains what looks like a secret',
}
_LINE_TEXT = {PRIVATE_KEY: 'a private key', URL_PASSWORD: 'a password inside an address',
              ASSIGNED: 'a password, key or token'}
_SKIP_TEXT = {
    BINARY: 'not checked: it is not a text file',
    TOO_LARGE: 'checked only in part: it is too large',
    MISSING: 'not checked: it does not exist',
    LINK: 'not checked: it is a link, or is inside a linked folder',
    NOT_A_FILE: 'not checked: it is not a regular file',
    BAD_PATH: 'not checked: the path is not valid',
}


def message(entry):
    """One line in plain English for an entry of any list returned by ``scan``."""
    if 'reason' in entry:
        return f"{entry['path']}: {_SKIP_TEXT.get(entry['reason'], 'not checked: it cannot be read')}."
    kind = entry['type']
    if entry['line'] is None:
        return f"{entry['path']}: {_NAME_TEXT[kind]}."
    what = _LINE_TEXT.get(kind) or 'a secret (' + kind.replace('-', ' ') + ')'
    return f"{entry['path']}, line {entry['line']}: this looks like {what}."
