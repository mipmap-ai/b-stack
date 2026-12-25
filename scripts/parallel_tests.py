"""Runs a unittest file's tests in several processes and proves that every discovered test ran, once.

A test file ends with `parallel_tests.main()` instead of `unittest.main()`:
  python3 <file>                      every test, on --jobs processes
  python3 <file> Class Class.test_x   only those, named as unittest names them (-k <pattern> works too)
  python3 <file> --shard 0/2          one of 2 shares of the selected tests; together the shares are all of them

A free process takes the next test, so uneven tests don't leave one waiting. A class with setUpClass stays in one
process. $BSTACK_TEST_WORKER is a process's number: no two running at once share it, so tests that build in a shared
cache folder use a folder of that name in it. After the run, the ids that ran are compared with the ids discovered: one that never ran, or ran twice, fails
the run, whatever the tests said. `shares` also splits test_rules.py's cases.
"""
from collections import Counter
from collections.abc import Callable, Iterable
import argparse
import io
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import unittest

MAX_JOBS = 4  # some tests start Kotlin or Swift compilers (over 1 GB each)
STOP_SECONDS = 10  # what a stopped process gets to clean up


def shard(text: str) -> tuple[int, int]:
    """'I/N' (I from 0) as (I, N), for argparse."""
    try:
        index, total = map(int, text.split('/'))
    except ValueError:
        index, total = -1, 0
    if not 0 <= index < total:
        raise argparse.ArgumentTypeError(f'{text!r} must be I/N with I from 0 to N-1, e.g. 0/2')
    return index, total


def shares(items: Iterable, total: int, cost: Callable[..., float]) -> list[list]:
    """`total` lists with every item in exactly one: the costliest first, each to the list with the least so far (then
    the shortest). The same items always split the same way, so shards on different machines agree."""
    lists: list[list] = [[] for _ in range(total)]
    costs = [0.0] * total
    for item in sorted(items, key=lambda i: -cost(i)):
        least = min(range(total), key=lambda n: (costs[n], len(lists[n])))
        lists[least].append(item)
        costs[least] += cost(item)
    return lists


def flat(suite: unittest.TestSuite) -> list[unittest.TestCase]:
    return [t for item in suite for t in (flat(item) if isinstance(item, unittest.TestSuite) else [item])]


def unit(test: unittest.TestCase, split: Iterable[str]) -> str:
    """What one process runs as a whole: the test's class if it has setUpClass (and isn't in `split`), else the test."""
    cls = type(test)
    own_setup = cls.setUpClass.__func__ is not unittest.TestCase.setUpClass.__func__
    return cls.__qualname__ if own_setup and cls.__qualname__ not in split else f'{cls.__qualname__}.{test._testMethodName}'


class Result(unittest.TextTestResult):
    """Records what ran, how long it took and what went wrong."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.ran: list[tuple[str, float]] = []

    def startTest(self, test: unittest.TestCase) -> None:
        super().startTest(test)
        self.started = time.monotonic()

    def stopTest(self, test: unittest.TestCase) -> None:
        super().stopTest(test)
        self.ran.append((test.id(), time.monotonic() - self.started))


def worker() -> None:
    """Runs each list of test ids that arrives on stdin (one JSON line) and answers with one JSON line. The tests and
    what they start get an empty stdin and write to stderr, so they can't touch those lines."""
    requests, replies = os.fdopen(os.dup(0)), os.fdopen(os.dup(1), 'w')
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    os.dup2(2, 1)
    module = sys.modules['__main__']
    try:
        for line in requests:
            names = [i.removeprefix('__main__.') for i in json.loads(line)]
            suite = unittest.defaultTestLoader.loadTestsFromNames(names, module)
            result = unittest.TextTestRunner(stream=io.StringIO(), resultclass=Result).run(suite)
            problems = [(kind, str(test), text) for kind, found in (('ERROR', result.errors), ('FAIL', result.failures))
                        for test, text in found]
            problems += [('UNEXPECTED SUCCESS', str(test), '') for test in result.unexpectedSuccesses]
            replies.write(json.dumps({'ran': result.ran, 'problems': problems, 'skipped': len(result.skipped)}) + '\n')
            replies.flush()
    except KeyboardInterrupt:
        sys.exit(130)


class Run:
    def __init__(self, verbose: bool) -> None:
        self.verbose = verbose
        self.lock = threading.Lock()
        self.stopped = False
        self.processes: set[subprocess.Popen] = set()
        self.ran: list[tuple[str, float]] = []
        self.failed: list[str] = []
        self.skipped = 0

    def start(self, number: int) -> subprocess.Popen | None:
        with self.lock:
            if self.stopped:
                return None
            # Its own process group: stop() ends what its tests started too, and Ctrl-C reaches it once, from stop().
            process = subprocess.Popen([sys.executable, sys.modules['__main__'].__file__, '--worker'], text=True,
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, process_group=0,
                                       env={**os.environ, 'BSTACK_TEST_WORKER': str(number)})
            self.processes.add(process)
            return process

    def report(self, ids: list[str], reply: dict) -> None:
        with self.lock:
            self.ran += [tuple(entry) for entry in reply['ran']]
            self.skipped += reply['skipped']
            for kind, test, text in reply['problems']:
                self.failed.append(f'{kind}: {test}')
                print(f'\n{"=" * 70}\n{kind}: {test}\n{"-" * 70}\n{text}', flush=True)
            if self.verbose:
                print(*(f'{seconds:7.1f}s {test}' for test, seconds in reply['ran']), sep='\n', flush=True)
            elif not reply['problems']:
                print('.' * len(ids), end='', flush=True)

    def work(self, units: queue.SimpleQueue, number: int) -> None:
        process = None
        while not self.stopped:
            try:
                ids = units.get_nowait()
            except queue.Empty:
                break
            process = process or self.start(number)
            if process is None:
                return
            try:
                process.stdin.write(json.dumps(ids) + '\n')
                process.stdin.flush()
                line = process.stdout.readline()
            except BrokenPipeError:
                line = ''
            if line:
                self.report(ids, json.loads(line))
            elif not self.stopped:
                self.report(ids, {'ran': [], 'skipped': 0, 'problems': [
                    ('ERROR', ', '.join(ids), f'The test process ended (exit code {process.wait()}) before the test did.')]})
                process = None  # the tests left get a new one
        if process:
            process.stdin.close()
            process.wait()

    def all(self, units: list[list[str]], jobs: int) -> None:
        waiting = queue.SimpleQueue()
        for ids in units:
            waiting.put(ids)
        threads = [threading.Thread(target=self.work, args=(waiting, n)) for n in range(min(jobs, len(units)))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    def stop(self) -> None:
        with self.lock:
            self.stopped = True
        for sent in (signal.SIGINT, signal.SIGKILL):
            for process in self.processes:
                try:
                    os.killpg(process.pid, sent)
                except (ProcessLookupError, PermissionError):  # gone (macOS says the second for a group of zombies)
                    pass
            deadline = time.monotonic() + STOP_SECONDS
            for process in self.processes:
                try:
                    process.wait(max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    pass


def main(alone: Iterable[str] = (), split: Iterable[str] = ()) -> None:
    """`alone`: classes or tests with tight time limits, run one at a time before the rest. `split`: classes whose
    setUpClass may run in several processes, so their tests needn't stay together."""
    if sys.argv[1:] == ['--worker']:
        return worker()
    parser = argparse.ArgumentParser(description=sys.modules['__main__'].__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('names', nargs='*', help='only these: Class or Class.test_x (default: every test)')
    parser.add_argument('-k', action='append', metavar='PATTERN', help='only tests matching this, as unittest\'s -k')
    parser.add_argument('-v', '--verbose', action='store_true', help='print each test and its seconds')
    parser.add_argument('--jobs', type=int, default=min(MAX_JOBS, os.cpu_count() or 1),
                        help=f'processes at once (default: one per core, at most {MAX_JOBS})')
    parser.add_argument('--shard', type=shard, metavar='I/N', help='only share I (from 0) of N')
    args = parser.parse_args()

    loader = unittest.TestLoader()
    if args.k:
        loader.testNamePatterns = [k if '*' in k else f'*{k}*' for k in args.k]
    module = sys.modules['__main__']
    suite = loader.loadTestsFromNames(args.names, module) if args.names else loader.loadTestsFromModule(module)
    if loader.errors:
        sys.exit('\n'.join(loader.errors))
    units: dict[str, list[str]] = {}
    for test in {t.id(): t for t in flat(suite)}.values():  # a test named twice runs once
        units.setdefault(unit(test, split), []).append(test.id())
    if not units:
        sys.exit('No tests selected.')

    def cost(name: str) -> int:
        return len(units[name])

    names = shares(units, args.shard[1], cost)[args.shard[0]] if args.shard else sorted(units, key=cost, reverse=True)
    alone = set(alone)
    first = [n for n in names if n in alone or n.split('.')[0] in alone]
    expected = [i for n in names for i in units[n]]

    def interrupt(*_) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)  # `timeout` and CI stop a run with SIGTERM
    run = Run(args.verbose)
    started = time.monotonic()
    try:
        run.all([units[n] for n in first], 1)
        run.all([units[n] for n in names if n not in first], max(1, args.jobs))
    except KeyboardInterrupt:
        run.stop()
        print('\nStopped: not every test ran.')
        sys.exit(130)

    ran, wanted = Counter(i for i, _ in run.ran), Counter(expected)
    missing, extra = sorted((wanted - ran).elements()), sorted((ran - wanted).elements())
    print('\n\nSlowest: ' + ', '.join(f'{i.removeprefix("__main__.")} {s:.0f}s'
                                      for i, s in sorted(run.ran, key=lambda e: -e[1])[:10]))
    share = f', shard {args.shard[0]}/{args.shard[1]}' if args.shard else ''
    print(f'Ran {len(run.ran)} of {len(expected)} tests in {time.monotonic() - started:.0f}s '
          f'({max(1, args.jobs)} processes{share}), {run.skipped} skipped')
    for title, found in (('Failed', run.failed), ('Never ran', missing), ('Ran more than once, or not selected', extra)):
        if found:
            print(f'{title}:', *found, sep='\n  ')
    failed = run.failed or missing or extra
    print('FAILED' if failed else 'OK', flush=True)
    sys.exit(1 if failed else 0)
