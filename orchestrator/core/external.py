"""Tasks whose work is done outside Orkestrator, by people or by other tools (V52, D15/D19).

The plan names the branch where the work arrives (``source: {"branch": "..."}``). The engine takes one exact
version of it, a *delivery*, and checks, reviews and merges only that one, even if the branch moves on. It never
writes on the source branch. Another version is taken only when a person asks for it.

State of the task: ``delivery`` is the version taken last, the proof that replaces the DONE of an author;
``deliveries`` the ones before; ``delivery_request`` a request of a person not carried out yet;
``delivery_journal`` a version already chosen whose files are not in place yet.
"""
import re
from pathlib import Path

from .questions import ON_HOLD, PAUSE, PAUSE_ALL, RETRY, REWORK, TOPICS, Topic
from .state import DONE
from .util import read_json

KEEP_DELIVERIES = 50
TAKE = ('The new version is ready on that branch: take it now.', RETRY)
SAME = ('Check again the version taken last.', REWORK)
DELIVER = 'When the new version is on the branch, choose 1 (or type: ork task deliver TASK).'

QUESTIONS = {
    'delivery_missing': Topic(
        'The branch with the outside work was not found in the online copy of the project: {branch}',
        'This task is done outside Orkestrator, so there is nothing to check yet. ' + ON_HOLD,
        (('The branch is there now: take its version.', RETRY), SAME, PAUSE_ALL),
        'Check the name of the branch in the plan and publish the branch, then choose 1.'),
    'delivery_unusable': Topic(
        'The outside work on the branch {branch} cannot be used: {why}.',
        'There is nothing that can be checked and merged. ' + ON_HOLD,
        (TAKE, SAME, PAUSE_ALL), DELIVER),
    'delivery_scope': Topic(
        'The outside work on the branch {branch} changes files that this task is not allowed to change.',
        'Such changes are never merged. The files are in the Details. ' + ON_HOLD,
        (TAKE, ('I have added these files to the allowed files of the task: check the same version again.', REWORK),
         PAUSE_ALL), DELIVER),
    'delivery_checks': Topic(
        'The outside work on the branch {branch} did not pass the automatic checks.',
        'Only work that passes them is reviewed and merged. The failed check is in the Details. ' + ON_HOLD,
        (TAKE, SAME, PAUSE_ALL),
        DELIVER + ' Choose 2 only if the cause was this computer and not the work.'),
    'delivery_review': Topic(
        'The AI reviewer did not approve the outside work on the branch {branch}. The complete review is in the file {path}',
        'The remarks are for the person who does the work. ' + ON_HOLD,
        (TAKE, SAME, PAUSE_ALL), 'Send the review to the person who does the work. ' + DELIVER),
    'delivery_conflict': Topic(
        'The outside work on the branch {branch} and work merged in the meantime changed the same parts of the project.',
        'Orkestrator does not change outside work, so the two changes must be combined on that branch. ' + ON_HOLD,
        (TAKE, PAUSE_ALL), 'Merge the present version of the project into that branch and solve the conflict. ' + DELIVER),
    'delivery_waiting': Topic(
        'This task waits for a new version of the outside work on the branch {branch}.',
        'The version taken last was already checked. ' + ON_HOLD,
        (TAKE, SAME, PAUSE_ALL), DELIVER),
}
TOPICS.update(QUESTIONS)  # the catalogue of the questions has no other place for the words of a feature
TAKES_VERSION = (RETRY, PAUSE)  # choices after which a version is taken (with PAUSE: after ork resume)


def source_branch(task):
    source = task.get('source') if isinstance(task, dict) else None
    return source.get('branch') if isinstance(source, dict) else None


def is_external(task):
    return bool(source_branch(task))


def full_branch_name(name):
    """True for a branch name that git accepts, written without refs/heads/."""
    return (isinstance(name, str) and 0 < len(name) <= 200 and name != '@'
            and not re.search(r'[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{|//|/\.|\.lock(?:/|$)', name)
            and not name.startswith(('-', '/', '.', 'refs/')) and not name.endswith(('/', '.')))


def source_problem(task):
    """What is wrong in ``source``, or None."""
    source = task.get('source')
    if not isinstance(source, dict) or set(source) != {'branch'}:
        return 'source must be a group with only the setting branch, for example {"branch": "feature/login"}'
    if not full_branch_name(source['branch']):
        return 'source.branch must be the complete name of a branch, without refs/heads/'
    return None


def tasks_for_authors(tasks, done=()):
    """IDs of the approved tasks that an AI author still has to do."""
    return [t.get('id') for t in tasks if isinstance(t, dict) and t.get('status', 'approved') == 'approved'
            and t.get('id') not in done and not is_external(t)]


def done_tasks(instance):
    done = set()
    for path in (Path(instance) / 'state' / 'tasks').glob('*.json'):
        try:
            state = read_json(path)
            if state.get('status') == DONE:
                done.add(state['id'])
        except (ValueError, KeyError, AttributeError, FileNotFoundError):
            continue  # not proved to be done
    return done


def no_author_problem(instance):
    """Why ``workers.development`` cannot be 0 in this project, or None. The plan installed counts, or plan.json
    before the first start: without a readable plan nobody can tell that no author is needed."""
    root = Path(instance)
    for path in (root / 'state' / 'plan' / 'current.json', root / 'plan.json'):
        try:
            plan = read_json(path)
        except FileNotFoundError:
            continue
        except (ValueError, RecursionError):
            return f'0 is possible only with a plan that can be read ({path.name})'
        tasks = plan.get('tasks') if isinstance(plan, dict) else None
        if not isinstance(tasks, list):
            return f'0 is possible only with a plan that has a list of tasks ({path.name})'
        waiting = tasks_for_authors(tasks, done_tasks(root))
        if waiting:
            return ('0 is possible only if every task has an outside source; these need an author: '
                    + ', '.join(map(str, waiting[:8])))
        return None
    return '0 is possible only if every task of the plan has an outside source, and there is no plan yet'


def delivered(task, t):
    """The version of an outside task that was taken, with its proof (version, branch, time), or None."""
    delivery = t.get('delivery')
    if is_external(task) and isinstance(delivery, dict) and all(delivery.get(k) for k in ('sha', 'branch', 'at')):
        return delivery
    return None


def proof(delivery):
    return f"delivered from outside: branch {delivery['branch']}, commit {delivery['sha']}, taken at {delivery['at']}"


def result(t, text, report=None):
    """Remember how the present delivery ended, for who works outside."""
    if t.get('delivery'):
        t['delivery']['result'] = text
        if report:
            t['delivery']['report'] = str(report)


def replaced_by_delivery(q, tid):
    """True if asking for a new version also settles the question that holds the task: the questions above, and any
    technical problem of this task alone, because the new version starts from zero. Never an approval, a service, a
    quarantined branch or a program that is still running."""
    if not q:
        return False
    return q.get('kind') in QUESTIONS or (q.get('kind') == 'technical_block' and q.get('task') == tid
                                          and q.get('topic') != 'process_alive')


def request(t, who, at):
    """A person asked for a new version. ``step``: where the task goes on if there is none."""
    earlier = t.get('delivery_request') or {}
    t['delivery_request'] = {'by': who, 'at': at, 'step': earlier.get('step') or t.get('step')}
