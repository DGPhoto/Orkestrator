"""R01 (R25): memory and processor are measured on each system, and decide if another step can start.

No test reads the real computer: the data of the systems are simulated."""
import ctypes
import json
import struct
import subprocess
import unittest
from dataclasses import replace
from functools import partial
from unittest.mock import patch

from orchestrator.core import resources
from orchestrator.core.clock import FakeClock
from orchestrator.core.resources import GB, MB, Limits, Meter, Reading, decide, default_limits

KB = 1024
TOTAL = 16 * GB
LIMITS = Limits(GB, {'coder': GB, 'review': GB, 'suite': 2 * GB}, 2)   # a coder needs 2 GB, 2.4 GB after a wait


def broken(*args):
    raise OSError('not available')


class FakeKernel32:
    """The Windows functions, with the real layout of their data."""

    def __init__(self):
        self.free, self.commit_free, self.works = 8 * GB, 20 * GB, True
        self.idle = self.kernel = self.user = 0
        self.files = [100, 28]                          # pages in use in each paging file

    def spend(self, seconds, busy):
        """Processor time that passes; the kernel time includes the idle time."""
        idle = int(seconds * (1 - busy) * 10**7)
        self.idle += idle
        self.kernel += idle
        self.user += int(seconds * 10**7) - idle

    def GlobalMemoryStatusEx(self, ref):
        status = ref._obj
        assert ctypes.sizeof(status) == status.length == 64
        struct.pack_into('<7Q', (ctypes.c_char * 64).from_buffer(status), 8, TOTAL, self.free, 24 * GB, self.commit_free,
                         0, 0, 0)
        return self.works

    def GetSystemTimes(self, idle, kernel, user):
        idle._obj.value, kernel._obj.value, user._obj.value = self.idle, self.kernel, self.user
        return self.works

    def K32EnumPageFilesW(self, callback, context):
        pointer = callback.argtypes[1] if callback.argtypes else type(callback)._argtypes_[1]
        for used in self.files:
            info = pointer._type_(length=ctypes.sizeof(pointer._type_), total=1000, used=used, peak=used)
            callback(context, pointer(info), 'C:\\pagefile.sys')
        return self.works


class Computer:
    """A simulated computer: ``set`` changes it, ``meter`` reads it through the real code of the system."""
    platform = None

    def __init__(self):
        self.clock = FakeClock()
        self.available, self.load, self.readable = 8 * GB, 0.5, True
        self.meter = Meter(self.platform, self.clock, cores=lambda: 8, **self.sources())

    def loadavg(self):
        if not self.readable:
            broken()
        return 99.0, self.load * 8, 99.0                # only the 5 minutes average counts

    def read(self):
        return self.meter.read()


class Linux(Computer):
    platform = 'linux'

    def sources(self):
        return {'memory': partial(resources.linux_memory, self.file), 'swap': partial(resources.linux_swap, self.file),
                'cpu': partial(resources.unix_cpu, self.loadavg, lambda: 8)}

    def file(self, path):
        assert path == '/proc/meminfo'
        if not self.readable:
            broken()
        return (f'MemTotal:       {TOTAL // KB} kB\nMemFree:          {200 * MB // KB} kB\n'
                f'MemAvailable:   {self.available // KB} kB\nSwapTotal:   {4 * GB // KB} kB\n'
                f'SwapFree:   {3 * GB // KB} kB\nHugePages_Total:       0\n')


class Mac(Computer):
    platform = 'darwin'
    text = ('Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free:      {free}.\n'
            'Pages active:      400000.\nPages inactive:    390000.\nPages speculative:   1000.\n'
            'Pages purgeable:      64.\n"Translation faults":   123456789.\nFile-backed pages:    {files}.\n')

    def sources(self):
        return {'memory': partial(resources.mac_memory, self.sysctl, self.vm_stat),
                'swap': partial(resources.mac_swap, self.sysctl),
                'cpu': partial(resources.unix_cpu, self.loadavg, lambda: 8)}

    def sysctl(self, name):
        if not self.readable:
            return None
        return {'hw.memsize': struct.pack('<Q', TOTAL),
                'vm.swapusage': struct.pack('<QQQII', 4 * GB, 3 * GB, GB, 16384, 1)}[name]

    def vm_stat(self):
        if not self.readable:
            raise subprocess.TimeoutExpired('vm_stat', 2)
        free = 200 * MB // 16384
        return self.text.format(free=free, files=self.available // 16384 - free - 64)


class Windows(Computer):
    platform = 'win32'

    def sources(self):
        self.kernel = FakeKernel32()
        return {'memory': partial(resources.windows_memory, self.kernel),
                'swap': partial(resources.windows_swap, self.kernel, 4096),
                'cpu': resources.WindowsCpu(self.clock, self.kernel)}

    def read(self):
        self.kernel.free, self.kernel.works = self.available, self.readable
        self.meter.read()
        for _ in range(30):                             # five minutes with a look every ten seconds
            self.clock.sleep(10)
            self.kernel.spend(10, min(self.load, 1))
            reading = self.meter.read()
        return reading


class EachSystem(unittest.TestCase):
    """The same story on every system, from the data of the system to the decision."""

    def each(self):
        for system in (Linux, Mac, Windows):
            with self.subTest(system=system.platform):
                yield system()

    def test_enough(self):
        for computer in self.each():
            reading = computer.read()
            self.assertEqual((reading.memory_total, reading.memory_available, reading.cores), (TOTAL, 8 * GB, 8))
            self.assertAlmostEqual(reading.cpu, 0.5, places=3)
            self.assertEqual(reading.unknown, ())
            self.assertEqual(decide('coder', reading, LIMITS, running=3), resources.Decision(True))

    def test_scarce_then_recovering(self):
        for computer in self.each():
            waiting = ()
            answers = []
            for available in (2.1, 1.9, 2.1, 1.95, 2.3, 2.5, 2.1):
                computer.available = int(available * 1024) * MB
                decision = decide('coder', computer.read(), LIMITS, running=1, waiting_for=waiting)
                self.assertEqual(decision.start, not decision.reason)
                waiting = decision.causes
                answers.append(decision.start)
            self.assertEqual(answers, [True, False, False, False, False, True, True])

    def test_busy_processor_then_recovering(self):
        for computer in self.each():
            high, middle, low = (1.6, 1.3, 1.1) if computer.platform != 'win32' else (0.99, 0.85, 0.7)
            waiting, answers = (), []
            for load in (middle, high, middle, low, middle):
                computer.load = load
                decision = decide('coder', computer.read(), LIMITS, running=1, waiting_for=waiting)
                self.assertEqual(decision.start, not decision.reason)
                waiting = decision.causes
                answers.append(decision.start)
            self.assertEqual(answers, [True, False, False, True, True])

    def test_unknown(self):
        for computer in self.each():
            computer.readable = False
            reading = computer.read()
            self.assertEqual(reading, Reading(cores=8))
            self.assertEqual(reading.unknown, ('memory', 'swap', 'processor'))
            self.assertIn('Memory available: unknown', resources.reading_text(reading))
            wait = decide('coder', reading, running=1)
            self.assertEqual((wait.start, wait.causes), (False, ('memory',)))
            self.assertIn('unknown', wait.reason)
            alone = decide('coder', reading, waiting_for=wait.causes)   # the step in progress ended
            self.assertTrue(alone.start)
            self.assertIn('one step at a time', alone.notice)


class Measures(unittest.TestCase):
    def test_free_memory_and_swap(self):
        self.assertEqual((Linux().read().memory_free, Linux().read().swap_used), (200 * MB, GB))
        self.assertEqual((Mac().read().memory_free, Mac().read().swap_used), (200 * MB, GB))
        self.assertEqual((Windows().read().memory_free, Windows().read().swap_used), (8 * GB, 128 * 4096))

    def test_linux_without_available_memory_is_unknown_not_guessed(self):
        reading = Meter('linux', memory=partial(resources.linux_memory, lambda path: 'MemTotal: 100 kB\nMemFree: 50 kB\n'),
                        swap=broken, cpu=broken, cores=lambda: None).read()
        self.assertEqual(reading, Reading(memory_total=100 * KB, memory_free=50 * KB))

    def test_macos_text_that_changed_is_unknown(self):
        computer = Mac()
        for old, new in (('File-backed pages', 'File pages'), ('16384 bytes', '16 KB'), ('16384', '1000'),
                         ('Pages purgeable:      64.', 'Pages purgeable:      64K')):
            with self.subTest(new=new):
                computer.text = Mac.text.replace(old, new)
                reading = computer.read()
                self.assertEqual((reading.memory_total, reading.memory_available), (TOTAL, None))

    def test_macos_command_has_a_time_limit(self):
        with patch.object(subprocess, 'run') as run:
            run.return_value.stdout = b'text'
            self.assertEqual(resources._vm_stat(), 'text')
        self.assertEqual(run.call_args.args, (['/usr/bin/vm_stat'],))
        self.assertEqual(run.call_args.kwargs['timeout'], resources.COMMAND_SECONDS)

    def test_windows_counts_the_memory_it_can_still_promise(self):
        computer = Windows()
        computer.kernel.commit_free = GB
        reading = computer.read()
        self.assertEqual((reading.memory_available, reading.memory_free), (GB, 8 * GB))

    def test_windows_processor_is_unknown_at_first_and_ignores_a_short_peak(self):
        clock, kernel = FakeClock(), FakeKernel32()
        cpu = resources.WindowsCpu(clock, kernel)

        def look(seconds, busy):
            clock.sleep(seconds)
            kernel.spend(seconds, busy)
            return cpu()
        self.assertIsNone(cpu())
        self.assertIsNone(look(30, 1))
        self.assertAlmostEqual(look(30, 0)[1], 0.5)
        for _ in range(20):
            look(30, 0.2)
        self.assertAlmostEqual(look(30, 1)[1], 0.28)            # 30 seconds of 300
        self.assertAlmostEqual(look(900, 0.6)[1], 0.6)          # looks far apart: only the last interval
        self.assertLessEqual(len(cpu._samples), 12)

    def test_impossible_values_are_unknown(self):
        good = {'memory': lambda: (TOTAL, GB, GB), 'swap': lambda: 0, 'cpu': lambda: ('load', 1.0), 'cores': lambda: 4}
        self.assertEqual(Meter('linux', **good).read(), Reading(TOTAL, GB, GB, 0, 4, 1.0, 'load'))
        for name, value, field in (
                ('memory', (TOTAL, TOTAL + 1, 0), 'memory_available'), ('memory', (TOTAL, -1, 0), 'memory_available'),
                ('memory', (TOTAL,), 'memory_available'), ('memory', None, 'memory_available'), ('swap', -1, 'swap_used'),
                ('cpu', ('load', float('nan')), 'cpu'), ('cpu', ('busy', 1.2), 'cpu'), ('cpu', None, 'cpu'),
                ('cores', 0, 'cores')):
            with self.subTest(name=name, value=value):
                reading = Meter('linux', **{**good, name: lambda: value}).read()
                self.assertIsNone(getattr(reading, field))

    def test_each_system_has_its_own_probes(self):
        for platform, memory in (('linux', resources.linux_memory), ('darwin', resources.mac_memory),
                                 ('win32', resources.windows_memory)):
            found = resources.probes(platform, FakeClock())
            self.assertIs(found['memory'], memory)
            self.assertEqual(set(found), {'memory', 'swap', 'cpu', 'cores'})


class Decisions(unittest.TestCase):
    calm = Reading(TOTAL, 8 * GB, GB, 0, 8, 0.5, 'load')

    def test_values_around_the_limit_do_not_alternate(self):
        cases = [
            (self.calm, 'memory_available', 2 * GB, 100 * MB),
            (self.calm, 'cpu', LIMITS.max_load, 0.1),
            (replace(self.calm, cpu_kind='busy'), 'cpu', LIMITS.max_busy, 0.04),
        ]
        for reading, field, limit, step in cases:
            with self.subTest(field=field, kind=reading.cpu_kind):
                waiting, answers = (), []
                for n in range(20):
                    value = limit + (step if n % 2 else -step)
                    decision = decide('coder', replace(reading, **{field: value}), LIMITS, running=1, waiting_for=waiting)
                    waiting = json.loads(json.dumps(decision.causes))       # it can be kept in a saved state
                    answers.append(decision.start)
                self.assertEqual(sum(a != b for a, b in zip(answers, answers[1:])), 0 if not answers[0] else 1)
                self.assertFalse(answers[-1])

    def test_the_limits_are_exact(self):
        at = replace(self.calm, memory_available=2 * GB)
        self.assertTrue(decide('coder', at, LIMITS).start)
        self.assertFalse(decide('coder', replace(at, memory_available=2 * GB - 1), LIMITS).start)
        self.assertFalse(decide('suite', at, LIMITS).start)             # it needs more
        self.assertFalse(decide('something else', at, LIMITS).start)    # counts as the largest

    def test_memory_promised_to_steps_just_started_is_not_given_twice(self):
        reading = replace(self.calm, memory_available=3 * GB)
        self.assertTrue(decide('coder', reading, LIMITS, running=1).start)
        wait = decide('coder', reading, LIMITS, running=1, reserved=GB + 1)
        self.assertFalse(wait.start)
        self.assertIn('steps just started', wait.reason)

    def test_test_suites_have_a_fixed_maximum(self):
        self.assertTrue(decide('suite', self.calm, LIMITS, running=1, suites=1).start)
        self.assertTrue(decide('review', self.calm, LIMITS, running=2, suites=2).start)
        wait = decide('suite', self.calm, LIMITS, running=2, suites=2)
        self.assertEqual(wait.causes, ('suites',))
        self.assertIn('2 at a time', wait.reason)

    def test_a_busy_processor_never_blocks_the_only_step(self):
        busy = replace(self.calm, cpu=9.0)
        self.assertEqual(decide('coder', busy, LIMITS, running=1).causes, ('processor',))
        self.assertTrue(decide('coder', busy, LIMITS, waiting_for=('processor',)).start)

    def test_unknown_processor_does_not_delay_steps(self):
        decision = decide('coder', replace(self.calm, cpu=None, cpu_kind=None), LIMITS, running=3,
                          waiting_for=('processor',))
        self.assertTrue(decision.start)
        self.assertIn('unknown', decision.notice)

    def test_every_reason_is_shown(self):
        low = replace(self.calm, memory_available=2 * GB - 1, cpu=2.0)
        wait = decide('suite', low, LIMITS, running=2, suites=2)
        self.assertEqual(wait.causes, ('memory', 'suites', 'processor'))
        self.assertEqual(wait.reason, (
            'Memory is low: 1.99 GB available, 3.60 GB needed. Orkestrator will start the next step when more memory '
            'is free. Test suites in progress: 2. This computer can run 2 at a time. Orkestrator will start this one '
            'when another ends. The processor has been very busy in the last minutes (load 2.00 for each core). '
            'Orkestrator will start the next step when this is below 1.20, or when no other step is in progress.'))
        self.assertIn('Close some programs', decide('coder', low, LIMITS).reason)
        self.assertIn('lower the memory limits', decide('coder', replace(low, memory_total=2 * GB), LIMITS).reason)

    def test_default_limits_follow_the_computer(self):
        def limits(total, cores):
            return default_limits(Reading(memory_total=total, cores=cores))
        self.assertEqual([limits(*c).max_suites for c in ((8 * GB, 12), (64 * GB, 16), (GB, 1), (None, 8), (GB, None))],
                         [2, 4, 1, 1, 1])
        self.assertEqual(limits(None, 8).step_memory, resources.STEP_MEMORY)
        for total in (GB, 2 * GB, 8 * GB, 64 * GB):
            with self.subTest(total=total):                 # half of the memory is always enough for a step
                reading = Reading(total, total // 2, 0, 0, 4, 0.1, 'load')
                for kind in resources.STEP_MEMORY:
                    self.assertTrue(decide(kind, reading, waiting_for=('memory',)).start)

    def test_reading_text(self):
        self.assertEqual(resources.reading_text(self.calm), 'Memory available: 8.00 GB (total: 16.00 GB). '
                         'Swap used: 0.00 GB. Processor: load 0.50 for each core.')


if __name__ == '__main__':
    unittest.main()
