"""Run every enforcement gate. Exit non-zero if any gate fails. CI runs this; agents run it before handing back.

Gates:
  compiler  build every crate and target with the pinned toolchain: unsafe forbidden, deprecated APIs and every
            other warning are errors (Cargo.toml's workspace lints, RUSTFLAGS=-D warnings)
  clippy    no unwrap/expect/panic, indexing, `as` casts, catch-all matches on enums, banned APIs (clippy.toml)
  deny      every crate in the dependency tree comes from crates.io and has an allowed license (deny.toml)
  arch      the crate graph against the module shape (arch/shape.toml), and the source checks in arch/checker
  settings  the enforcement settings in effect (compiler arguments per target, Clippy's config, cargo's config,
            deny.toml, toolchain) are the ones recorded in arch/settings.json, and CODEOWNERS covers every enforcement
            path (scripts/settings.py)
  tests     every test: unit, integration, property and doc tests
  verify    the feature map is complete, and every journey passes against the built app (scripts/verify.py)
  release   every journey passes against the app built with the release profile (verify.py release)

compiler, clippy, tests, verify and release share one build folder, so they run one after another; deny, arch and
settings run beside them. Each gate's output is printed whole when it fails, followed by its result and time; a summary
in gate order comes last. A gate that crashes or gives no result fails.
Every run is recorded against the git tree of the files it saw (scripts/handback.py). Recording never
blocks, but CI fails unless one run passed every gate on exactly its files.

Usage: python3 scripts/check.py [--only GATE ...]
"""
from pathlib import Path
import argparse
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from handback import record_check, snapshot  # noqa: E402
from lanes import run_gates  # noqa: E402
from limits import interrupt_on_terminate, run as run_command, stop  # noqa: E402
from tools import rust_env, tool_path  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
GATES = ['compiler', 'clippy', 'deny', 'arch', 'settings', 'tests', 'verify', 'release']
# What runs when (scripts/lanes.py): one lane for the gates that build in .build/target, and one for each gate that
# doesn't. arch and settings build in .build/arch and .build/settings; deny builds nothing.
STAGES = [[['compiler', 'clippy', 'tests', 'verify', 'release'], ['deny'], ['arch'], ['settings']]]
NOISE = ('Compiling ', 'Checking ', 'Finished ', 'Running ', 'Doc-tests ', 'Blocking ', 'Locking ', 'Adding ',
         'Downloaded ', 'Downloading ', 'Updating ')


def run(cmd: list[str], env: dict) -> tuple[bool, str]:
    proc = run_command(cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    lines = [l for l in (proc.stdout + proc.stderr).splitlines() if not l.strip().startswith(NOISE)]
    return proc.returncode == 0, '\n'.join(lines).strip()


def gate(name: str, env: dict) -> tuple[bool, str]:
    if name == 'compiler':
        return run(['cargo', 'build', '--workspace', '--all-targets'], env)
    if name == 'clippy':
        return run(['cargo', 'clippy', '--workspace', '--all-targets'], env)
    if name == 'deny':
        return run([str(tool_path('cargo-deny')), '--manifest-path', 'Cargo.toml', '--config', 'deny.toml', 'check',
                    '--hide-inclusion-graph', 'bans', 'licenses', 'sources'], env)
    if name in ('arch', 'settings'):
        return run([sys.executable, str(ROOT / f'scripts/{name}.py')], env)
    if name == 'tests':
        ok, output = run(['cargo', 'test', '--workspace', '--all-targets', '--no-fail-fast'], env)
        if not ok:
            return ok, output
        return run(['cargo', 'test', '--workspace', '--doc', '--no-fail-fast'], env)
    return run([sys.executable, str(ROOT / 'scripts/verify.py'), 'release' if name == 'release' else 'run'], env)


def check(selected: list[str]) -> list[str]:
    env = rust_env()
    before = snapshot(ROOT)  # observe mode: a run counts only for files that didn't change while it ran
    failed = run_gates(selected, STAGES, lambda name: gate(name, env), stop)
    record_check(ROOT, selected, failed, before)  # observe mode: lets scripts/handback.py tell whether hand-backs were checked
    return failed


if __name__ == '__main__':
    interrupt_on_terminate()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--only', action='append', choices=GATES)
    chosen = parser.parse_args().only or GATES
    try:
        failed = check([g for g in GATES if g in chosen])
    except KeyboardInterrupt:
        sys.exit('\nStopped.')  # an interrupted run isn't a check, so it isn't recorded
    sys.exit(1 if failed else 0)
