"""A screen that updates itself while a person types (M01). See docs/V41-M01.md.

    with LiveView(overview) as view:            # overview() returns the text to show
        answer = view.ask('Your choice: ')

The keyboard and the window belong to the thread that calls ``ask``. The text comes from another thread, so a slow
or broken ``overview`` never holds back the keys. Without a full-screen terminal, ``ask`` prints plain text.
"""
import codecs
import collections
import os
import re
import sys
import threading
import time
import unicodedata

from ..core.history import _safe_text as hide_secrets      # the common filter, as in core/progress_report.py

POLL = 0.1            # seconds: how soon new data and a new window size are seen while nobody types
FALLBACK_SIZE = (80, 24)

_SEQUENCES = re.compile(
    r'(?:\x1b[\]PX^_]|[\x90\x98\x9d-\x9f])[^\x07\x1b\x9c\r\n]*(?:\x07|\x1b\\|\x9c)?'    # titles, links, device strings
    r'|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]'                                                # colours, cursor movements
    r'|\x1b[ -/]*[0-~]')


# --- text -----------------------------------------------------------------------------------------

def clean(text):
    """``text`` without anything that could move the cursor, change the window or reorder the letters."""
    text = _SEQUENCES.sub('', str(text)).replace('\r\n', '\n').replace('\r', '\n')
    return '\n'.join(''.join(_visible(c) for c in line.expandtabs()) for line in text.split('\n'))


def _visible(char):
    if char.isprintable():
        return '' if '\ufe00' <= char <= '\ufe0f' else char      # they change the width of the letter before
    return '' if unicodedata.category(char) == 'Cf' else ' '


def _width(char):
    return 0 if unicodedata.category(char) in ('Mn', 'Me') else 2 if unicodedata.east_asian_width(char) in 'WF' else 1


def _columns(text):
    return sum(map(_width, text))


def _fit(text, width):
    """As much of the start of ``text`` as fits in ``width`` columns."""
    used = 0
    for i, char in enumerate(text):
        used += _width(char)
        if used > width:
            return text[:i]
    return text


def _ago(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f'{seconds} s'
    if seconds < 3600:
        return f'{seconds // 60} min'
    return f'{seconds // 3600} h {seconds % 3600 // 60:02d} min'


def _write(stream, text):
    """Write now. EOFError if nobody can see it any more: then nobody can answer either."""
    try:
        try:
            stream.write(text)
        except UnicodeEncodeError:
            encoding = getattr(stream, 'encoding', None) or 'ascii'
            stream.write(text.encode(encoding, 'replace').decode(encoding))
        stream.flush()
    except (OSError, ValueError) as ex:
        raise EOFError('the output is closed') from ex


# --- the answer being typed -----------------------------------------------------------------------

class Editor:
    """One line of typed text and its cursor. Nothing else changes them."""

    def __init__(self):
        self.clear()

    def clear(self):
        self.text, self.cursor = '', 0

    def _replace(self, start, end, new=''):
        self.text = self.text[:start] + new + self.text[end:]
        self.cursor = start + len(new)

    def key(self, key):
        """Apply one key: a single character, or the name of a key."""
        at = self.cursor
        if key == '\t':
            key = ' '
        if len(key) == 1:
            if key.isprintable():
                self._replace(at, at, key)
        elif key == 'backspace':
            self._replace(max(0, at - 1), at)
        elif key == 'delete':
            self._replace(at, at + 1)
        elif key == 'left':
            self.cursor = max(0, at - 1)
        elif key == 'right':
            self.cursor = min(len(self.text), at + 1)
        elif key == 'home':
            self.cursor = 0
        elif key == 'end':
            self.cursor = len(self.text)
        elif key == 'delete-before':
            self._replace(0, at)
        elif key == 'delete-after':
            self._replace(at, len(self.text))
        elif key == 'delete-word':
            self._replace(len(re.sub(r'\S*\s*\Z', '', self.text[:at])), at)

    def show(self, prompt, width):
        """(what the line shows, column of the cursor) in ``width`` columns. A long answer scrolls sideways."""
        prompt = _fit(prompt, width * 2 // 3)
        room = width - _columns(prompt) - 1         # one column is for the cursor at the end of the text
        start = self.cursor
        used = 0
        while start and used + _width(self.text[start - 1]) <= room:
            start -= 1
            used += _width(self.text[start])
        return prompt + _fit(self.text[start:], room + 1), _columns(prompt) + used


_CONTROL_KEYS = {
    '\r': 'enter', '\n': 'enter', '\x7f': 'backspace', '\x08': 'backspace', '\x03': 'interrupt', '\x04': 'eof',
    '\x01': 'home', '\x05': 'end', '\x02': 'left', '\x06': 'right', '\x15': 'delete-before', '\x0b': 'delete-after',
    '\x17': 'delete-word', '\x0c': 'redraw'}
_SEQUENCE_KEYS = {'D': 'left', 'C': 'right', 'H': 'home', 'F': 'end', '1~': 'home', '7~': 'home', '4~': 'end',
                  '8~': 'end', '3~': 'delete'}
_KEY = re.compile(r'\x1b\[\[.'                               # function keys of the Linux console
                  r'|\x1b\[(?P<number>\d*)[0-?]*[ -/]*(?P<csi>[@-Z\\-~])'
                  r'|\x1b\[[0-?]*[ -/]*(?=[^ -~])'           # broken sequence: what follows is a key of its own
                  r'|\x1bO(?P<ss3>.)|\x1b[^\[O\x1b]|\x1b(?=\x1b)|(?P<char>[^\x1b])', re.DOTALL)


class KeyDecoder:
    """Characters of a terminal to keys. A sequence can arrive in pieces."""

    def __init__(self):
        self.rest = ''

    def feed(self, text):
        text, keys, at = self.rest + text, [], 0
        while at < len(text):
            found = _KEY.match(text, at)
            if not found:
                break
            at = found.end()
            char, final = found['char'], found['csi'] or found['ss3']
            if char:
                keys.append(_CONTROL_KEYS.get(char, char))
            elif final:
                key = _SEQUENCE_KEYS.get(found['number'] + '~' if final == '~' else final)
                if key:
                    keys.append(key)
        self.rest = text[at:]
        return keys

    def idle(self):
        """Nothing followed: it was the Esc key alone, not the start of a sequence."""
        self.rest = ''


# --- terminals ------------------------------------------------------------------------------------

class _Terminal:
    """Full screen on a real terminal. ``leave`` can be called at any moment and again after an interruption."""

    def __init__(self, stdin, stdout, size=None):
        self.stdin, self.stdout = stdin, stdout
        self._size = size or os.get_terminal_size
        self._screen = False
        self.keys = KeyDecoder()

    def enter(self):
        try:
            self._prepare()
            self._screen = True
            self.write('\x1b[?1049h\x1b[2J\x1b[H')
        except BaseException:
            self.leave()
            raise

    def leave(self):
        try:
            if self._screen:
                try:
                    self.write('\x1b[0m\x1b[2J\x1b[H\x1b[?1049l\x1b[?25h')
                except EOFError:
                    pass                 # the window is gone
                self._screen = False
        finally:
            self._restore()

    def write(self, text):
        _write(self.stdout, text)

    def size(self):
        """(columns, rows) of the window now."""
        try:
            columns, rows = self._size(self.stdout.fileno())
        except (AttributeError, OSError, ValueError):
            return FALLBACK_SIZE
        return (columns, rows) if columns > 0 and rows > 0 else FALLBACK_SIZE


class PosixTerminal(_Terminal):
    """Linux and macOS."""

    def __init__(self, stdin, stdout, size=None, termios=None, select=None, read=None):
        super().__init__(stdin, stdout, size)
        if termios is None:
            import termios
        if select is None:
            from select import select
        self.termios, self._select, self._read = termios, select, read or os.read
        self.fd = stdin.fileno()
        self._saved = None
        self._decoder = codecs.getincrementaldecoder('utf-8')('ignore')

    def _prepare(self):
        t = self.termios
        self._saved = t.tcgetattr(self.fd)
        mode = [list(v) if isinstance(v, list) else v for v in self._saved]
        mode[0] &= ~t.IXON                                 # Ctrl+S must not freeze the window
        mode[3] &= ~(t.ICANON | t.ECHO | t.IEXTEN)
        mode[6][t.VMIN], mode[6][t.VTIME] = 1, 0
        # Ctrl+C stays an interruption. Ctrl+Z and Ctrl+\ would leave the shell with a broken window.
        try:
            off = bytes([os.fpathconf(self.fd, 'PC_VDISABLE') & 0xff])
        except (AttributeError, OSError, ValueError):
            off = b'\0'
        mode[6][t.VSUSP] = mode[6][t.VQUIT] = off
        t.tcsetattr(self.fd, t.TCSADRAIN, mode)

    def _restore(self):
        if self._saved is None:
            return
        # Ctrl+C can break the wait of TCSADRAIN: TCSANOW does not wait.
        for when in (self.termios.TCSADRAIN, self.termios.TCSANOW):
            try:
                self.termios.tcsetattr(self.fd, when, self._saved)
                break
            except (self.termios.error, OSError):
                pass
        self._saved = None

    def read(self, timeout):
        """Keys pressed within ``timeout`` seconds, maybe none. EOFError when the terminal is gone."""
        try:
            if not self._select([self.fd], [], [], timeout)[0]:
                self.keys.idle()
                return []
            data = self._read(self.fd, 4096)
        except (OSError, ValueError) as ex:
            raise EOFError('the terminal is closed') from ex
        if not data:
            raise EOFError('the terminal is closed')
        return self.keys.feed(self._decoder.decode(data))


class WindowsTerminal(_Terminal):
    """Console of Windows 10 or later. Keys are read as console events: with ``msvcrt.getwch`` the letter "à" and the
    arrows start with the same code."""

    KEYS = {0x25: 'left', 0x27: 'right', 0x24: 'home', 0x23: 'end', 0x2e: 'delete'}
    ALT = 0x12

    def __init__(self, stdin, stdout, size=None, console=None):
        super().__init__(stdin, stdout, size)
        self.console = console or _Console(stdin, stdout)
        self._saved = None
        self._half = ''         # first half of a character that Windows sends as two events

    def _prepare(self):
        mode = self.console.output_mode()
        if mode is None or not self.console.has_keyboard():
            raise OSError('this is not a console')
        self._saved = mode
        if not self.console.set_output_mode(mode | 0x0001 | 0x0004):       # processed output, control sequences
            raise OSError('this console has no full-screen support')

    def _restore(self):
        if self._saved is not None:
            self.console.set_output_mode(self._saved)
            self._saved = None

    def read(self, timeout):
        events = self.console.read(timeout)
        if not events:
            self.keys.idle()
        keys, text = [], self._half
        self._half = ''
        for down, repeat, code, char in events:
            if not down and not (code == self.ALT and char):       # Alt+digits gives its letter when Alt goes up
                continue
            if char:
                text += chr(char) * max(1, repeat)
            elif code in self.KEYS:
                keys += self._typed(text) + [self.KEYS[code]] * max(1, repeat)
                text = ''
        if text and '\ud800' <= text[-1] <= '\udbff':
            text, self._half = text[:-1], text[-1]
        return keys + self._typed(text)

    def _typed(self, text):
        text = text.encode('utf-16-le', 'surrogatepass').decode('utf-16-le', 'ignore')
        return ['eof' if key == '\x1a' else key for key in self.keys.feed(text)]       # Ctrl+Z ends the input


def _input_record():
    import ctypes
    word, dword, boolean = ctypes.c_uint16, ctypes.c_uint32, ctypes.c_int32      # the sizes of Windows on any system

    class InputRecord(ctypes.Structure):
        """INPUT_RECORD with a KEY_EVENT_RECORD, its largest variant."""
        _fields_ = [('type', word), ('down', boolean), ('repeat', word), ('code', word), ('scan', word), ('char', word),
                    ('state', dword)]
    return InputRecord


class _Console:
    """The few console functions of Windows that are needed here."""

    def __init__(self, stdin, stdout):
        import ctypes
        import msvcrt
        from ctypes import wintypes
        self._ctypes, self._dword = ctypes, wintypes.DWORD
        self._api = ctypes.WinDLL('kernel32')
        self._in = wintypes.HANDLE(msvcrt.get_osfhandle(stdin.fileno()))
        self._out = wintypes.HANDLE(msvcrt.get_osfhandle(stdout.fileno()))
        self._records = (_input_record() * 128)()

    def _mode(self, handle):
        mode = self._dword()
        return mode.value if self._api.GetConsoleMode(handle, self._ctypes.byref(mode)) else None

    def output_mode(self):
        return self._mode(self._out)

    def has_keyboard(self):
        return self._mode(self._in) is not None

    def set_output_mode(self, mode):
        return bool(self._api.SetConsoleMode(self._out, self._dword(mode)))

    def read(self, timeout):
        """Key events within ``timeout`` seconds: (pressed, repetitions, key code, UTF-16 code or 0)."""
        waited = self._api.WaitForSingleObject(self._in, self._dword(int(timeout * 1000)))
        if waited == 0x102:             # WAIT_TIMEOUT
            return []
        count = self._dword()
        if waited != 0 or not self._api.ReadConsoleInputW(self._in, self._records, self._dword(len(self._records)),
                                                          self._ctypes.byref(count)):
            raise EOFError('the console is closed')
        return [(bool(r.down), r.repeat, r.code, r.char) for r in self._records[:count.value] if r.type == 1]


def open_terminal(stdin, stdout, platform=None, env=None):
    """The full-screen terminal for these streams, or None: then the view is plain text."""
    platform = sys.platform if platform is None else platform
    env = os.environ if env is None else env
    try:
        if not (stdin.isatty() and stdout.isatty()):
            return None
        if platform == 'win32':
            return WindowsTerminal(stdin, stdout)
        if env.get('TERM', '') in ('', 'dumb', 'unknown'):
            return None
        return PosixTerminal(stdin, stdout)
    except Exception:                    # not a real terminal, whatever it says
        return None


# --- the view -------------------------------------------------------------------------------------

class _Update:
    """One call of the data function, in its own thread. The result is read only after ``done``."""

    def __init__(self, source, started):
        self.source, self.started = source, started
        self.done = threading.Event()
        self.lines = self.error = None

    def __call__(self):
        try:
            text = clean(self.source()).rstrip()
            self.lines = text.split('\n') if text else []
        except BaseException as ex:      # also SystemExit: it must not end this thread in silence
            self.fail(ex)
        finally:
            self.done.set()

    def fail(self, ex):
        try:
            text = ' '.join(clean(hide_secrets(str(ex), None)).split())
        except Exception:
            text = ''
        self.error = text or type(ex).__name__


def _in_thread(update):
    # A daemon: a data function that never ends must not keep the program open.
    threading.Thread(target=update, name='live-view', daemon=True).start()


class LiveView:
    """``source()`` returns the text to show. It is called again ``interval`` seconds after it ended, never twice at
    the same time, always outside the thread that reads the keys. Use it with ``with``: the terminal is given back
    however the block ends."""

    def __init__(self, source, interval=5, stdin=None, stdout=None, *, terminal=None, platform=None, env=None,
                 clock=time.monotonic, start=_in_thread, plain_wait=3):
        self.source, self.interval = source, interval
        self.stdin = sys.stdin if stdin is None else stdin
        self.stdout = sys.stdout if stdout is None else stdout
        self.terminal = terminal or open_terminal(self.stdin, self.stdout, platform, env)    # None: plain text
        self.clock, self._start = clock, start
        self.plain_wait = plain_wait     # plain text: seconds given to the data function before the question
        self.editor = Editor()
        self._keys = collections.deque()
        self._entered = False
        self._update = None              # the call in progress
        self._wanted, self._due = True, 0
        self._lines, self._lines_at, self._error = [], None, None
        self._shown = self._window = self._cursor = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        """Give the terminal back. Ctrl+C in the middle does not stop it: it is raised at the end."""
        interrupted = None
        while self._entered:
            try:
                self.terminal.leave()
                self._entered = False
            except KeyboardInterrupt as ex:
                interrupted = ex
        if interrupted:
            raise interrupted

    # Same thing, for the middle of a session: the next ``ask`` goes back to the full screen.
    pause = close

    def refresh(self):
        """Ask for new data as soon as possible. A call already in progress does not count: it may have read the
        data before the change."""
        self._wanted = True

    # --- questions

    def ask(self, prompt='> ', notice=''):
        """The line typed by the person. ``notice`` is shown above the question. KeyboardInterrupt for Ctrl+C,
        EOFError when there is no more input."""
        prompt = ' '.join(clean(prompt).split('\n'))
        notice = clean(notice).rstrip()
        self.refresh()
        if not self._open():
            return self._ask_plain(prompt, notice)
        try:
            while True:
                while self._keys:
                    key = self._keys.popleft()
                    if key == 'enter':
                        answer = self.editor.text
                        self.editor.clear()
                        return answer
                    if key == 'interrupt':
                        raise KeyboardInterrupt
                    if key == 'eof':
                        if not self.editor.text:
                            raise EOFError
                        key = 'delete'
                    if key == 'redraw':
                        self._shown = None
                        self.refresh()
                    self.editor.key(key)
                self._work()
                self._draw(prompt, notice.split('\n') if notice else [])
                self._keys.extend(self.terminal.read(POLL))
        except KeyboardInterrupt:
            self.editor.clear()
            self._keys.clear()
            raise

    def _open(self):
        """True if the full screen is on. A terminal that refuses it gets plain text from now on."""
        if self.terminal is None or self._entered:
            return self._entered
        self._shown = None
        self._entered = True             # first: an interruption from here on must give the terminal back
        try:
            self.terminal.enter()
        except Exception:
            self.close()
            self.terminal = None
        return self._entered

    def _ask_plain(self, prompt, notice):
        for _ in range(2):               # the second time only if a call was already in progress
            self._work()
            if self._update is None:
                break
            self._update.done.wait(self.plain_wait)
        self._collect()
        status = self._status()
        lines = self._lines + ([] if status.startswith('Updated') else [status]) + ([notice] if notice else [])
        _write(self.stdout, ''.join(line + '\n' for line in lines))
        if self.stdin is sys.stdin and self.stdout is sys.stdout:
            return input(prompt)
        _write(self.stdout, prompt)
        line = self.stdin.readline()
        if not line:
            _write(self.stdout, '\n')
            raise EOFError
        answer = line.rstrip('\r\n')
        if not self._typed():
            _write(self.stdout, answer + '\n')       # nobody typed it: show it, so a scripted session reads well
        return answer

    def _typed(self):
        try:
            return self.stdin.isatty()
        except (AttributeError, ValueError, OSError):
            return False

    # --- data

    def _collect(self):
        update = self._update
        if update is None or not update.done.is_set():
            return
        self._update, self._error = None, update.error
        self._due = self.clock() + self.interval
        if update.error is None:
            # The age counts from the start of the call: the view never looks newer than its data.
            self._lines, self._lines_at = update.lines, update.started

    def _work(self):
        """Take the data that is ready and start the next call when it is time. Never waits."""
        self._collect()
        if self._update is None and (self._wanted or self.clock() >= self._due):
            self._wanted = False
            update = self._update = _Update(self.source, self.clock())
            try:
                self._start(update)
            except Exception as ex:      # no more threads: try again later
                update.fail(ex)
                update.done.set()
            self._collect()

    def _status(self):
        now = self.clock()
        shown = '' if self._lines_at is None else f'Showing the view from {_ago(now - self._lines_at)} ago.'
        if self._error is not None:
            return f'{shown or "Nothing to show yet."} Could not update it: {self._error}'
        if self._update and now - self._update.started >= max(1, self.interval):
            return (f'{shown or "Nothing to show yet."} The update is taking long '
                    f'({_ago(now - self._update.started)}).')
        return f'Updated {_ago(now - self._lines_at)} ago' if shown else 'Loading...'

    # --- drawing

    def _frame(self, prompt, notice, columns, rows):
        """(the lines of the window, column of the cursor). The last line is the question; the others give way."""
        width = max(1, columns - 1)      # a full line would make some terminals scroll
        bottom = ([self._status()] + notice)[:rows - 1]
        room = rows - 1 - len(bottom)
        lines = self._lines
        if len(lines) > room:
            hidden = len(lines) - room + 1
            lines = lines[:room - 1] + [f'... {hidden} more lines: make the window taller to see them'] if room else []
        lines = lines + [''] * (room - len(lines))
        question, cursor = self.editor.show(prompt, width)
        return [_fit(line, width) for line in lines + bottom] + [question], cursor

    def _draw(self, prompt, notice):
        """Write only the lines that changed, then put the cursor back in the answer."""
        window = self.terminal.size()
        frame, cursor = self._frame(prompt, notice, *window)
        old = self._shown if window == self._window else None
        if frame == old and cursor == self._cursor:
            return
        out = ['\x1b[?25l' if old else '\x1b[?25l\x1b[2J']
        out += [f'\x1b[{i};1H{line}\x1b[K' for i, line in enumerate(frame, 1) if not old or old[i - 1] != line]
        out.append(f'\x1b[{len(frame)};{cursor + 1}H\x1b[?25h')
        self._shown = None               # if the writing breaks off, the next one draws everything
        self.terminal.write(''.join(out))
        self._shown, self._window, self._cursor = frame, window, cursor
