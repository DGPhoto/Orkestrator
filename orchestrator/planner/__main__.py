"""Command line for analyzing plans, drafting tasks and checking splits."""
import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

from ..core.config import ConfigError, load_config
from ..core.util import read_json
from .analysis import analyze, render
from .draft import draft
from .evidence import local_folders
from .split import split


def _positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError('Use a positive whole number.')
    return number


def _save(target, report, root, source, config):
    if target.is_symlink():
        raise ValueError
    target = target.resolve()
    protected = [root]
    for folders in local_folders(config).values():
        protected.extend(folder.resolve() for folder in folders)
    if target == source.resolve() or any(target.is_relative_to(folder) for folder in protected):
        raise ValueError
    target.parent.mkdir(parents=True, exist_ok=True)
    # Replacing a fresh file also protects inputs with a hard link at the destination.
    tmp = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
    try:
        with tmp:
            tmp.write((json.dumps(report, indent=2, sort_keys=True) + '\n').encode('utf-8'))
        os.replace(tmp.name, target)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python3 -m orchestrator.planner')
    commands = parser.add_subparsers(dest='command', required=True)
    check = commands.add_parser('analyze', help='Check a plan and estimate which tasks can start together.')
    check.add_argument('--instance', type=Path, metavar='DIR', required=True,
                       help='Folder containing the project settings.')
    check.add_argument('--plan', type=Path, metavar='FILE',
                       help='Plan to check. Defaults to state/plan/current.json, then plan.json in the instance.')
    check.add_argument('--all', action='store_true', help='Include completed tasks and ignore saved task states.')
    check.add_argument('--json', type=Path, metavar='OUT', help='Write a JSON report outside the instance and repositories.')
    check.add_argument('--max-cited', type=_positive, help='Warn above this many distinct cited files.')
    check.add_argument('--scope-ratio', type=_positive, default=3, help='Warn at this scope multiple (default 3).')
    propose = commands.add_parser('draft', help='Ask the read-only reviewer for a plan and check it.')
    propose.add_argument('--instance', type=Path, metavar='DIR', required=True,
                         help='Folder containing the project settings.')
    propose.add_argument('--request', type=Path, metavar='FILE', required=True,
                         help='UTF-8 text describing the goals and relevant files.')
    propose.add_argument('--out', type=Path, metavar='DIR', required=True,
                         help='New or empty folder outside the instance and repositories.')
    divide = commands.add_parser('split', help='Check a task split on a copy of the plan.')
    divide.add_argument('--instance', type=Path, metavar='DIR', required=True,
                        help='Folder containing plan.json and project.json.')
    divide.add_argument('--task', metavar='ID', help='Check only this task, regardless of size or conflicts.')
    divide.add_argument('--out', type=Path, metavar='DIR', required=True,
                        help='New or empty folder outside the instance and repositories.')
    args = parser.parse_args(argv)
    if args.command == 'draft':
        return draft(args.instance, args.request, args.out)
    if args.command == 'split':
        return split(args.instance, args.task, args.out)
    root = args.instance.resolve()
    source = args.plan or root / 'state' / 'plan' / 'current.json'
    try:
        config = load_config(root)
    except (OSError, ConfigError):
        config = None
    try:
        if args.plan is None:
            try:
                source.lstat()
            except FileNotFoundError:
                source = root / 'plan.json'
            if not source.resolve().is_relative_to(root) or not source.is_file():
                raise ValueError
        plan = read_json(source)
    except (OSError, ValueError, RuntimeError):
        report = {'errors': [f'Cannot read {source}. Choose a valid JSON plan.'], 'warnings': [],
                  'tasks': [], 'conflicts': [], 'first_start': None}
    else:
        report = analyze(plan, root, config, remaining_only=not args.all,
                         max_cited=args.max_cited, scope_ratio=args.scope_ratio)
    report['plan_file'] = str(source)
    report['include_completed'] = args.all
    print(render(report))
    if args.json:
        try:
            _save(args.json, report, root, source, config)
        except (OSError, ValueError, RuntimeError):
            print('Warning  JSON was not saved. Choose a writable file outside the instance, plan and repositories.',
                  file=sys.stderr)
    return int(bool(report['errors']))


if __name__ == '__main__':
    sys.exit(main())
