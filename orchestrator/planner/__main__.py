"""Command line for analyzing, mapping, drafting and splitting plans."""
import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from ..core.config import ConfigError, load_config
from ..core.projects import inside, same_path
from .analysis import analyze, load_plan, render
from .catalog import Catalog
from .context import copies, direct_path, is_link, settings_file
from .draft import draft
from .evidence import local_folders
from .plan_map import render_map
from .reviewer import DraftError
from .split import split
from .tools import recommend


def _positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError('Use a positive whole number.')
    return number


def _in_repository(target):
    for folder in target.parents:
        metadata = folder / '.git'
        if metadata.is_file() or (metadata / 'HEAD').is_file():
            return True
        if (folder / 'HEAD').is_file() and (folder / 'objects').is_dir():
            return True
    return False


def _target(target, root, source, config, mapping):
    if is_link(target):
        raise ValueError
    target = target.resolve()
    protected = [root]
    for folders in local_folders(config).values():
        protected.extend(folder.resolve() for folder in folders)
    if same_path(target, source.resolve()) or any(inside(target, folder) for folder in protected):
        raise ValueError
    if mapping and _in_repository(target):
        raise ValueError
    return target


def _save(target, text, root, source, config, *, mapping=False):
    target = _target(target, root, source, config, mapping)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Replacing a fresh file also protects inputs with a hard link at the destination.
    tmp = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
    try:
        with tmp:
            tmp.write(text.encode('utf-8'))
        os.replace(tmp.name, target)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _suggest_tools(args, config, plan, source, report):
    rows = report['tasks']
    standalone = args.command == 'tools'
    if not config:
        raise DraftError('Check project.json and the reviewer settings.')
    target = args.json if args.command == 'analyze' else args.out
    if target:
        if not direct_path(target):
            raise DraftError('Choose a direct output path separate from the catalog.')
        target = _target(target, config.root, source, config, True)
    if standalone and args.task is not None:
        rows = [r for r in rows if r['id'] == args.task]
        if not rows:
            raise DraftError('Choose a task ID included in the analysis.')
    locations = {(r, b): p for r, b, p in copies(config)}
    catalog = Catalog(config, locations, args.catalog)
    if target and (settings_file(target) or catalog.protected(target)):
        raise DraftError('Choose an output path outside the tool settings and catalog.')
    recommend(config, plan, rows, target.parent if target else None, catalog, locations)
    if target and (not direct_path(target) or catalog.protected(target)):
        raise DraftError('The output path changed during the review. Choose a direct path and try again.')
    report['catalog'] = catalog.summary()
    if standalone:
        result = {'plan_file': str(source), 'catalog': report['catalog'], 'tasks': [
            {k: row[k] for k in ('id', 'tools_to_consider', 'warnings')} for row in rows]}
        _save(target, json.dumps(result, indent=2) + '\n', config.root, source, config, mapping=True)
        for row in rows:
            for warning in row['warnings']:
                print(f"Warning  {row['id']}  {warning}")
        print(f'Tool suggestions saved to {target}')


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python3 -m orchestrator.planner')
    commands = parser.add_subparsers(dest='command', required=True)
    check = commands.add_parser('analyze', help='Check a plan and estimate which tasks can start together.')
    chart = commands.add_parser('map', help='Save an interactive plan map to open offline.')
    chart.add_argument('--out', type=Path, metavar='FILE.html', required=True,
                       help='Write the map outside the instance and repositories.')
    check.add_argument('--json', type=Path, metavar='OUT', help='Write a JSON report outside the instance and repositories.')
    check.add_argument('--max-cited', type=_positive, help='Warn above this many distinct cited files.')
    check.add_argument('--scope-ratio', type=_positive, default=3, help='Warn at this scope multiple (default 3).')
    propose = commands.add_parser('draft', help='Ask the read-only reviewer for a plan and check it.')
    propose.add_argument('--request', type=Path, metavar='FILE', required=True,
                         help='UTF-8 text describing the goals and relevant files.')
    propose.add_argument('--out', type=Path, metavar='DIR', required=True,
                         help='New or empty folder outside the instance and repositories.')
    divide = commands.add_parser('split', help='Check a task split on a copy of the plan.')
    suggest = commands.add_parser('tools', help='Ask the read-only reviewer for tools to consider for each task.')
    suggest.add_argument('--out', type=Path, metavar='FILE.json', required=True, help='Save the suggestions as JSON.')
    suggest.add_argument('--task', metavar='ID', help='Request suggestions only for this task.')
    for command in (check, chart):
        command.add_argument('--tools', action='store_true', help='Ask the reviewer for relevant skills and MCP servers.')
    for command in (check, chart, propose, divide, suggest):
        command.add_argument('--catalog', type=Path, metavar='FILE', help='Add tools from a JSON catalog.')
        command.add_argument('--instance', type=Path, metavar='DIR', required=True,
                             help='Folder containing the project settings.')
    for command in (check, chart, divide, suggest):
        command.add_argument('--plan', type=Path, metavar='FILE',
                             help='Plan to check. Defaults to state/plan/current.json, then plan.json in the instance.')
        command.add_argument('--all', action='store_true', help='Include completed tasks in the simulation.')
    divide.add_argument('--assist', action='store_true',
                        help='Ask the reviewer for relevant tools and help splitting tasks when needed.')
    divide.add_argument('--task', metavar='ID', help='Check only this task, regardless of size or conflicts.')
    divide.add_argument('--out', type=Path, metavar='DIR', required=True,
                        help='New or empty folder outside the instance and repositories.')
    args = parser.parse_args(argv)
    if args.catalog and ((args.command in ('analyze', 'map') and not args.tools)
                         or (args.command == 'split' and not args.assist)):
        print('Error  Use --catalog with --tools for analysis or maps, or with --assist for splits.', file=sys.stderr)
        return 1
    if args.command == 'draft':
        return draft(args.instance, args.request, args.out, catalog=args.catalog)
    if args.command == 'split':
        return split(args.instance, args.task, args.out, source=args.plan, include_completed=args.all,
                     assist=args.assist, catalog=args.catalog)
    root = args.instance.resolve()
    try:
        config = load_config(root)
    except (OSError, ConfigError):
        config = None
    source, plan = load_plan(root, args.plan)
    mapping = args.command == 'map'
    standalone = args.command == 'tools'
    with_tools = standalone or args.tools
    if plan is None:
        report = {'errors': [f'Cannot read {source}. Choose a valid JSON plan.'], 'warnings': [],
                  'tasks': [], 'conflicts': [], 'first_start': None}
    else:
        options = dict(with_details=mapping)
        if args.command == 'analyze':
            options.update(max_cited=args.max_cited, scope_ratio=args.scope_ratio)
        report = analyze(plan, root, config, remaining_only=not args.all, **options)
    report['plan_file'] = str(source)
    report['include_completed'] = args.all
    if with_tools:
        if report['errors']:
            print(render(report))
            return 1
        try:
            _suggest_tools(args, config, plan, source, report)
            if standalone:
                return 0
        except DraftError as exc:
            print(f'Error  {exc}', file=sys.stderr)
            return 1
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, OverflowError,
                subprocess.SubprocessError):
            print('Error  Cannot prepare tool suggestions. Check the assignments, reviewer and output path.',
                  file=sys.stderr)
            return 1
    if mapping and not report['errors']:
        try:
            _save(args.out, render_map(plan, report), root, source, config, mapping=True)
        except (OSError, ValueError, RuntimeError):
            print('Error  Map was not saved. Choose a writable file outside the instance, plan and repositories.',
                  file=sys.stderr)
            return 1
        print(f'Plan map saved to {args.out}')
        return 0
    print(render(report))
    if mapping:
        return 1
    if args.json:
        try:
            _save(args.json, json.dumps(report, indent=2, sort_keys=True) + '\n', root, source, config)
        except (OSError, ValueError, RuntimeError):
            print('Warning  JSON was not saved. Choose a writable file outside the instance, plan and repositories.',
                  file=sys.stderr)
    return int(bool(report['errors']))


if __name__ == '__main__':
    sys.exit(main())
