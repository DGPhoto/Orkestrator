# Prepare and check a plan with Orkestrator Planner

Run the Planner from the engine folder with Python 3.10 or later. On Windows you can use `py -3` in place of `python3`.

## Draft a plan from a request

Use `draft` to ask the project's reviewer to divide the work into small tasks. This sends data to the configured AI provider and can use your quota. Use `analyze` below for a local check without an agent.

```text
python3 -m orchestrator.planner draft --instance DIR --request FILE [--catalog FILE] --out DIR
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

The Planner also accepts the project wizard's review commands. It runs Codex in a read-only session outside the project and disables Claude's tools for the draft. It keeps the working folder, prompt and adapter logs in temporary storage under the output folder. For `analyze --tools` without `--json` it uses the system temporary folder. Use a trusted installation of the reviewer. Checking the command cannot isolate everything the provider program can read or record under your user account.

The reviewer receives the request, repository names, allowed integration branches, a file list and up to 8 KiB of UTF-8 text per cited file. The Planner includes the README even when the tool catalog is empty. When available, tool names, types and descriptions are shared as explained under [Tools to consider](#tools-to-consider). The combined input data is limited to 128 KiB.

For `draft`, `tools` and `split --assist`, the Planner first looks for the instance's integration copy. It can read the README and cited files directly from the saved integration branch even when the files are absent from the working folder. It can also use an existing local repository or exported project folder. A regular folder can contain uncommitted changes. The Planner never downloads files or switches branches. If no local copy is available, a warning names the repository and branch that lack project context. The reviewer can still use the text you supplied.

The Planner skips hidden files, links, ignored files, files outside the repository rules and common credential names. When reading directly from a branch, it checks that branch's ignore rules and skips files larger than 8 MiB before loading their contents. File names cannot identify every secret. Only cite files safe to share and keep sensitive data out of the request.

Check the warnings for shortened input and paths detected in the request for which no excerpt was sent. For example, the Planner omits excerpts from binary files and text it cannot decode as UTF-8. A file name can still appear in the request or the file list. The draft must use individual file paths, include acceptance criteria and keep the project's approval and validation settings. Check that the proposed work covers your request.

## Analyze an existing plan

Use `analyze` before applying a plan to see which tasks can start together and which files might keep them waiting.

```text
python3 -m orchestrator.planner analyze --instance DIR [--plan FILE] [--all] [--tools] [--catalog FILE] [--json OUT]
```

To try the included example, run

```text
python3 -m orchestrator.planner analyze --instance examples/generic
```

The included example supports analysis. To use `draft` with a copy of this example, first add `commands.review` to its Claude reviewer using the table above.

By default the command reads the installed plan in `DIR/state/plan/current.json`. It falls back to `DIR/plan.json` only if the installed file is absent. An unreadable or invalid installed plan produces an error. Check the file name at the top of the report.

The Planner checks the whole plan for errors, then reads `DIR/state/tasks/<ID>.json` for each task. A task is complete if its status is `DONE` or it has a saved integration identifier (`integrated_sha`). Completed tasks count as satisfied prerequisites. The report excludes them from starts, conflicts and task warnings. A missing state file leaves the task in the analysis. If the file cannot be read or belongs to a different task, the report also warns you.

Use `--all` to ignore saved task states and simulate the whole plan from the beginning.

```text
python3 -m orchestrator.planner analyze --instance my-instance --all
```

Use `--plan` to choose another file. Saved task states still apply by task ID. Add `--all` if you want to check a proposal independently of past work. To save the report, run

```text
python3 -m orchestrator.planner analyze --instance my-instance --plan drafts/plan.json --json reports/analysis.json
```

Relative command line paths start in the current folder. A task's `description_file` is read inside the instance, even when the plan comes from another folder.

The default check uses only local information. Add `--tools` to ask the reviewer for suggestions. Neither mode applies the plan. Choose a JSON destination outside the instance and its repositories, separate from the plan. The command creates missing output folders and replaces an existing report. Without `--json` it only prints the report.

## Open a plan map offline

Use `map` to see which tasks depend on each other and read their full instructions.

```text
python3 -m orchestrator.planner map --instance DIR [--plan FILE] [--all] [--tools] [--catalog FILE] --out FILE.html
```

For example, from the engine folder, save the included example in a separate folder beside the engine.

```text
python3 -m orchestrator.planner map --instance examples/generic --out ../reports/plan.html
```

Open `plan.html` in a current browser. The file works offline and contains the task descriptions, so share it only with people who may read the plan. Run the command again to refresh it. Choose an output file outside the instance, repositories and exported project folder, separate from the source plan. The command creates missing folders and replaces the file in one step. If the plan is invalid or saving fails, the command returns 1 and leaves any previous map in place.

- Follow each arrow from a prerequisite to the task waiting for it. Scroll sideways to see later levels. Hover over a dashed line or tap it to see why two tasks conflict.
- Select a task to read its description, objective, acceptance criteria, allowed paths, dependencies, conflicts and warnings. The map shows the full text of `description_file` inside the instance when readable and uses `description` otherwise. Use Tab and Enter to open details and Esc to close them.
- Search by ID or title. Press Enter to move between matches.
- **First start** marks the group selected by `analyze` with available slots. Without usable settings it shows the estimate without slot limits. The estimate can include work already in progress or on hold.

The map uses the same plan selection, saved states and analysis as `analyze`. By default completed tasks appear dimmed and count as satisfied prerequisites. Add `--all` to show them at full strength and repeat the analysis from the beginning. The task labels and remaining and completed counts still show saved progress. Use `--plan FILE` to inspect another plan.

## Tools to consider

Ask the reviewer which skills and MCP servers could help the author with each assignment. A server can provide access to other services or data. The author decides what to use. The Planner leaves `project.json` unchanged. It never runs or installs suggestions.

```text
python3 -m orchestrator.planner tools --instance DIR [--plan FILE] [--task ID] [--all] [--catalog FILE] --out FILE.json
python3 -m orchestrator.planner analyze --instance DIR --tools --json FILE.json
python3 -m orchestrator.planner map --instance DIR --tools --out FILE.html
```

The same plan selection and completion rules apply to all three commands. With `tools --task ID` only the chosen assignment goes to the reviewer. To include a completed task, add `--all`. Choose a direct output path outside the instance, repositories and tool settings. Keep the report separate from the plan and the catalog.

- **Tools** saves a JSON report. Each entry in `tasks` contains `id`, `tools_to_consider` and `warnings`. Each suggestion has a `name`, `type`, `installed`, `source` and one-line `reason`.
- **Analyze** with `--tools` shows the suggestions in the text and adds `tools_to_consider` to each task in the JSON report.
- **Map** with `--tools` shows the names, types, installation status, reasons and warnings in the task panels. You can still open the saved map offline.
- `draft` and `split --assist` include a **Tools to consider** section in the proposed instructions when the catalog has entries. If the Planner finds a split locally, `--assist` can still request suggestions for the new assignments. Use plain `split` to keep the whole check local.

The reviewer considers the project domain, development and other needs together. For example, an analysis in Python might benefit from both scientific and programming skills. The Planner checks each name and type against the catalog and keeps up to eight distinct choices per task. It warns about unrecognized suggestions, missing tools named in assignments, uninstalled suggestions and MCP servers disabled for the author. When preparing a draft or split, it checks the file instructions before adding the suggestions.

To flag missing tools, name them explicitly in the assignment. Use `skill: writing` or `MCP: reference`, or put the name in quotes or backticks after the label, as in `skill "writing"`. The Planner also recognizes `$writing` and the server name in `mcp__reference__search`. It ignores ordinary phrases like “create a skill for reports” and uppercase variables like `$HOME`.

### What the reviewer receives

These requests use the [reviewer settings](#reviewer-settings-and-data-shared) and can use your provider quota. For tool suggestions the Planner shares the start of each available README (up to 8 KiB under the same file rules as draft), plan heading fields such as title, description and priorities, the selected assignments, excerpts of files they cite (up to 8 KiB each under the same rules) and the catalog names, types and descriptions. Keep these texts safe to share. Tool instructions, server commands, environment settings, headers and connection addresses are excluded. The Planner omits server descriptions that look like connection details.

If the Planner recognizes MCP server settings in a README excerpt or plan heading field, it omits that excerpt or field and warns you. This includes JSON and TOML examples. Keep a general project description in a separate heading field if the README contains configuration examples. Tool descriptions containing server settings are omitted. The map also hides fields containing these settings in completed tasks.

Remove server settings from assignments before requesting a review. A split copies the entire plan, so the Planner checks the source plan for server settings before displaying the assignments. It also checks proposed drafts and splits before saving them. If a check fails, keep the settings in their configuration file and refer to the server by name in your plan.

An assignment including its description file must fit in 32 KiB. The Planner may send multiple groups of assignments to keep each input within 128 KiB. It reserves up to 64 KiB for the README excerpts, plan heading and catalog together. It shortens tool descriptions first, keeping all names. If these still do not fit, `draft` and `split --assist` warn you and continue without suggestions. For `tools`, `analyze --tools` and `map --tools`, reduce the catalog or heading and retry. A failed review, timeout or invalid reply stops publication and leaves any previous report in place.

Check **Catalog** before interpreting an empty suggestion list. It shows the number of distinct tools and the folders or settings that supplied them. `~` stands for your home folder. With zero or one tool the Planner warns that the catalog is almost empty. Check the folders below or add a manual catalog. An empty list can reflect limited choices or missing project context. The JSON from `tools` and `analyze --tools` includes `catalog.count`, `catalog.folders` and `catalog.warnings`.

### Where tools come from

- The Planner reads `name` and `description` from the opening section between `---` lines in `.claude/skills/*/SKILL.md` in the project and home folders, installed Claude plugin skills in `~/.claude/plugins/` and user skills in `~/.codex/skills/`. It skips trailing comments on single-line values. It also lists Markdown agents and commands from `.claude/agents` and `.claude/commands` as skills. If a name is missing, it uses the skill folder or Markdown file name.
- It looks for MCP servers in the repository's `.mcp.json`, files passed via `--mcp-config` in agent commands, `~/.claude.json` (including matching projects), `~/.claude/settings.json`, `~/.claude/.mcp.json`, `~/.claude/mcp.json` and `~/.codex/config.toml`. Relative agent file names are checked in the instance and then the local project copy. On Python 3.10 use simple `[mcp_servers.name]` tables with a quoted description.
- The Planner skips symbolic links and linked folders. If a skill is linked, add its name and description with `--catalog`. For Claude project settings, the Planner checks both the integration copy and the original local project path.
- **Installed** means found locally or declared installed in a manual catalog. The Planner makes no connection tests. It checks the author's `commands.code` or default command for restrictions such as `--strict-mcp-config` and an empty server list. For Claude and Codex authors it also warns when a server is configured only for another provider or agent. A configured server may still require access.

Use `--catalog FILE` with `tools`, `analyze --tools`, `map --tools`, `draft` or `split --assist` to add choices. Supply a UTF-8 JSON list. Use `skill` or `mcp` as the type. Give a short source so the author knows where to look. Installation defaults to false. An existing local entry with the same type and name takes precedence.

```json
[
  {
    "name": "style-guide",
    "type": "skill",
    "description": "Check the terminology in a manual.",
    "installed": false,
    "source": "Team writing guide"
  }
]
```

## Read the results

The opening summary shows how many tasks remain, how many completed tasks were excluded, how many can start together, the number of conflicting pairs and the most frequent warnings. With `--all` the task count covers the entire plan.

1. **Correct errors first.** A missing or unreadable plan, a dependency cycle or another plan error returns exit code 1. The analysis stops before estimating starts. A readable `project.json` lets the engine check the repositories, branches, roles and validation steps. Without usable settings, the report lists the missing checks.
2. **Check the first start.** The estimate assumes free slots, available services and all required approvals. It gives priority to work in progress, then considers other approved tasks with no outstanding dependencies in priority order, breaking ties by ID. Each must be compatible with every task already chosen. The theoretical count uses this order. The second count caps it at the smaller of `workers.development` and the author's `max_sessions`. Unknown limits appear as `null` in JSON. Tasks still in progress remain in the estimate. The running service makes the final decision using the current state.
3. **Check the whole schedule.** Each task holds a slot for its estimated duration. The Planner assumes the full duration for work already in progress. Whenever one or more tasks finish, the Planner fills the free slots in the same order as for the first start. It checks dependencies and conflicts with tasks still running. Without usable settings there is no slot limit. The estimate excludes unapproved tasks and warns about work waiting for them.
   - **Estimated time** measures the hours until the last task finishes. **Total work** adds up all task hours, including overlapping work.
   - **Critical path** traces the tasks that determine the finish time. Starting at the last finish, the Planner follows the task that released each constraint. For simultaneous finishes it prefers a direct dependency, then a conflict, then a task that freed a slot. The hours on this path equal the estimated time for the schedule.
   - **Weighted average parallelism** divides total work by estimated time. For example, two tasks running together for one hour followed by one task running alone for three hours give (2 + 3) / 4 = 1.25. **Maximum parallelism** counts the most tasks running at once. Both are zero when no work can run.
   - **Steps** counts groups of simultaneous starts. The report still shows starts per group for comparison with older reports. These counts do not determine the split decision.
4. **Review conflicts.** Each pair has a reason and shows the overlapping paths for each task. The engine considers overlapping allowed paths and shared resources in the same repository. It excludes tasks already ordered by direct or indirect dependencies and tasks without approved status. Pattern overlap is conservative. Narrow the paths when possible. Add a dependency if the order matters.
5. **Review each task.** Compare its allowed paths with the files named in its description. An outside file may be a reference that the task only reads. Check whether it really needs permission to change that file.

For example, consider four approved tasks in the same repository with equal priority and two available slots.

| Task | Allowed paths | Depends on |
| --- | --- | --- |
| A | `src/*` | — |
| B | `src/b` | — |
| C | `src/c` | — |
| D | `doc/d` | A |

A starts first. Its scope overlaps both B and C, so only A starts. D waits for A. If A only changes `src/a`, narrowing its scope to that file lets A, B and C start in theory. With two slots, A and B start.

## How time estimates work

Times are estimates. Approval delays, service availability, and the actual difficulty of the work can change the outcome. The map shows the same critical path, hours and timing source as the analysis. Both the analysis report and the map cards show each task's weight in points and estimated duration in hours.

### Set or check the weight

Add an optional field such as `"estimate": 3.5` to a task in the plan. Use a positive number of development points, excluding checks, review and integration. The Planner uses that number in place of its calculation. The engine ignores the field when scheduling work. Invalid values produce a warning and the Planner calculates the weight.

Without an explicit estimate, add these contributions from the task description, including any readable description file.

| Input | Points |
| --- | --- |
| Each distinct cited file | 0.5 plus its size in bytes divided by 16,384, with at most 2 extra points for size |
| Each distinct literal allowed path | 0.25 |
| Each distinct allowed path containing `*`, `?` or `[` | 1 |
| Each acceptance criterion | 0.25 |
| Each started block of 500 description characters | 0.25 |

A file mentioned in the description and listed in the allowed paths contributes to both rows. File sizes come from the local integration branch or the local folder inventory. Only metadata is needed. A new file or a file with unknown size receives the base points.

### Convert points to hours

Estimated hours = weight × development hours per point + fixed hours per task. The defaults are 1 hour per point and 0.5 hours per task (0.15 for checks, 0.25 for review and 0.10 for integration).

The Planner looks for completed tasks in `state/events.jsonl`, then in the service log `logs/events.jsonl` if the first source has no usable samples. Each source includes its `archive/events-*.jsonl` files in name order before the current file. The report names the source and counts the completed tasks and those with changed line counts.

- For each task with an `integrated` event and measured development time, the Planner adds up the recorded work intervals for each phase. It pairs `step_start` with the corresponding end event, such as `develop_done`, `validation_ok`, `gate` or `integrated`. It ignores gaps between jobs, unfinished intervals, damaged records and intervals interrupted by a restart.
- The fixed cost adds the separate median durations for checks, review and integration. A missing phase uses its own default.
- One point represents 100 changed lines for calibration. The Planner takes the median of each measured task's development hours × 100 / changed lines. For example, a task that took one hour and added 150 lines and removed 50 contributes 0.5 hours per point.

The report separates line counts from events and from local Git history. In JSON, `calibration.line_sample_size` is the number of tasks with a positive count. The two counts in `calibration.line_sources` (`events` and `git`) add up to that total.

1. A positive `data.changed_lines` in the task's events takes priority.
2. Otherwise the Planner looks for the final commit recorded in the `integrated` event (`data.sha`) or in the service log, including archived logs. It counts lines added and removed between the integration branch just before the task and that final commit. This includes all rounds of corrections and excludes work already integrated by other tasks. Binary files contribute no lines.
   - The Planner first uses `base` from `state/tasks/<ID>.json` when `integrated_sha` matches the recorded commit.
   - Otherwise it checks the preceding integration on the same repository and branch, including tasks without timing samples. That commit must be an ancestor of the final commit. The Planner checks intervening commits for a gap or another task's work. When the task merged an updated base, the preceding integration must match the incoming base.
3. If the base is uncertain, the Planner adds up changes from commits identified by title as described under **Changed files** below. This can count a line more than once if a correction changes it again. With a recorded final commit, only its history qualifies. If the local copy lacks that commit, the task keeps its timing data without a line count. Older records without a commit identifier can still use titles on the integration branch.
4. As a last resort, the Planner compares the final commit with its first parent. It skips this fallback for a merge that brought an updated base into the task, since that comparison would count other tasks' changes.

The Planner reads the instance's local integration copy first. It can also use an existing local repository configured for the project. It never fetches history or changes the working files. The report warns you if no local history is available or if the local copy cannot supply all missing counts. For example, a recorded commit may be absent or contain only binary changes.

Tasks without a usable count still contribute to the phase durations. If no task has a usable count, one point uses the median development duration. Without usable timing samples, all rates use the defaults.

## Counts and thresholds

- **Allowed files** include literal paths for planned files and matching names in the local integration branch. If that listing is unavailable, the Planner can use the names in a local project copy, which may include untracked files. Repository restrictions still apply. A pattern without an inventory has an unknown count.
- **Cited files** are distinct names in the combined description. The Planner recognizes files in the local inventory, common source, test, document and configuration extensions, and paths under recognizable folders.
  - Write the full file name, such as `config.json`, `main.go` or `plan.lock`. Words like `config`, `JSON`, `go` and `lock` count on their own only if the local inventory contains a file with that name.
  - For a new file without an extension, use a folder from the repository or the allowed paths, a common folder such as `src` or `docs`, or an explicit path like `./custom/new`. Use forward slashes and quote paths with spaces.
  - Version numbers such as `3.x` and `4.0.0-rc1`, settings such as `governance.humans` and alternatives such as `on/off` do not by themselves identify files.
  - A missing description file triggers a warning. The report still lists visible names but skips the scope comparison against citations for incomplete descriptions. If it finds no names, it shows the count as unknown.
- **Changed files** count distinct paths across commits for each identified task on the integration branch in the same repository. Completed tasks still contribute to this history. The Planner matches commit prefixes and task IDs from the plan and saved revisions in `state/plan/revisions/`. A unique custom prefix can identify a task on its own. Shared prefixes require a task ID. Merges and commits without a known parent are excluded. The report shows the median, sample size and limits once per repository and branch near the top. Each task shows its own changed file count when known. The Planner omits the comparison when no usable history exists.

A wide scope warning appears at **3 times** the cited count or the historical median. A large task warning appears **above 10** cited files by default. When history is available the default rises to twice the median if that is higher. Set fixed thresholds for a run with

```text
python3 -m orchestrator.planner analyze --instance my-instance --max-cited 10 --scope-ratio 4
```

Here, 10 cited files are within the limit and 11 trigger a warning. When comparing a task with past work, the Planner excludes that task's own changes. Its effective limit can therefore differ from the branch estimate.

## Use the JSON report

The JSON identifies the selected file in `plan_file` and records the `--all` setting in `include_completed`. A successful analysis includes `excluded_completed` (a count), `baselines` (history and limits by repository and branch), `errors`, general `warnings`, `conflicts`, `first_start` and `tasks`. Each task includes its own warnings, counts, outstanding dependencies and predecessors. The JSON retains the detailed comparison sample when available and the effective thresholds for each task. Each conflict includes a short explanation, detailed reasons and the overlapping paths by task in `scopes`. The report lists active task IDs in `in_progress`. Each analyzed task includes `weight`, `weight_source` (plan or assignment) and `estimated_hours`. The `calibration` object includes the source, sample counts, median hours by phase, fixed hours and hours per point.

The `simulation` object records `total_hours`, `work_hours`, `critical_path`, `critical_path_hours`, `max_parallelism` and `weighted_average_parallelism`. The `timeline` gives each scheduled task's `start_hours` and `finish_hours` relative to the start of the plan. For compatibility, `schedule` lists groups of simultaneous starts, `steps` counts those groups and `average_parallelism` counts starts per group. Without `--tools`, the same inputs, saved states, local files and history produce the same JSON bytes. Reviewer suggestions may vary.

Warnings, including conflicts, return exit code 0 for a valid plan. If the requested output cannot be saved, the command warns on standard error and keeps the plan's exit code. Check that the output was saved before using it. An earlier report may still exist.

## Try a task split

Use `split` to see whether parts of a task could run together. The check runs locally unless you request help with `--assist`.

```text
python3 -m orchestrator.planner split --instance DIR [--plan FILE] [--all] [--task ID] [--assist] [--catalog FILE] --out DIR
```

Supply valid project settings so the Planner can check local folders, project rules and available slots. Use a new or empty output folder outside the instance, repositories and exported project. Choose a direct path without links or `..`. The only file saved is the proposed replacement plan, `plan.json`. The original files stay in place.

Check the source file under **Before**. As with `analyze`, the Planner reads `DIR/state/plan/current.json` and falls back to `DIR/plan.json` only if the installed file is absent. Use `--plan FILE` to choose another plan. Use unique field names in each JSON object.

Both estimates use saved task states by ID. Completed tasks satisfy prerequisites and stay in the proposed plan. The Planner excludes them from the candidate list, conflicts and start counts. Use `--all` to simulate the whole plan. Even with `--all`, the Planner skips tasks that have started or finished and tasks whose saved state it cannot verify. The service also prevents narrowing the allowed paths of work already started.

### Split a task written in prose

Suppose task A says “Let people search for labels and export the results. Read settings from `plan.json` and leave it unchanged.” It allows changes under `src/*` and has separate checks for search and export. To request a split, run

```text
python3 -m orchestrator.planner split --instance my-instance --task A --assist --out proposals/search
```

The Planner tries the local rules first. If they cannot identify separate groups, `--assist` asks the configured reviewer for two to four parts. This also works when the description names no files, mentions a folder or refers to a file outside the allowed paths, such as `plan.json` above. The request requires valid acceptance criteria and access to any description file the task specifies.

The request uses the same read-only command checks, temporary workspace and time limit as `draft` and can use your provider quota. Review the [reviewer settings](#reviewer-settings-and-data-shared) before you start.

The reviewer receives the task ID, title, objective, description including any description file, allowed paths and acceptance criteria (up to 32 KiB together). The Planner can add a filtered list of file names within those paths, excerpts of cited files within them and the README, up to 128 KiB total. The [project and tool context](#tools-to-consider) includes tool descriptions when available. Other assignments stay private. Keep sensitive data out of the selected assignment.

Each part needs a title, instructions, individual files and acceptance criteria. The Planner checks the files against the original paths and project rules. Parts sharing a file must be ordered by a dependency. Each original criterion must appear unchanged in at least one part. Check the assignments and dependencies under **After**.

Each part inherits the original task's prerequisites, even if the reviewer omits them. Its `depends_on` list can repeat those prerequisites and name other new parts. The Planner keeps each dependency once. For example, if A needs P, both `["P", "A1"]` and `["A1"]` give A2 the same prerequisites. The Planner rejects cycles and names any unknown task or additional task from the plan that the reviewer tries to add as a prerequisite.

The reviewer is asked to mark files used for context as read-only. If a part mentions a file outside its own allowed paths, a warning names the part and file beside the full instructions under **After**. This check includes files assigned to another part even if they do not exist yet. A reference grants no permission to edit the file. The Planner rejects direct edit instructions it recognizes, such as “Change `plan.json`.” Check each warning yourself because wording can vary.

For task A, every split needs the IDs A1 and A2. If either is already in the plan, even with different capitalization, the Planner stops before contacting the reviewer. It checks any additional IDs when it validates the proposal. If the plan or the selected task's description file changes during review, the Planner discards the proposal. Check the latest instructions and run the command again.

With or without `--assist`, the Planner saves a proposal if the **estimated critical path is shorter**. If the estimated hours are equal, **at least two parts must overlap in time and the last part must finish no later than the original task**. A part starting exactly when another finishes does not count as overlap. Extra checks, review and integration increase total work and can raise weighted average parallelism even when every part runs in sequence. That increase alone does not qualify.

The Planner rejects a longer schedule even if the split removes conflicts or lets more tasks start immediately. If no split improves the estimate, the Planner explains why and exits successfully without saving a proposal.

The parts share the original development points in proportion to their file and allowed path contributions from the table above. Each part pays the full fixed cost. The proposal saves each share as `estimate` so that analyzing or mapping the same proposal with the same history reproduces the comparison. The Planner uses the same local measurements for both sides.

For example, split one task into three equally weighted parts. The first two run together and the third needs both. With two free slots and default rates, a 9-point task takes 9.5 hours. Each part takes 3.5 hours. The path takes 7 hours even though total work rises to 10.5 hours. For a 0.75-point task, the estimate rises from 1.25 to 1.5 hours. The extra fixed cost on the path outweighs the time saved by working in parallel.

Now let an independent 10-point task run in a third slot. The plan takes 10.5 hours in both cases, with or without the split. The Planner accepts the 9-point split because the parts overlap and finish 2.5 hours earlier. It rejects the 0.75-point split because the last part finishes 0.25 hours later.

If work starts or finishes during the review, check the latest state and repeat the comparison. A failed review or invalid proposal returns exit code 1. The output folder may remain empty. Nothing is applied automatically.

### Reproduce the two-slot example

Create an empty folder outside the engine and a subfolder called `instance`. Replace `DEMO` in the commands below with the full path of the empty folder. Save these two UTF-8 files in `instance`. The example uses placeholder commands and needs no repository, service or agent. Use it only with the Planner.

Save the settings as `project.json`.

```json
{
  "project": {"id": "example"},
  "repositories": {"app": {"url": "repository", "integration_branches": {"dev": {}}}},
  "workers": {"development": 2},
  "agents": {"one": {"command": ["fake"], "max_sessions": 2}, "two": {"command": ["fake"]}},
  "roles": {"author": "one", "reviewer": "two"},
  "validation": {"steps": [{"name": "check", "command": ["fake"]}]}
}
```

Save the tasks as `plan.json`.

```json
{
  "schema_version": 1,
  "tasks": [
    {
      "id": "A", "title": "Search and export", "objective": "Find and export data independently",
      "description": "Add search to src/a. Add export to src/x. Keep existing shortcuts.",
      "stream": "work", "priority": "normal", "repository": "app", "integration_branch": "dev",
      "allowed_paths": ["src/*"],
      "acceptance_criteria": ["src/a finds labels", "src/x exports tables", "Checks pass"]
    },
    {
      "id": "B", "title": "Labels", "objective": "Clear labels", "description": "Edit src/b.",
      "stream": "work", "priority": "normal", "repository": "app", "integration_branch": "dev",
      "allowed_paths": ["src/b"], "acceptance_criteria": ["Labels are readable"]
    },
    {
      "id": "C", "title": "Dates", "objective": "Consistent dates", "description": "Edit src/c.",
      "stream": "work", "priority": "normal", "repository": "app", "integration_branch": "dev",
      "allowed_paths": ["src/c"], "acceptance_criteria": ["Dates use one format"]
    },
    {
      "id": "D", "title": "Guide", "objective": "Explain both features", "description": "Edit doc/d.",
      "stream": "work", "priority": "normal", "repository": "app", "integration_branch": "dev",
      "allowed_paths": ["doc/d"], "depends_on": ["A"], "acceptance_criteria": ["Both examples work"]
    }
  ]
}
```

From the engine folder, run

```text
python3 -m orchestrator.planner split --instance "DEMO/instance" --task A --out "DEMO/split"
python3 -m orchestrator.planner analyze --instance "DEMO/instance" --plan "DEMO/split/plan.json"
```

The first command prints both analyses. The second checks the saved proposal independently.

| What to check | Before | After |
| --- | --- | --- |
| Allowed paths for the work | A can change `src/*` | A1 can change `src/a`, A2 can change `src/x` |
| Conflicting pairs | 2 (A with B and C) | 0 |
| First start without slot limits | A | A1, A2, B, C |
| First start with two slots | A | A1, A2 |
| D waits for | A | A1 and A2 |
| Estimated critical path | 7 hours | 5.5 hours |
| Total work | 8.75 hours | 9.25 hours |
| Maximum parallelism | 2 | 2 |
| Weighted average parallelism | 1.25 | 1.68 |

Check that A1 keeps the search criterion and A2 keeps the export criterion. Both keep the shortcut instruction and “Checks pass”. Try changing A to a single goal such as “Keep src/a and src/x identical.” with one matching criterion. Run `split` again with a fresh output folder. The report explains why the work stays together.

### How the Planner chooses a split

Without `--task`, the Planner looks for tasks with at least two conflicting peers or more cited files than the analysis size limit. It uses the default limit described above, including the adjustment for past changes. A wide scope alone can often be fixed by narrowing the allowed paths. Candidates are listed by decreasing conflict count, then decreasing cited count, then task ID. The Planner tries them in order and proposes one split per run. Use `--task ID` to examine a specific task even below the thresholds.

Describe each independent outcome in a separate sentence or line. Name all the files in the description, group the ones needed together and give each outcome a testable criterion. The Planner looks for separate groups of files in the description, objective and criteria. Each group needs a distinct instruction, objective or criterion after file names, punctuation and numbers are removed. A list of names or repeated labels alone gives no reason to split.

For a local split, each cited file must be allowed and belong to one group. In a local project copy, use individual files and avoid paths through links. File-specific requirements stay with their group. Instructions, objectives and criteria without file names go to every child. Each child needs at least one criterion. Missing assignments, unclear groups or a single indivisible goal can leave no proposal. This is a successful check with exit code 0. Invalid input, a failed plan check or a save error returns 1.

The Planner copies the plan, replaces the selected task and checks the result with the same project settings. Child IDs append numbers starting at 1. An explicit development branch gets a numbered suffix. Check for name collisions. Children keep the original prerequisites, status, approvals, validation settings and shared resources. Each direct dependent waits for all children. The split instructions include the relevant text from `description_file` directly. Other tasks still use their original instance files.

**Check the meaning yourself.** File names cannot prove that two outcomes are independent. Verify that every required file is named, common criteria can be met separately and no step needs the other result first. A shared resource can still prevent simultaneous starts. Compare the remaining conflicts and the estimate with available slots. Neither count predicts total time.

### Apply a reviewed split manually

For a real project, run the split against your own instance. Check that the selected task is still waiting to start. If the plan changed, repeat the check on the current plan in a fresh output folder. Never install the demonstration settings or plan.

```text
python3 -m orchestrator --instance my-instance plan status
python3 -m orchestrator.planner split --instance my-instance --task A --out proposals/search
python3 -m orchestrator.planner analyze --instance my-instance --plan proposals/search/plan.json
```

Review the complete replacement in `proposals/search/plan.json`. Repeat the analysis after edits. Compare the **Original plan identifier** printed by `split` with the full identifier on the **Installed revision** line from `plan status`. If they match, replace `ORIGINAL_ID` below with that identifier. This lets the service reject the change if another plan was installed during your review. Only when ready, submit the proposal to the running service.

```text
python3 -m orchestrator --instance my-instance plan apply proposals/search/plan.json --expected-sha ORIGINAL_ID --reason "Separate search and export"
python3 -m orchestrator --instance my-instance plan status
```

Check the installed revision again if the service is still finishing work. Applying a plan leaves the instance's original `plan.json` unchanged. The next split uses the installed revision by default.
