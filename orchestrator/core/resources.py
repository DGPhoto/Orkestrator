"""Memory and processor of this computer, and the decision to start another step (R25; docs/V41-R01.md).

``Meter`` measures, ``decide`` answers. Neither starts, stops or saves anything. A measurement that cannot be
read is None ("unknown"), never a guess. The disk is handled by ``diskspace``.
"""
import math
import os
import re
import struct
import subprocess
import sys
from dataclasses import dataclass

from .clock import Clock

MB = 1024 * 1024
GB = 1024 * MB

MIN_FREE_MEMORY = GB            # stays free after a step starts, for the person's programs and for peaks
STEP_MEMORY = {'coder': 768 * MB, 'review': 768 * MB, 'suite': GB}      # first estimates, on the safe side
SUITE_CORES = 4                 # one test suite at a time for this many cores...
SUITE_MEMORY = 3 * GB           # ...and for this much memory
MAX_LOAD = 1.5                  # Linux, macOS: average load of the last 5 minutes, for each core
MAX_BUSY = 0.95                 # Windows: part of the processor time in use, in the last 5 minutes
MEMORY_MARGIN = 1.2             # after a wait for memory, this much more than the limit is needed
CPU_MARGIN = 0.8                # after a wait for the processor, it must go down to this part of the limit

CPU_WINDOW = 300                # Windows: seconds of the average
CPU_MIN_WINDOW = 60             # with less than this a short peak would look like a busy computer
COMMAND_SECONDS = 2             # vm_stat answers at once; the engine never waits longer than this


@dataclass(frozen=True)
class Reading:
    """What the computer has now. None: unknown."""
    memory_total: 'int | None' = None
    memory_available: 'int | None' = None       # can be given to programs, also by giving up file caches
    memory_free: 'int | None' = None            # not used for anything
    swap_used: 'int | None' = None
    cores: 'int | None' = None
    cpu: 'float | None' = None                  # see cpu_kind
    cpu_kind: 'str | None' = None               # 'load' (for each core, can be over 1) or 'busy' (0 to 1)

    @property
    def unknown(self):
        """Names of the measurements that this computer did not give."""
        return tuple(name for name, value in (
            ('memory', self.memory_available), ('swap', self.swap_used), ('processor', self.cpu)) if value is None)


@dataclass(frozen=True)
class Limits:
    min_free_memory: int
    step_memory: dict                           # kind of step: bytes; another kind counts as the largest
    max_suites: int
    max_load: float = MAX_LOAD
    max_busy: float = MAX_BUSY


@dataclass(frozen=True)
class Decision:
    start: bool
    causes: tuple = ()          # of a wait: 'memory', 'processor', 'suites'. Give them to the next ``decide``
    reason: str = ''            # of a wait, for the person
    notice: str = ''            # for the person, also when the step can start: what could not be measured


# --- measurements ---------------------------------------------------------------------------------
# Each function has the source of its data as an argument, so that every system can be simulated on any other.

def _read(path):
    with open(path, encoding='ascii', errors='replace') as file:
        return file.read()


def _meminfo(read):
    return {name: int(kb) * 1024
            for name, kb in re.findall(r'^(\w+):\s+(\d+) kB\s*$', read('/proc/meminfo'), re.MULTILINE)}


def linux_memory(read=_read):
    """(total, available, free) in bytes."""
    values = _meminfo(read)
    return values.get('MemTotal'), values.get('MemAvailable'), values.get('MemFree')


def linux_swap(read=_read):
    values = _meminfo(read)
    return values['SwapTotal'] - values['SwapFree']


def unix_cpu(loadavg=None, cores=os.cpu_count):
    """The 5 minutes average: a short peak does not count."""
    return 'load', (loadavg or os.getloadavg)()[1] / cores()


def _sysctl(name):
    from . import procs         # only macOS needs it
    return procs._darwin_sysctlbyname(name)


def _vm_stat():
    return subprocess.run(['/usr/bin/vm_stat'], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=COMMAND_SECONDS, check=True,
                          env={**os.environ, 'LC_ALL': 'C'}).stdout.decode('ascii', 'replace')


def mac_memory(sysctl=_sysctl, vm_stat=_vm_stat):
    """(total, available, free). Free pages alone would say that a healthy Mac is always full: files kept in
    memory and purgeable pages are available too. The text of vm_stat is not a stable format: if one of the
    fields is missing, what depends on it is unknown."""
    raw = sysctl('hw.memsize')
    total = struct.unpack('<Q', raw)[0] if raw and len(raw) == 8 else None
    try:
        text = vm_stat()
    except (OSError, subprocess.SubprocessError):
        return total, None, None
    size = re.search(r'\(page size of (\d+) bytes\)', text)
    if not size or int(size[1]) not in (4096, 16384):
        return total, None, None

    def pages(name):
        found = re.findall(rf'^{name}:\s+(\d+)\.?\s*$', text, re.MULTILINE)
        return int(found[0]) * int(size[1]) if len(found) == 1 else None
    free, files, purgeable = pages('Pages free'), pages('File-backed pages'), pages('Pages purgeable')
    known = None not in (free, files, purgeable)
    return total, free + files + purgeable if known else None, free


def mac_swap(sysctl=_sysctl):
    # struct xsw_usage: total, available, used (64 bit), page size, encrypted (32 bit)
    raw = sysctl('vm.swapusage')
    return struct.unpack('<QQQII', raw)[2] if raw and len(raw) == 32 else None


def _kernel32():
    import ctypes
    return ctypes.WinDLL('kernel32')


def windows_memory(kernel32=None):
    """(total, available, free). Windows refuses memory also when its paging file cannot grow any more, so
    the smaller of the two amounts is what a new program can have."""
    import ctypes as c

    class Status(c.Structure):                  # MEMORYSTATUSEX
        _fields_ = [('length', c.c_uint32), ('load', c.c_uint32)] + [(name, c.c_uint64) for name in (
            'total', 'free', 'commit_total', 'commit_free', 'virtual_total', 'virtual_free', 'extended')]
    status = Status(length=c.sizeof(Status))
    if not (kernel32 or _kernel32()).GlobalMemoryStatusEx(c.byref(status)):
        return None, None, None
    return status.total, min(status.free, status.commit_free), status.free


def windows_swap(kernel32=None, page_size=None):
    import ctypes as c
    import mmap
    used = []

    class PageFile(c.Structure):                # ENUM_PAGE_FILE_INFORMATION
        _fields_ = [('length', c.c_uint32), ('reserved', c.c_uint32), ('total', c.c_size_t),
                    ('used', c.c_size_t), ('peak', c.c_size_t)]

    def found(context, info, name):
        used.append(info.contents.used)
        return 1
    # WINFUNCTYPE exists only on Windows; the other one lets the tests run this code everywhere.
    callback = getattr(c, 'WINFUNCTYPE', c.CFUNCTYPE)(c.c_int, c.c_void_p, c.POINTER(PageFile), c.c_wchar_p)(found)
    if not (kernel32 or _kernel32()).K32EnumPageFilesW(callback, None):
        return None
    return sum(used) * (page_size or mmap.PAGESIZE)


class WindowsCpu:
    """Windows has no load average: the processor time in use is averaged between two looks up to
    ``CPU_WINDOW`` apart. Unknown for the first minute. Keep the same object between the looks."""

    def __init__(self, clock, kernel32=None):
        self.clock, self.kernel32 = clock, kernel32
        self._samples = []                      # (time, idle, total), oldest first

    def __call__(self):
        import ctypes as c
        idle, kernel, user = c.c_uint64(), c.c_uint64(), c.c_uint64()   # FILETIME: 64 bits, low part first
        if not (self.kernel32 or _kernel32()).GetSystemTimes(c.byref(idle), c.byref(kernel), c.byref(user)):
            return None
        now = self.clock.monotonic()
        total = kernel.value + user.value       # the kernel time includes the idle time
        samples = self._samples
        samples.append((now, idle.value, total))
        while len(samples) > 2 and now - samples[1][0] >= CPU_WINDOW:
            del samples[0]
        start, first_idle, first_total = samples[0]
        if now - start < CPU_MIN_WINDOW or total <= first_total:
            return None
        return 'busy', 1 - (idle.value - first_idle) / (total - first_total)


def probes(platform=None, clock=None):
    """{name: function} for a system. Any of them can be replaced (see ``Meter``)."""
    platform = platform or sys.platform
    if platform == 'win32':
        return {'memory': windows_memory, 'swap': windows_swap, 'cpu': WindowsCpu(clock or Clock()),
                'cores': os.cpu_count}
    if platform == 'darwin':
        return {'memory': mac_memory, 'swap': mac_swap, 'cpu': unix_cpu, 'cores': os.cpu_count}
    return {'memory': linux_memory, 'swap': linux_swap, 'cpu': unix_cpu, 'cores': os.cpu_count}


def _amount(value, least=0):
    return value if type(value) is int and value >= least else None


class Meter:
    """Reads the resources. Keep one object: on Windows the processor needs two looks (``WindowsCpu``)."""

    def __init__(self, platform=None, clock=None, **replaced):
        self.probes = {**probes(platform, clock), **replaced}

    def _probe(self, name, size=None):
        """The answer of a probe, or None: a computer that cannot be measured must not stop the engine."""
        try:
            value = self.probes[name]()
            return value if size is None or len(value) == size else None
        except Exception:
            return None

    def read(self):
        total, available, free = (_amount(v) for v in self._probe('memory', 3) or (None,) * 3)
        total = total or None
        if total is not None:                   # an amount over the total is wrong, whatever the cause
            available = available if available is not None and available <= total else None
            free = free if free is not None and free <= total else None
        kind, cpu = self._probe('cpu', 2) or (None, None)
        if (kind not in ('load', 'busy') or type(cpu) not in (int, float) or not math.isfinite(cpu) or cpu < 0
                or kind == 'busy' and cpu > 1):
            kind = cpu = None
        return Reading(total, available, free, _amount(self._probe('swap')), _amount(self._probe('cores'), 1),
                       cpu, kind)


# --- decision -------------------------------------------------------------------------------------

def default_limits(reading):
    """Fixed limits for this computer. On a small one they are lower, or no step could ever start."""
    total = reading.memory_total
    smaller = (lambda size, part: size) if total is None else (lambda size, part: min(size, total // part))
    suites = 1 if total is None or reading.cores is None else min(reading.cores // SUITE_CORES, total // SUITE_MEMORY)
    return Limits(smaller(MIN_FREE_MEMORY, 8), {kind: smaller(size, 4) for kind, size in STEP_MEMORY.items()},
                  max(1, suites))


def decide(kind, reading, limits=None, *, running=0, suites=0, reserved=0, waiting_for=()):
    """Can a step of this ``kind`` ('coder', 'review', 'suite') start now? It never concerns running steps.

    ``running``: steps in progress in every project of the computer, test suites included; ``suites``: the
    suites among them; ``reserved``: memory promised to steps that started but do not use it yet;
    ``waiting_for``: the ``causes`` of the last decision for the same step. A resource in it must recover
    beyond its limit by a margin, so that small changes around the limit do not alternate the answer."""
    limits = limits or default_limits(reading)
    busy = max(running, suites) > 0
    causes, reasons, notices = [], [], []

    if reading.memory_available is None:
        # Waiting only for a step in progress: it ends, so this never lasts for ever.
        notices.append('The free memory of this computer cannot be measured (unknown), so Orkestrator runs one '
                       'step at a time.')
        if busy:
            causes.append('memory')
            reasons.append('The free memory is unknown. Orkestrator will start the next step when the step in '
                           'progress ends.')
    else:
        need = limits.min_free_memory + limits.step_memory.get(kind, max(limits.step_memory.values(), default=0))
        left = max(0, reading.memory_available - reserved)
        enough = round(need * MEMORY_MARGIN)
        if left < (enough if 'memory' in waiting_for else need):
            causes.append('memory')
            promised = ', not counting what the steps just started will use' if reserved else ''
            text = f'Memory is low: {_gb(left, math.floor)} available{promised}, {_gb(enough, math.ceil)} needed. '
            if reading.memory_total is not None and enough > reading.memory_total:
                text += (f'This computer has only {_gb(reading.memory_total, math.floor)} in total: lower the memory '
                         'limits of Orkestrator.')
            else:
                text += ('Orkestrator will start the next step when more memory is free.' if busy else
                         'Close some programs, then Orkestrator continues by itself.')
            reasons.append(text)

    if kind == 'suite' and suites >= limits.max_suites:
        causes.append('suites')
        reasons.append(f'Test suites in progress: {suites}. This computer can run {limits.max_suites} at a time. '
                       'Orkestrator will start this one when another ends.')

    if reading.cpu is None:
        notices.append('The load of the processor cannot be measured now (unknown), so it is not considered.')
    elif busy:
        # With nothing in progress a busy processor only makes the step slower: waiting could last for ever.
        limit = limits.max_load if reading.cpu_kind == 'load' else limits.max_busy
        calm = limit * CPU_MARGIN
        if reading.cpu >= (calm if 'processor' in waiting_for else limit):
            causes.append('processor')
            now, below = ((f'load {reading.cpu:.2f} for each core', f'{calm:.2f}') if reading.cpu_kind == 'load'
                          else (f'{reading.cpu:.0%} in use', f'{calm:.0%}'))
            reasons.append(f'The processor has been very busy in the last minutes ({now}). Orkestrator will start '
                           f'the next step when this is below {below}, or when no other step is in progress.')
    return Decision(not causes, tuple(causes), ' '.join(reasons), ' '.join(notices))


def _gb(size, rounding):
    """Rounded so that an amount that is not enough never looks equal to the one needed."""
    return f'{rounding(size / GB * 100) / 100:.2f} GB'


def reading_text(reading):
    """One line for the person."""
    def gb(size):
        return 'unknown' if size is None else _gb(size, math.floor)
    cpu = ('unknown' if reading.cpu is None else f'{reading.cpu:.0%} in use' if reading.cpu_kind == 'busy'
           else f'load {reading.cpu:.2f} for each core')
    return (f'Memory available: {gb(reading.memory_available)} (total: {gb(reading.memory_total)}). '
            f'Swap used: {gb(reading.swap_used)}. Processor: {cpu}.')
