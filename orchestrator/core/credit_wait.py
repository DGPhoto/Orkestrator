"""Exhausted credit of an AI service, described as a wait (C62).

Pure functions: nothing is saved, announced or scheduled here. The caller keeps the returned record while the wait
lasts, passes it back at the next failure for the same service, and drops it when the service works again.
"""
import json
import re

from ..adapters.quota_reset import MAX_RESET_DELAY, finite_time
from .questions import assistant
from .util import iso

CREDIT = 'credit'
# 'quota' and 'rate_limit' are included because a missing credit can look like a limit that resets by itself
# ("Quota exceeded. Check your plan and billing details."). A limit with a known reset time is never changed.
RECHECKED = ('error', 'quota', 'rate_limit')
BACKOFF = (900, 1800, 3600, 7200)

# As for sign-in and network problems (V29): only the last line counts, and only when the WHOLE line is a message
# that the program of an assistant writes itself. The agent can write about credit, so in doubt it is no proof.
LINE_START = re.compile(r'(?i)^(?:\[?\d{4}-\d\d-\d\dT[\d:.]+(?:Z|[+-]\d\d:?\d\d)?\]? )?(?:error: ?)?')
STATUS_START = re.compile(r'(?i)^(?:api error: \d{3} |unexpected status \d{3} [a-z ]+: )')
MESSAGE = re.compile(
    r'(?i)(?:'
    r'credit balance (?:is )?too low(?: \W add funds: https://\S+)?'
    r'|your credit balance is too low to access the [a-z]+ api\. please go to plans & billing to upgrade or purchase credits'
    r'|quota exceeded\. check your plan and billing details'
    r'|you exceeded your current quota, please check your plan and billing details'
    r'(?:\. for more information on this error, read the docs: https://\S+)?'
    r'|billing hard limit has been reached'
    r'|your workspace is out of credits\. (?:add credits|ask your workspace owner to refill in order) to continue'
    r')\.?')
PAYMENT_REQUIRED = re.compile(r'(?i)unexpected status 402 payment required: .*, url: https?://\S+(?:, [a-z-]+(?: id)?: \S+)*')
AFTER_BODY = re.compile(r'(?i)(?:, [a-z-]+(?: id)?: \S+)*')
BODY_TYPES = ('billing_error', 'insufficient_quota')


def _credit_body(text):
    """True for the JSON error of a service, followed at most by the address and the number of the request."""
    try:
        body, end = json.JSONDecoder().raw_decode(text)
    except (ValueError, RecursionError):
        return False
    error = body.get('error') if isinstance(body, dict) else None
    if not isinstance(error, dict) or not AFTER_BODY.fullmatch(text[end:]):
        return False
    return (error.get('type') in BODY_TYPES or error.get('code') in BODY_TYPES
            or bool(MESSAGE.fullmatch(str(error.get('message') or '').strip())))


def credit_exhausted(res):
    """True when an adapter result says that the credit has ended. In doubt False: the result keeps its own kind."""
    if res.kind == CREDIT:
        return True
    if res.kind not in RECHECKED or (res.kind != 'error' and res.reset_at is not None):
        return False
    last = ((res.detail or '').strip().splitlines() or [''])[-1].strip()
    line = LINE_START.sub('', last, count=1)
    if MESSAGE.fullmatch(line) or PAYMENT_REQUIRED.fullmatch(line):
        return True
    status = STATUS_START.match(line)
    if not status:
        return False
    rest = line[status.end():]
    return bool(MESSAGE.fullmatch(rest)) or _credit_body(rest)


def _same_episode(previous, service):
    """True for the saved record of a wait still open for this service. A damaged record counts as none."""
    return (isinstance(previous, dict) and previous.get('kind') == CREDIT and previous.get('service') == service
            and isinstance(previous.get('notification_key'), str) and bool(previous['notification_key'])
            and finite_time(previous.get('since')) and finite_time(previous.get('next_check_at'))
            and type(previous.get('checks')) is int and previous['checks'] > 0)


def credit_wait(res, service, now, previous=None, agent=None, backoff=None):
    """The wait for exhausted credit as a JSON-ready dict, or None when the result is something else.

    ``now``: Unix time from the clock of the caller. ``previous``: the record of the wait still open for this
    service, also after a restart. ``agent``: settings of the service in project.json, used for its name.
    ``backoff``: seconds before each check; the last one repeats.
    """
    if not credit_exhausted(res):
        return None
    delays = backoff or BACKOFF

    def next_check(checks):
        return now + min(MAX_RESET_DELAY, max(1, delays[min(checks, len(delays)) - 1]))

    if _same_episode(previous, service):
        since, key, checks = previous['since'], previous['notification_key'], previous['checks']
        at = previous['next_check_at']
        # Another task that failed during the wait is not a new check: the time already announced stays valid.
        # A time too far away (the clock was set back) is calculated again.
        if not now < at <= next_check(checks):
            if at <= now:
                checks += 1
            at = next_check(checks)
    else:
        since, checks, at = now, 1, next_check(1)
        key = f'{CREDIT}:{service}:{int(now * 1000)}'
    who = assistant(service, agent)['who']
    when = iso(at)[:16].replace('T', ' ')
    return {
        'kind': CREDIT, 'service': service, 'since': since, 'checks': checks, 'next_check_at': at,
        'consumes_attempt': False, 'notification_key': key,
        'message': f'The credit or the subscription of {who} has ended. Tasks that need it are waiting, and nothing is '
                   f'lost. Renew it on the website of the service. The next check is at {when} UTC. '
                   'This wait does not count as a failed attempt.'}
