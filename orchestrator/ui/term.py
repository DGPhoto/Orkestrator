"""Terminal colours for activity levels."""
import os
import sys

# QUESTION is bright blue (94): plain blue (34) cannot be read on a black window (V28, V4UX-16).
COLORS = {'OK': 32, 'INFO': None, 'WARN': 33, 'ERROR': 31, 'QUESTION': 94}


def _enable_vt(stream):
    import ctypes
    import msvcrt
    from ctypes import wintypes

    console = ctypes.WinDLL('kernel32')
    handle = wintypes.HANDLE(msvcrt.get_osfhandle(stream.fileno()))
    mode = wintypes.DWORD()
    if not console.GetConsoleMode(handle, ctypes.byref(mode)):
        return False
    return bool(console.SetConsoleMode(handle, wintypes.DWORD(mode.value | 0x0004)))


def supports_color(stream=None):
    stream = sys.stdout if stream is None else stream
    try:
        return ('NO_COLOR' not in os.environ and stream.isatty()
                and (sys.platform != 'win32' or _enable_vt(stream)))
    except Exception:
        return False


def can_redraw(stream, env=None):
    """True if ``stream`` is a window where the text can be drawn again from the top (V13). NO_COLOR is only
    about the colours. On Windows 10 or later this turns on the control sequences of the console."""
    env = os.environ if env is None else env
    try:
        return bool(stream.isatty() and (_enable_vt(stream) if sys.platform == 'win32'
                                         else env.get('TERM') != 'dumb'))
    except Exception:
        return False


def redraw(text, first=False):
    """What to write to show ``text`` in place of what the window shows. The lines are written over the old
    ones, so the window does not flicker."""
    return ('\033[2J' if first else '') + '\033[H' + text.replace('\n', '\033[K\n') + '\033[J'


def set_title(text, stream=None):
    """Title of the terminal window (V14). Nothing happens if the output is not a window."""
    stream = sys.stdout if stream is None else stream
    text = ''.join(c for c in text if c.isprintable())[:120]
    try:
        if not stream.isatty():
            return False
        if sys.platform == 'win32':
            import ctypes
            return bool(ctypes.WinDLL('kernel32').SetConsoleTitleW(ctypes.c_wchar_p(text)))
        if os.environ.get('TERM', 'dumb') == 'dumb':
            return False
        stream.write(f'\033]0;{text}\007')
        stream.flush()
        return True
    except Exception:
        return False


def colorize(text, level, stream=None):
    code = COLORS.get(level)
    if code and supports_color(stream):
        return f'\033[{code}m{text}\033[0m'
    return text
