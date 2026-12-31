"""Recognise and verify the Python that may be shipped with Orkestrator (R24, D9). No engine imports.

``check`` only reads the folder of the bundle: it never runs, downloads, installs or changes anything, and never
chooses another Python. A refusal carries its reason, so that the caller can say why it uses the installed Python.
"""
import hashlib
import json
import os
import platform
import re
import stat
from dataclasses import dataclass
from pathlib import Path

MANIFEST = 'python-bundle.json'
FORMAT = 1

# Why a bundle is refused.
ABSENT = 'absent'              # there is no bundle
INVALID = 'invalid'            # the manifest cannot be understood
OUTSIDE = 'outside'            # a path or a link may lead out of the folder of the bundle
OTHER_SYSTEM = 'other-system'  # made for another system or processor
ALTERED = 'altered'            # the files are not those of the manifest
UNREADABLE = 'unreadable'      # the computer could not read it now: nothing is known about its content

_SYSTEMS = {'darwin': 'macos'}
_PROCESSORS = {'amd64': 'x86_64', 'x64': 'x86_64', 'aarch64': 'arm64'}
_VERSION = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+')
_SHA256 = re.compile(r'[0-9a-f]{64}')
_JUNCTION = 0xA0000003  # stat.IO_REPARSE_TAG_MOUNT_POINT, defined by Python on Windows only


@dataclass(frozen=True)
class Manifest:
    python: str         # version, for example '3.12.8'
    system: str         # 'linux', 'macos' or 'windows'
    processor: str      # 'x86_64' or 'arm64'
    origin_url: str     # where the build comes from
    origin_sha256: str  # digest of the archive it was taken from
    interpreter: str    # one of the files
    files: dict         # path in the bundle, always with '/' -> SHA-256


@dataclass(frozen=True)
class Result:
    interpreter: 'Path | None' = None     # only for a verified bundle
    manifest: 'Manifest | None' = None    # only for a verified bundle
    manifest_sha256: 'str | None' = None  # only for a verified bundle
    reason: 'str | None' = None           # one of the constants above, only for a refusal
    message: str = ''                     # the reason in words, for the user

    @property
    def ok(self):
        return self.interpreter is not None


class _Refused(Exception):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def system_name(name=None):
    name = (platform.system() if name is None else name).lower()
    return _SYSTEMS.get(name, name)


def processor_name(name=None):
    name = (platform.machine() if name is None else name).lower()
    return _PROCESSORS.get(name, name)


def _inside(path):
    """True for a plain relative path that stays in the folder on every system, Windows included."""
    if '\\' in path or ':' in path or any(ord(c) < 32 for c in path):
        return False
    # Windows drops final dots and spaces: '.. ' would be '..'. This also refuses '.', '..' and empty parts.
    return all(part and part[-1] not in '. ' for part in path.split('/'))


def _text(data, key):
    value = data.get(key) if isinstance(data, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise _Refused(INVALID, f'The manifest of the bundled Python has no valid "{key}".')
    return value


def _matching(data, key, pattern):
    value = _text(data, key)
    if not pattern.fullmatch(value):
        raise _Refused(INVALID, f'The manifest of the bundled Python has no valid "{key}".')
    return value


def _parse(raw):
    """The Manifest in these bytes."""
    try:
        data = json.loads(raw.decode('utf-8'))
    except (ValueError, RecursionError):
        raise _Refused(INVALID, 'The manifest of the bundled Python is not valid JSON.') from None
    if not isinstance(data, dict) or type(data.get('format')) is not int or data['format'] != FORMAT:
        raise _Refused(INVALID, 'The manifest of the bundled Python has a format that this version does not know.')
    files = data.get('files')
    if not isinstance(files, dict) or not files:
        raise _Refused(INVALID, 'The manifest of the bundled Python lists no files.')
    interpreter = _text(data, 'interpreter')
    for path in (interpreter, *files):
        if not _inside(path):
            raise _Refused(OUTSIDE, f'The manifest of the bundled Python has a path outside its folder: {path!r}.')
    for path, digest in files.items():
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise _Refused(INVALID, f'The manifest of the bundled Python has no valid SHA-256 for {path!r}.')
    if MANIFEST in files:
        raise _Refused(INVALID, 'The manifest of the bundled Python lists itself.')
    if interpreter not in files:
        raise _Refused(INVALID, f'The manifest of the bundled Python does not list its interpreter {interpreter!r}.')
    origin = data.get('origin')
    return Manifest(python=_matching(data, 'python', _VERSION), system=system_name(_text(data, 'system')),
                    processor=processor_name(_text(data, 'processor')), origin_url=_text(origin, 'url'),
                    origin_sha256=_matching(origin, 'sha256', _SHA256), interpreter=interpreter, files=dict(files))


def _is_link(info):
    return stat.S_ISLNK(info.st_mode) or getattr(info, 'st_reparse_tag', 0) == _JUNCTION


def _present(root):
    """{path in the bundle: Path} of every file there is. Links are refused, not followed."""
    found, folders = {}, [(root, '')]
    while folders:
        folder, prefix = folders.pop()
        for name in sorted(os.listdir(folder)):
            path, rel = folder / name, prefix + name
            info = os.lstat(path)
            if _is_link(info):
                raise _Refused(OUTSIDE, f'The bundled Python contains a link, which may lead outside: {rel!r}.')
            if stat.S_ISDIR(info.st_mode):
                folders.append((path, rel + '/'))
            elif stat.S_ISREG(info.st_mode):
                found[rel] = path
            else:
                raise _Refused(ALTERED, f'The bundled Python contains something that is not a file: {rel!r}.')
    return found


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def _check(folder, system, processor, manifest_sha256):
    if not folder.is_dir():
        raise _Refused(ABSENT, 'There is no bundled Python.')
    root = folder.resolve()
    names = os.listdir(root)
    if not names:
        raise _Refused(ABSENT, 'There is no bundled Python: its folder is empty.')
    if MANIFEST not in names:
        raise _Refused(ALTERED, f'The bundled Python has lost its manifest, {MANIFEST}.')
    info = os.lstat(root / MANIFEST)
    if _is_link(info):
        raise _Refused(OUTSIDE, 'The manifest of the bundled Python is a link, which may lead outside.')
    if not stat.S_ISREG(info.st_mode):
        raise _Refused(ALTERED, 'The manifest of the bundled Python is not a file.')
    raw = (root / MANIFEST).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if manifest_sha256 is not None and digest != manifest_sha256:
        raise _Refused(ALTERED, 'The manifest of the bundled Python is not the expected one.')
    manifest = _parse(raw)
    if (manifest.system, manifest.processor) != (system, processor):
        raise _Refused(OTHER_SYSTEM, f'The bundled Python is for {manifest.system} {manifest.processor}, '
                                     f'this computer is {system} {processor}.')
    present = _present(root)
    present.pop(MANIFEST, None)
    # An added file counts too: Python would load a module or a library placed next to its own.
    for what, paths in (('has lost', manifest.files.keys() - present.keys()),
                        ('contains an unknown file', present.keys() - manifest.files.keys())):
        if paths:
            more = f' and {len(paths) - 1} more' if len(paths) > 1 else ''
            raise _Refused(ALTERED, f'The bundled Python {what}: {min(paths)!r}{more}.')
    for rel, path in present.items():
        if _sha256(path) != manifest.files[rel]:
            raise _Refused(ALTERED, f'A file of the bundled Python was changed: {rel!r}.')
    interpreter = present[manifest.interpreter]
    if not os.access(interpreter, os.X_OK):
        raise _Refused(ALTERED, f'The bundled Python cannot be run: {manifest.interpreter!r} is not executable.')
    return Result(interpreter=interpreter, manifest=manifest, manifest_sha256=digest)


def check(folder, *, system=None, processor=None, manifest_sha256=None):
    """Verify the bundle in ``folder`` and return a Result: the interpreter, or the reason of the refusal.

    ``manifest_sha256`` is the digest of the manifest from a source the caller trusts. Without it a person who
    rewrites both the files and the manifest is not noticed. ``system`` and ``processor`` are those of this
    computer unless given.
    """
    try:
        return _check(Path(folder), system_name(system), processor_name(processor), manifest_sha256)
    except _Refused as ex:
        return Result(reason=ex.reason, message=str(ex))
    except OSError as ex:
        return Result(reason=UNREADABLE,
                      message=f'The bundled Python could not be read: {ex.strerror or type(ex).__name__}.')
