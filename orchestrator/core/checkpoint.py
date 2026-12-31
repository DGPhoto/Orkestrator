"""Verified checkpoint of the engine state, taken before an engine update (U02: the part of R11 that R19 needs).

One JSON file holds the service, task and plan state given by the caller, with a SHA-256 for each part and one for
the header (versions, time and part hashes). The caller takes the state at a safe point and decides where the file
goes; nothing here reads or changes the state of an instance.
"""
import json
import re
from dataclasses import dataclass

from .. import __version__
from .eventlog import redact
from .procs import secret_like_name
from .util import OrchestratorError, canonical_json, iso, read_json, sha256_bytes, write_json

KIND = 'orkestrator-checkpoint'
FORMAT_VERSION = 1
PARTS = ('service', 'tasks', 'plan')

# Values of ``CheckpointError.reason``.
MISSING = 'missing'                             # there is no file
UNREADABLE = 'unreadable'                       # the system does not let us read it
TRUNCATED = 'truncated'                         # not complete JSON
NOT_CHECKPOINT = 'not_checkpoint'               # JSON, but another kind of file
UNKNOWN_VERSION = 'unknown_version'             # another checkpoint format
MISSING_PART = 'missing_part'
ALTERED = 'altered'                             # a hash does not match
INCOMPATIBLE = 'incompatible'                   # a part of the wrong kind, or another engine version
CREDENTIALS = 'credentials'                     # the state to save holds a credential
NOT_WRITTEN = 'not_written'

_URL_PASSWORD = re.compile(r'://[^\s/?#@:]*:[^\s/?#@]+@')


class CheckpointError(OrchestratorError):
    """The checkpoint is refused. ``reason`` is one of the constants above, ``part`` the part concerned or None."""

    def __init__(self, reason, message, part=None):
        super().__init__(message)
        self.reason = reason
        self.part = part


@dataclass(frozen=True)
class Checkpoint:
    engine_version: str
    created: str
    service: dict
    tasks: dict
    plan: dict


def _hash(data):
    return sha256_bytes(canonical_json(data).encode('utf-8'))


def _header_hash(doc):
    """Covers everything but the data, which has its own hashes, and this hash itself."""
    header = {k: v for k, v in doc.items() if k not in ('parts', 'sha256')}
    header['parts'] = {name: part.get('sha256') for name, part in doc['parts'].items()}
    return _hash(header)


def _check_kind(name, data):
    """Every part is a JSON object; ``tasks`` holds one object for each task ID."""
    if not isinstance(data, dict):
        raise CheckpointError(INCOMPATIBLE, f'The "{name}" part of the checkpoint is not a JSON object.', name)
    if name == 'tasks' and not all(isinstance(task, dict) for task in data.values()):
        raise CheckpointError(INCOMPATIBLE, 'The state of a task in the checkpoint is not a JSON object.', name)


def _is_credential(text):
    return redact(text) != text or bool(_URL_PASSWORD.search(text))


def _credential_at(value, where):
    """Where the first credential is, or None. The answer never contains the credential."""
    if isinstance(value, str):
        return where if _is_credential(value) else None
    if isinstance(value, dict):
        for key, item in value.items():
            if _is_credential(key):
                return f'{where} (a field name)'
            if secret_like_name(key) and isinstance(item, str) and item:
                return f'{where}.{key}'
            found = _credential_at(item, f'{where}.{key}')
            if found:
                return found
    elif isinstance(value, list):
        for number, item in enumerate(value):
            found = _credential_at(item, f'{where}[{number}]')
            if found:
                return found
    return None


def _snapshot(name, data):
    """A private copy of ``data``, proved equal to what JSON gives back."""
    _check_kind(name, data)
    try:
        copy = json.loads(json.dumps(data))
        digest = _hash(copy)
        same = copy == data
    except (TypeError, ValueError, RecursionError):
        same = False
    if not same:
        raise CheckpointError(INCOMPATIBLE, f'The "{name}" part cannot be saved as JSON without changing it.', name)
    where = _credential_at(copy, name)
    if where:
        raise CheckpointError(CREDENTIALS, f'The checkpoint was not written: the state seems to hold a credential '
                                           f'in {where}. Credentials are never copied.', name)
    return {'sha256': digest, 'data': copy}


def create_checkpoint(path, *, service, tasks, plan, clock=None, engine_version=__version__):
    """Write the checkpoint atomically, read it back and return it. ``tasks`` is ``{task ID: state}``.

    If the state is refused or the write fails or is interrupted, a checkpoint already in ``path`` stays as it was."""
    given = {'service': service, 'tasks': tasks, 'plan': plan}
    doc = {'kind': KIND, 'format_version': FORMAT_VERSION, 'engine_version': engine_version,
           'created': iso(clock=clock), 'parts': {name: _snapshot(name, given[name]) for name in PARTS}}
    doc['sha256'] = _header_hash(doc)
    try:
        write_json(path, doc, clock=clock)
    except OSError as ex:
        raise CheckpointError(NOT_WRITTEN, f'The checkpoint could not be written: {ex}. '
                                           'A previous checkpoint was not changed.') from ex
    return read_checkpoint(path)


def _matches(compute, data, expected):
    try:
        return compute(data) == expected
    except (ValueError, RecursionError):        # text that cannot be encoded, too many levels
        return False


def read_checkpoint(path, *, engine_version=None):
    """The verified content of ``path``; anything else raises ``CheckpointError`` and no state is returned.

    With ``engine_version`` a checkpoint of any other engine version is refused too."""
    try:
        doc = read_json(path)
    except FileNotFoundError:
        raise CheckpointError(MISSING, f'There is no checkpoint at {path}.') from None
    except OSError as ex:
        raise CheckpointError(UNREADABLE, f'The checkpoint cannot be read: {ex}.') from ex
    except (ValueError, RecursionError):
        raise CheckpointError(TRUNCATED, f'The checkpoint {path} is incomplete or damaged: '
                                         'it is not valid JSON.') from None
    if not isinstance(doc, dict) or doc.get('kind') != KIND:
        raise CheckpointError(NOT_CHECKPOINT, f'{path} is not an Orkestrator checkpoint.')
    version = doc.get('format_version')
    if type(version) is not int or version != FORMAT_VERSION:
        raise CheckpointError(UNKNOWN_VERSION, f'The checkpoint {path} has the unknown format version {version!r}. '
                                               f'This engine reads version {FORMAT_VERSION}.')
    parts = doc.get('parts')
    if not isinstance(parts, dict):
        raise CheckpointError(MISSING_PART, f'The checkpoint {path} has no parts.')
    for name in PARTS:
        if not isinstance(parts.get(name), dict) or not {'sha256', 'data'} <= parts[name].keys():
            raise CheckpointError(MISSING_PART, f'The "{name}" part of the checkpoint is missing.', name)
    for name in parts:
        if name not in PARTS:
            raise CheckpointError(INCOMPATIBLE, f'The checkpoint has the unknown part "{name}".', name)
    for name in PARTS:
        if not _matches(_hash, parts[name]['data'], parts[name]['sha256']):
            raise CheckpointError(ALTERED, f'The "{name}" part of the checkpoint was altered: '
                                           'its hash does not match.', name)
    if not _matches(_header_hash, doc, doc.get('sha256')):
        raise CheckpointError(ALTERED, 'The header of the checkpoint (versions, time, hashes) was altered: '
                                       'its hash does not match.')
    for name in PARTS:
        _check_kind(name, parts[name]['data'])
    if engine_version is not None and doc.get('engine_version') != engine_version:
        raise CheckpointError(INCOMPATIBLE, f'The checkpoint belongs to engine version {doc.get("engine_version")}, '
                                            f'not to {engine_version}.')
    return Checkpoint(doc.get('engine_version'), doc.get('created'), *(parts[name]['data'] for name in PARTS))


def verify_checkpoint(path, *, engine_version=None):
    """Raise ``CheckpointError`` unless ``read_checkpoint`` accepts the file. Returns its engine version and time."""
    found = read_checkpoint(path, engine_version=engine_version)
    return {'engine_version': found.engine_version, 'created': found.created}
