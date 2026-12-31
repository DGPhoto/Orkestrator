"""The live view on simulated terminals (POSIX and Windows): no real terminal, console or clock."""
import io
import re
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from orchestrator.ui.live_view import (Editor, KeyDecoder, LiveView, PosixTerminal, WindowsTerminal, _input_record,
                                       clean, open_terminal)


class Screen(io.StringIO):
    """A window that understands the few sequences the view writes. Any other one is an error."""
    encoding = 'utf-8'

    def __init__(self, columns=60, rows=8):
        super().__init__()
        self.columns, self.rows = columns, rows
        self.full = False
        self.cursor_visible = True
        self.normal = []                    # text written outside the full screen
        self.wipe()
        self.broken = None                  # exception raised by the next write

    def wipe(self):
        self.cells = {}
        self.x = self.y = 0

    def resize(self, columns, rows):
        """Like a real window: what was drawn is moved around, so the old picture is worth nothing."""
        self.columns, self.rows = columns, rows
        self.cells = {(y, x): '#' for y in range(rows) for x in range(columns)}

    def fileno(self):
        return -1

    def isatty(self):
        return True

    def write(self, text):
        if self.broken:
            ex, self.broken = self.broken, None
            raise ex
        for part in re.findall(r'\x1b\[[?0-9;]*[A-Za-z]|[^\x1b]|\x1b', text):
            if len(part) == 1:
                if not part.isprintable() and part != '\n':
                    raise AssertionError(f'control character on the screen: {part!r}')
                if not self.full:
                    self.normal.append(part)
                    continue
                if part == '\n' or self.x >= self.columns or self.y >= self.rows:
                    raise AssertionError('written outside the window')
                self.cells[self.y, self.x] = part
                self.x += 1
                continue
            body, final = part[2:-1], part[-1]
            if body == '?1049':
                self.full = final == 'h'
            elif body == '?25':
                self.cursor_visible = final == 'h'
            elif final == 'H':
                self.y, self.x = (int(n) - 1 for n in (body or '1;1').split(';'))
            elif part == '\x1b[2J':
                self.cells = {}
            elif part == '\x1b[K':
                self.cells = {at: c for at, c in self.cells.items() if at[0] != self.y or at[1] < self.x}
            elif part != '\x1b[0m':
                raise AssertionError(f'unknown sequence {part!r}')
        return len(text)

    def lines(self):
        return [''.join(self.cells.get((y, x), ' ') for x in range(self.columns)).rstrip() for y in range(self.rows)]

    def size(self, fd):
        return self.columns, self.rows


class FakeTermios:
    error = type('error', (Exception,), {})
    IXON, ICANON, ECHO, IEXTEN, ISIG = 1, 2, 4, 8, 16
    VMIN, VTIME, VSUSP, VQUIT, VINTR = range(5)
    TCSADRAIN, TCSANOW = 'drain', 'now'

    def __init__(self):
        self.mode = [0xff, 0, 0, 0xff, 0, 0, [b'\x04', b'\0', b'\x1a', b'\x1c', b'\x03']]
        self.original = self.copy()
        self.fail = []                      # exceptions raised by the next changes

    def copy(self):
        return self.mode[:6] + [list(self.mode[6])]

    def tcgetattr(self, fd):
        return self.copy()

    def tcsetattr(self, fd, when, mode):
        if self.fail:
            raise self.fail.pop(0)
        self.mode = mode


class Script:
    """What happens while the view waits for keys: text is typed, functions are called, '' is a quiet moment."""

    def __init__(self, steps):
        self.steps = list(steps)

    def next(self):
        if not self.steps:
            raise AssertionError('the view waits for keys that never come')
        step = self.steps.pop(0)
        if callable(step):
            step()
            return ''
        return step


class Posix:
    platform = 'linux'
    KEYS = dict(left='\x1b[D', right='\x1b[C', home='\x1b[H', end='\x1b[F', delete='\x1b[3~', backspace='\x7f')

    def __init__(self, screen, script):
        self.termios = FakeTermios()
        self.script = script
        self.data = b''
        self.terminal = PosixTerminal(SimpleNamespace(fileno=lambda: -1), screen, screen.size, self.termios,
                                      self.select, lambda fd, size: self.data)

    def select(self, reading, writing, errors, timeout):
        self.data = self.script.next().encode()
        return (reading if self.data else []), [], []

    def restored(self):
        return self.termios.mode == self.termios.original


class Windows:
    platform = 'win32'
    CODES = dict(left=0x25, right=0x27, home=0x24, end=0x23, delete=0x2e)
    KEYS = {**{name: f'<{name}>' for name in CODES}, 'backspace': '\x08'}

    def __init__(self, screen, script):
        self.script = script
        self.mode, self.supported = 3, True
        self.changes = []
        self.terminal = WindowsTerminal(None, screen, screen.size, console=self)

    def output_mode(self):
        return self.mode

    def has_keyboard(self):
        return True

    def set_output_mode(self, mode):
        self.changes.append(mode)
        if mode & 4 and not self.supported:
            return False
        self.mode = mode
        return True

    def read(self, timeout):
        events = []
        for name, text in re.findall(r'<(\w+)>|([^<])', self.script.next()):
            if name:
                pairs = [(self.CODES[name], 0)]
            else:
                data = text.encode('utf-16-le')
                pairs = [(0, int.from_bytes(data[i:i + 2], 'little')) for i in range(0, len(data), 2)]
            for code, char in pairs:
                events += [(True, 1, code, char), (False, 1, code, char)]
        return events

    def restored(self):
        return self.mode == 3


class Data:
    """The data function, and the thread that would run it: ``finish`` ends the call in progress."""

    def __init__(self, text='the view'):
        self.text, self.calls, self.pending = text, 0, []

    def __call__(self):
        self.calls += 1
        if isinstance(self.text, BaseException):
            raise self.text
        return self.text

    def finish(self):
        self.pending.pop(0)()


class ViewCases:
    """The same behaviour on both systems."""
    System = None

    def setUp(self):
        self.now = 1000.0
        self.screen = Screen()
        self.script = Script([])
        self.system = self.System(self.screen, self.script)
        self.keys = self.system.KEYS
        self.data = Data()
        self.view = self.open()

    def open(self, manual=False, **options):
        options.setdefault('start', self.data.pending.append if manual else lambda update: update())
        return LiveView(self.data, 5, None, self.screen, terminal=self.system.terminal, clock=lambda: self.now,
                        **options)

    def later(self, seconds, text=None):
        def step():
            self.now += seconds
            if text is not None:
                self.data.text = text
        return step

    def ask(self, *steps, prompt='Choice: ', notice='', view=None):
        self.script.steps = list(steps)
        return (view or self.view).ask(prompt, notice)

    def see(self, *lines, cursor=None):
        """A step that checks the window."""
        def step():
            shown = self.screen.lines()
            for line in lines:
                self.assertIn(line, shown)
            if cursor is not None:
                self.assertEqual((self.screen.y, self.screen.x), (self.screen.rows - 1, cursor))
                self.assertTrue(self.screen.cursor_visible)
        return step

    # --- typing

    def test_typed_text_and_cursor_survive_refreshes(self):
        left = self.keys['left']
        answer = self.ask('helo', left, self.see('the view', 'Choice: helo', cursor=11),
                          self.later(6, 'second'), '', self.see('second', 'Choice: helo', cursor=11),
                          self.later(6, 'third\nview'), '', self.see('third', 'view', 'Choice: helo', cursor=11),
                          'l', self.see('Choice: hello', cursor=12), '\r')
        self.assertEqual(answer, 'hello')
        self.assertEqual(self.data.calls, 3)

    def test_typed_text_and_cursor_survive_resizing(self):
        answer = self.ask('abcdef', self.keys['left'] * 2, lambda: self.screen.resize(30, 4), '',
                          self.see('the view', 'Choice: abcdef', cursor=12),
                          lambda: self.screen.resize(9, 2), '', self.see('Choiccde', cursor=7),
                          lambda: self.screen.resize(1, 1), '', '',
                          lambda: self.screen.resize(70, 12), '', self.see('the view', 'Choice: abcdef', cursor=12),
                          lambda: self.assertNotIn('#', ''.join(self.screen.lines())), 'X\r')
        self.assertEqual(answer, 'abcdXef')

    def test_editing_keys(self):
        k = self.keys
        self.assertEqual(self.ask('bcd', k['home'], 'a', k['right'], k['delete'], k['end'], 'e', k['backspace'],
                                  'f\r'), 'abdf')

    def test_letters_of_every_alphabet(self):
        self.assertEqual(self.ask('perché 日本 😀\r'), 'perché 日本 😀')

    def test_long_answer_scrolls_and_keeps_its_cursor_visible(self):
        self.screen.resize(20, 5)
        text = 'abcdefghijklmnopqrstuvwxyz'
        self.assertEqual(self.ask(text, self.see('Choice: qrstuvwxyz', cursor=18), '\r'), text)

    def test_keys_after_the_answer_belong_to_the_next_question(self):
        self.assertEqual(self.ask('one\rtwo'), 'one')
        self.assertEqual(self.ask('\r'), 'two')

    def test_end_of_input_only_on_an_empty_line(self):
        end = '\x1a' if self.System is Windows else '\x04'
        self.assertEqual(self.ask('ab', end, '\r'), 'ab')
        with self.assertRaises(EOFError):
            self.ask(end)

    # --- data

    def test_blocked_data_function_does_not_block_the_keys(self):
        release, entered = threading.Event(), threading.Event()

        def blocked():
            entered.set()
            release.wait(60)
            return 'late'
        self.addCleanup(release.set)
        self.data = blocked
        view = LiveView(blocked, 5, None, self.screen, terminal=self.system.terminal, clock=lambda: self.now)
        answer = self.ask(lambda: entered.wait(60), 'typed', self.see('Loading...', 'Choice: typed'), '\r', view=view)
        self.assertEqual(answer, 'typed')
        self.assertTrue(entered.is_set())
        self.assertFalse(release.is_set())

    def test_slow_data_keeps_the_last_view_and_shows_its_age(self):
        view = self.open(manual=True)
        self.ask(self.data.finish, '', self.see('the view', 'Updated 0 s ago'),
                 self.later(6), '', self.later(120), 'x',
                 self.see('the view', 'Choice: x',
                          'Showing the view from 2 min ago. The update is taking long'[:59]),
                 lambda: self.assertEqual(len(self.data.pending), 1),       # never two calls together
                 self.later(0, 'fresh'), self.data.finish, '',
                 self.see('fresh', 'Updated 2 min ago', 'Choice: x'), '\r', view=view)

    def test_failing_data_keeps_the_last_view_and_recovers(self):
        for error in (ValueError('disk\x1b[2J\nfull'), SystemExit('disk full')):
            with self.subTest(error=type(error).__name__):
                self.data.text = 'the view'
                self.screen.resize(100, 8)
                view = self.open()
                self.ask('ab', self.later(8, error), '', self.later(2), '',
                         self.see('the view', 'Choice: ab',
                                  'Showing the view from 10 s ago. Could not update it: disk full'),
                         self.later(6, 'fixed'), '', self.see('fixed', 'Updated 0 s ago', 'Choice: ab'), '\r',
                         view=view)

    def test_thread_that_cannot_start_does_not_stop_the_question(self):
        def start(update):
            raise RuntimeError('no threads')
        view = self.open(start=start)
        self.ask('a', self.see('Nothing to show yet. Could not update it: no threads', 'Choice: a'), '\r', view=view)

    def test_error_message_hides_secrets(self):
        self.data.text = ValueError('password=hunter2 refused')
        self.screen.resize(100, 8)
        self.ask('', lambda: self.assertNotIn('hunter2', ''.join(self.screen.lines())),
                 lambda: self.assertIn('refused', ''.join(self.screen.lines())), '\r')

    def test_refresh_during_a_call_starts_another_one(self):
        view = self.open(manual=True)
        self.ask('', view.refresh, self.data.finish, '', lambda: self.assertEqual(len(self.data.pending), 1),
                 self.later(0, 'after the change'), self.data.finish, '', self.see('after the change'), '\r', view=view)

    def test_control_characters_never_reach_the_screen(self):
        self.data.text = 'a\x1b[2Jb\x1b]0;title\x07c\x07\x9b31md\u202ee\r\nnext\tline'
        self.ask('', self.see('abc de', 'next    line', 'Note: ok', 'Pick: '.rstrip()), '\r',
                 prompt='Pi\x1b[8mck: ', notice='Note: \x1b[5mok')

    def test_tall_view_says_what_is_hidden(self):
        self.data.text = '\n'.join(f'row {i}' for i in range(20))
        self.ask('', self.see('row 0', 'row 4', '... 15 more lines: make the window taller to see them', 'Choice:'),
                 '\r')

    # --- the terminal is given back

    def assert_restored(self):
        self.assertTrue(self.system.restored())
        self.assertFalse(self.screen.full)
        self.assertTrue(self.screen.cursor_visible)

    def in_use(self):
        self.assertFalse(self.system.restored())
        self.assertTrue(self.screen.full)

    def test_restored_after_exit(self):
        with self.view:
            self.ask('a', self.in_use, '\r')
            self.in_use()
        self.assert_restored()

    def test_restored_after_ctrl_c(self):
        def signal():
            raise KeyboardInterrupt
        for step in (signal, '\x03'):
            with self.subTest(step=step), self.assertRaises(KeyboardInterrupt):
                with self.view:
                    self.ask('half', self.in_use, step)
            self.assert_restored()
        self.assertEqual(self.ask('new\r'), 'new')           # the interrupted answer is not carried over

    def test_restored_after_an_error(self):
        with self.assertRaises(ZeroDivisionError), self.view:
            self.ask('a', self.in_use, lambda: 1 / 0)
        self.assert_restored()

    def test_restored_when_ctrl_c_arrives_while_leaving(self):
        with self.assertRaises(KeyboardInterrupt), self.view:
            self.ask('\r')
            self.screen.broken = KeyboardInterrupt()
        self.assert_restored()

    def test_restored_when_ctrl_c_arrives_while_entering(self):
        with self.assertRaises(KeyboardInterrupt), self.view:
            self.screen.broken = KeyboardInterrupt()
            self.ask()
        self.assert_restored()

    def test_closed_window_ends_the_question_and_restores_the_modes(self):
        with self.assertRaises(EOFError), self.view:
            self.ask('a', lambda: setattr(self.screen, 'broken', OSError('gone')), 'b')
        self.assertTrue(self.system.restored())

    def test_pause_gives_the_terminal_back_and_the_next_question_returns(self):
        self.ask('a\r')
        self.view.pause()
        self.assert_restored()
        self.assertEqual(self.ask('b', self.in_use, self.see('the view', 'Choice: b'), '\r'), 'b')


class PosixView(ViewCases, unittest.TestCase):
    System = Posix

    def test_ctrl_c_stays_a_signal_and_ctrl_z_is_off(self):
        t = self.system.termios

        def check():
            self.assertFalse(t.mode[3] & (t.ICANON | t.ECHO))
            self.assertTrue(t.mode[3] & t.ISIG)
            self.assertEqual(t.mode[6][t.VINTR], b'\x03')
            self.assertNotEqual(t.mode[6][t.VSUSP], b'\x1a')
        self.ask(check, '\r')

    def test_restored_even_if_the_first_way_fails(self):
        t = self.system.termios
        with self.view:
            self.ask('\r')
            t.fail = [t.error('interrupted')]
        self.assert_restored()

    def test_letter_split_between_two_reads(self):
        pieces = [b'caff\xc3', b'\xa8\r']
        self.system.terminal._read = lambda fd, size: pieces.pop(0)
        self.assertEqual(self.ask('.', '.'), 'caffè')

    def test_end_of_the_terminal(self):
        self.system.terminal._read = lambda fd, size: b''
        with self.assertRaises(EOFError), self.view:
            self.ask('.')
        self.assert_restored()


class WindowsView(ViewCases, unittest.TestCase):
    System = Windows

    def test_old_console_gets_plain_text(self):
        self.system.supported = False
        self.view.stdin = io.StringIO('2\n')
        self.assertEqual(self.ask(), '2')
        self.assertIn('the view\n', ''.join(self.screen.normal))
        self.assertTrue(self.system.restored())
        self.assertEqual(self.system.changes[-1], 3)

    def test_events_of_the_console(self):
        read = [[(True, 3, 0x41, ord('a')), (False, 1, 0x41, ord('a')), (True, 1, 0x10, 0)],       # held down; Shift
                [(False, 1, 0x12, 0xe0)],                                                          # Alt+0224
                [(True, 1, 0, 0xd83d)], [(True, 1, 0, 0xde00)],                                    # two halves
                [(True, 2, 0x25, 0)]]
        self.system.read = lambda timeout: read.pop(0)
        got = [self.system.terminal.read(0) for _ in range(5)]
        self.assertEqual(got, [['a'] * 3, ['à'], [], ['😀'], ['left'] * 2])

    def test_layout_of_a_console_event(self):
        import ctypes
        record = _input_record()
        self.assertEqual(ctypes.sizeof(record), 20)
        fields = ('type', 'down', 'repeat', 'code', 'scan', 'char', 'state')
        self.assertEqual([getattr(record, name).offset for name in fields], [0, 4, 8, 10, 12, 14, 16])


class PlainText(unittest.TestCase):
    def view(self, typed='', data=lambda: 'line \x1b[31mone\nline two', out=None, **options):
        self.out = out or io.StringIO()
        options.setdefault('start', lambda update: update())
        return LiveView(data, 5, io.StringIO(typed), self.out, clock=lambda: 0, plain_wait=0, **options)

    def test_redirected_output_is_readable(self):
        with self.view('3\n4') as view:
            self.assertEqual(view.ask('Choice: ', 'Note'), '3')
            self.assertEqual(self.out.getvalue(), 'line one\nline two\nNote\nChoice: 3\n')
            self.assertEqual(view.ask('Again: '), '4')
            with self.assertRaises(EOFError):
                view.ask()
        self.assertNotIn('\x1b', self.out.getvalue())

    def test_blocked_and_failing_data_still_get_a_question(self):
        view = self.view('1\n', start=lambda update: None)
        self.assertEqual(view.ask(), '1')
        self.assertIn('Loading...\n', self.out.getvalue())

        def fail():
            raise ValueError('no disk')
        self.assertEqual(self.view('1\n', fail).ask(), '1')
        self.assertIn('Nothing to show yet. Could not update it: no disk\n', self.out.getvalue())

    def test_encoding_without_the_letters(self):
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw, encoding='ascii', newline='')
        self.assertEqual(self.view('1\n', lambda: 'perché', out).ask(), '1')
        self.assertIn(b'perch?\n', raw.getvalue())

    def test_the_usual_prompt_on_the_real_streams(self):
        class Tty(io.StringIO):
            def isatty(self):
                return True
        stdin, stdout = Tty(), Tty()
        with patch('sys.stdin', stdin), patch('sys.stdout', stdout), patch('builtins.input', return_value='x') as ask:
            view = LiveView(lambda: 'the view', platform='linux', env={'TERM': 'dumb'}, start=lambda update: update())
            self.assertEqual(view.ask('Choice: '), 'x')
        ask.assert_called_once_with('Choice: ')
        self.assertEqual(stdout.getvalue(), 'the view\n')

    def test_which_terminals_get_the_full_screen(self):
        def stream(tty):
            return SimpleNamespace(isatty=lambda: tty, fileno=lambda: -1)
        with patch('orchestrator.ui.live_view.PosixTerminal', return_value='posix'), \
                patch('orchestrator.ui.live_view.WindowsTerminal', return_value='windows') as windows:
            for tty_in, tty_out, platform, term, expected in (
                    (True, True, 'linux', 'xterm', 'posix'), (True, True, 'darwin', 'xterm-256color', 'posix'),
                    (True, True, 'win32', '', 'windows'), (True, False, 'linux', 'xterm', None),
                    (False, True, 'linux', 'xterm', None), (True, False, 'win32', '', None),
                    (True, True, 'linux', 'dumb', None), (True, True, 'linux', '', None)):
                with self.subTest(platform=platform, term=term, tty=(tty_in, tty_out)):
                    self.assertEqual(open_terminal(stream(tty_in), stream(tty_out), platform, {'TERM': term}), expected)
            windows.side_effect = OSError('no console')
            self.assertIsNone(open_terminal(stream(True), stream(True), 'win32', {}))
        self.assertIsNone(open_terminal(None, None, 'linux', {'TERM': 'xterm'}))


class Pieces(unittest.TestCase):
    def test_sequences_in_pieces_and_unknown_ones(self):
        keys = KeyDecoder()
        self.assertEqual(keys.feed('a\x1b'), ['a'])
        self.assertEqual(keys.feed('['), [])
        self.assertEqual(keys.feed('D\x1bOC\x1b[1;5C\x1b[15~\x1b[200~b'), ['left', 'right', 'right', 'b'])
        self.assertEqual(keys.feed('\x1b'), [])
        keys.idle()                                          # the Esc key alone does not eat the next letter
        self.assertEqual(keys.feed('[x'), ['[', 'x'])

    def test_editor_commands(self):
        editor = Editor()
        for key in [*'one two three', 'delete-word', 'left', 'left', 'delete-after']:
            editor.key(key)
        self.assertEqual((editor.text, editor.cursor), ('one tw', 6))
        for key in ('left', 'delete-before', '\t', '\x00'):
            editor.key(key)
        self.assertEqual((editor.text, editor.cursor), (' w', 1))

    def test_wide_letters_count_two_columns(self):
        editor = Editor()
        for key in '日本語':
            editor.key(key)
        self.assertEqual(editor.show('> ', 20), ('> 日本語', 8))
        self.assertEqual(editor.show('> ', 7), ('> 本語', 6))

    def test_clean_removes_only_what_is_not_text(self):
        self.assertEqual(clean('è 日本 €\nb\x00c\x85d\x1bPdata\x1b\\e'), 'è 日本 €\nb c de')


if __name__ == '__main__':
    unittest.main()
