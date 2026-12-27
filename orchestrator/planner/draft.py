"""Generate and validate a self-contained proposal without installing it."""
import subprocess
import sys
import tempfile
from pathlib import Path, PureWindowsPath

from ..core import plan as engine
from ..core import storage
from ..core.config import ConfigError, load_config
from ..core.gitops import Perimeter
from ..core.projects import inside
from . import analysis, context, reviewer, tools
from .catalog import Catalog
from .evidence import cited_files, local_folders
from .reviewer import DraftError


def _destination(config, out):
    message = 'Choose a new or empty output folder outside the instance and all project folders.'
    if not context.direct_path(out):
        raise DraftError('Use an output path without symbolic links or "..".')
    out = out.resolve()
    protected = [config.root]
    for folders in local_folders(config).values():
        protected.extend(path.resolve() for path in folders)
    if any(inside(out, path) or inside(path, out) for path in protected):
        raise DraftError(message)
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise DraftError(message)
    return out


def _analyze(config, plan, locations):
    # Never let an untrusted reply ask P01 to read a file in the instance.
    if isinstance(plan, dict) and isinstance(plan.get('tasks'), list):
        if any(isinstance(t, dict) and 'description_file' in t for t in plan['tasks']):
            raise DraftError('Put each complete assignment in description and omit description_file.')
    report = analysis.analyze(plan, config.root, config)
    if report['errors']:
        raise DraftError(analysis.render(report))

    # Keep project defaults for approvals, development branches and checks.
    # The proposal is data from the reviewer, including any unexpected fields.
    if (plan.keys() - {'schema_version', 'priorities', 'tasks'} or type(plan['schema_version']) is not int
            or not all(isinstance(p, str) and p.strip() for p in plan.get('priorities', []))):
        raise DraftError('Request only the plan version, priorities and tasks.')
    fields = {*engine.REQUIRED, 'depends_on', 'shared_resources', 'status', 'commit_prefix'}
    for task in plan['tasks']:
        if task.keys() - fields:
            raise DraftError('Request only task details. Leave project settings and approvals unchanged.')
        for field in ('id', 'title', 'objective', 'stream', 'description', 'priority', 'commit_prefix'):
            if field not in task:
                continue
            if not isinstance(task[field], str) or not task[field].strip() or '\0' in task[field]:
                raise DraftError(f'Request a complete, nonempty {field} for each task.')
        if PureWindowsPath(task['id'] + '.md').is_reserved() or task['id'].endswith('\n'):
            raise DraftError('Choose simple task IDs that are valid file names on all systems.')
        criteria = task['acceptance_criteria']
        if not criteria or not all(isinstance(item, str) and item.strip() for item in criteria):
            raise DraftError('Request at least one clear acceptance criterion for each task.')
        if not task['allowed_paths']:
            raise DraftError('Specify the files each task may change.')
        repo = task['repository']
        folder = locations[repo, task['integration_branch']]
        perimeter = Perimeter(config.repo(repo))
        for name in task['allowed_paths']:
            if not perimeter.allowed(name):
                raise DraftError('Choose files allowed by the project settings.')
            path = context.check_path(folder, name)
            if path and path.is_dir():
                raise DraftError('List individual files in the allowed paths.')
    return analysis.render(report)


def _publish_json(src, dst):
    try:
        storage._rename_noreplace(src, dst)
    except storage.NoAtomicRename:
        # Leave the private source to TemporaryDirectory. A failure to unlink
        # it after publishing plan.json must never roll back the assignments.
        try:
            dst.hardlink_to(src)
        except OSError as exc:
            if exc.errno not in storage._NO_LINK:
                raise
            storage._copy_new(src, dst)


def _rename_noreplace(src, dst):
    """Publish without overwriting another run's files, even without exclusive rename."""
    try:
        if src.is_dir():
            storage._replace(src, dst)
        else:
            _publish_json(src, dst)
    except FileExistsError as exc:
        raise DraftError(f'{dst.name} already exists. Choose a new or empty output folder.') from exc


def _publish(out, stage, plan):
    tasks = stage / 'tasks'
    tasks.mkdir()
    for task in plan['tasks']:
        (tasks / (task['id'] + '.md')).write_bytes(task['description'].encode('utf-8'))
    proposal = stage / 'plan.json'
    proposal.write_bytes(engine.plan_text(plan).encode('utf-8'))
    # Publish the self-contained JSON last. Never replace another run's files.
    _rename_noreplace(tasks, out / 'tasks')
    try:
        _rename_noreplace(proposal, out / 'plan.json')
    except BaseException:
        _rename_noreplace(out / 'tasks', tasks)
        raise


def draft(root, request, out, *, catalog=None):
    try:
        config = load_config(root.resolve(strict=True))
        out = _destination(config, out)
        locations = {(rid, branch): folder for rid, branch, folder in context.copies(config)}
        available = Catalog(config, locations, catalog)
        if request.absolute() in available.private_files:
            raise DraftError('Choose a request file separate from the tool settings.')
        text = context.read_request(request)
        extra = tools.project_context(config, locations, available, optional=True) if available.entries else {}
        inputs = context.inputs(config, text, locations, extra, available.private_files)
        plan = reviewer.propose(config, inputs, out)
        context.check_proposal(plan)
        sections = []
        if isinstance(plan, dict) and isinstance(plan.get('tasks'), list):
            for task in plan['tasks']:
                if isinstance(task, dict):
                    items = tools.take_suggestions(task, available, task.get('id', ''), requested=bool(extra))
                    sections.append((task, items))
        report = _analyze(config, plan, locations)
        for task, items in sections:
            tools.append_section(task, items)
        # Remove private review data first. Another run may have claimed the
        # output folder during review, or a link may now redirect it.
        out = _destination(config, out)
        try:
            with tempfile.TemporaryDirectory(dir=out) as tmp:
                _publish(out, Path(tmp), plan)
        except OSError as exc:
            raise DraftError('Cannot save the draft. Check free space and write access to the output folder.') from exc
    except DraftError as exc:
        print(f'Error  {exc}', file=sys.stderr)
        return 1
    except ConfigError:
        print('Error  Check project.json in the selected instance.', file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, OverflowError,
            subprocess.SubprocessError):
        print('Error  Cannot prepare the draft. Check the request, reviewer and output folder.', file=sys.stderr)
        return 1
    if inputs['truncated']:
        print('Warning  Some file names or excerpts were shortened. Check the proposed files.')
    known = {name for entry in inputs['repositories'] for name in entry['files']}
    sent = {name for entry in inputs['repositories'] for name in entry['excerpts']}
    omitted = [name for name in cited_files(text, known) if name not in sent]
    if omitted:
        print(f"Warning  No excerpt sent for {', '.join(omitted)}. Check the proposed changes to these files.")
    if any(folder is None for folder in locations.values()):
        print('Warning  A local project copy was unavailable. Check the proposed file names.')
    print(report)
    print(f'\nDraft saved in {out}. Nothing was applied. Review the draft, then use plan apply to install it.')
    return 0
