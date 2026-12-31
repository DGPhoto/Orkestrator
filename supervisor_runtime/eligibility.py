"""Which release of the engine may be installed, and who has to ask for it (R19, D6).

Pure decisions: no files, no network, no clock. The form and the order of the versions are those of
releases.py. Tags are written as they are published: ``engine/X.Y.Z`` or ``engine/X.Y.Z-rcN[.M]``.
"""
import re
from dataclasses import dataclass

from .releases import CHANNELS, is_preview, select_latest, version_key

AUTOMATIC = 'automatic'  # may be installed without asking
EXPLICIT = 'explicit'    # only if a person asks for exactly this version
REFUSED = 'refused'      # never, not even on request

_PREFIX = 'engine/'
_DEVELOPMENT = re.compile(r'engine/[0-9]+\.[0-9]+\.[0-9]+[-.+]?(?:dev|alpha|beta)(?:[-.]?[0-9]+)?')
_LEADING_ZERO = re.compile(r'(?<![0-9])0[0-9]')


@dataclass(frozen=True)
class Decision:
    """kind: AUTOMATIC | EXPLICIT | REFUSED

    reason: newer_stable | candidate | failed_trial | development | unknown_form | unknown_channel |
            unknown_current | already_installed | older
    message: the reason in plain English, never empty
    """
    tag: object
    kind: str
    reason: str
    message: str

    def permits(self, requested=None):
        """May it be installed now? ``requested``: the version a person asked for by name, with or without
        ``engine/``; None if nobody asked. A general "update now" is not a request for a version."""
        if self.kind == AUTOMATIC:
            return True
        return (self.kind == EXPLICIT and isinstance(requested, str)
                and requested.removeprefix(_PREFIX) == self.tag.removeprefix(_PREFIX))


def _key(tag):
    """version_key(tag), or None if the form is not one that is published. Other digits than 0-9 and leading
    zeros would be a second way to write the same version."""
    try:
        key = version_key(tag)
    except ValueError:
        return None
    return key if tag.isascii() and not _LEADING_ZERO.search(tag) else None


def decide(tag, current, channel, failed=()):
    """Decision for the release ``tag``.

    current: tag of the version in use; None if there is none.
    channel: one of CHANNELS. It says which versions are shown, never which are installed without asking.
    failed: tags of the versions whose trial failed (or a single tag).
    """
    def answer(kind, reason, message):
        return Decision(tag, kind, reason, message)

    if channel not in CHANNELS:
        return answer(REFUSED, 'unknown_channel', 'The update channel in the settings is not known.')
    if isinstance(tag, str) and _DEVELOPMENT.fullmatch(tag):
        return answer(REFUSED, 'development', 'This is a development version, not a release.')
    key = _key(tag)
    if key is None:
        return answer(REFUSED, 'unknown_form', 'This is not the name of a release.')
    name = tag.removeprefix(_PREFIX)
    if current is not None:
        current_key = _key(current)
        if current_key is None:
            return answer(REFUSED, 'unknown_current', 'The version in use is not known, so it is not possible to '
                          'say whether version %s is newer.' % name)
        if key == current_key:
            return answer(REFUSED, 'already_installed', 'Version %s is already in use.' % name)
        if key < current_key:
            return answer(REFUSED, 'older', 'Version %s is older than the version in use.' % name)
    failed = (failed,) if isinstance(failed, str) else failed or ()
    # Compared as versions: "-rc1" and "-rc1.0" are the same one.
    if key in {_key(other) for other in failed}:
        return answer(EXPLICIT, 'failed_trial', 'Version %s was tried and did not work. It is installed again only '
                      'if you ask for exactly this version.' % name)
    if is_preview(tag):
        return answer(EXPLICIT, 'candidate', 'Version %s is a release candidate. It is installed only if you ask '
                      'for exactly this version.' % name)
    return answer(AUTOMATIC, 'newer_stable', 'Version %s is a final release, newer than the version in use.' % name
                  if current is not None else 'Version %s is a final release.' % name)


def choose_automatic(records, current, channel, failed=()):
    """The highest of the ``{'tag', 'sha'}`` records that may be installed without asking, else None."""
    return select_latest([r for r in records or () if isinstance(r, dict)
                          and decide(r.get('tag'), current, channel, failed).kind == AUTOMATIC], channel)
