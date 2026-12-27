"""Command line for analyzing, mapping, drafting and splitting plans."""
import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

from ..core.config import ConfigError, load_config
from ..core.projects import inside, same_path
from .analysis import analyze, load_plan, render
from .context import is_link
from .draft import draft
from .evidence import local_folders
from .plan_map import render_map
from .split import split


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


def _save(target, text, root, source, config, *, mapping=False):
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
    target.parent.mkdir(parents=True, exist_ok=True)
    # Replacing a fresh file also protects inputs with a hard link at the destination.
    tmp = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
    try:
        with tmp:
            tmp.write(text.encode('utf-8'))
        os.replace(tmp.name, target)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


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
    for command in (check, chart, propose, divide):
        command.add_argument('--instance', type=Path, metavar='DIR', required=True,
                             help='Folder containing the project settings.')
    for command in (check, chart, divide):
        command.add_argument('--plan', type=Path, metavar='FILE',
                             help='Plan to check. Defaults to state/plan/current.json, then plan.json in the instance.')
        command.add_argument('--all', action='store_true', help='Include completed tasks in the simulation.')
    divide.add_argument('--assist', action='store_true',
                        help='Ask the read-only reviewer for a split if no separate goals are found.')
    divide.add_argument('--task', metavar='ID', help='Check only this task, regardless of size or conflicts.')
    divide.add_argument('--out', type=Path, metavar='DIR', required=True,
                        help='New or empty folder outside the instance and repositories.')
    args = parser.parse_args(argv)
    if args.command == 'draft':
        return draft(args.instance, args.request, args.out)
    if args.command == 'split':
        return split(args.instance, args.task, args.out, source=args.plan, include_completed=args.all,
                     assist=args.assist)
    root = args.instance.resolve()
    try:
        config = load_config(root)
    except (OSError, ConfigError):
        config = None
    source, plan = load_plan(root, args.plan)
    mapping = args.command == 'map'
    if plan is None:
        report = {'errors': [f'Cannot read {source}. Choose a valid JSON plan.'], 'warnings': [],
                  'tasks': [], 'conflicts': [], 'first_start': None}
    else:
        options = dict(with_details=True) if mapping else dict(max_cited=args.max_cited, scope_ratio=args.scope_ratio)
        report = analyze(plan, root, config, remaining_only=not args.all, **options)
    report['plan_file'] = str(source)
    report['include_completed'] = args.all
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
