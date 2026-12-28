# Orkestrator development metrics: v3.0 compared with v4.0

Orkestrator developed its own 4.0 release with AI agents. In each task one agent writes the change, the engine
validates it (compile plus the complete test suite) and a second agent reviews it before it is merged. This report
measures that process from the engine's event log and the Git history of the integration branches, and compares it
with the late development of 3.0 (rc8).

## Summary

- **v4 tasks are much larger.** Median changed lines per task were 242 in v3,
  1,514 in v4 with the serial test suite (6.3x v3) and 1,341 in v4 with the parallel suite
  (5.5x v3). Tasks per day (14.6 in v3, 7.7 and 9.7 in v4) therefore compare different work.
- **Per unit of work, v4 with the parallel suite was the fastest period.** Its median task took 2.67 hours to
  integration per 1,000 changed lines, against 3.12 in v3 and 5.29 in v4 with the serial suite.
- **Churn of integrated tasks per day** was 16,847 lines in v4 with the parallel suite, 4.4x the v3 rate of 3,821.
- **With the 12-shard test suite** mean validation time was 23.6 minutes against 37.6 with the serial suite
  (37% lower), and the 90th-percentile time to integration 5.4 hours against 15.5. Time blocked
  waiting for the operator totalled 35.5 task-hours in the 4.2-day serial window and 0.1 in the 1.6-day parallel window.
- **Not everything improved.** First-verdict approval was 40.0% with the parallel suite, 65.6% with the serial suite and
  75.0% in v3, and integrated tasks needed 3.8, 3.6 and 1.9 completed validations each. The data does not
  link findings to task size. After these periods the reviewers were told to block only on normal-use defects.

## Charts

v3 and the two v4 periods. The preliminary rc2 period appears only in the tables.

![Task size](task-size.svg)

![Churn of integrated tasks per day](throughput.svg)

![Time to integration](lead-time.svg)

![Size-normalised lead time](size-normalised.svg)

![Validation run time](validation.svg)

![Where the recorded time went](time-shares.svg)

![First-pass review approval](first-pass.svg)

## Measurements

### Size and throughput

| Period | Integrated tasks | Window (UTC) | Days | Median files | Median changed lines | Total changed lines | Tasks/day | Changed lines/day |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| v3.0 rc8 | 12 | 2026-12-19 00:46 to 2026-12-19 20:28 | 0.8 | 4.5 | 242 | 3,138 | 14.6 | 3,821 |
| v4.0 · serial suite | 32 | 2026-12-20 23:54 to 2026-12-25 03:30 | 4.2 | 8.5 | 1,514 | 45,684 | 7.7 | 11,010 |
| v4.0 · parallel suite | 15 | 2026-12-25 03:30 to 2026-12-26 16:38 | 1.6 | 8 | 1,341 | 26,066 | 9.7 | 16,847 |
| v4.0 rc2 · rc1 engine (preliminary) | 1 | 2026-12-26 16:38 to 2026-12-26 18:59 | 0.1 | 34 | 901 | 901 | 10.2 | 9,176 |

### Time to integration

| Period | Median (h) | 90th percentile (h) | Median h per 1,000 changed lines |
|---|---:|---:|---:|
| v3.0 rc8 | 0.6 | 2.1 | 3.1 |
| v4.0 · serial suite | 6.2 | 15.5 | 5.3 |
| v4.0 · parallel suite | 3.6 | 5.4 | 2.7 |
| v4.0 rc2 · rc1 engine (preliminary) | 2.3 | 2.3 | 2.6 |

### Steps

| Period | Development (min) | Validation (min) | Review (min) | Validations per task | Tasks with a verdict | First-verdict approval (%) | Non-approval verdicts per task | Answer events per task | Blocked time (h) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| v3.0 rc8 | 9.7 | 10.2 | 0.9 | 1.9 | 12 | 75.0 | 0.2 | 0.5 | 0.3 |
| v4.0 · serial suite | 26.7 | 37.6 | 5.5 | 3.6 | 32 | 65.6 | 0.6 | 0.5 | 35.5 |
| v4.0 · parallel suite | 49.6 | 23.6 | 10.9 | 3.8 | 15 | 40.0 | 0.9 | 0.7 | 0.1 |
| v4.0 rc2 · rc1 engine (preliminary) | 58.8 | 25.0 | 3.8 | 1.0 | 1 | 100 | 0.0 | 1.0 | 0.0 |

### Share of summed step intervals (%)

| Period | Development | Validation | Review | Waiting between steps | Blocked on the operator |
|---|---:|---:|---:|---:|---:|
| v3.0 rc8 | 27.1 | 31.1 | 2.8 | 36.9 | 2.1 |
| v4.0 · serial suite | 19.9 | 33.1 | 3.8 | 30.0 | 13.2 |
| v4.0 · parallel suite | 54.8 | 29.2 | 13.1 | 2.8 | 0.1 |
| v4.0 rc2 · rc1 engine (preliminary) | 75.2 | 21.3 | 3.2 | 0.2 | 0.0 |

## Method

- **Periods.** v3 is the last stretch of 3.0 rc8 development in its event log. v4 is split at 2026-12-25 03:30 UTC,
  when the test suite was split into 12 parallel shards; the script does not check the configuration of each run.
  The preliminary rc2 period, the first tasks of the new 4.0 rc1 engine, starts 2026-12-26 16:38 UTC and has
  1 integrated task(s). A period without a fixed start begins at the first task event of its log; one without a
  fixed end ends at its last integration. Events on a boundary belong to the later period. All times are UTC.
- **Tasks.** A task belongs to the period in which it was integrated, and only integrated tasks enter time to
  integration, size and per-task counts. Time to integration runs from the task's first event in the log to its
  integration; the 90th percentile is the value at index floor(0.9 x (n - 1)) of the sorted sample. Hours per
  1,000 changed lines is the median, over tasks with a non-zero size, of each task's hours divided by its size.
- **Steps.** Start and end events are paired per task over the whole log: development (start to done, blocked or no
  change), validation (start to passed or failed), review (start to verdict), blocked (blocked to answer or resume),
  and the waits between steps (for a free slot, for validation, for review and for the merge). Means, shares and
  blocked hours use every paired interval that started in the period, from any task. A start that is followed by a
  second start without an end is dropped (0 in v3.0 rc8, 19 in v4.0 · serial suite, 4 in v4.0 · parallel suite, 0 in v4.0 rc2 · rc1 engine).
- **Shares.** Summed intervals by step. Tasks run in parallel, so they describe accumulated work, not the wall-clock
  time of one task.
- **Review.** First-verdict approval: among integrated tasks with at least one verdict, the share whose first was
  APPROVED. Non-approval verdicts are all other verdicts, divided by integrated tasks.
- **Size.** Added plus deleted lines (binary files excluded) and distinct files over the task's non-merge commits on
  the integration branch whose subject is `<prefix> <task>: ...`. A line rewritten in a fix round counts again, so
  this is churn, not net growth, complexity or value. Churn per day is the period's total churn divided by its days.

## Limits

- The samples are small (12, 32 and 15 tasks), so single tasks move the percentiles.
- Neither tasks per day nor raw time to integration compares v3 with v4: the work differed. The size-normalised
  measures are fairer but do not control for task mix, and rework raises churn per day.
- The v4 comparison is a before-and-after observation: task size and waiting changed together with the test suite,
  so it cannot isolate the effect of sharding.
- Lines are not value. Read churn together with first-verdict approval.
- The figures describe this development process, with these agents on one machine, not the product's own speed.

## Proposed measurements for 4.1

Time to integration per size band, first-verdict approval, defects found after integration, manual interventions
per task, and serial against sharded validation on the same revisions.

## Reproduce

```
python3 docs/metrics/measure_progress.py --v3-events RC8_INSTANCE/logs/events.jsonl \
  --v4-events V4_INSTANCE/logs/events.jsonl --repo CLONE_WITH_BOTH_BRANCHES --out docs/metrics
```

Requires Python 3 and Git, both event logs and a clone with `origin/develop/rc8` and `origin/develop/v4`. The script
only reads its inputs and writes the report files, charts and `data.json` (the period aggregates) under `--out`.
