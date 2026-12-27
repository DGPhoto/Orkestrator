# Check a plan with Orkestrator Planner

Use `analyze` before applying a plan to see which tasks can start together and which files might keep them waiting. Run it from the engine folder with Python 3.10 or later.

```text
python3 -m orchestrator.planner analyze --instance DIR [--plan FILE] [--json OUT]
```

On Windows you can use `py -3` in place of `python3`. To try the included example, run

```text
python3 -m orchestrator.planner analyze --instance examples/generic
```

By default the command reads `DIR/plan.json`. To check a proposed replacement against the same project settings and save the report, run

```text
python3 -m orchestrator.planner analyze --instance my-instance --plan drafts/plan.json --json reports/analysis.json
```

Relative command line paths start in the current folder. A task's `description_file` is read inside the instance, even when the plan comes from another folder.

The command neither starts agents nor applies the plan. It uses local information only. Choose a JSON destination outside the instance and its repositories, separate from the plan. The command creates missing output folders and replaces an existing report. Without `--json` it only prints the report.

## Read the results

1. **Correct errors first.** A missing or unreadable plan, a dependency cycle or another plan error returns exit code 1. The analysis stops before estimating starts. A readable `project.json` lets the engine check the repositories, branches, roles and validation steps. Without usable settings, the report lists the missing checks.
2. **Check the first start.** The estimate assumes an empty queue, available services and all required approvals. It considers approved tasks with no dependencies in priority order, then by ID. Each must be compatible with every task already chosen. The theoretical count uses this order. The second count caps it at the smaller of `workers.development` and the author's `max_sessions`. Unknown limits appear as `null` in JSON. The running service makes the final decision using the current state.
3. **Review conflicts.** Each pair has a reason. The engine considers overlapping allowed paths and shared resources in the same repository. It excludes tasks already ordered by direct or indirect dependencies and tasks without approved status. Pattern overlap is conservative. Narrow the paths when possible. Add a dependency if the order matters.
4. **Review each task.** Compare its allowed paths with the files named in its description. An outside file may be a reference that the task only reads. Check whether it really needs permission to change that file.

For example, consider four approved tasks in the same repository with equal priority and two available slots.

| Task | Allowed paths | Depends on |
| --- | --- | --- |
| A | `src/*` | — |
| B | `src/b` | — |
| C | `src/c` | — |
| D | `doc/d` | A |

A starts first. Its scope overlaps both B and C, so only A starts. D waits for A. If A only changes `src/a`, narrowing its scope to that file lets A, B and C start in theory. With two slots, A and B start.

## Counts and thresholds

- **Allowed files** include literal paths for planned files and matching names in the local integration branch. If that listing is unavailable, the Planner can use the names in a local project copy, which may include untracked files. Repository restrictions still apply. A pattern without an inventory has an unknown count.
- **Cited files** are distinct relative paths, file names with extensions and known root file names found in the combined description. Use forward slashes and quote paths with spaces. This is a text estimate. It can miss unusual names or count examples. A missing description file triggers a warning. Visible names still appear, but incomplete descriptions are excluded from the scope comparison against citations. No names found means unknown.
- **Changed files** count distinct paths across commits for each other identified task on the integration branch in the same repository. The Planner matches commit prefixes and task IDs from the plan and saved revisions in `state/plan/revisions/`. A unique custom prefix can identify a task on its own. Shared prefixes require a task ID. Merges and commits without a known parent are excluded. The report shows the sample and median when available. It omits the comparison when no usable history exists.

A wide scope warning appears at **3 times** the cited count or the historical median. A large task warning appears **above 10** cited files by default. When history is available the default rises to twice the median if that is higher. Set fixed thresholds for a run with

```text
python3 -m orchestrator.planner analyze --instance my-instance --max-cited 10 --scope-ratio 4
```

Here, 10 cited files are within the limit and 11 trigger a warning. The effective thresholds appear with each task.

## Use the JSON report

The JSON contains `errors`, general `warnings`, `conflicts`, `first_start` and `tasks`. Each task includes its own warnings, counts, direct dependencies and all predecessors. Conflicts include both a short explanation and the engine's detailed reasons. The same inputs, local files and history produce the same JSON bytes.

Warnings, including conflicts, return exit code 0 for a valid plan. If the requested output cannot be saved, the command warns on standard error and keeps the plan's exit code. Check that the output was saved before using it. An earlier report may still exist.
