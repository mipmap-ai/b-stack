"""Run check.py's gates in lanes: independent gates at the same time, gates that share a folder in order. The same file
in every starter that uses it."""
from concurrent.futures import ThreadPoolExecutor
from typing import Callable
import threading
import time
import traceback


def run_gates(selected: list[str], stages: list[list[list[str]]], gate: Callable[[str], tuple[bool, str]],
              stop: Callable[[], None], at_once: int = 4) -> list[str]:
    """Run the selected gates and return the ones that failed. A stage is a list of lanes and starts when the stage
    before it is done; lanes run at the same time, at most `at_once`; a lane's gates run in order. `gate` returns whether
    the gate passed, and its output. A gate that crashes or never runs fails. On Ctrl-C, `stop` ends every running
    command."""
    results: dict[str, bool] = {}
    printing = threading.Lock()
    stopping = threading.Event()

    def lane(names: list[str]) -> None:
        for name in names:
            if stopping.is_set():
                return
            started = time.monotonic()
            try:
                ok, output = gate(name)
            except SystemExit as error:
                ok, output = False, f'{name} stopped before it had a result: {error.code}'
            except Exception:
                ok, output = False, f'{name} crashed before it had a result:\n{traceback.format_exc()}'
            if stopping.is_set():
                return  # a stopped command's failure says nothing about the code
            with printing:
                results[name] = ok
                if not ok and output:
                    print(output)
                print(f'{"PASS" if ok else "FAIL"} {name}  ({time.monotonic() - started:.0f}s)', flush=True)

    pool = ThreadPoolExecutor(max_workers=at_once)
    try:
        for stage in stages:
            lanes = [[name for name in names if name in selected] for names in stage]
            for running in [pool.submit(lane, names) for names in lanes if names]:
                running.result()
    except BaseException:
        stopping.set()
        stop()
        pool.shutdown(cancel_futures=True)
        raise
    pool.shutdown()
    for name in selected:
        if name not in results:
            results[name] = False
            print(f'FAIL {name}  (it never ran: no lane has it; add it to STAGES in scripts/check.py)', flush=True)
    if len(selected) > 1:
        print('Summary: ' + ', '.join(f'{n} {"PASS" if results[n] else "FAIL"}' for n in selected), flush=True)
    return [n for n in selected if not results[n]]
