# Prepare and check a plan with Orkestrator Planner

Run the Planner from the engine folder with Python 3.10 or later. On Windows you can use `py -3` in place of `python3`.

## Draft a plan from a request

Use `draft` to ask the project's reviewer to divide the work into small tasks. This sends data to the configured AI provider and can use your quota. Use `analyze` below for a local check without an agent.

```text
python3 -m orchestrator.planner draft --instance DIR --request FILE --out DIR
```

Write a UTF-8 request of up to 32 KiB. Describe the outcomes, name the files the reviewer should see and explain any required order. Use paths relative to the repository with forward slashes. Quote names containing spaces. For example, save this as `request.txt`.

```text
In docs/setup.md, add a first-run example and show the expected result.
In docs/export.md, explain how to export a report and verify its contents.
The two guides can be updated independently. Keep each example in its own guide.
```

Choose a new or empty output folder outside the instance, repositories and exported project folder. Use direct paths without `..` or symbolic links for both the request file and the output folder. Use a regular request file with no hard links. Avoid adding files to the output folder during review. The Planner checks it again before saving.

```text
python3 -m orchestrator.planner draft --instance my-instance --request request.txt --out drafts/guides
```

The Planner displays the reviewer's time limit before starting the review. It checks the proposed plan against `project.json` and prints the same analysis as `analyze`. Look for two tasks with separate paths and no unnecessary dependencies. A conflict is a warning. A failed review, ambiguous reply, invalid plan or unsafe path returns exit code 1 without publishing a draft. The output folder may remain empty.

The Planner saves the assignments first and `plan.json` last. On drives that cannot rename files without overwriting an existing file, it uses a hard link or creates a new file exclusively for the copy. If another program creates `plan.json` first, the Planner keeps that file and withdraws its own assignments. Wait for the success message before opening the draft. If saving fails, check free space and write access before retrying. Each retry starts a new review.

On success, review `drafts/guides/plan.json` and the assignments in `drafts/guides/tasks/<id>.md`. Each Markdown file is an exact copy of the task's `description`. Only the JSON goes to the service. Edit the JSON to change the plan. Editing the copies alone has no effect.

**Nothing is applied automatically.** The draft is a complete proposed plan. If the project already has a plan, reconcile the tasks and keep completed work before applying it. Check the dependencies, allowed paths and acceptance criteria. Run the analysis again after edits. When ready, apply the reviewed plan yourself.

```text
python3 -m orchestrator.planner analyze --instance my-instance --plan drafts/guides/plan.json
python3 -m orchestrator --instance my-instance plan apply drafts/guides/plan.json --reason "Update the two guides"
```

### Reviewer settings and data shared

The reviewer selected by `roles.reviewer` must have an explicit `commands.review` in `project.json` and use standard input. Use the program name without a path. The Planner refuses a missing review command, a generic command adapter, wrappers and unrecognized options. These are examples of supported review command lists.

| Adapter | `commands.review` |
| --- | --- |
| `codex` | `["codex", "exec", "--sandbox", "read-only", "-"]` |
| `claude-code` | `["claude", "-p", "--output-format", "json", "--tools", "Read,Glob,Grep"]` |

The Planner also accepts the project wizard's review commands. It runs Codex in a read-only session outside the project and disables Claude's tools for the draft. It keeps the working folder, prompt and adapter logs in temporary storage under the output folder. Use a trusted installation of the reviewer. Checking the command cannot isolate everything the provider program can read or record under your user account.

The reviewer receives the request, repository names, allowed integration branches, a file list and up to 8 KiB of UTF-8 text per cited file. The combined input data is limited to 128 KiB. The Planner prefers the local integration copy, then a local repository or exported project folder. These copies may contain uncommitted changes. Without a local copy it can only supply the request and repository and branch names.

The Planner skips hidden files, links, ignored files, files outside the repository rules and common credential names. File names cannot identify every secret. Only cite files safe to share and keep sensitive data out of the request.

Check the warnings for shortened input and paths detected in the request for which no excerpt was sent. For example, the Planner omits excerpts from binary files and text it cannot decode as UTF-8. A file name can still appear in the request or the file list. The draft must use individual file paths, include acceptance criteria and keep the project's approval and validation settings. Check that the proposed work covers your request.

## Analyze an existing plan

Use `analyze` before applying a plan to see which tasks can start together and which files might keep them waiting.

```text
python3 -m orchestrator.planner analyze --instance DIR [--plan FILE] [--json OUT]
```

To try the included example, run

```text
python3 -m orchestrator.planner analyze --instance examples/generic
```

The included example supports analysis. To use `draft` with a copy of this example, first add `commands.review` to its Claude reviewer using the table above.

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
