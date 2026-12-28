#!/usr/bin/env python3
"""Orkestrator development metrics: v3.0 rc8 compared with v4.0 development.

Reads the engine's event logs (events.jsonl of each development instance) and the Git history of the integration
branches, and writes data.json, one SVG per chart, README.md and index.html into an output folder.
Standard library only. Read-only on its inputs.

usage: measure_progress.py --v3-events FILE --v4-events FILE --repo GIT_CLONE --out DIR
"""
import argparse, collections, datetime as dt, html, json, statistics, subprocess, sys
from pathlib import Path

UTC = dt.timezone.utc
def ts(s):
    return dt.datetime.strptime(s, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=UTC).timestamp()

# Period windows (UTC). A task belongs to the period in which it was integrated.
PERIODS = [
    ('v3', 'v3.0 rc8', 'late 3.0 rc8 development, small fix tasks', 'v3', None, None),
    ('v4a', 'v4.0 · serial suite', '4.0 development, test suite run serially', 'v4', None, '2026-12-25T03:30:00Z'),
    ('v4b', 'v4.0 · parallel suite', '4.0 development, test suite split into 12 parallel shards', 'v4', '2026-12-25T03:30:00Z', '2026-12-26T16:38:00Z'),
    ('rc2', 'v4.0 rc2 · rc1 engine', 'first tasks on the 4.0 rc1 engine (preliminary)', 'v4', '2026-12-26T16:38:00Z', None),
]
PHASES = [('develop', 'Development', ('develop_start',), ('develop_done', 'blocked', 'no_change')),
          ('validation', 'Validation', ('validation_start',), ('validation_ok', 'validation_failed')),
          ('review', 'Review', ('review_start',), ('gate',)),
          ('wait', 'Waiting for the operator', ('blocked',), ('answer', 'resumed'))]
QUEUES = [(('task_initialized', 'requeued'), 'develop_start'), (('develop_done',), 'validation_start'),
          (('validation_ok',), 'review_start'), (('gate:APPROVED',), 'integrated')]


def load(path):
    out = []
    for line in open(path, encoding='utf-8'):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get('task'):
            out.append(e)
    return sorted(out, key=lambda e: (e['ts'], e.get('seq', 0)))


def tasks_from(events):
    """Per task: phase intervals paired over the whole history, gates, refreshes, answers, integration time."""
    t = collections.defaultdict(lambda: {'first': None, 'integrated': None, 'sha': None, 'iv': collections.defaultdict(list),
                                         'gates': [], 'refresh': 0, 'answers': 0, 'unmatched': 0})
    open_ = collections.defaultdict(dict)
    for e in events:
        k, ev, now = e['task'], e['event'], ts(e['ts'])
        r = t[k]
        r['first'] = r['first'] or now
        name = 'gate:' + (e.get('data') or {}).get('verdict', '') if ev == 'gate' else ev
        if ev == 'gate':
            r['gates'].append((e.get('data') or {}).get('verdict'))
        if ev == 'refresh':
            r['refresh'] += 1
        if ev == 'answer':
            r['answers'] += 1
        if ev == 'integrated':
            r['integrated'], r['sha'] = now, (e.get('data') or {}).get('sha')
        for key, _, starts, ends in PHASES:
            if ev in ends and key in open_[k]:
                s0 = open_[k].pop(key); r['iv'][key].append((s0, now - s0))
            if ev in starts:
                if key in open_[k]:
                    r['unmatched'] += 1
                open_[k][key] = now
        for i, (starts, end) in enumerate(QUEUES):
            q = f'q{i}'
            if ev == end and q in open_[k]:
                s0 = open_[k].pop(q); r['iv']['queue'].append((s0, now - s0))
            if name in starts or ev in starts:
                open_[k][q] = now
    return t


def git(repo, *a):
    p = subprocess.run(['git', '-C', repo, *a], capture_output=True, text=True)
    if p.returncode:
        sys.exit(f'git {" ".join(a)} failed: {p.stderr.strip()}')
    return p.stdout


def size(repo, branch, task):
    """Churn of a task: added + deleted lines over its own non-merge commits ('<prefix> <ID>: ...')."""
    import re
    files, lines, commits, mine = set(), 0, 0, False
    subject = re.compile(r'^\S+ ' + re.escape(task) + ': ')
    for row in git(repo, 'log', '--no-merges', '--numstat', '--format=format:@@%s', '--fixed-strings', f'--grep= {task}: ', branch).splitlines():
        if row.startswith('@@'):
            mine = bool(subject.match(row[2:]))
            commits += mine
            continue
        c = row.split('\t')
        if mine and len(c) == 3 and c[0] != '-':
            files.add(c[2]); lines += int(c[0]) + int(c[1])
    return (len(files), lines) if commits else None


def pct(q, p):
    q = sorted(q)
    return q[int(p * (len(q) - 1))] if q else None


def measure(args):
    logs = {'v3': tasks_from(load(args.v3_events)), 'v4': tasks_from(load(args.v4_events))}
    branch = {'v3': 'origin/develop/rc8', 'v4': 'origin/develop/v4'}
    first_event = {k: min(r['first'] for r in v.values()) for k, v in logs.items()}
    rows, missing = [], []
    for key, label, note, src, a, b in PERIODS:
        lo, hi = ts(a) if a else first_event[src], ts(b) if b else None
        sel = {k: r for k, r in logs[src].items() if r['integrated'] and r['integrated'] >= lo and (hi is None or r['integrated'] < hi)}
        if not sel:
            continue
        end = hi or max(r['integrated'] for r in sel.values())
        days = (end - lo) / 86400
        sizes = {}
        for k in sel:
            s = size(args.repo, branch[src], k)
            if s is None:
                missing.append(k)
            else:
                sizes[k] = s
        lead = [(r['integrated'] - r['first']) / 3600 for r in sel.values()]
        # Phase run times: every interval that STARTED in the window, from any task (pairing is over the full history).
        inwin = lambda s0: s0 >= lo and (hi is None or s0 < hi)
        keys = [p[0] for p in PHASES] + ['queue']
        ivs = {p: [d for r in logs[src].values() for s0, d in r['iv'][p] if inwin(s0)] for p in keys}
        tot = {p: sum(ivs[p]) / 3600 for p in keys}
        cnt = {p: len(ivs[p]) for p in keys}
        allt = sum(tot.values()) or 1
        val_per_task = sum(len(r['iv']['validation']) for r in sel.values()) / len(sel)
        first_pass = [r['gates'][0] == 'APPROVED' for r in sel.values() if r['gates']]
        rows.append({
            'period': key, 'label': label, 'note': note, 'tasks': len(sel), 'window_days': round(days, 2),
            'window_start': dt.datetime.fromtimestamp(lo, UTC).strftime('%Y-%m-%d %H:%M'), 'window_end': dt.datetime.fromtimestamp(end, UTC).strftime('%Y-%m-%d %H:%M'),
            'total_changed_lines': sum(s[1] for s in sizes.values()), 'tasks_with_gate': sum(1 for r in sel.values() if r['gates']),
            'median_files': statistics.median(s[0] for s in sizes.values()) if sizes else None,
            'median_changed_lines': statistics.median(s[1] for s in sizes.values()) if sizes else None,
            'tasks_per_day': round(len(sel) / days, 1), 'changed_lines_per_day': round(sum(s[1] for s in sizes.values()) / days),
            'lead_median_h': round(statistics.median(lead), 2), 'lead_p90_h': round(pct(lead, 0.9), 2),
            'hours_per_1000_lines': None if not [k for k in sel if k in sizes and sizes[k][1]] else round(statistics.median((r['integrated'] - r['first']) / 3.6 / sizes[k][1] for k, r in sel.items() if k in sizes and sizes[k][1]), 2) if sizes else None,
            'mean_min': {p: round(60 * tot[p] / cnt[p], 1) if cnt[p] else None for p in tot},
            'share_pct': {p: round(100 * tot[p] / allt, 1) for p in tot},
            'validations_per_task': round(val_per_task, 2),
            'first_pass_approval_pct': round(100 * sum(first_pass) / len(first_pass), 1) if first_pass else None,
            'fix_rounds_per_task': round(sum(sum(1 for g in r['gates'] if g != 'APPROVED') for r in sel.values()) / len(sel), 2),
            'base_refreshes_per_task': round(sum(r['refresh'] for r in sel.values()) / len(sel), 2),
            'operator_answers_per_task': round(sum(r['answers'] for r in sel.values()) / len(sel), 2),
            'operator_wait_h': round(tot['wait'], 1),
            'unmatched_starts': sum(r['unmatched'] for r in sel.values()),
        })
    return rows, missing


# ---------- charts (static SVG, light background so they read on any page) ----------
INK, MUTED, GRID, BG = '#1f2328', '#59636e', '#d8dee4', '#ffffff'
C = ['#0072B2', '#E69F00', '#009E73', '#CC79A7', '#56B4E9']  # Okabe-Ito, colour-blind safe
FONT = "font-family='-apple-system,Segoe UI,Helvetica,Arial,sans-serif'"


def fmt(v):
    if v is None:
        return 'n/a'
    if isinstance(v, str):
        return v
    if isinstance(v, (int,)) or (isinstance(v, float) and v >= 100):
        return f'{v:,.0f}'
    return f'{v:.1f}'


def esc(s):
    return html.escape(str(s), quote=True)


def svg(w, h, title, body, desc):
    return (f"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 {w} {h}' width='{w}' height='{h}' role='img' {FONT}>"
            f"<title>{esc(title)}</title><desc>{esc(desc)}</desc><rect width='{w}' height='{h}' fill='{BG}'/>"
            f"<text x='20' y='30' font-size='16' font-weight='600' fill='{INK}'>{esc(title)}</text>{body}</svg>")


def bar_chart(rows, field, title, subtitle, unit='', color=C[0], w=640, h=300):
    m = {'l': 170, 'r': 70, 't': 62, 'b': 20}
    vals = [r[field] if not isinstance(field, tuple) else r[field[0]][field[1]] for r in rows]
    vmax = max(v for v in vals if v is not None) or 1
    bh = (h - m['t'] - m['b']) / len(rows)
    body = [f"<text x='20' y='50' font-size='12' fill='{MUTED}'>{esc(subtitle)}</text>"]
    for i, (r, v) in enumerate(zip(rows, vals)):
        y = m['t'] + i * bh
        body.append(f"<text x='{m['l'] - 10}' y='{y + bh / 2 + 4}' font-size='12' text-anchor='end' fill='{INK}'>{esc(r['label'])}</text>")
        body.append(f"<text x='{m['l'] - 10}' y='{y + bh / 2 + 18}' font-size='10' text-anchor='end' fill='{MUTED}'>n = {r['tasks']}</text>")
        if v is None:
            continue
        bw = (w - m['l'] - m['r']) * v / vmax
        body.append(f"<rect x='{m['l']}' y='{y + bh * 0.2}' width='{bw:.1f}' height='{bh * 0.6:.1f}' rx='2' fill='{color}'/>")
        body.append(f"<text x='{m['l'] + bw + 6}' y='{y + bh / 2 + 4}' font-size='12' fill='{INK}'>{fmt(v)}{esc(unit)}</text>")
    return svg(w, h, title, ''.join(body), f'{title}. {subtitle}')


def paired(rows, f1, f2, l1, l2, title, subtitle, unit, w=640, h=300):
    m = {'l': 170, 'r': 80, 't': 78, 'b': 30}
    vmax = max(max(r[f1], r[f2]) for r in rows) or 1
    X = lambda v: m['l'] + (w - m['l'] - m['r']) * v / vmax
    bh = (h - m['t'] - m['b']) / len(rows)
    body = [f"<text x='20' y='50' font-size='12' fill='{MUTED}'>{esc(subtitle)}</text>",
            f"<circle cx='{m['l']}' cy='64' r='5' fill='{C[0]}'/><text x='{m['l'] + 10}' y='68' font-size='12' fill='{INK}'>{esc(l1)}</text>",
            f"<circle cx='{m['l'] + 120}' cy='64' r='5' fill='{C[1]}'/><text x='{m['l'] + 130}' y='68' font-size='12' fill='{INK}'>{esc(l2)}</text>"]
    for i, r in enumerate(rows):
        y = m['t'] + i * bh + bh / 2
        body.append(f"<text x='{m['l'] - 10}' y='{y + 4}' font-size='12' text-anchor='end' fill='{INK}'>{esc(r['label'])}</text>")
        body.append(f"<line x1='{X(0)}' x2='{w - m['r']}' y1='{y}' y2='{y}' stroke='{GRID}'/>")
        body.append(f"<line x1='{X(r[f1])}' x2='{X(r[f2])}' y1='{y}' y2='{y}' stroke='{MUTED}' stroke-width='2'/>")
        body.append(f"<circle cx='{X(r[f1])}' cy='{y}' r='6' fill='{C[0]}'/><circle cx='{X(r[f2])}' cy='{y}' r='6' fill='{C[1]}'/>")
        body.append(f"<text x='{X(r[f2]) + 10}' y='{y + 4}' font-size='12' fill='{INK}'>{fmt(r[f1])} / {fmt(r[f2])}{esc(unit)}</text>")
    return svg(w, h, title, ''.join(body), f'{title}. {subtitle}')


def stacked(rows, title, subtitle, w=720, h=300):
    keys = [('develop', 'Development'), ('validation', 'Validation'), ('review', 'Review'), ('queue', 'Waiting between steps'), ('wait', 'Waiting for the operator')]
    m = {'l': 170, 'r': 20, 't': 86, 'b': 20}
    bh = (h - m['t'] - m['b']) / len(rows)
    X = lambda v: m['l'] + (w - m['l'] - m['r']) * v / 100
    body = [f"<text x='20' y='50' font-size='12' fill='{MUTED}'>{esc(subtitle)}</text>"]
    lx = 20
    for j, (_, name) in enumerate(keys):
        body.append(f"<rect x='{lx}' y='62' width='10' height='10' fill='{C[j]}'/><text x='{lx + 14}' y='71' font-size='11' fill='{INK}'>{esc(name)}</text>")
        lx += 30 + 6.5 * len(name)
    for i, r in enumerate(rows):
        y = m['t'] + i * bh
        body.append(f"<text x='{m['l'] - 10}' y='{y + bh / 2 + 4}' font-size='12' text-anchor='end' fill='{INK}'>{esc(r['label'])}</text>")
        acc = 0
        for j, (k, name) in enumerate(keys):
            v = r['share_pct'][k]
            x0 = X(acc); acc += v
            body.append(f"<rect x='{x0:.1f}' y='{y + bh * 0.18:.1f}' width='{max(0, X(acc) - x0):.1f}' height='{bh * 0.64:.1f}' fill='{C[j]}'><title>{esc(name)}: {v}%</title></rect>")
            if X(acc) - x0 > 34:
                body.append(f"<text x='{x0 + (X(acc) - x0) / 2:.1f}' y='{y + bh / 2 + 4}' font-size='11' text-anchor='middle' fill='#ffffff'>{round(v)}%</text>")
    return svg(w, h, title, ''.join(body), f'{title}. {subtitle}')


TITLES = {}
def write(rows, missing, out):
    out.mkdir(parents=True, exist_ok=True)
    main = [r for r in rows if r['period'] != 'rc2']
    charts = [
        ('task-size.svg', bar_chart(main, 'median_changed_lines', 'Task size', 'Median changed lines per integrated task (added + deleted, all task commits)', color=C[2])),
        ('throughput.svg', bar_chart(main, 'changed_lines_per_day', 'Churn of integrated tasks per day', 'Changed lines (added + deleted) of tasks integrated in the period, per day of the window', color=C[0])),
        ('lead-time.svg', paired(main, 'lead_median_h', 'lead_p90_h', 'median', '90th percentile', 'Time to integration', 'Hours from a task\'s first event to its integration', ' h')),
        ('size-normalised.svg', bar_chart(main, 'hours_per_1000_lines', 'Size-normalised lead time', 'Median hours to integration per 1,000 changed lines of the task (lower is better)', ' h', C[3])),
        ('validation.svg', bar_chart(main, ('mean_min', 'validation'), 'Validation run time', 'Mean minutes from validation start to result, failures included', ' min', C[1])),
        ('time-shares.svg', stacked(main, 'Where the recorded time went', 'Share of summed step intervals (parallel tasks add up)')),
        ('first-pass.svg', bar_chart(main, 'first_pass_approval_pct', 'First-pass review approval', 'Share of integrated tasks whose first review verdict was APPROVED', '%', C[4])),
    ]
    for name, s in charts:
        TITLES[name] = s.split('<title>')[1].split('</title>')[0]
        (out / name).write_text(s, encoding='utf-8')
    data = {'generated_by': 'measure_progress.py', 'periods': rows, 'tasks_without_commits': missing}
    (out / 'data.json').write_text(json.dumps(data, indent=1), encoding='utf-8')
    return charts


def main():
    a = argparse.ArgumentParser()
    a.add_argument('--v3-events', required=True); a.add_argument('--v4-events', required=True)
    a.add_argument('--repo', required=True); a.add_argument('--out', required=True)
    args = a.parse_args()
    rows, missing = measure(args)
    write(rows, missing, Path(args.out))
    print(json.dumps(rows, indent=1)); print('tasks without commits:', missing)


# ---------- report text ----------
def report(rows, charts, out):
    R = {r['period']: r for r in rows}
    v3, a, b = R['v3'], R['v4a'], R['v4b']
    x = lambda p, q: p / q
    pc = lambda new, old: 100 * (new - old) / old
    tbl = lambda head, keys: '\n'.join(['| ' + ' | '.join(head) + ' |', '|' + '|'.join(['---'] + ['---:'] * (len(head) - 1)) + '|'] +
                                       ['| ' + ' | '.join([r['label'] + (' (preliminary)' if r['period'] == 'rc2' else '')] + [fmt(k(r)) for k in keys]) + ' |' for r in rows])
    rc2 = R.get('rc2')
    md = f"""# Orkestrator development metrics: v3.0 compared with v4.0

Orkestrator developed its own 4.0 release with AI agents. In each task one agent writes the change, the engine
validates it (compile plus the complete test suite) and a second agent reviews it before it is merged. This report
measures that process from the engine's event log and the Git history of the integration branches, and compares it
with the late development of 3.0 (rc8).

## Summary

- **v4 tasks are much larger.** Median changed lines per task were {fmt(v3['median_changed_lines'])} in v3,
  {fmt(a['median_changed_lines'])} in v4 with the serial test suite ({x(a['median_changed_lines'], v3['median_changed_lines']):.1f}x v3) and {fmt(b['median_changed_lines'])} in v4 with the parallel suite
  ({x(b['median_changed_lines'], v3['median_changed_lines']):.1f}x v3). Tasks per day ({fmt(v3['tasks_per_day'])} in v3, {fmt(a['tasks_per_day'])} and {fmt(b['tasks_per_day'])} in v4) therefore compare different work.
- **Per unit of work, v4 with the parallel suite was the fastest period.** Its median task took {b['hours_per_1000_lines']:.2f} hours to
  integration per 1,000 changed lines, against {v3['hours_per_1000_lines']:.2f} in v3 and {a['hours_per_1000_lines']:.2f} in v4 with the serial suite.
- **Churn of integrated tasks per day** was {fmt(b['changed_lines_per_day'])} lines in v4 with the parallel suite, {x(b['changed_lines_per_day'], v3['changed_lines_per_day']):.1f}x the v3 rate of {fmt(v3['changed_lines_per_day'])}.
- **With the 12-shard test suite** mean validation time was {fmt(b['mean_min']['validation'])} minutes against {fmt(a['mean_min']['validation'])} with the serial suite
  ({-pc(b['mean_min']['validation'], a['mean_min']['validation']):.0f}% lower), and the 90th-percentile time to integration {fmt(b['lead_p90_h'])} hours against {fmt(a['lead_p90_h'])}. Time blocked
  waiting for the operator totalled {fmt(a['operator_wait_h'])} task-hours in the {fmt(a['window_days'])}-day serial window and {fmt(b['operator_wait_h'])} in the {fmt(b['window_days'])}-day parallel window.
- **Not everything improved.** First-verdict approval was {fmt(b['first_pass_approval_pct'])}% with the parallel suite, {fmt(a['first_pass_approval_pct'])}% with the serial suite and
  {fmt(v3['first_pass_approval_pct'])}% in v3, and integrated tasks needed {fmt(b['validations_per_task'])}, {fmt(a['validations_per_task'])} and {fmt(v3['validations_per_task'])} completed validations each. The data does not
  link findings to task size. After these periods the reviewers were told to block only on normal-use defects.

## Charts

v3 and the two v4 periods. The preliminary rc2 period appears only in the tables.

""" + '\n\n'.join(f'![{TITLES[n]}]({n})' for n, _ in charts) + f"""

## Measurements

### Size and throughput

{tbl(['Period', 'Integrated tasks', 'Window (UTC)', 'Days', 'Median files', 'Median changed lines', 'Total changed lines', 'Tasks/day', 'Changed lines/day'],
     [lambda r: r['tasks'], lambda r: r['window_start'] + ' to ' + r['window_end'], lambda r: r['window_days'], lambda r: r['median_files'], lambda r: r['median_changed_lines'],
      lambda r: r['total_changed_lines'], lambda r: r['tasks_per_day'], lambda r: r['changed_lines_per_day']])}

### Time to integration

{tbl(['Period', 'Median (h)', '90th percentile (h)', 'Median h per 1,000 changed lines'],
     [lambda r: r['lead_median_h'], lambda r: r['lead_p90_h'], lambda r: r['hours_per_1000_lines']])}

### Steps

{tbl(['Period', 'Development (min)', 'Validation (min)', 'Review (min)', 'Validations per task', 'Tasks with a verdict', 'First-verdict approval (%)', 'Non-approval verdicts per task', 'Answer events per task', 'Blocked time (h)'],
     [lambda r: r['mean_min']['develop'], lambda r: r['mean_min']['validation'], lambda r: r['mean_min']['review'], lambda r: r['validations_per_task'], lambda r: r['tasks_with_gate'],
      lambda r: r['first_pass_approval_pct'], lambda r: r['fix_rounds_per_task'], lambda r: r['operator_answers_per_task'], lambda r: r['operator_wait_h']])}

### Share of summed step intervals (%)

{tbl(['Period', 'Development', 'Validation', 'Review', 'Waiting between steps', 'Blocked on the operator'],
     [lambda r: r['share_pct']['develop'], lambda r: r['share_pct']['validation'], lambda r: r['share_pct']['review'], lambda r: r['share_pct']['queue'], lambda r: r['share_pct']['wait']])}

## Method

- **Periods.** v3 is the last stretch of 3.0 rc8 development in its event log. v4 is split at 2026-12-25 03:30 UTC,
  when the test suite was split into 12 parallel shards; the script does not check the configuration of each run.
  The preliminary rc2 period, the first tasks of the new 4.0 rc1 engine, starts 2026-12-26 16:38 UTC and has
  {rc2['tasks'] if rc2 else 0} integrated task(s). A period without a fixed start begins at the first task event of its log; one without a
  fixed end ends at its last integration. Events on a boundary belong to the later period. All times are UTC.
- **Tasks.** A task belongs to the period in which it was integrated, and only integrated tasks enter time to
  integration, size and per-task counts. Time to integration runs from the task's first event in the log to its
  integration; the 90th percentile is the value at index floor(0.9 x (n - 1)) of the sorted sample. Hours per
  1,000 changed lines is the median, over tasks with a non-zero size, of each task's hours divided by its size.
- **Steps.** Start and end events are paired per task over the whole log: development (start to done, blocked or no
  change), validation (start to passed or failed), review (start to verdict), blocked (blocked to answer or resume),
  and the waits between steps (for a free slot, for validation, for review and for the merge). Means, shares and
  blocked hours use every paired interval that started in the period, from any task. A start that is followed by a
  second start without an end is dropped ({', '.join(f"{r['unmatched_starts']} in {r['label']}" for r in rows)}).
- **Shares.** Summed intervals by step. Tasks run in parallel, so they describe accumulated work, not the wall-clock
  time of one task.
- **Review.** First-verdict approval: among integrated tasks with at least one verdict, the share whose first was
  APPROVED. Non-approval verdicts are all other verdicts, divided by integrated tasks.
- **Size.** Added plus deleted lines (binary files excluded) and distinct files over the task's non-merge commits on
  the integration branch whose subject is `<prefix> <task>: ...`. A line rewritten in a fix round counts again, so
  this is churn, not net growth, complexity or value. Churn per day is the period's total churn divided by its days.

## Limits

- The samples are small ({v3['tasks']}, {a['tasks']} and {b['tasks']} tasks), so single tasks move the percentiles.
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
python3 docs/metrics/measure_progress.py --v3-events RC8_INSTANCE/logs/events.jsonl \\
  --v4-events V4_INSTANCE/logs/events.jsonl --repo CLONE_WITH_BOTH_BRANCHES --out docs/metrics
```

Requires Python 3 and Git, both event logs and a clone with `origin/develop/rc8` and `origin/develop/v4`. The script
only reads its inputs and writes the report files, charts and `data.json` (the period aggregates) under `--out`.
"""
    (out / 'README.md').write_text(md, encoding='utf-8')
    return md


def page(md, charts, out):
    """Standalone HTML version: same text, charts inline."""
    import re
    body, intable, inpre = [], False, False
    for line in md.splitlines():
        if line.startswith('```'):
            body.append('</pre>' if inpre else '<pre>'); inpre = not inpre; continue
        if inpre:
            body.append(esc(line)); continue
        if line.startswith('|'):
            cells = [c.strip() for c in line.strip('|').split('|')]
            if set(''.join(cells)) <= set('-:'):
                continue
            if not intable:
                body.append('<div class="t"><table><thead><tr>' + ''.join(f'<th>{esc(c)}</th>' for c in cells) + '</tr></thead><tbody>'); intable = True
            else:
                body.append('<tr>' + ''.join(f'<td>{esc(c)}</td>' for c in cells) + '</tr>')
            continue
        if intable:
            body.append('</tbody></table></div>'); intable = False
        m = re.match(r'!\[(.+)\]\((.+)\)', line)
        inline = lambda s: re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', re.sub(r'`(.+?)`', r'<code>\1</code>', esc(s)))
        if m:
            fig = '<figure>' + dict(charts)[m.group(2)] + '</figure>'
            if body and body[-1].startswith('<div class="charts">'):
                body[-1] = body[-1][:-6] + fig + '</div>'
            else:
                body.append('<div class="charts">' + fig + '</div>')
        elif line.startswith('### '):
            body.append(f'<h3>{inline(line[4:])}</h3>')
        elif line.startswith('## '):
            body.append(f'<h2>{inline(line[3:])}</h2>')
        elif line.startswith('# '):
            body.append(f'<h1>{inline(line[2:])}</h1>')
        elif line.startswith('- '):
            body.append(f'<li>{inline(line[2:])}')
        elif line.startswith('  ') and body:
            body[-1] += ' ' + inline(line.strip())
        elif line.strip():
            if body and body[-1].startswith('<p>'):
                body[-1] += ' ' + inline(line)
            else:
                body.append(f'<p>{inline(line)}')
    css = (":root{color-scheme:light dark;--bg:light-dark(#ffffff,#0a0d18);--ink:light-dark(#0b0d12,#e8ebf5);--mut:light-dark(#4a5163,#a3aac0);"
           "--zone:light-dark(#eef2ff,#141a2e);--line:light-dark(#d5dbef,#262e48);--blue:#1240e0}"
           ":root[data-theme=light]{color-scheme:light}:root[data-theme=dark]{color-scheme:dark}*{box-sizing:border-box;min-width:0}"
           "body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 Inter,-apple-system,'Segoe UI',Helvetica,Arial,sans-serif;overflow-x:clip}"
           "header{background:var(--blue);color:#fff;padding:36px 16px 30px}header div,main{max-width:1000px;margin:0 auto}"
           "h1{font:600 clamp(30px,5vw,46px)/1.05 'Space Grotesk',Inter,sans-serif;margin:0}header p{margin:10px 0 0;max-width:70ch;color:#dfe6ff}"
           "main{padding:8px 16px 64px}h2{font:600 24px/1.2 'Space Grotesk',Inter,sans-serif;margin:40px 0 12px;padding-top:14px;border-top:2px solid var(--ink)}"
           "h3{font:600 17px/1.3 'Space Grotesk',Inter,sans-serif;margin:26px 0 8px}p,li{max-width:75ch}li{margin:8px 0 8px 20px}"
           ".charts{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,440px),1fr));gap:16px}"
           "figure{margin:0;background:#fff;border:1px solid var(--line);padding:4px}figure svg{display:block;width:100%;height:auto}"
           ".t{overflow-x:auto;background:var(--zone);padding:4px 10px;margin:8px 0}table{border-collapse:collapse;font-size:14px;font-variant-numeric:tabular-nums;width:100%}"
           "th,td{border-bottom:1px solid var(--line);padding:7px 10px;text-align:right;white-space:nowrap}th:first-child,td:first-child{text-align:left}"
           "th{font-weight:600;color:var(--mut);white-space:normal;vertical-align:bottom}tr:last-child td{border-bottom:0}"
           "pre{background:var(--zone);padding:12px;overflow-x:auto;font-size:13px}code{overflow-wrap:anywhere;font-size:.92em}")
    h1 = body.pop(0)[4:-5]; lead = []
    while body and not body[0].startswith('<h2'):
        lead.append(body.pop(0)[3:])
    html_ = ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
             '<title>Orkestrator development metrics</title>'
             '<meta name="claude:search" content="A public report comparing the development process of Orkestrator 3.0 and 4.0: task size, work integrated per day, '
             'time to integration, validation time, review outcomes and where time went. Tables, static charts, method and limits, like an engineering datasheet.">'
             '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600&amp;family=Space+Grotesk:wght@600&amp;display=swap">'
             f'<style>{css}</style></head><body><header><div><h1>{h1}</h1>' + ''.join(f'<p>{x}</p>' for x in lead) + '</div></header><main>'
             + '\n'.join(body) + '</main></body></html>')
    (out / 'index.html').write_text(html_, encoding='utf-8')


def main():
    a = argparse.ArgumentParser()
    a.add_argument('--v3-events', required=True); a.add_argument('--v4-events', required=True)
    a.add_argument('--repo', required=True); a.add_argument('--out', required=True)
    args = a.parse_args()
    rows, missing = measure(args)
    out = Path(args.out)
    charts = write(rows, missing, out)
    page(report(rows, charts, out), charts, out)
    print(f'{len(rows)} periods, {len(charts)} charts written to {out}; tasks without commits: {missing or "none"}')


if __name__ == '__main__':
    main()
