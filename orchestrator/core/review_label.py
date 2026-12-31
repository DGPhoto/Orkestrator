"""Label of a review, from the recorded data only (G06): was the work checked by another model?

    label = review_label(authors, reviewer)     # INDEPENDENT, SAME_MODEL or UNKNOWN
    TEXT[label]                                 # the words for the person

``authors`` is the record of each assistant that wrote part of the work, ``reviewer`` that of the one that reviewed it:
``{'agent': name, 'model': model, 'session_id': id or None}``. ``model`` is the model that was used for that work, saved
at that time. A pure function: it reads no settings and no files, and it never raises on incomplete or damaged records.
"""
import re
from collections.abc import Mapping

INDEPENDENT = 'independent'
SAME_MODEL = 'same_model'
UNKNOWN = 'unknown'

TEXT = {
    INDEPENDENT: 'Independent review (another model)',
    SAME_MODEL: 'Same model in a separate session',
    UNKNOWN: 'Unknown (the records do not show if it was another model)',
}

# Words that let the program choose: they do not say which model did the work.
NOT_A_MODEL = frozenset(('', 'auto', 'best', 'default', 'inherit', 'none', 'null', 'opusplan', 'synthetic', 'unknown'))


def _words(record):
    """The model of a record as a tuple of words, without what does not change the model: the service that offers it,
    the date of its release, the size of its context, upper case and separators. None if the model is not known."""
    model = record.get('model') if isinstance(record, Mapping) else None
    if not isinstance(model, str):
        return None
    name = re.sub(r'\[[^\]]*\]$', '', model.strip().lower()).strip().rpartition('/')[2]
    name = re.sub(r'^(?:[a-z-]+\.)+(?=[a-z])', '', name)                    # region.vendor.model
    name = re.sub(r'-v\d+:\d+$', '', name)                                  # model-v1:0
    name = re.sub(r'[-:@]latest$', '', name)
    name = re.sub(r'[-@](?:20\d{6}|20\d\d-\d\d-\d\d)$', '', name)
    words = tuple(w for w in re.split(r'[^a-z0-9:]+', name) if w)
    return None if '-'.join(words) in NOT_A_MODEL else words


def _maybe_same(a, b):
    """Two different names that can be the same model: one is the other without its first words ("x-2" and "vendor-x-2"),
    or is a short name without a version ("x" and "vendor-x-2")."""
    short, long = sorted((a, b), key=len)
    return (long[-len(short):] == short
            or not any(c.isdigit() for c in ''.join(short)) and set(short) <= set(long))


def _session(record):
    value = record.get('session_id') if isinstance(record, Mapping) else None
    return value if isinstance(value, str) and value.strip() else None


def review_label(authors, reviewer):
    """The label of one review. ``authors``: a list of records (or a single one), with everyone who worked on the task.

    One author with the model of the reviewer is enough for SAME_MODEL, also if the other authors are not known.
    INDEPENDENT needs the model of the reviewer and of every author, all surely different from it."""
    if isinstance(authors, Mapping):
        authors = [authors]
    if not isinstance(authors, (list, tuple)) or not authors:
        return UNKNOWN
    mine, session = _words(reviewer), _session(reviewer)
    if mine is None or (session and any(_session(a) == session for a in authors)):
        return UNKNOWN      # the work and its review in one session: neither of the other labels is true
    models = [_words(a) for a in authors]
    if mine in models:
        return SAME_MODEL
    if any(m is None or _maybe_same(m, mine) for m in models):
        return UNKNOWN
    return INDEPENDENT
