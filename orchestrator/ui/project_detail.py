"""One project in detail (M04): its tasks, its activity as it happens, its report, its reviews and its questions.

``ProjectDetail`` stays on the folder it was given and only reads it. It knows nothing about the keyboard: the menu
gives it the names of the keys (``handle``) and shows what it returns (``screen``); ``run`` is that loop.
``ActivityLog`` follows ``logs/activity.log`` with a limited amount of memory, also when the file is rotated.
"""
import collections
import os
import re
from pathlib import Path

from ..core import progress_report as pr
from ..core.questions import upgrade
from . import progress, sessions, term

CHUNK_BYTES = 64 * 1024             # read at a time; a longer line is cut
TAIL_BYTES = 256 * 1024             # end of the log shown at the beginning; also the most that one call reads
KEEP_LINES = 2000                   # lines of the activity kept in memory
LINE_CHARS = 4096                   # longest line kept
SHOWN_CHARS = 2000                  # longest line shown
ANCHOR_BYTES = 256                  # what was read last: it recognises the file after a rotation
ROUNDS = 8                          # calls to the log in one refresh, so that the keyboard is never kept waiting
REVIEW_BYTES = 64 * 1024            # part of a review report that is read: the verdict and the summary come first
REFRESH_SECONDS = 5

VIEWS = (('tasks', 'Tasks'), ('activity', 'Activity'), ('report', 'Report'), ('reviews', 'Reviews'),
         ('questions', 'Questions'))
NAMES = tuple(name for name, _ in VIEWS)
BACK = ('q', 'esc', '0')


# --- the activity log ----------------------------------------------------------------------------

_ROTATED = re.compile(r'(?i)activity(?!\.log$).*\.log(?!.*\.(?:gz|bz2|xz|zst|zip|lock|tmp)$).*')


def _key(st, path):
    """What stays the same when a file is renamed. Some network drives do not say it: then the name counts."""
    return (st.st_dev, st.st_ino) if st.st_ino else str(path)


def _line(raw):
    text = raw.decode('utf-8', 'replace').rstrip('\r')
    if len(text) <= LINE_CHARS:
        return text
    # Whole words only: half a password would not be recognised by the filter.
    head, space, _ = text[:LINE_CHARS].rpartition(' ')
    return head + ' ...' if space else '(a line that is too long to be shown)'


class ActivityLog:
    """New lines of ``logs/activity.log``, each one once and in order. The file is never kept open (Windows could not
    rename it) and only complete lines are taken. When the file is no longer the one being read, the rest of it is
    looked for among the rotated files (``logs`` and ``logs/archive``), then the later ones, then the new file."""

    def __init__(self, instance):
        self.folder = Path(instance) / 'logs'
        self.path = self.folder / 'activity.log'
        self.open()

    def open(self):
        """Start again near the end of the log."""
        self.ident = None           # the file being read; None: whatever ``activity.log`` is
        self.position = 0
        self.anchor = b''           # the bytes just before ``position``
        self.skipping = False       # inside a line that is too long
        self.behind = True          # there may be more to read now
        self.earlier = False        # the log has lines before the first one read
        self.trouble = False        # the log cannot be read now
        self.known = set()          # rotated files that need no reading
        self.ready = False
        try:
            self._open()
            self.ready = True
        except OSError:
            self.trouble = True

    def _open(self):
        self.known = {key for key, _ in self._rotated()}
        try:
            with open(self.path, 'rb') as f:
                st = os.fstat(f.fileno())
                start = max(0, st.st_size - TAIL_BYTES)
                if start:
                    f.seek(start - 1)
                    data = f.read(TAIL_BYTES + 1)
                    end = data.find(b'\n') + 1
                    self.skipping = not end
                    self.position = start - 1 + (end or len(data))
                    self.anchor = data[:end or len(data)][-ANCHOR_BYTES:]
                    self.earlier = True
                self.ident = _key(st, self.path)
        except FileNotFoundError:
            pass

    def read(self, limit):
        """At most ``limit`` new lines. ``behind`` then says whether it is worth asking again now."""
        out, budget = [], TAIL_BYTES
        if not self.ready:
            self.open()
        self.trouble = not self.ready
        self.behind = self.ready
        try:
            while self.behind and len(out) < limit and budget > 0:
                step = self._step(limit - len(out))
                if step is None:
                    self.behind = False
                else:
                    out += step[0]
                    budget -= step[1] or CHUNK_BYTES
        except OSError:                 # in use by another program: the position did not move, so nothing is lost
            self.behind, self.trouble = False, True
        return out

    def _rotated(self):
        """[(key, path)] of the rotated files, oldest first."""
        out = []
        for folder in (self.folder, self.folder / 'archive'):
            try:
                names = [n for n in os.listdir(folder) if _ROTATED.fullmatch(n)]
            except (FileNotFoundError, NotADirectoryError):
                continue
            for name in names:
                path = folder / name
                try:
                    if path.is_symlink() or not path.is_file():
                        continue                # a link could lead to another project
                    st = os.stat(path)
                except FileNotFoundError:
                    continue
                out.append((st.st_mtime_ns, name, _key(st, path), path))
        return [(key, path) for _, _, key, path in sorted(out, key=lambda x: x[:2])]

    def _more(self, path, adopt=False):
        """(key, next bytes, whether they reach the end) if ``path`` is the file being read, else None."""
        with open(path, 'rb') as f:
            st = os.fstat(f.fileno())
            key = _key(st, path)
            if st.st_size < self.position or not (self.anchor or key == self.ident or adopt):
                return None
            f.seek(self.position - len(self.anchor))
            if f.read(len(self.anchor)) != self.anchor:
                return None                     # emptied and written again, or another file
            data = f.read(CHUNK_BYTES)
            return key, data, self.position + len(data) >= st.st_size

    def _step(self, limit):
        """(lines, bytes used), or None when there is nothing more to read now."""
        rotated, missing, found, current = self._rotated(), False, None, False
        waiting = [key for key, _ in rotated if key not in self.known]
        if self.ident is not None or not waiting:
            try:
                found = self._more(self.path, adopt=self.ident is None)
                current = found is not None
            except FileNotFoundError:
                missing = True                  # between the rotation and the first new line
        if current:
            if self.ident is None and any(key not in self.known for key, _ in self._rotated()):
                return [], 0                    # rotated in this very moment: that file comes first
            # Listed before the file was opened, so they are all older than it.
            self.known = {key for key, _ in rotated}
        elif self.ident is not None:
            for key, path in sorted(reversed(rotated), key=lambda x: x[0] != self.ident):
                try:
                    found = self._more(path)
                except FileNotFoundError:
                    continue
                if found:
                    break
        if found:
            self.ident, data, whole = found
            lines, used = self._cut(data, limit, last=whole and not current)
            if used:
                self.position += used
                self.anchor = (self.anchor + data[:used])[-ANCHOR_BYTES:]
                return lines, used
            if current:
                return None
            self.known.add(self.ident)
        # The file is finished, or it is no longer there.
        later = next((key for key, _ in rotated if key not in self.known), None)
        if later is None and missing:
            return None
        self.ident, self.position, self.anchor, self.skipping = later, 0, b'', False
        return [], 0

    def _cut(self, data, limit, last):
        """The complete lines of ``data`` and how many bytes they take. ``last``: the file does not grow any more."""
        lines, used = [], 0
        if self.skipping:
            used = data.find(b'\n') + 1
            if not used:
                return [], len(data)
            self.skipping = False
        while len(lines) < limit:
            end = data.find(b'\n', used)
            if end < 0:
                break
            lines.append(_line(data[used:end]))
            used = end + 1
        else:
            return lines, used
        if used < len(data) and (last or (not used and len(data) == CHUNK_BYTES)):
            lines.append(_line(data[used:]))
            self.skipping = not last
            used = len(data)
        return lines, used


class Activity:
    """What the person sees of the log: the newest lines, or a place where they stopped to read.

    Lines have a number that never changes: ``start`` is the first one in memory, ``end`` comes after the last one,
    ``top`` is the first one on the screen, None while the newest ones are followed. While it is stopped, only lines
    above ``top`` leave the memory; when there is no more room the rest waits in the file."""

    def __init__(self, instance):
        self.log = ActivityLog(instance)
        self.lines, self.start, self.top = collections.deque(), 0, None
        self.earlier = self.log.earlier
        self.pull()

    @property
    def end(self):
        return self.start + len(self.lines)

    def pull(self):
        from .commands import _noise
        for _ in range(ROUNDS):
            room = KEEP_LINES if self.top is None else KEEP_LINES - (self.end - self.top)
            if room <= 0:
                return
            self.lines.extend(x for x in self.log.read(room) if x.strip() and not _noise(x))
            self.earlier = self.earlier or self.log.earlier
            while len(self.lines) > KEEP_LINES:
                self.lines.popleft()
                self.start += 1
                self.earlier = True
            if not self.log.behind:
                return

    def newest(self):
        """Back to the last lines. With too much to read in between, it goes on from the end of the log."""
        self.top = None
        self.pull()
        if self.log.behind:
            self.start, self.lines = self.end, collections.deque()
            self.log.open()
            self.pull()

    def back(self, end, rows, height):
        """The first line of a page that finishes before ``end``. ``rows(n)``: rows taken by line ``n``."""
        used, n = 0, end
        while n > self.start:
            used += rows(n - 1)
            if used > height and n < end:
                break
            n -= 1
        return n

    def forward(self, top, rows, height):
        """The first line after a page that begins with ``top``."""
        used, n = 0, top
        while n < self.end:
            used += rows(n)
            if used > height and n > top:
                break
            n += 1
        return n


# --- text ----------------------------------------------------------------------------------------

def wrap(text, width):
    """``text`` in rows of at most ``width`` columns; the later ones are indented."""
    indent = ' ' * min(len(text) - len(text.lstrip(' ')) + 2, width // 2)
    out = []
    while pr._columns(text) > width:
        used = cut = 0
        while used + pr._width(text[cut]) <= width:
            used += pr._width(text[cut])
            cut += 1
        cut = max(cut, len(indent) + 1 if out else 1)       # always something, also in a very narrow window
        space = text.rfind(' ', len(text) - len(text.lstrip(' ')) + 1, cut + 1)
        cut = space if space > 0 else cut
        out.append(text[:cut].rstrip())
        text = indent + text[cut:].lstrip(' ')
    return out + [text]


_PAINT = re.compile(r'\033\[(\d+)m')
_LEVELS = {str(code): level for level, code in pr.COLORS.items() if code}


def _report_rows(text):
    """The lines of ``render_terminal`` with their level in place of the colours."""
    for line in text.splitlines():
        code = next((c for c in _PAINT.findall(line) if c != '0'), None)
        yield _PAINT.sub('', line), _LEVELS.get(code)


# --- the project ---------------------------------------------------------------------------------

_REVIEW_WHO = re.compile(r'\((.+)\)\s*$')
_REVIEW_FIELD = re.compile(r'- (Task|UTC|Verdict|Verdetto):\s*(.+)')
_SECOND = re.compile(r'(?i)#+\s*automatic second review')
_LATER = re.compile(r'(?i)#+\s*review after the merge')
# Reviews without a report of their own: only the state of the task tells them.
_NO_REPORT = ('skipped', 'still to do', 'it could not be done', 'asked to')


def _english(q):
    """A question in the words of this version; one with damaged parts is shown as it is."""
    try:
        return upgrade(q)
    except (TypeError, ValueError, KeyError, AttributeError):
        return q


class ProjectDetail:
    """The five views of the project in ``instance``, and of no other one."""

    def __init__(self, ctx, instance, view='tasks'):
        self.ctx, self.instance = ctx, Path(os.path.abspath(instance))
        self.clean = pr._Cleaner(ctx.home)
        self.activity = Activity(self.instance)
        self.rows = {}              # view: ([(text, level)], when it was made)
        self.offset = dict.fromkeys(NAMES, 0)
        self.size = (80, 18)        # columns and rows of the text, as last shown
        self.reviews_read = {}      # what the report of each review says: {path: (version, review)}
        self.name = None
        self.show(view)

    # what is shown
    def present(self):
        """False if the project was moved or deleted: the menu says so and never takes another one in its place."""
        return (self.instance / 'project.json').is_file()

    def show(self, view):
        if view not in NAMES:
            raise ValueError(f'unknown view {view!r}')
        self.view = view
        if view != 'report' or view not in self.rows:
            self._build(view)

    def tick(self):
        """Take what is new. The report is made only when it is asked: it needs the whole history of the project."""
        self.activity.pull()
        if self.view in ('activity', 'report') or self.offset[self.view]:
            return                  # a list that is being read does not move under the eyes
        if abs(self.ctx.now() - self.rows[self.view][1]) >= REFRESH_SECONDS:
            self._build(self.view)

    @property
    def behind(self):
        """True if there is more to show at once, without waiting."""
        return self.activity.top is None and self.activity.log.behind

    def _model(self):
        # Without times and summary the technical log is not read: this can be done every few seconds.
        model = pr.collect_all([self.instance], self.ctx.now, self.ctx.tz, home=self.ctx.home, changed_files=None,
                               times=False, settings=sessions.effective_settings,
                               engine_state=lambda instance: progress.engine_state(instance, self.ctx))['projects'][0]
        self.name = model['project']
        return model

    def _build(self, view):
        if view == 'activity':
            if self.name is None:
                self._model()
            return
        try:
            rows = list(getattr(self, f'_{view}')())
        except OSError as ex:
            from .commands import computer_reason
            rows = [(f'This cannot be read now: {computer_reason(ex)}. Press R to try again.', 'WARN')]
        self.rows[view] = rows, self.ctx.now()

    def _tasks(self):
        model = self._model()
        tasks, done = pr._in_order(model), model['progress']
        yield from ((f'Note: {x}', 'WARN') for x in model['problems'])
        if not tasks:
            yield 'This project has no tasks yet.', None
            return
        yield pr.progress_bar(done['done'], done['total']), 'OK'
        yield '', None
        ids = max(pr._columns(t['id']) for t in tasks)
        priorities = max(pr._columns(t['priority']) for t in tasks)
        yield from (pr._screen_task(t, ids, priorities) for t in tasks)

    def _report(self):
        model = progress.collect(self.ctx, [self.instance])
        self.name = model['project']
        return _report_rows(pr.render_terminal(model, color=True))

    # reviews
    def _reviews(self):
        """Every review, the newest first. The state of a task keeps only the last one: the others are in the reports."""
        model = self._model()
        titles = {t['id']: t['title'] for t in model['tasks']}
        found, notes = self._review_files(), []
        for t in pr._in_order(model):
            if not any(x['task'] == t['id'] for x in found):
                lines = pr._review_lines(t, str)
            else:
                lines = [(f"{x['title']}: {x['text']}", x['level']) for x in t['other_reviews']
                         if x['text'].startswith(_NO_REPORT)]
            notes += [(f"  {t['id']}  {text}", level) for text, level in lines]
        if not found and not notes:
            yield 'No reviews yet.', None
            return
        for x in found:
            title = titles.get(x['task'])
            yield (f"{x['at'] or 'date not known'}  Task {x['task']}" + (f' "{title}"' if title else '')
                   + f": {x['kind']}: {x['verdict'] or 'result not known'}" + (f" ({x['who']})" if x['who'] else ''),
                   'OK' if x['verdict'] == 'approved' else 'WARN')
            if x['summary']:
                yield f"     {x['summary']}", None
        if notes:
            yield from [('', None)] * bool(found)
            yield 'From the state of the tasks:', None
            yield from notes

    def _review_files(self):
        folder, read, out = self.instance / 'reports' / 'gates', {}, []
        for path in sorted(folder.glob('*/*.md')):
            try:
                st = os.stat(path)
                version = st.st_mtime_ns, st.st_size
                old = self.reviews_read.get(path)
                if old and old[0] == version:
                    review = old[1]
                elif path.resolve().is_relative_to(self.instance.resolve()):
                    with open(path, 'rb') as f:
                        review = self._review(path, f.read(REVIEW_BYTES).decode('utf-8', 'replace'))
                else:
                    continue                    # a link to the files of something else
            except FileNotFoundError:
                continue
            read[path] = version, review
            out.append(review)
        self.reviews_read = read
        return sorted(out, key=lambda x: x['order'], reverse=True)

    def _review(self, path, text):
        text = text.replace('\r\n', '\n')
        head = text.strip().split('\n\n', 2)[:2]
        first = head[0].splitlines()[0] if head[0] else ''
        fields = dict(m.groups() for m in map(_REVIEW_FIELD.match, '\n'.join(head).splitlines()) if m)
        verdict = fields.get('Verdict') or fields.get('Verdetto')
        who, at = _REVIEW_WHO.search(first), pr._epoch(fields.get('UTC', '').strip() or None)
        return {'task': self.clean(fields.get('Task') or path.parent.name, 80, one_line=True),
                'kind': 'second review' if _SECOND.match(first) else 'later review' if _LATER.match(first) else 'review',
                'who': self.clean(who.group(1), 80, one_line=True) if who else None,
                'verdict': pr._verdict(verdict.strip().strip('*'), self.clean) if verdict else None,
                'at': pr.local_time(at, self.ctx.tz), 'order': (at or 0, path.name),
                'summary': pr._review_summary(text, self.clean)}

    # questions
    def _questions(self):
        """Every question with its answer: first those that wait, then the newest."""
        reader = pr._Reader(self.instance)
        items = reader.json('questions/questions.json', {}, 'The questions (questions/questions.json)').get('items')
        if self.name is None:
            self._model()
        yield from ((f'Note: {x}', 'WARN') for x in reader.problems)
        items = [_english(q) for q in pr._list(items) if isinstance(q, dict)]
        if not items and not reader.problems:
            yield 'No questions yet.', None
        tz, one = self.ctx.tz, lambda value, limit=pr.TEXT_LIMIT: self.clean(value, limit, one_line=True)
        for q in sorted(reversed(items), key=lambda q: q.get('status') != 'open'):
            waiting, task = q.get('status') == 'open', one(q.get('task'), 80)
            yield (f"{one(q.get('id'), 40) or '-'}  {f'Task {task}' if task else 'General'}  "
                   f"(asked {pr.local_time(q.get('created'), tz) or 'on a date not known'})"
                   + (': waiting for your answer' if waiting else ''), 'QUESTION' if waiting else None)
            yield f"     {one(q.get('problem')) or '-'}", None
            if waiting:
                for n, choice in enumerate(pr._list(q.get('alternatives')), 1):
                    yield f'       {n}. {one(choice, 300)}', None
                yield f"     Answer with: ork answer {one(q.get('id'), 40)} \"your answer\"", None
                continue
            at = pr.local_time(q.get('answered_at'), tz)
            if q.get('status') == 'answered':
                yield f"     Answer{f' ({at})' if at else ''}: {one(q.get('answer')) or '-'}", 'OK'
            else:
                why = one(q.get('decision'))
                yield f"     Closed without an answer{f' ({at})' if at else ''}" + (f': {why}' if why else ''), None

    # the screen
    def _wrapped(self, n):
        from .commands import _level
        text = self.clean(self.activity.lines[n - self.activity.start], SHOWN_CHARS, one_line=True)
        level = _level(text)
        return [(row, level) for row in wrap(text, self.size[0])]

    def _count(self, n):
        return len(self._wrapped(n))

    def _body(self):
        """(rows of the present view, the line that says where one is)."""
        width, height = self.size
        if self.view == 'activity':
            return self._activity_body()
        rows = [(row, level) for text, level in self.rows[self.view][0] for row in wrap(text, width)]
        offset = self.offset[self.view] = max(0, min(self.offset[self.view], len(rows) - height))
        left = len(rows) - offset - height
        where = f'{left} more row(s) below.' if left > 0 else 'End of the list.' if offset else ''
        if offset and self.view != 'report':
            where += ' Not updated while you read: press Home for the latest.'
        elif self.view == 'report':
            where = f'Made at {pr.local_time(self.rows["report"][1], self.ctx.tz)}. Press R to make it again. ' + where
        return rows[offset:offset + height], where.strip()

    def _activity_body(self):
        act, height = self.activity, self.size[1]
        top = act.back(act.end, self._count, height) if act.top is None else act.top
        after = act.forward(top, self._count, height)
        rows = [row for n in range(top, after) for row in self._wrapped(n)][:height]
        if act.log.trouble:
            return rows, 'The activity log cannot be read now. Trying again.'
        if not act.lines:
            return [('No activity yet.', None)], ''
        if act.top is None:
            return rows, 'Following the newest lines.'
        left = act.end - after
        where = f'Paused. {left}{" or more" if act.log.behind else ""} line(s) below.'
        if top == act.start and act.earlier:
            where += f' Earlier lines are in {Path("logs") / "activity.log"}.'
        return rows, where

    def frame(self, width, height):
        """[(text, level)]: at most ``height`` rows of ``width`` columns."""
        width, height = max(10, width), max(6, height)
        self.size = width, height - 5
        rows, where = self._body()
        tabs = '  '.join(f'[{n} {title}]' if name == self.view else f'{n} {title}'
                         for n, (name, title) in enumerate(VIEWS, 1))
        keys = 'Up/Down, PgUp/PgDn: scroll'
        keys += ('  Space: ' + ('pause' if self.activity.top is None else 'newest lines') if self.view == 'activity'
                 else '  R: update') + '  Q: back'
        out = [(f'Project: {self.name}', None), (tabs, None), ('', None), *rows]
        out += [('', None)] * (height - 2 - len(out)) + [(where, None), (keys, None)]
        return [(pr._cut(text, width), level) for text, level in out]

    def screen(self, width, height, color=False):
        """The frame as one text, with the colours of ``ork progress``."""
        out = []
        for text, level in self.frame(width, height):
            code = pr.SCREEN_COLORS.get(level) if color and text else None
            out.append(''.join(f'\033[{c}m' for c in code.split(';')) + text + '\033[0m' if code else text)
        return '\n'.join(out) + '\n'

    # keys
    def handle(self, key):
        """Do what a key asks: 1-5, tab, up, down, pageup, pagedown, home, end, space, r. False: go back."""
        key = ' ' if key == ' ' else str(key).strip().lower()
        if key in BACK:
            return False
        if key in ('1', '2', '3', '4', '5'):
            self.show(NAMES[int(key) - 1])
        elif key == 'tab':
            self.show(NAMES[(NAMES.index(self.view) + 1) % len(NAMES)])
        elif key == 'r':
            self._build(self.view)
        elif self.view == 'activity':
            self._scroll_activity(key)
        else:
            page = max(1, self.size[1] - 1)
            step = {'up': -1, 'down': 1, 'pageup': -page, 'pagedown': page}.get(key, 0)
            if key == 'end':
                self.offset[self.view] = sum(len(wrap(text, self.size[0])) for text, _ in self.rows[self.view][0])
            elif key == 'home':
                self.offset[self.view] = 0
            self.offset[self.view] = max(0, self.offset[self.view] + step)
            self._body()                        # never past the end
            if key == 'home' and self.view != 'report':
                self._build(self.view)
        return True

    def _scroll_activity(self, key):
        act, height = self.activity, self.size[1]
        following = act.top is None
        if key == 'end' or (key in (' ', 'space') and not following):
            act.newest()
            return
        if key not in (' ', 'space', 'up', 'down', 'pageup', 'pagedown', 'home') or not act.lines:
            return
        if following:
            if key in ('down', 'pagedown'):
                return
            act.top = act.back(act.end, self._count, height)
        if key == 'up':
            act.top = max(act.start, act.top - 1)
        elif key == 'pageup':
            act.top = act.back(act.top, self._count, height)
        elif key == 'home':
            act.top = act.start
        elif key in ('down', 'pagedown'):
            after = act.forward(act.top, self._count, height)
            if after >= act.end:                # the last line is on the screen: is there anything after it?
                act.pull()
                if after >= act.end and not act.log.behind:
                    act.top = None
                    return
            act.top = after if key == 'pagedown' and after < act.end else min(act.top + 1, act.end - 1)
            act.pull()                          # room was made for lines that waited in the file


def run(ctx, instance, read_key, view='tasks', seconds=1.0):
    """Show the project until the person goes back. ``read_key(seconds)`` waits at most that long and gives the name
    of a key (see ``ProjectDetail.handle``) or None; EOFError when there is no keyboard any more."""
    from .commands import Stop
    detail = None
    window, color = term.can_redraw(ctx.stdout, ctx.env), pr.use_color(ctx.stdout, ctx.env)
    last = size = None
    try:
        while not ctx.output_closed:
            if detail is None:
                detail = ProjectDetail(ctx, instance, view)
            else:
                detail.tick()
            if not detail.present():
                raise Stop(f'The project is no longer in {detail.instance}: it was moved or deleted. Choose a project '
                           'again.', 1)
            before, size = size, ctx.window_size()
            text = detail.screen(size[0], size[1] - 1, color)
            if text != last or size != before:
                ctx.write(term.redraw(text, size != before) if window else text, end='')
                last = text
            key = read_key(0 if detail.behind else seconds)
            if key is not None and not detail.handle(key):
                break
    except (EOFError, KeyboardInterrupt):
        ctx.write('')
    return 0
