"""Commands and downloads that end: at a limit, or when the run that started them is stopped. The same file in every
starter."""
from http.client import HTTPException
from pathlib import Path
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request

_LOCK = threading.Lock()
_RUNNING: set[subprocess.Popen] = set()
_STOPPED = False


def download(url: str, to: Path, *, timeout: float = 60, tries: int = 3, pause: float = 2) -> None:
    """Save url to a file. A connection that sends nothing for `timeout` seconds, breaks or ends early is tried again,
    from the start."""
    problem: Exception | None = None
    for attempt in range(tries):
        if attempt:
            time.sleep(pause)
        try:
            with urllib.request.urlopen(url, timeout=timeout) as response, to.open('wb') as out:
                shutil.copyfileobj(response, out)
                size = response.headers.get('Content-Length')
                if size and out.tell() != int(size):
                    raise OSError(f'got {out.tell()} of {size} bytes')
            return
        except (OSError, HTTPException) as error:
            problem = error
            to.unlink(missing_ok=True)
    sys.exit(f'Downloading {url} failed {tries} times ({problem}). Check the network and the free disk space, then run '
             'again.')


def _signal(proc: subprocess.Popen, signum: int) -> None:
    """Signal the command's whole group, even when the command itself is gone: a child it left keeps its output open."""
    try:
        os.killpg(proc.pid, signum)
    except (ProcessLookupError, PermissionError):
        pass


def run(cmd: list[str], *, limit: float | None = None, hint: str = '', input: str | None = None,
        **options) -> subprocess.CompletedProcess[str]:
    """subprocess.run in a process group of its own. After `limit` seconds, or on an exception, the whole group is
    killed. A command that finishes keeps what it left running (Gradle's daemon)."""
    with _LOCK:
        if _STOPPED:
            raise KeyboardInterrupt('stopped')
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL if input is None else subprocess.PIPE, text=True,
                                process_group=0, **options)
        _RUNNING.add(proc)
    try:
        out, err = proc.communicate(input, timeout=limit)
    except BaseException as error:
        _signal(proc, signal.SIGKILL)
        proc.wait()
        if not isinstance(error, subprocess.TimeoutExpired):
            raise
        name = ' '.join([Path(cmd[0]).name, *cmd[1:3]])
        sys.exit(f'{name} didn\'t finish in {limit / 60:g} minutes, so it was stopped. {hint}'.strip())
    finally:
        with _LOCK:
            _RUNNING.discard(proc)
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def interrupt_on_terminate() -> None:
    """SIGTERM stops this run the way Ctrl-C does."""
    def interrupt(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)


def stop(grace: float = 15) -> None:
    """From the main thread, on Ctrl-C or SIGTERM: interrupt every running command, so it can clean up (close the
    emulator, say), then kill what is left. No command starts after this."""
    global _STOPPED
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    with _LOCK:
        _STOPPED = True
        running = list(_RUNNING)
    for proc in running:
        _signal(proc, signal.SIGINT)
    deadline = time.monotonic() + grace
    for proc in running:
        try:
            proc.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
        _signal(proc, signal.SIGKILL)
