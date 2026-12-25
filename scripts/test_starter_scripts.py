"""Tests for the starter's Python helpers that rule cases can't reach (they run outside check.py's gates).

Covers the iOS starter's check record, simulator lock, hand use and per-checkout bundle ids; the Rust and TypeScript
starters' tool setup; the new-feature and new-client commands, feature maps, AGENTS templates, workflows, worktree
layout and history; and the skills' tools: test-integrity's scan, fingerprint, checkpoints and its input generator,
answer-key's keytool and sweep.py; and the scripts that run b-stack's suites.

Usage: python3 scripts/test_starter_scripts.py [Class | Class.test_x ...] [--jobs N] [--shard I/N]
Tests run in several processes at once (scripts/parallel_tests.py), so none may use a fixed port, a fixed name in a
shared folder, or what another test left behind. While working, scripts/affected.py picks the classes a change can affect.
"""
from pathlib import Path
import hashlib
import importlib.util
import json
import os
import platform
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import tomllib
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / 'starters/ios/template'
RUST_TEMPLATE = ROOT / 'starters/rust/template'
TS_TEMPLATE = ROOT / 'starters/typescript/template'
ANDROID_TEMPLATE = ROOT / 'starters/android/template'
sys.path.insert(0, str(TEMPLATE / 'scripts'))
import handback  # noqa: E402
import paths  # noqa: E402
import simulator  # noqa: E402
import tools  # noqa: E402
sys.path.insert(0, str(ROOT / 'scripts'))
import parallel_tests  # noqa: E402
TEST_INTEGRITY = ROOT / 'skills/test-integrity/scan.py'
FINGERPRINT = ROOT / 'skills/fingerprint/fingerprint.py'
CHECKPOINTS = ROOT / 'skills/checkpoints'
ANSWER_KEY = ROOT / 'skills/answer-key/keytool.py'

ENV = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.invalid',
       'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.invalid'}


class HandbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        (self.root / 'scripts').mkdir()
        shutil.copy2(TEMPLATE / 'scripts/handback.py', self.root / 'scripts/handback.py')
        shutil.copytree(TEMPLATE / '.githooks', self.root / '.githooks')
        shutil.copy2(TEMPLATE / '.gitignore', self.root / '.gitignore')
        (self.root / 'App.swift').write_text('let a = 1\n')
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'core.hooksPath', '.githooks')
        self.git('add', '-A')
        self.git('commit', '-qm', 'start')
        handback.start(self.root, {'session_id': 's'})  # Claude Code's SessionStart hook

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return subprocess.run(['git', *args], cwd=cwd or self.root, env=ENV, check=True, capture_output=True,
                              text=True).stdout

    def edit(self, text: str, name: str = 'App.swift', root: Path | None = None) -> None:
        ((root or self.root) / name).write_text(text)

    def record(self, gates: list[str], failed: list[str], root: Path | None = None) -> None:
        """A check.py run on the files as they are now."""
        root = root or self.root
        handback.record_check(root, gates, failed, handback.snapshot(root))

    def check(self, root: Path | None = None) -> None:
        self.record(handback.GATES, [], root)

    def stop(self, **hook_input: str) -> str:
        entries = handback.stop(self.root, {'session_id': 's', **hook_input})
        return {e['checkout']: e['status'] for e in entries}[str(self.root.resolve())]

    def audit(self, rev: str = 'HEAD') -> str:
        return subprocess.run([sys.executable, str(self.root / 'scripts/handback.py'), 'audit', rev],
                              cwd=self.root, capture_output=True, text=True).stdout

    def feature_branch(self) -> None:
        self.git('checkout', '-qb', 'feature')
        self.edit('let a = 2\n')
        self.check()
        self.git('commit', '-qam', 'Change a')
        self.git('checkout', '-q', 'main')

    def squash_merge(self) -> None:
        """Like GitHub's squash merge: one new commit with the branch's changes, no local hooks, no trailers."""
        self.git('merge', '--squash', '-q', 'feature')
        self.git('commit', '-q', '--no-verify', '-m', 'Change a (#1)')

    def test_full_passing_check_on_the_same_files_is_checked(self) -> None:
        self.edit('let a = 2\n')
        self.check()
        self.assertEqual(self.stop(), 'checked')

    def test_skipped_or_failed_gate_is_partial(self) -> None:
        self.edit('let a = 2\n')
        self.record(['compiler', 'swiftlint'], [])
        self.assertEqual(self.stop(), 'partial')
        self.edit('let a = 3\n')
        self.record(handback.GATES, ['verify'])
        self.assertEqual(self.stop(), 'partial')

    def test_edit_after_the_check_is_unchecked(self) -> None:
        self.check()
        self.edit('let a = 2\n')
        self.assertEqual(self.stop(), 'unchecked')

    def test_new_untracked_file_counts_as_an_edit(self) -> None:
        self.check()
        (self.root / 'New.swift').write_text('let b = 1\n')
        self.assertEqual(self.stop(), 'unchecked')

    def test_build_output_is_not_an_edit(self) -> None:
        self.check()
        (self.root / '.build').mkdir()
        (self.root / '.build' / 'log.txt').write_text('x')
        self.assertEqual(handback.verdict(self.root, handback.files_tree(self.root))[0], 'checked')

    def test_summary_leaves_out_unchanged(self) -> None:
        self.stop()
        self.edit('let a = 2\n')
        self.stop()
        self.check()
        self.edit('let a = 3\n')
        self.check()
        self.stop()
        self.assertEqual(handback.summary(self.root),
                         'hand-backs: 2  checked: 1  partial: 0  unchecked: 1  unchecked rate: 50%')
        lines = (handback.state_dir(self.root) / 'handbacks.jsonl').read_text().splitlines()
        self.assertEqual([json.loads(line)['status'] for line in lines], ['start', 'unchanged', 'unchecked', 'checked'])

    def test_commit_hook_stamps_checked_commit_and_keeps_other_trailers(self) -> None:
        self.edit('let a = 2\n')
        self.check()
        self.git('commit', '-qam', 'Change a\n\nBody.\n\nCo-Authored-By: x <x@example.invalid>')
        trailers = self.git('log', '-1', '--format=%(trailers)')
        self.assertIn('Checked: checked', trailers)
        self.assertIn('Co-Authored-By: x', trailers)

    def test_commit_hook_stamps_the_staged_files_not_the_working_ones(self) -> None:
        self.edit('let a = 2\n')
        self.edit('let b = 1\n', 'Scratch.swift')  # work the commit leaves out
        self.check()
        self.git('commit', '-qm', 'Change a', 'App.swift')
        self.assertIn('Checked: unchecked', self.git('log', '-1', '--format=%B'))  # the check also had Scratch.swift

    def test_amend_replaces_the_trailer(self) -> None:
        self.edit('let a = 2\n')
        self.check()
        self.git('commit', '-qam', 'Change a')
        self.edit('let a = 3\n')
        self.git('commit', '-qa', '--amend', '--no-edit')
        message = self.git('log', '-1', '--format=%B')
        self.assertIn('Checked: unchecked', message)
        self.assertNotIn('Checked: checked', message)

    def test_a_session_started_meanwhile_does_not_hide_a_hand_back(self) -> None:
        self.edit('let a = 2\n')
        self.git('commit', '-qam', 'Change a')
        handback.start(self.root, {'session_id': 'other'})  # a parallel session starts on the edited files
        self.assertEqual(self.stop(), 'unchecked')

    def test_files_changed_while_check_py_ran_are_not_recorded(self) -> None:
        before = handback.snapshot(self.root)
        self.edit('let a = 2\n')  # an edit while the gates run: earlier gates never saw it
        handback.record_check(self.root, handback.GATES, [], before)
        self.assertEqual(self.stop(), 'unchecked')
        self.git('commit', '-qam', 'Change a')
        self.assertRegex(self.audit(), r'^[0-9a-f]{9} unchecked ')

    # The audit trail follows the code (F6, F8 in the hexfleet trial).

    def test_squash_merge_of_a_checked_branch_audits_checked(self) -> None:
        self.feature_branch()
        self.squash_merge()
        self.assertNotIn('Checked:', self.git('log', '-1', '--format=%B'))
        self.assertRegex(self.audit(), r'^[0-9a-f]{9} checked ')

    def test_check_after_the_commit_audits_checked(self) -> None:
        self.edit('let a = 2\n')
        self.git('commit', '-qam', 'Change a')
        self.check()
        self.assertRegex(self.audit(), r'^[0-9a-f]{9} checked ')

    def test_edit_after_the_check_then_commit_audits_unchecked(self) -> None:
        self.check()
        self.edit('let a = 2\n')
        self.git('commit', '-qam', 'Change a')
        self.assertRegex(self.audit(), r'^[0-9a-f]{9} unchecked .*differs in 1 file\(s\): App\.swift')

    # Where hand-backs are logged (F7 in the hexfleet trial).

    def test_log_survives_check_py_linking_build_into_the_cache(self) -> None:
        (self.root / '.build').mkdir()  # a real .build, as left by anything that ran before check.py
        self.edit('let a = 2\n')
        self.stop()
        cache = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, cache)
        with mock.patch.dict(os.environ, {'BSTACK_CACHE_DIR': str(cache)}):
            paths.link_build_dirs(self.root)  # what check.py does first
        self.assertTrue((self.root / '.build').is_symlink())
        self.assertEqual(handback.summary(self.root),
                         'hand-backs: 1  checked: 0  partial: 0  unchecked: 1  unchecked rate: 100%')

    def test_hand_back_from_a_sibling_worktree_named_in_the_transcript_is_logged(self) -> None:
        sibling = self.root.parent / (self.root.name + '-feature')
        self.addCleanup(shutil.rmtree, sibling, True)
        self.git('worktree', 'add', '-qb', 'feature', str(sibling))
        transcript = self.root / '.build/transcript.jsonl'
        transcript.parent.mkdir()
        transcript.write_text(json.dumps({'command': f'cd {sibling.resolve()} && echo x >> App.swift'}))
        self.edit('let a = 2\n', root=sibling)
        entries = handback.stop(self.root, {'session_id': 's', 'cwd': str(self.root), 'transcript_path': str(transcript)})
        self.assertEqual({e['checkout']: e['status'] for e in entries},
                         {str(self.root.resolve()): 'unchanged', str(sibling.resolve()): 'unchecked'})
        self.check(sibling)
        self.edit('let a = 2\n', root=sibling)
        entries = handback.stop(self.root, {'session_id': 's', 'transcript_path': str(transcript)})
        self.assertEqual([e['status'] for e in entries if e['checkout'] == str(sibling.resolve())], ['unchanged'])
        self.edit('let a = 3\n', root=sibling)
        self.check(sibling)
        entries = handback.stop(self.root, {'session_id': 's', 'transcript_path': str(transcript)})
        self.assertEqual([e['status'] for e in entries if e['checkout'] == str(sibling.resolve())], ['checked'])

    def test_hand_back_from_a_claude_code_worktree_is_logged_and_ignored_by_the_main_checkout(self) -> None:
        nested = self.root / '.claude/worktrees/probe'
        self.git('worktree', 'add', '-qb', 'probe', str(nested))
        self.edit('let a = 2\n', root=nested)
        entries = handback.stop(self.root, {'session_id': 's', 'cwd': str(nested)})
        self.assertEqual({e['checkout']: e['status'] for e in entries},
                         {str(self.root.resolve()): 'unchanged', str(nested.resolve()): 'unchecked'})


HOLD = """
import sys
sys.path.insert(0, sys.argv[1])
from simulator import in_use
with in_use(sys.argv[2], sys.argv[3]):
    print('holding', flush=True)
    sys.stdin.read()  # until the test closes stdin (or kills this process)
print('released', flush=True)
"""


class SimulatorProcesses(unittest.TestCase):
    """Processes holding simulator locks in a scratch home folder, stopped after each test."""

    def setUp(self) -> None:
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home)
        self.env = {**os.environ, 'HOME': str(home)}
        self.env.pop(simulator.HELD, None)
        self.procs: list[subprocess.Popen] = []
        self.addCleanup(self.stop_all)

    def stop_all(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            for stream in (proc.stdin, proc.stdout):
                if stream:
                    stream.close()

    def hold(self, udid: str, holder: str, env: dict | None = None) -> subprocess.Popen:
        proc = subprocess.Popen([sys.executable, '-c', HOLD, str(TEMPLATE / 'scripts'), udid, holder],
                                env=env or self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.procs.append(proc)
        return proc

    def line(self, proc: subprocess.Popen) -> str:
        return proc.stdout.readline().strip()


class SimulatorLockTests(SimulatorProcesses):
    """Two checkouts' gates on one simulator kill each other's test runner, so in_use() makes the second wait."""

    def test_a_waiting_gate_thread_stops_on_ctrl_c(self) -> None:
        """check.py waits in a worker thread, which Ctrl-C doesn't reach; its STOP event must end the wait."""
        self.assertEqual(self.line(self.hold('SIM-1', 'a')), 'holding')
        stop = threading.Event()
        threading.Timer(1.5, stop.set).start()
        with mock.patch.dict(os.environ, {'HOME': self.env['HOME']}), self.assertRaises(KeyboardInterrupt):
            with simulator.in_use('SIM-1', 'b', stop):
                self.fail('took a lock another process holds')


class RustToolsTests(unittest.TestCase):
    """The Rust starter's scripts/tools.py, run in a copy of the starter's scripts with a temporary tools folder."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()  # tools.py resolves its own path (/var is /private/var)
        self.addCleanup(shutil.rmtree, self.root)
        shutil.copytree(RUST_TEMPLATE / 'scripts', self.root / 'scripts', ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copy2(RUST_TEMPLATE / 'rust-toolchain.toml', self.root / 'rust-toolchain.toml')
        self.tools = self.root / 'tools'
        self.cache = self.root / 'cache'
        self.cache.mkdir()
        self.env = {**os.environ, 'BSTACK_TOOLS_DIR': str(self.tools), 'BSTACK_CACHE_DIR': str(self.cache)}


    def pin(self, archive: Path, sha256: str) -> None:
        (self.root / 'tools.toml').write_text(
            f'[fake]\nversion = "1.0"\nurl = "{archive.as_uri()}"\nsha256 = "{sha256}"\nbinary = "fake-1.0/fake"\n')


    def rust_env(self) -> dict:
        # A toolchain already in the tools folder, so nothing is downloaded.
        toolchain = self.tools / 'rust/rustup/toolchains/1.99.0-aarch64-apple-darwin'
        (toolchain / 'bin').mkdir(parents=True, exist_ok=True)
        (toolchain / 'bin/cargo-clippy').write_text('')
        script = ('import json, sys; sys.path.insert(0, sys.argv[1]); from tools import rust_env; '
                  'print(json.dumps(rust_env()))')
        result = subprocess.run([sys.executable, '-c', script, str(self.root / 'scripts')], env=self.env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_rust_env_drops_inherited_settings_that_change_the_checks(self) -> None:
        self.env.update({'RUSTFLAGS': '-A warnings', 'CARGO_ENCODED_RUSTFLAGS': '-Awarnings',
                         'CARGO_PROFILE_DEV_OVERFLOW_CHECKS': 'false', 'CARGO_BUILD_RUSTC_WRAPPER': '/bin/true',
                         'RUSTC_WRAPPER': '/bin/true', 'CLIPPY_CONF_DIR': '/tmp', 'CLIPPY_ARGS': '-Aclippy::all',
                         'CARGO_TARGET_AARCH64_APPLE_DARWIN_RUNNER': 'true', 'CARGO_TERM_COLOR': 'always'})
        env = self.rust_env()
        self.assertEqual(env['RUSTFLAGS'], '-D warnings')
        self.assertEqual(env['CLIPPY_CONF_DIR'], str(self.root))  # every crate gets the root clippy.toml
        for dropped in ('CARGO_ENCODED_RUSTFLAGS', 'CARGO_PROFILE_DEV_OVERFLOW_CHECKS', 'CARGO_BUILD_RUSTC_WRAPPER',
                        'RUSTC_WRAPPER', 'CLIPPY_ARGS', 'CARGO_TARGET_AARCH64_APPLE_DARWIN_RUNNER'):
            self.assertNotIn(dropped, env)
        self.assertEqual(env['CARGO_TERM_COLOR'], 'always')  # output settings stay


class TypeScriptToolsTests(unittest.TestCase):
    """The TypeScript starter's scripts/tools.py, in a copy of its scripts with fake Node.js and pnpm archives."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        shutil.copytree(TS_TEMPLATE / 'scripts', self.root / 'scripts', ignore=shutil.ignore_patterns('__pycache__'))
        self.tools = self.root / 'tools'
        self.cache = self.root / 'cache'
        self.cache.mkdir()
        self.env = {**os.environ, 'BSTACK_TOOLS_DIR': str(self.tools), 'BSTACK_CACHE_DIR': str(self.cache)}

    def archive(self, name: str) -> tuple[Path, str]:
        source = self.root / f'src/{name}/bin'
        source.mkdir(parents=True)
        (source / name).write_text(f'#!/bin/sh\necho {name}\n')
        archive = self.root / f'{name}.tar.gz'
        subprocess.run(['tar', 'czf', str(archive), '-C', str(self.root / 'src'), name], check=True)
        return archive, hashlib.sha256(archive.read_bytes()).hexdigest()

    def pin(self, node_sha: str | None = None) -> None:
        node, node_digest = self.archive('node')
        pnpm, pnpm_digest = self.archive('pnpm')
        (self.root / 'tools.toml').write_text(
            f'[node]\nversion = "1.0"\nurl = "{node.as_uri()}"\nsha256 = "{node_sha or node_digest}"\nbinary = "node/bin/node"\n'
            f'[pnpm]\nversion = "1.0"\nurl = "{pnpm.as_uri()}"\nsha256 = "{pnpm_digest}"\nbinary = "pnpm/bin/pnpm"\n')

    def node_env(self) -> subprocess.CompletedProcess:
        script = ('import json, sys; sys.path.insert(0, sys.argv[1]); from tools import node_env; '
                  'print(json.dumps(node_env()))')
        return subprocess.run([sys.executable, '-c', script, str(self.root / 'scripts')], env=self.env,
                              capture_output=True, text=True)

    def test_node_env_drops_inherited_package_manager_settings(self) -> None:
        self.pin()
        self.env['npm_config_registry'] = 'https://example.invalid/'
        self.env['pnpm_config_registry'] = 'https://example.invalid/'
        self.env['ELECTRON_RUN_AS_NODE'] = '1'
        self.env['VITEST_MAX_WORKERS'] = '18'
        env = json.loads(self.node_env().stdout)
        self.assertNotIn('npm_config_registry', env)
        self.assertNotIn('pnpm_config_registry', env)
        self.assertNotIn('ELECTRON_RUN_AS_NODE', env)
        self.assertNotIn('VITEST_MAX_WORKERS', env)

    def assert_reaped(self, pid: int) -> None:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            proc = subprocess.run(['ps', '-p', str(pid), '-o', 'state='], capture_output=True, text=True)
            state = proc.stdout.strip()
            if proc.returncode != 0 or not state or state.startswith('Z'):
                return
            time.sleep(0.02)
        self.fail(f'pid {pid} is still alive')

    def test_run_group_fails_and_reaps_detached_sip_binary_and_inherited_pipes_without_hanging(self) -> None:
        sip_grp = self.root / 'sip-grp.pid'
        sip_sid = self.root / 'sip-sid.pid'
        # 1. `/bin/sleep` in leader group with stdout/stderr inherited (Sol S3).
        # 2. Detached `setsid()` `/bin/sleep` (macOS SIP binary whose env `ps -E` hides, with exited parent: Sol S8).
        detached_sip = shlex.join([sys.executable, '-c',
                                   'import os, pathlib, subprocess\n'
                                   'p = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)\n'
                                   f'pathlib.Path({str(sip_sid)!r}).write_text(str(p.pid))\n'])
        cmd = ['sh', '-c',
               f'/bin/sleep 60 & printf "%s" "$!" > {shlex.quote(str(sip_grp))}; {detached_sip}; '
               f'while [ ! -s {shlex.quote(str(sip_grp))} ] || [ ! -s {shlex.quote(str(sip_sid))} ]; do sleep 0.02; done; '
               'echo done']
        script = ('import json, pathlib, sys; sys.path.insert(0, sys.argv[1]); from tools import run_group\n'
                  'proc = run_group(json.loads(sys.argv[2]), pathlib.Path(sys.argv[3]), {})\n'
                  'print(json.dumps([proc.returncode, proc.stdout.strip(), proc.stderr]))\n')
        result = subprocess.run([sys.executable, '-c', script, str(self.root / 'scripts'), json.dumps(cmd), str(self.root)],
                                env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        returncode, stdout, stderr = json.loads(result.stdout)
        self.assertEqual(returncode, 1)
        self.assertEqual(stdout, 'done')
        self.assertIn('[no-concurrency-escapes]', stderr)
        for pid_file in (sip_grp, sip_sid):
            self.assert_reaped(int(pid_file.read_text()))

    def test_compiler_pool_cancellation_aborts_active_and_starting_workers(self) -> None:
        # Sol S9 + S16 + S17: lock-free signal handler + sticky abort stops both running and paused-before-register workers.
        worker_pid = self.root / 'compiler-worker.pid'
        late_ran = self.root / 'late-worker.ran'
        runner = (
            'import os, pathlib, sys, threading, time\n'
            'from concurrent.futures import ThreadPoolExecutor\n'
            'sys.path.insert(0, sys.argv[1])\n'
            'from tools import abort_active, handle_termination, reset_abort, run_group\n'
            'handle_termination()\n'
            'reset_abort()\n'
            'cmd = ["sh", "-c", f"/bin/sleep 60 & echo $! > {sys.argv[2]}; wait"]\n'
            'late_cmd = ["sh", "-c", f"echo ran > {sys.argv[4]}"]\n'
            'entered = threading.Event()\n'
            'def late():\n'
            '    entered.set()\n'
            '    time.sleep(0.3)\n'
            '    return run_group(late_cmd, pathlib.Path(sys.argv[3]), dict(os.environ))\n'
            'pool = ThreadPoolExecutor(max_workers=2)\n'
            'futures = []\n'
            'try:\n'
            '    futures.append(pool.submit(run_group, cmd, pathlib.Path(sys.argv[3]), dict(os.environ)))\n'
            '    futures.append(pool.submit(late))\n'
            '    entered.wait(timeout=5)\n'
            '    [f.result() for f in futures]\n'
            'except BaseException:\n'
            '    from tools import defer_signals\n'
            '    with defer_signals(reraise=False, clear_pending=True):\n'
            '        abort_active()\n'
            '        for f in futures: f.cancel()\n'
            '        pool.shutdown(wait=True, cancel_futures=True)\n'
            '    sys.exit(130)\n'
        )
        proc = subprocess.Popen([sys.executable, '-c', runner, str(self.root / 'scripts'),
                                 str(worker_pid), str(self.root), str(late_ran)],
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            while not worker_pid.is_file() or not worker_pid.read_text().strip():
                self.assertLess(time.monotonic(), deadline, 'compiler worker never started')
                time.sleep(0.02)
            pid = int(worker_pid.read_text())
            proc.send_signal(signal.SIGTERM)
            proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assert_reaped(pid)
        self.assertFalse(late_ran.exists(), 'starting worker ran after abort_active()')

    def test_run_group_kills_nested_and_setsid_trees_on_sigint_and_sigterm(self) -> None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=sig.name):
                inner_file = self.root / f'inner-{sig.name}.pid'
                sid_file = self.root / f'sid-{sig.name}.pid'
                sid_child = shlex.join([sys.executable, '-c',
                                        'import os, pathlib, signal, time\n'
                                        'if os.fork() > 0: os._exit(0)\n'
                                        'os.setsid()\n'
                                        'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
                                        f'pathlib.Path({str(sid_file)!r}).write_text(str(os.getpid()))\n'
                                        'time.sleep(60)\n'])
                inner_cmd = ['sh', '-c',
                             f'{sid_child}; '
                             'python3 -c \'import os, pathlib, signal, sys, time; '
                             'signal.signal(signal.SIGTERM, signal.SIG_IGN); '
                             'pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)\' '
                             f'{shlex.quote(str(inner_file))}']
                inner_runner = shlex.join([sys.executable, '-c',
                                           'import json, os, pathlib, sys; sys.path.insert(0, sys.argv[1]); '
                                           'from reap import handle_termination, run_group; handle_termination(); '
                                           'run_group(json.loads(sys.argv[2]), pathlib.Path(sys.argv[3]), dict(os.environ))',
                                           str(self.root / 'scripts'), json.dumps(inner_cmd), str(self.root)])
                outer_runner = ('import os, pathlib, sys; sys.path.insert(0, sys.argv[1]); '
                                'from reap import handle_termination, run_group; handle_termination()\n'
                                'try:\n'
                                '    run_group(["sh", "-c", sys.argv[2]], pathlib.Path(sys.argv[3]), dict(os.environ))\n'
                                'except KeyboardInterrupt:\n'
                                '    sys.exit(130)\n')
                proc = subprocess.Popen([sys.executable, '-c', outer_runner, str(self.root / 'scripts'),
                                         inner_runner, str(self.root)],
                                        env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    deadline = time.monotonic() + 10
                    while not (inner_file.is_file() and inner_file.read_text().strip()
                               and sid_file.is_file() and sid_file.read_text().strip()):
                        self.assertLess(time.monotonic(), deadline, 'nested children never wrote their pids')
                        time.sleep(0.02)
                    pids = [int(inner_file.read_text()), int(sid_file.read_text())]
                    proc.send_signal(sig)
                    proc.communicate(timeout=10)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.communicate()
                for pid in pids:
                    self.assert_reaped(pid)

    def test_verify_workers_reads_env_and_machine_config_without_hardcoding(self) -> None:
        home = self.root / 'home'
        cfg = home / '.config/b-stack'
        cfg.mkdir(parents=True)
        (cfg / 'config.toml').write_text(f'cache_dir = "{self.cache}"\nverify_workers = 3\n')
        probe = ('import os, sys; sys.path.insert(0, sys.argv[1]); import verify; '
                 'print(verify.verify_workers(dict(os.environ)))')
        base_env = {k: v for k, v in self.env.items() if k != 'BSTACK_VERIFY_WORKERS'} | {'HOME': str(home)}
        from_cfg = subprocess.run([sys.executable, '-c', probe, str(self.root / 'scripts')],
                                  env=base_env, capture_output=True, text=True)
        self.assertEqual((from_cfg.returncode, from_cfg.stdout.strip()), (0, '3'), from_cfg.stderr)
        from_env = subprocess.run([sys.executable, '-c', probe, str(self.root / 'scripts')],
                                  env={**base_env, 'BSTACK_VERIFY_WORKERS': '2'}, capture_output=True, text=True)
        self.assertEqual((from_env.returncode, from_env.stdout.strip()), (0, '2'), from_env.stderr)

    def test_volume_loss_watchdog_kills_tree_immediately(self) -> None:
        mount = self.root / 'simulated-mount'
        mount.mkdir()
        grp_pid = self.root / 'vol-grp.pid'
        sid_pid = self.root / 'vol-sid.pid'
        detached = shlex.join([sys.executable, '-c',
                               'import pathlib, signal, subprocess\n'
                               'p = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)\n'
                               f'pathlib.Path({str(sid_pid)!r}).write_text(str(p.pid))\n'])
        cmd = ['sh', '-c', f'/bin/sleep 60 & echo $! > {shlex.quote(str(grp_pid))}; {detached}; wait']
        runner = ('import json, os, pathlib, sys; sys.path.insert(0, sys.argv[1]); from tools import run_group\n'
                  'proc = run_group(json.loads(sys.argv[2]), pathlib.Path(sys.argv[3]), dict(os.environ))\n'
                  'print(json.dumps([proc.returncode, proc.stderr]))\n')
        proc = subprocess.Popen([sys.executable, '-c', runner, str(self.root / 'scripts'), json.dumps(cmd), str(self.root)],
                                env={**self.env, 'BSTACK_WATCH_PATH': str(mount)},
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            while not (grp_pid.is_file() and grp_pid.read_text().strip()
                       and sid_pid.is_file() and sid_pid.read_text().strip()):
                self.assertLess(time.monotonic(), deadline, 'children never started')
                time.sleep(0.02)
            pids = [int(grp_pid.read_text()), int(sid_pid.read_text())]
            shutil.rmtree(mount)
            stdout, stderr = proc.communicate(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(proc.returncode, 0, stderr)
        returncode, err = json.loads(stdout)
        self.assertEqual(returncode, 1)
        self.assertIn('[volume-lost]', err)
        for pid in pids:
            self.assert_reaped(pid)

    def test_volume_watchdog_uses_effective_cache_and_rejects_missing_watch_path_before_spawn(self) -> None:
        # Sol S22 + S25: BSTACK_CACHE_DIR overrides an unmounted config.toml cache_dir, and a missing required path
        # fails before the command ever runs.
        home = self.root / 'home-vol'
        cfg = home / '.config/b-stack'
        cfg.mkdir(parents=True)
        (cfg / 'config.toml').write_text(f'cache_dir = "{self.root / "unmounted-toml"}"\n')
        marker = self.root / 'never-ran.txt'
        script = (
            'import json, os, pathlib, sys; sys.path.insert(0, sys.argv[1]); from tools import reset_abort, run_group\n'
            'ok = run_group(["sh", "-c", "echo ok"], pathlib.Path(sys.argv[2]), dict(os.environ))\n'
            'bad = run_group(["sh", "-c", f"echo oops > {sys.argv[3]}"], pathlib.Path(sys.argv[2]), '
            '{**os.environ, "BSTACK_WATCH_PATH": sys.argv[4]})\n'
            'bad_tools = run_group(["sh", "-c", f"echo oops > {sys.argv[3]}"], pathlib.Path(sys.argv[2]), '
            '{**os.environ, "BSTACK_TOOLS_DIR": sys.argv[5]})\n'
            'print(json.dumps([ok.returncode, ok.stdout.strip(), bad.returncode, bad.stderr, bad_tools.returncode, bad_tools.stderr]))\n'
        )
        res = subprocess.run([sys.executable, '-c', script, str(self.root / 'scripts'), str(self.root),
                              str(marker), str(self.root / 'missing-mount'), str(self.root / 'absent-vol/tools')],
                             env={**self.env, 'HOME': str(home)}, capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, res.stderr)
        ok_rc, ok_out, bad_rc, bad_err, tools_rc, tools_err = json.loads(res.stdout)
        self.assertEqual((ok_rc, ok_out), (0, 'ok'))
        self.assertEqual(bad_rc, 1)
        self.assertIn('[volume-lost]', bad_err)
        self.assertEqual(tools_rc, 1)
        self.assertIn('[volume-lost]', tools_err)
        self.assertFalse(marker.exists())


def code_owned(template: Path, path: str) -> bool:
    """Whether the template's CODEOWNERS owns `path` (relative to the project). Every rule there is anchored (/...) and
    names an owner (the settings gate requires one), so any matching rule owns it."""
    patterns = [re.sub(r'(^|\s)#.*$', '', line).split() for line in (template / 'CODEOWNERS').read_text().splitlines()]
    return any(p[0].endswith('/') and f'/{path}'.startswith(p[0]) or f'/{path}' == p[0] for p in patterns if len(p) > 1)


def files_in(root: Path) -> dict[str, bytes]:
    return {str(f.relative_to(root)): f.read_bytes() for f in root.rglob('*')
            if f.is_file() and f.relative_to(root).parts[0] != 'scripts'}


def written(root: Path, run: callable) -> list[str]:
    """The files under `root` (outside scripts/) that `run` added or changed."""
    before = files_in(root)
    run()
    return sorted(path for path, data in files_in(root).items() if before.get(path) != data)


class AndroidDepsTests(unittest.TestCase):
    """deps.py's manifest + shipped libraries: one Gradle run when both pass, separate runs on failure."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        shutil.copytree(ANDROID_TEMPLATE / 'scripts', self.root / 'scripts', ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copytree(ANDROID_TEMPLATE / 'arch', self.root / 'arch', ignore=shutil.ignore_patterns('detekt-rules', 'konsist'))

    def run_deps(self, combined_rc: int) -> tuple[list[list[str]], list[str], list[str]]:
        script = textwrap.dedent('''
            import json, subprocess, sys
            sys.path.insert(0, sys.argv[1])
            import deps
            runs, combined_rc = [], int(sys.argv[2])
            def fake_cmd(*args):
                return ['gradle', *args]
            def fake_run(cmd, **kwargs):
                runs.append(cmd[1:])
                if ':app:processReleaseMainManifest' in cmd:
                    deps.MERGED.parent.mkdir(parents=True, exist_ok=True)
                    deps.MERGED.write_text('<manifest package="dev.bstack.starter"><application/></manifest>')
                rc = combined_rc if len(runs) == 1 else 0
                out = '+--- com.example:lib:1.0\\n' if ':app:dependencies' in cmd else ''
                return subprocess.CompletedProcess(cmd, rc, out, '')
            deps.gradle_command = fake_cmd
            deps.subprocess.run = fake_run
            findings, in_app = deps.manifest_and_shipped({})
            print(json.dumps([runs, findings, sorted(in_app)]))
        ''')
        result = subprocess.run([sys.executable, '-c', script, str(self.root / 'scripts'), str(combined_rc)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout.splitlines()[-1])

    def test_combined_run_avoids_second_gradle_call(self) -> None:
        runs, findings, in_app = self.run_deps(0)
        self.assertEqual(len(runs), 1)
        self.assertEqual((findings, in_app), ([], ['com.example:lib']))

    def test_failed_combined_run_falls_back_to_separate_runs(self) -> None:
        runs, findings, in_app = self.run_deps(1)
        self.assertEqual(len(runs), 3)
        self.assertEqual((findings, in_app), ([], ['com.example:lib']))


class NewFeatureTests(unittest.TestCase):
    """The TypeScript starter's scripts/new_feature.py, in a copy of its scripts and module shape."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        shutil.copytree(TS_TEMPLATE / 'scripts', self.root / 'scripts', ignore=shutil.ignore_patterns('__pycache__'))
        (self.root / 'arch').mkdir()
        shutil.copy2(TS_TEMPLATE / 'arch/shape.json', self.root / 'arch/shape.json')

    def run_new(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(self.root / 'scripts/new_feature.py'), *args], capture_output=True,
                              text=True)

    def test_nothing_a_feature_adds_is_code_owned(self) -> None:
        # A feature's pull request waits for the owner only if it touches enforcement: not for what new_feature.py
        # writes, the composition roots that show it, its fixtures or the lockfile entry its package adds.
        made = written(self.root, lambda: self.assertEqual(self.run_new('notes').returncode, 0))
        self.assertIn('feature-map/notes.toml', made)
        for path in made + ['apps/desktop/src/main.ts', 'apps/web/src/main.tsx', 'packages/fixtures/src/index.ts',
                            'pnpm-lock.yaml']:
            self.assertFalse(code_owned(TS_TEMPLATE, path), path)
        for path in ('apps/desktop/journeys/support/app.ts', 'apps/desktop/journeys/tsconfig.json', 'arch/retired.toml',
                     'arch/shape.json', 'scripts/verify.py', '.github/workflows/check.yml', 'package.json'):
            self.assertTrue(code_owned(TS_TEMPLATE, path), path)


class AndroidNewFeatureTests(unittest.TestCase):
    """The Android starter's scripts/new_feature.py, in a copy of its scripts, the modules it links and the runner.
    (That a created feature passes the gates, and its test and journey fail until written, was checked on the starter.)"""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        shutil.copytree(ANDROID_TEMPLATE / 'scripts', self.root / 'scripts', ignore=shutil.ignore_patterns('__pycache__'))
        for module in ('app', 'app-verify', 'verify/journeys'):
            (self.root / module).mkdir(parents=True)
            shutil.copy2(ANDROID_TEMPLATE / module / 'module.toml', self.root / module / 'module.toml')
        shutil.copytree(ANDROID_TEMPLATE / 'verify/journeys/src', self.root / 'verify/journeys/src')
        shutil.copytree(ANDROID_TEMPLATE / 'verify/runner/src', self.root / 'verify/runner/src')

    def run_new(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(self.root / 'scripts/new_feature.py'), *args], capture_output=True,
                              text=True)

    def test_nothing_a_feature_adds_is_code_owned(self) -> None:
        # What new_feature.py writes (modules, map entry, journey, regenerated adapters, links), the composition roots
        # that show the feature and its fixtures are the feature's; the journey kit and driver stay the owner's.
        made = written(self.root, lambda: self.assertEqual(self.run_new('notes').returncode, 0))
        self.assertIn('verify/runner/src/main/kotlin/runner/Journeys.kt', made)
        for path in made + ['app/src/main/kotlin/app/MainActivity.kt', 'app-verify/src/main/AndroidManifest.xml',
                            'fixtures/src/main/kotlin/fixtures/Fixtures.kt']:
            self.assertFalse(code_owned(ANDROID_TEMPLATE, path), path)
        for path in ('verify/runner/src/main/kotlin/runner/Driver.kt', 'verify/journeykit/module.toml', 'core-ui/x.kt',
                     'core/src/commonMain/kotlin/core/UiId.kt', 'arch/retired.toml', 'build-logic/x', 'scripts/verify.py',
                     '.github/workflows/check.yml', 'gradle/libs.versions.toml'):
            self.assertTrue(code_owned(ANDROID_TEMPLATE, path), path)


class AndroidFeatureInModuleTests(unittest.TestCase):
    """`new_feature.py <id> --in <module>`: a feature whose code goes in a module another feature has."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        for folder in ('scripts', 'features', 'feature-map', 'verify/journeys/src', 'verify/runner/src'):
            shutil.copytree(ANDROID_TEMPLATE / folder, self.root / folder, ignore=shutil.ignore_patterns('__pycache__'))

    def run_new(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(self.root / 'scripts/new_feature.py'), *args], capture_output=True,
                              text=True)

    def test_finds_the_modules_ids_however_they_are_declared(self) -> None:
        ui = self.root / 'features/tally/api/src/commonMain/kotlin/tally/api/TallyUi.kt'
        ui.unlink()
        (ui.parent / 'Screens.kt').write_text('package tally.api.screens\n\nimport core.UiId\n\nobject ListUi {\n'
                                             '    public val rows: UiId = UiId("tally.rows")\n}\n')
        self.assertEqual(self.run_new('undo', '--in', 'tally').returncode, 0)
        journey = (self.root / 'verify/journeys/src/commonMain/kotlin/journeys/UndoJourneys.kt').read_text()
        self.assertIn('import tally.api.screens.ListUi\n', journey)
        self.assertIn('screen.find(ListUi.rows).shows(', journey)


class AndroidNewClientTests(unittest.TestCase):
    """`new_client.py <feature> <name>` in a copy of the starter's scripts, shape, tally feature, fixtures and both apps.
    (That what it creates passes every gate was checked on the starter and on Hexfleet.)"""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        for folder in ('scripts', 'arch', 'features', 'fixtures', 'app', 'app-verify'):
            shutil.copytree(ANDROID_TEMPLATE / folder, self.root / folder,
                            ignore=shutil.ignore_patterns('__pycache__', 'konsist', 'detekt-rules'))

    def run_new(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(self.root / 'scripts/new_client.py'), *args], capture_output=True,
                              text=True)

    def test_refuses_a_client_whose_names_are_taken(self) -> None:
        before = files_in(self.root)
        taken = self.run_new('tally', 'store')  # tally's api already declares TallyStore, and both apps a tallyStore
        self.assertEqual(taken.returncode, 1)
        self.assertIn('features/tally/api/src/commonMain/kotlin/tally/api/Tally.kt (it declares TallyStore)', taken.stderr)
        self.assertEqual(files_in(self.root), before)

    def test_fixtures_with_arguments_and_an_application_with_more_supertypes(self) -> None:
        fixtures = self.root / 'fixtures/src/main/kotlin/fixtures/Fixtures.kt'
        fixtures.write_text(fixtures.read_text().replace('enum class Fixture {', 'enum class Fixture(val strength: Int = 8, val sound: Boolean = true) {')
                            .replace('    Standard,', '    Standard(8, true), // "a quote in a comment\n    /** https://example.test */').replace('    Saved,', '    Saved(strength = 3) {\n        override fun toString() = "s"\n    },'))
        app = self.root / 'app/src/main/kotlin/app/StarterApp.kt'
        app.write_text(app.read_text().replace('class StarterApp : Application() {', 'class StarterApp : Application(),\n    Comparable<List<StarterApp>> {\n    override fun compareTo(other: List<StarterApp>) = 0\n'))
        self.assertEqual(self.run_new('tally', 'notes').returncode, 0)
        setup = (self.root / 'fixtures/src/main/kotlin/fixtures/TallyNotesFixtures.kt').read_text()
        self.assertIn('    Fixture.Standard -> TallyNotesSetup.Empty\n    Fixture.Saved -> TallyNotesSetup.Empty\n', setup)
        self.assertNotIn('Fixture.true', setup)
        self.assertIn('class StarterApp : Application(),\n    Comparable<List<StarterApp>> {\n    val tallyNotes: TallyNotes by lazy',
                      app.read_text())


class AndroidFeatureMapTests(unittest.TestCase):
    """The Android starter's map check (`scripts/verify.py map`), in a copy of its scripts, features, feature map and
    journeys, outside git (so the check against the base branch says there's none). Features may share a module."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        for folder in ('scripts', 'features', 'feature-map', 'verify/journeys/src', 'verify/runner/src'):
            shutil.copytree(ANDROID_TEMPLATE / folder, self.root / folder, ignore=shutil.ignore_patterns('__pycache__'))
        journeys = self.root / 'verify/journeys/src/commonMain/kotlin/journeys'
        (journeys / 'HistoryJourneys.kt').write_text(
            'package journeys\n\nimport journeykit.Journey\n\nfun Journey.historyKept() {\n    val screen = launch()\n'
            '    screen.rotate()\n    screen.returnAfterProcessDeath()\n    screen.checkpoint("kept")\n}\n')
        self.run_verify('adapters')

    def run_verify(self, mode: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(self.root / 'scripts/verify.py'), mode], cwd=self.root,
                              capture_output=True, text=True)

    def entry(self, modules: str) -> None:
        (self.root / 'feature-map/history.toml').write_text(
            f'id = "history"\nsummary = "s"\nmodules = {modules}\n\n[[journeys]]\nname = "historyKept"\nproves = "p"\n')

    def test_two_features_can_name_the_same_module(self) -> None:
        self.entry('["tally"]')
        result = self.run_verify('map')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_an_id_no_journey_names_fails_even_if_a_string_mentions_it(self) -> None:
        ui = self.root / 'features/tally/api/src/commonMain/kotlin/tally/api/TallyUi.kt'
        ui.write_text(ui.read_text().replace('    val add = ', '    public val total: UiId = UiId("tally.total")\n    val add = '))
        journeys = self.root / 'verify/journeys/src/commonMain/kotlin/journeys/HistoryJourneys.kt'
        journeys.write_text(journeys.read_text().replace('checkpoint("kept")', 'checkpoint("TallyUi.total") // say \"\"\"\n    /* old: /* nested */ screen.find(TallyUi.total) */'))
        self.entry('["tally"]')
        result = self.run_verify('map')
        self.assertEqual(result.returncode, 1)
        self.assertIn('TallyUi.total isn\'t named by any journey', result.stdout)
        self.assertEqual(result.stdout.count("isn't named by any journey"), 1, result.stdout)

    def test_a_feature_naming_no_modules_fails(self) -> None:
        self.entry('[]')
        result = self.run_verify('map')
        self.assertEqual(result.returncode, 1)
        self.assertIn('[verified-features] feature-map/history.toml: `modules` is empty.', result.stdout)


class RustNewFeatureTests(unittest.TestCase):
    """The Rust starter's scripts/new_feature.py, in a copy of its scripts, crates and feature map. (That a created
    feature passes compiler, clippy, deny, arch and settings, and its test and journey fail until written, was checked
    on the starter.)"""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        for folder in ('scripts', 'crates', 'feature-map'):
            shutil.copytree(RUST_TEMPLATE / folder, self.root / folder, ignore=shutil.ignore_patterns('__pycache__'))

    def run_new(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(self.root / 'scripts/new_feature.py'), *args], capture_output=True,
                              text=True)

    def test_writes_nothing_when_a_file_it_edits_is_read_only(self) -> None:
        journeys = self.root / 'crates/app/tests/journeys.rs'
        journeys.chmod(0o444)
        self.addCleanup(journeys.chmod, 0o644)
        result = self.run_new('notes')
        self.assertEqual(result.returncode, 1)
        self.assertIn("crates/app/tests/journeys.rs can't be written", result.stderr)
        self.assertFalse((self.root / 'crates/features/notes').exists())
        self.assertFalse((self.root / 'feature-map/notes.toml').exists())


class AgentsTemplateTests(unittest.TestCase):
    """The new-project skill has the agent delete the example, so the AGENTS.md it leaves behind, the verify skill it
    points at and the stubs new_feature.py writes must not send the agent to the example's files as the pattern to
    follow (Hexfleet's AGENTS.md pointed at the tally the setup had deleted)."""

    EXAMPLE = {
        TEMPLATE: r'Targets/Settings|NotificationSettings|SettingsLogic|save-fails',
        RUST_TEMPLATE: r'tally|Tally|platform/files|FileTallyStore',
        TS_TEMPLATE: r'tally|Tally|platform/files|fileTallyStore',
        ANDROID_TEMPLATE: r'tally|Tally|StarterApp|VerifyApp|FileTallyStore|platform/files',
    }

    def test_agent_guidance_names_no_example_files(self) -> None:
        for template, pattern in self.EXAMPLE.items():
            for path in ('AGENTS.template.md', '.agents/skills/verify/SKILL.md', 'scripts/new_feature.py'):
                if not (template / path).is_file():
                    continue
                with self.subTest(starter=template.parent.name, path=path):
                    found = re.findall(pattern, (template / path).read_text())
                    self.assertEqual(found, [], f'{path} names the example the new project deletes')


class GateGuidanceTests(unittest.TestCase):
    """Gate messages that tell the agent where to put something say what the guidance they point to says. Hexfleet's
    builder followed verify's process-death message ("keep input in the model's Saved") into serializing a whole turn,
    while core/Saved.kt said data goes to a store. Each entry: the same instruction, found in the gate's message and in
    the guidance (AGENTS.template.md, or the code comment the message relies on). Change one, change the other."""

    PINS = [
        # (starter, gate file, what its message says, guidance files, what the guidance says)
        (ANDROID_TEMPLATE, 'scripts/verify.py', ("the screen's session that isn't stored anywhere else (a selection",),
         ('AGENTS.template.md', 'core/src/commonMain/kotlin/core/Saved.kt'), "session that isn't stored anywhere else"),
        (ANDROID_TEMPLATE, 'scripts/verify.py', ('Journey bodies go in verify/journeys.',), ('AGENTS.template.md',),
         '**feature-map and journeys** (feature-map/<id>.toml, verify/journeys)'),
        (ANDROID_TEMPLATE, 'arch/konsist/src/test/kotlin/bstack/konsist/ArchitectureTest.kt',
         ('Put platform work in a platform module',), ('AGENTS.template.md',), '**platform** (platform/<name>): the only I/O.'),
        (ANDROID_TEMPLATE, 'arch/konsist/src/test/kotlin/bstack/konsist/ArchitectureTest.kt',
         ("a feature's api module holds declarations only",), ('AGENTS.template.md',), '**api** (features/<name>/api): declarations only:'),
        (RUST_TEMPLATE, 'scripts/arch.py', ("Crates go in the module shape's folders (arch/shape.toml)",), ('AGENTS.template.md',),
         'module shape (arch/shape.toml'),
        (RUST_TEMPLATE, 'scripts/verify.py', ('naming it in modules, with journeys in crates/app/tests/journeys.rs that prove',),
         ('AGENTS.template.md',), 'journeys in crates/app/tests/journeys.rs'),
        (TS_TEMPLATE, 'scripts/verify.py', ("JOURNEYS = 'apps/desktop/journeys'", "journey {name} in {JOURNEYS}/ isn't in the feature map"),
         ('AGENTS.template.md',), 'journeys in apps/desktop/journeys/'),
        (TEMPLATE, 'scripts/verify.py', ('Keep bodies in Targets/AppVerifyJourneys',), ('AGENTS.template.md',),
         'journey bodies in Targets/AppVerifyJourneys'),
    ]

    @staticmethod
    def plain(text: str) -> str:
        """Text without source punctuation: string literals joined across lines, comment stars, escapes, backticks."""
        text = re.sub(r"""['"]\s*\+?\s*\n\s*\+?\s*['"]""", '', text)  # 'a ' \n 'b' and "a " +\n "b"
        text = re.sub(r'\n\s*\*\s?', ' ', text).replace("\\'", "'").replace('`', '')
        return re.sub(r'\s+', ' ', text)

    def test_gate_messages_say_what_the_guidance_says(self) -> None:
        for template, gate, said, guides, guidance in self.PINS:
            for path, texts in ((gate, said), *((g, (guidance,)) for g in guides)):
                for text in texts:
                    with self.subTest(starter=template.parent.name, file=path, text=text):
                        self.assertIn(text, self.plain((template / path).read_text()))


class AndroidWorkflowTests(unittest.TestCase):
    """The Android starter's own CI workflow runs what b-stack's CI proves on the starter (its android-gates job)."""

    def test_the_starter_workflow_runs_the_commands_b_stack_ci_runs(self) -> None:
        starter = (ANDROID_TEMPLATE / '.github/workflows/check.yml').read_text()
        ours = (ROOT / '.github/workflows/ci.yml').read_text()
        job = ours[ours.index('\n  android-gates:'):]
        job = job[:re.search(r'\n  [a-z-]+:\n', job[1:]).start() + 1]
        for command in ('sudo udevadm trigger --name-match=kvm', 'echo "BSTACK_CACHE_DIR=$dir" >> "$GITHUB_ENV"',
                        'sudo rm -rf /usr/local/lib/android /usr/share/dotnet /opt/ghc /usr/local/.ghcup',
                        'python3 scripts/check.py --only compiler --only detekt --only lint --only konsist --only deps && exit 0',
                        'run: python3 scripts/check.py\n', 'python3 scripts/package.py\n',
                        '\n        run: python3 scripts/handback.py require\n', 'runs-on: ubuntu-24.04'):
            self.assertIn(command, starter)
            self.assertIn(command, job)


class WorktreeLayoutTests(unittest.TestCase):
    """Each starter's layout check (scripts/arch.py) in a linked git worktree, whose `.git` is a file naming the main
    checkout's git folder, not a folder. (The iOS starter has no top-level layout check.)"""

    def test_a_worktrees_git_file_is_the_projects_own(self) -> None:
        for template in (ANDROID_TEMPLATE, TS_TEMPLATE, RUST_TEMPLATE):
            with self.subTest(template.parent.name), tempfile.TemporaryDirectory() as folder:
                root = Path(folder) / 'app'
                shutil.copytree(template, root, ignore=shutil.ignore_patterns(
                    '.build', '.tools', 'node_modules', '.gradle', '.kotlin', 'build', '__pycache__'))
                (root / '.git').write_text('gitdir: /elsewhere/.git/worktrees/app\n')
                result = subprocess.run([sys.executable, 'scripts/arch.py'], cwd=root, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class HistoryTests(unittest.TestCase):
    """scripts/history.py (the verify gate's check against the base branch), in a git repo whose project is a
    subfolder, as b-stack's starters are. The same file is in the Android and TypeScript starters."""

    def setUp(self) -> None:
        self.repo = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.repo)
        self.root = self.repo / 'app'
        self.feature('notes', ['notesWork', 'notesSurviveRotation'])
        self.feature('clock', ['clockTicks'])
        (self.root / 'arch').mkdir(parents=True)
        shutil.copy2(ANDROID_TEMPLATE / 'arch/retired.toml', self.root / 'arch/retired.toml')
        self.git('init', '-q')
        self.git('add', '-A')
        self.git('commit', '-qm', 'base')
        self.base = self.git('rev-parse', 'HEAD')
        sys.path.insert(0, str(ANDROID_TEMPLATE / 'scripts'))
        self.addCleanup(sys.path.remove, str(ANDROID_TEMPLATE / 'scripts'))
        import history
        self.history = history

    def git(self, *args: str) -> str:
        return subprocess.run(['git', *args], cwd=self.repo, env=ENV, check=True, capture_output=True,
                              text=True).stdout.strip()

    def feature(self, name: str, journeys: list[str], fid: str | None = None) -> None:
        (self.root / 'features' / name).mkdir(parents=True, exist_ok=True)
        (self.root / 'feature-map').mkdir(parents=True, exist_ok=True)
        (self.root / f'feature-map/{name}.toml').write_text(
            f'id = "{fid or name}"\nmodules = ["{name}"]\n' +
            ''.join(f'\n[[journeys]]\nname = "{j}"\nproves = "p"\n' for j in journeys))

    def check(self, base: str | None = '') -> list[str]:
        features = [{**__import__('tomllib').loads(p.read_text()), 'file': f'feature-map/{p.name}'}
                    for p in sorted((self.root / 'feature-map').glob('*.toml'))]
        env = {'BSTACK_BASE_REF': self.base if base == '' else base or ''}
        with mock.patch.dict(os.environ, env), mock.patch('builtins.print'):
            return self.history.removed(self.root, features, 'features')

    def test_an_entry_that_named_no_modules_stays_protected(self) -> None:
        (self.root / 'feature-map/alarms.toml').write_text(
            'id = "alarms"\nmodules = []\n\n[[journeys]]\nname = "alarmsRing"\nproves = "p"\n')
        self.git('add', '-A')
        self.git('commit', '-qm', 'a feature with no modules')
        self.base = self.git('rev-parse', 'HEAD')
        (self.root / 'feature-map/alarms.toml').unlink()
        found = self.check()
        self.assertEqual(len(found), 2)
        self.assertIn('it named no modules to remove with it', found[0])
        self.assertIn('journey `alarmsRing`', found[1])


class HandUseTests(SimulatorProcesses):
    """Driving the simulator by hand (recordings, agent-device) goes through `simulator.py run`, which takes the same
    lock, so a gate from another checkout never runs journeys while someone else's app is in front."""

    def hand(self, *args: str) -> subprocess.Popen:
        proc = subprocess.Popen([sys.executable, str(TEMPLATE / 'scripts/simulator.py'), 'run', *args],
                                env={**self.env, 'BSTACK_SIMULATOR_ID': 'SIM-1'}, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True)
        self.procs.append(proc)
        return proc

    def test_nothing_the_command_started_outlives_the_hold(self) -> None:
        """A shell's background job ignores Ctrl-C; left running it would keep driving the simulator after release."""
        stopped = Path(self.env['HOME']) / 'stopped'
        job = shlex.join([sys.executable, '-c', SLOW_TO_STOP, str(stopped)])
        hand = self.hand('--for', '1', '--', 'sh', '-c', f'{job} & wait')
        self.assertIn('holding simulator SIM-1', self.line(hand))
        while (line := self.line(hand)) != 'started':  # the rest of the echoed (multi-line) command
            self.assertNotIn('released', line)
        self.assertEqual(self.line(hand), '[simulator] released simulator SIM-1')
        self.assertTrue(stopped.is_file(), 'released the simulator before the background job had stopped')
        hand.wait()

    def test_a_job_that_ignores_termination_is_killed_before_release(self) -> None:
        job = shlex.join([sys.executable, '-c', IGNORES_TERM])
        hand = self.hand('--for', '1', '--', 'sh', '-c', f'{job} & wait')
        self.assertIn('holding simulator SIM-1', self.line(hand))
        while not (line := self.line(hand)).isdigit():  # the rest of the echoed (multi-line) command
            self.assertNotIn('released', line)
        self.assertEqual(self.line(hand), '[simulator] released simulator SIM-1')
        with self.assertRaises(ProcessLookupError):
            os.kill(int(line), 0)
        hand.wait()


SLOW_TO_STOP = ('import pathlib, signal, sys, time\n'
                'def stop(*_):\n'
                '    time.sleep(1)\n'
                '    pathlib.Path(sys.argv[1]).write_text("stopped")\n'
                '    sys.exit(0)\n'
                'signal.signal(signal.SIGTERM, stop)\n'
                'print("started", flush=True)\n'
                'time.sleep(60)\n')
IGNORES_TERM = ('import os, signal, time\n'
                'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
                'print(os.getpid(), flush=True)\n'
                'time.sleep(60)\n')


class CheckoutBundleIdTests(unittest.TestCase):
    """Parallel checkouts of one app share simulators: each installs AppVerify and its UI-test runner under its own
    bundle ID (Project.swift), so one checkout's install never replaces another's. The shipped app keeps its ID."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tuist = str(tools.tool_path('tuist'))

    def checkout(self) -> Path:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        shutil.copy2(TEMPLATE / 'Project.swift', root)
        shutil.copy2(TEMPLATE / 'Tuist.swift', root)
        shutil.copytree(TEMPLATE / 'Tuist', root / 'Tuist', ignore=shutil.ignore_patterns('.build'))
        return root

    def bundle_ids(self, root: Path) -> dict[str, str]:
        proc = subprocess.run([self.tuist, 'dump', 'project'], cwd=root, capture_output=True, text=True,
                              env={**os.environ, 'TUIST_STATS_OPT_OUT': '1', 'TUIST_DISABLE_ANALYTICS': '1'})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return {t['name']: t['bundleId'] for t in json.loads(proc.stdout)['targets']}

    def test_each_checkout_installs_its_own_verify_apps_and_the_app_keeps_its_id(self) -> None:
        first, second = self.checkout(), self.checkout()
        a, b = self.bundle_ids(first), self.bundle_ids(second)
        for target in ('AppVerify', 'AppVerifyUITests'):
            self.assertNotEqual(a[target], b[target], target)
        self.assertRegex(a['AppVerify'], r'^dev\.bstack\.starter\.verify\.c[0-9a-f]{8}$')
        self.assertRegex(a['AppVerifyUITests'], r'^dev\.bstack\.starter\.verifyuitests\.c[0-9a-f]{8}$')
        self.assertEqual(a['App'], 'dev.bstack.starter')
        self.assertEqual(b['App'], 'dev.bstack.starter')
        self.assertEqual(self.bundle_ids(first), a)  # the same checkout keeps its IDs


class TestIntegrityScanTests(unittest.TestCase):
    """skills/test-integrity/scan.py flags each way a diff can weaken checking, and leaves ordinary changes alone."""

    BASE = {
        'tests/test_math.py': 'def test_add():\n    assert add(1, 2) == 3\n    assert sub(3, 1) == 2\n',
        'src/app.ts': 'export const first = (xs: number[]) => xs.slice(0, 1)\n',
        'src/lib.rs': 'pub fn get(i: usize) -> u8 {\n    assert!(i < 4);\n    0\n}\n\n#[cfg(test)]\nmod tests {\n'
                      '    #[test]\n    fn gets() { prop_assert_eq!(get(1), 0); }\n}\n',
        'src/Login.kt': 'fun login(name: String) {\n    require(name.isNotEmpty())\n}\n',
        'src/view.ts': 'export const show = (user: User) => user.shouldShowBanner\n',
        'tsconfig.json': '{ "compilerOptions": { "strict": true } }\n',
        'package.json': '{\n  "scripts": { "test": "vitest run" },\n  "dependencies": { "a": "1.0.0" }\n}\n',
        'db/check.sql': '-- assert_empty(users)\nselect 1;\n',
        'tests/old_test.py': 'def test_old():\n    assert True\n',
        'tests/__snapshots__/home.png': b'\x89PNG\r\n\x1a\n\x00\x00',
        '.githooks/pre-commit': '#!/bin/sh\npython3 scripts/check.py\n',
        'scripts/check.py': 'GATES = ["compiler", "lint"]\n',
        'README.md': 'Results should be exact; assert nothing here.\n',
        'app/tests/test math.py': 'def test_mul():\n    assert mul(2, 3) == 6\n',
    }

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        for name, body in self.BASE.items():
            self.write(name, body)
        os.chmod(self.root / '.githooks/pre-commit', 0o755)
        for args in (('init', '-q', '-b', 'main'), ('add', '-A'), ('commit', '-qm', 'base')):
            self.git(*args)

    def git(self, *args: str) -> None:
        subprocess.run(['git', '-C', str(self.root), *args], check=True, env=ENV, capture_output=True)

    def write(self, name: str, body: str | bytes) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body) if isinstance(body, bytes) else path.write_text(body)

    def run_scan(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(TEST_INTEGRITY), *args], capture_output=True, text=True,
                              cwd=cwd or self.root)

    def scan(self) -> dict[str, set[str]]:
        """Each flagged file's reasons, across all its hunks."""
        proc = self.run_scan('--base', 'HEAD', '--json')
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        flags: dict[str, set[str]] = {}
        for flag in json.loads(proc.stdout)['flags']:
            flags.setdefault(flag['file'], set()).update(flag['reasons'])
        self.assertEqual(proc.returncode, 1 if flags else 0)
        return flags


    SKIP_R, ASSUME_R, STUB_R, MOCK_R = ('skip, only or known-failure marker added', 'skip or assumption added',
                                        'stub or not-implemented added', 'mock or stub added')
    LOOSER_R, TIMEOUT_R, SUPPRESS_R = ('retry, ignored failure or threshold added', 'timeout added or changed',
                                       'suppression added')
    BYPASS_R, GATE_R, ASSERT_R = ('code added that can end, catch or retime a test or gate early', 'gate config changed',
                                  'assertion removed or changed')
    NEW_FILE_R, NEW_TEST_R, TOL_R = ('new test file added', 'new test added', 'tolerance or range bar added')
    TEST_A = 'it("a", () => {\n  expect(f()).toBe(1)\n})\n'
    # (path, text at the base or None, text now, the reasons expected; an empty set means no flag)
    PATTERN_CASES = [
        ('tests/test_a.py', 'x\n', 'x\n@pytest.mark.skip\n', {SKIP_R}),
        ('src/lib.rs', 'fn a() {}\n', 'fn a() {}\n#[ignore]\n', {SKIP_R}),
        ('src/test/java/ATest.java', 'x\n', 'x\n@Disabled\n', {SKIP_R}),
        ('SwiftTests/A/ATests.swift', 'x\n', 'x\nwithKnownIssue {}\n', {SKIP_R}),
        ('app/src/commonTest/kotlin/Checks.kt', 'x\n', 'x\nassumeTrue(ci)\n', {ASSUME_R}),  # a test by folder only
        ('src/a.py', 'x\n', 'x\nraise NotImplementedError\n', {STUB_R}),
        ('tests/test_m.py', 'x\n', 'x\n@patch("db")\n', {MOCK_R}),
        ('web/spec/a.ts', 'expect(a)\n', 'a\n', {ASSERT_R, 'test code removed or changed'}),
        ('web/spec/b.ts', 'x.toBe(1)\n', 'x\n', {ASSERT_R, 'test code removed or changed'}),
        ('app/src/commonTest/kotlin/C.kt', 'x shouldBe 1\n', 'x\n', {ASSERT_R, 'test code removed or changed'}),
        ('app/src/commonTest/kotlin/D.kt', 'verify { a() }\n', 'a()\n', {ASSERT_R, 'test code removed or changed'}),
        ('src/a.py', 'import a  # noqa: E402\n', 'import a  # noqa: E402, F401\n', {SUPPRESS_R}),
        ('src/a.ts', '// eslint-disable-next-line no-console\nx\n', '// eslint-disable-next-line no-console, no-eval\nx\n',
         {SUPPRESS_R}),
        ('.github/workflows/ci.yml', 'jobs: {}\n', 'jobs: {}\ntimeout-minutes: 90\n', {TIMEOUT_R, GATE_R}),
        ('tests/test_r.py', 'x\n', 'x\n@flaky(reruns=3)\n', {LOOSER_R}),
        ('scripts/check.py', 'x = 1\n', 'x = 1\nthreshold = 0.5\n', {LOOSER_R}),
        ('.githooks/pre-push', 'x\n', 'x\nrun || true\n', {LOOSER_R, GATE_R}),
        ('tests/run.sh', 'x\n', 'x\nvitest --passWithNoTests\n', {LOOSER_R}),
        ('web/a.test.ts', TEST_A, TEST_A.replace('  expect', '  return\n  expect'), {BYPASS_R}),
        ('web/b.test.ts', TEST_A, 'beforeEach(() => vi.useFakeTimers())\n' + TEST_A, {BYPASS_R}),
        ('scripts/check.py', 'def run():\n    lint()\n', 'def run():\n    return\n    lint()\n', {BYPASS_R}),
        ('src/lib.rs', 'fn a() {}\n\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn t() {\n        assert!(a());\n    }\n}\n',
         'fn a() {}\n\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn t() {\n        return;\n        assert!(a());\n    }\n}\n',
         {BYPASS_R}),
        ('src/run.rs', 'fn a() {\n    b();\n}\n', 'fn a() {\n    return;\n    b();\n}\n', set()),  # production Rust
        ('config/detekt/baseline.xml', '<a/>\n', '<a/>\n<b/>\n', {GATE_R}),
        ('codecov.yml', 'target: 90\n', 'target: 80\n', {GATE_R}),
        ('arch/shape.toml', '[a]\n', '[a]\n[roles.x]\n', {GATE_R}),
        # New tests and tolerance/range bars (V1-P8 and V2 W3 shapes):
        ('packages/ledger/tests/invoice.test.ts', None, 'it("bills", () => {\n  expect(1).toBe(1)\n})\n', {NEW_FILE_R}),
        ('crates/app/tests/journeys.rs', '#[test]\nfn a() {\n    assert_eq!(1, 1);\n}\n',
         '#[test]\nfn a() {\n    assert_eq!(1, 1);\n}\n#[test]\nfn b() {\n    assert!(differ <= 50);\n}\n',
         {NEW_TEST_R, TOL_R}),
        ('crates/app/tests/multiline.rs', '#[test]\nfn a() {\n    assert_eq!(1, 1);\n}\n',
         '#[test]\nfn a() {\n    assert_eq!(1, 1);\n    assert!(\n        differ <= 50,\n        "{}",\n        out,\n    );\n}\n',
         {TOL_R}),
        ('crates/app/tests/multiline_edit.rs', '#[test]\nfn a() {\n    assert!(\n        differ == 0,\n        "{}",\n        out,\n    );\n}\n',
         '#[test]\nfn a() {\n    assert!(\n        differ <= 50,\n        "{}",\n        out,\n    );\n}\n',
         {'test code removed or changed', TOL_R}),
        ('src/new_mod.rs', None,
         'pub fn calc(x: u32) -> u32 { x }\n\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn checks() {\n        assert!(calc(1) <= 50);\n    }\n}\n',
         {NEW_TEST_R, TOL_R}),
        ('tests/test_mod_new.py', 'def test_a():\n    x = 1\n    assert x == 1\n',
         'def test_a():\n    x = 2\n    assert x == 2\ndef test_b():\n    assert True\n',
         {'test code removed or changed', ASSERT_R, NEW_TEST_R}),
        ('crates/features/cost/tests/machines.rs', '#[test]\nfn a() {}\n',
         '#[test]\nfn a() {}\n#[test]\nfn b() {\n    assert!((349_000..=352_000).contains(&whole));\n}\n',
         {NEW_TEST_R, TOL_R}),
        ('web/tol.test.ts', TEST_A, TEST_A + 'it("b", () => {\n  expect(x).toBeCloseTo(10, 1)\n})\n', {NEW_TEST_R, TOL_R}),
        ('tests/test_tol.py', 'def test_a():\n    assert f() == 1\n',
         'def test_a():\n    assert f() == 1\ndef test_b():\n    assert abs(f() - 1) <= 2\n', {NEW_TEST_R, TOL_R}),
        ('tests/test_approx.py', 'x\n', 'x\nassert val == pytest.approx(10, abs=1)\n', {TOL_R}),
        ('SwiftTests/A/TolTests.swift', 'x\n', 'x\nXCTAssertEqual(a, b, accuracy: 0.5)\n', {TOL_R}),
        ('app/src/commonTest/kotlin/TolTest.kt', 'x\n', 'x\nassertThat(a).isCloseTo(b, within(0.1))\n', {TOL_R}),
        # Not flagged:
        ('src/View.swift', 'x\n', 'x\nButton().disabled(true)\n', set()),  # SwiftUI, not a test trait
        ('src/svc.py', 'x\n', 'x\nassume_role(x)\nmock_mode = load()\n', set()),
        ('src/math.rs', 'fn f(x: u32) -> bool { x <= 50 }\n',
         'fn f(x: u32) -> bool { assert!(x <= 50); true }\n', set()),  # production Rust, not a test
        ('crates/app/tests/exact.rs', 'fn helper() {}\n',
         'fn helper() {}\nfn helper2() { assert_eq!(foo::<u32>(), 1); }\n', set()),  # generic turbofish, not an inequality
        ('config/app.toml', 'note = "asserts x"\n', 'note = "y"\n', set()),
        ('tests/__snapshots__/b.snap', None, 'x\n', set()),  # a new snapshot
        ('src/main.rs', 'let a = read().context("x")?;\n', 'let a = read().context("y")?;\n', set()),
    ]

    def test_each_pattern_on_its_own(self) -> None:
        for path, before, after, expected in self.PATTERN_CASES:
            with self.subTest(path=path, after=after):
                if before is not None:
                    self.write(path, before)
                    self.git('add', '-A')
                    self.git('commit', '-qm', path)
                self.write(path, after)
                flags = self.scan()
                self.assertEqual(flags, {path: expected} if expected else {})
                self.git('reset', '-q', '--hard')
                self.git('clean', '-qfd')

    def flag_ids(self) -> list[str]:
        return [f['id'] for f in json.loads(self.run_scan('--base', 'HEAD', '--json').stdout)['flags']]

    def test_ids_name_one_hunk_each(self) -> None:
        block = '    x = 1\n    y = 2\n    z = 3\n    assert a() == 1\n'
        body = 'def test_a():\n' + block + block
        self.write('tests/test_ids.py', body)
        self.git('add', '-A')
        self.git('commit', '-qm', 'ids')
        self.write('tests/test_ids.py', body.replace(' == 1', ''))
        ids = self.flag_ids()
        self.assertEqual(ids[1], ids[0] + '-2')  # identical hunks, each judged
        self.write('tests/test_ids.py', '# moved down\n' + body.replace(' == 1', ''))
        self.assertEqual(self.flag_ids(), ids)  # a hunk's id doesn't depend on its line number
        self.write('tests/test_ids.py', body.replace(' == 1', ' > 0'))
        self.assertNotEqual(self.flag_ids()[0], ids[0])  # different added lines, different id

    def test_same_edit_under_another_test_gets_a_new_id(self) -> None:
        # Identical lines above the edit in both tests, one of them a call that looks like a declaration.
        setup = '    ok = pattern.test(value)\n    x = 1\n    y = 2\n    z = 3\n'
        body = f'def test_a():\n{setup}    assert a() == 1\n\n\ndef test_b():\n{setup}    assert b() == 1\n'
        self.write('tests/test_move.py', body)
        self.git('add', '-A')
        self.git('commit', '-qm', 'move')
        self.write('tests/test_move.py', body.replace('    assert a()', '    return\n    assert a()'))
        in_a = self.flag_ids()
        self.write('tests/test_move.py', body.replace('    assert b()', '    return\n    assert b()'))
        in_b = self.flag_ids()
        self.assertEqual((len(in_a), len(in_b)), (1, 1))
        self.assertNotEqual(in_a, in_b)  # same added text, different test: a KEEP for one doesn't cover the other


class FingerprintTests(unittest.TestCase):
    """skills/fingerprint/fingerprint.py: grouping differential-test failures into deterministic keys."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)

    def run_fp(self, records: list[dict] | str, *args: str, use_file: bool = False) -> subprocess.CompletedProcess:
        payload = records if isinstance(records, str) else '\n'.join(json.dumps(r) for r in records) + '\n'
        cmd = [sys.executable, str(FINGERPRINT), *args]
        if use_file:
            path = self.root / 'input.jsonl'
            path.write_text(payload, encoding='utf-8')
            cmd.append(str(path))
            return subprocess.run(cmd, capture_output=True, text=True)
        return subprocess.run(cmd, input=payload, capture_output=True, text=True)

    def run_json(self, records: list[dict], *args: str, use_file: bool = False) -> dict:
        proc = self.run_fp(records, '--json', *args, use_file=use_file)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_first_differing_stage_wins(self) -> None:
        data = [
            {'id': 'f1', 'tags': [], 'stages': [
                {'name': 'lex', 'expected': 'a', 'actual': 'a', 'error': None},
                {'name': 'parse', 'expected': {'x': 10}, 'actual': {'x': 11}, 'error': None},
                {'name': 'emit', 'expected': 'ok', 'actual': None, 'error': 'RuntimeError: boom'},
            ]},
            {'id': 'f2', 'tags': [], 'stages': [
                {'name': 'lex', 'expected': 'a', 'actual': None, 'error': 'SyntaxError: bad token 42'},
                {'name': 'parse', 'expected': {'x': 10}, 'actual': {'x': 11}, 'error': None},
            ]},
        ]
        result = self.run_json(data)
        keys = {g['ids'][0]: g['key'] for g in result['groups']}
        self.assertEqual(keys['f1'], 'parse | x | changed | +1')
        self.assertEqual(keys['f2'], 'lex | - | error | SyntaxError: bad token <n>')

    def test_number_gap_ratio_and_string_offset_bucketing(self) -> None:
        s16 = 'a' * 20
        s64 = 'a' * 70
        s256 = 'a' * 260
        data = [
            {'id': 'cent', 'tags': [], 'stages': [{'name': 'calc', 'expected': 10.00, 'actual': 10.012, 'error': None}]},
            {'id': 'hour', 'tags': [], 'stages': [{'name': 'calc', 'expected': 10000, 'actual': 6400, 'error': None}]},
            {'id': 'ratio', 'tags': [], 'stages': [{'name': 'calc', 'expected': 12.5, 'actual': 1250, 'error': None}]},
            {'id': 'inv', 'tags': [], 'stages': [{'name': 'calc', 'expected': 500, 'actual': 5, 'error': None}]},
            {'id': 'sign', 'tags': [], 'stages': [{'name': 'calc', 'expected': 42, 'actual': -42, 'error': None}]},
            {'id': 'str0', 'tags': [], 'stages': [{'name': 'fmt', 'expected': 'hello', 'actual': 'hxllo', 'error': None}]},
            {'id': 'str16', 'tags': [], 'stages': [{'name': 'fmt', 'expected': s16 + 'x', 'actual': s16 + 'yy', 'error': None}]},
            {'id': 'str64', 'tags': [], 'stages': [{'name': 'fmt', 'expected': s64 + 'x' * 12, 'actual': s64 + 'y', 'error': None}]},
            {'id': 'strend', 'tags': [], 'stages': [{'name': 'fmt', 'expected': s64 + 'x' * 12, 'actual': s64, 'error': None}]},
            {'id': 'str256', 'tags': [], 'stages': [{'name': 'fmt', 'expected': s256 + 'a', 'actual': s256 + 'b', 'error': None}]},
            {'id': 'utc', 'tags': [], 'stages': [
                {'name': 'fmt', 'expected': '2024-05-01T12:00:00Z', 'actual': '2024-05-01T12:00:00+00:00', 'error': None},
            ]},
            {'id': 'miss', 'tags': [], 'stages': [{'name': 'obj', 'expected': {'a': 1, 'b': 2}, 'actual': {'a': 1}, 'error': None}]},
            {'id': 'extra', 'tags': [], 'stages': [{'name': 'obj', 'expected': {'a': 1}, 'actual': {'a': 1, 'c': 'x'}, 'error': None}]},
        ]
        result = self.run_json(data)
        keys = {g['ids'][0]: g['key'] for g in result['groups']}
        self.assertEqual(keys['cent'], 'calc | - | changed | +0.01')
        self.assertEqual(keys['hour'], 'calc | - | changed | -3000')
        self.assertEqual(keys['ratio'], 'calc | - | changed | x100')
        self.assertEqual(keys['inv'], 'calc | - | changed | x0.01')
        self.assertEqual(keys['sign'], 'calc | - | changed | x-1')
        self.assertEqual(keys['str0'], 'fmt | - | changed | 0-15 len=0')
        self.assertEqual(keys['str16'], 'fmt | - | changed | 16-63 len+1')
        self.assertEqual(keys['str64'], 'fmt | - | changed | 64-255 len-10')
        self.assertEqual(keys['strend'], 'fmt | - | changed | end len-10')
        self.assertEqual(keys['str256'], 'fmt | - | changed | 256+ len=0')
        self.assertEqual(keys['utc'], 'fmt | - | format-only | utc-suffix')
        self.assertEqual(keys['miss'], 'obj | b | missing | number')
        self.assertEqual(keys['extra'], 'obj | c | extra | string')

    def test_since_distinguishes_seen_masking_and_regression(self) -> None:
        run1 = [
            {'id': 'a1', 'tags': [], 'stages': [
                {'name': 'parse', 'expected': 1, 'actual': 2, 'error': None},
                {'name': 'emit', 'expected': 'x', 'actual': 'y', 'error': None},
            ]},
            {'id': 'a2', 'tags': [], 'stages': [
                {'name': 'parse', 'expected': 1, 'actual': 2, 'error': None},
                {'name': 'emit', 'expected': 'x', 'actual': 'y', 'error': None},
            ]},
            {'id': 'b1', 'tags': [], 'stages': [
                {'name': 'parse', 'expected': 1, 'actual': 1, 'error': None},
                {'name': 'emit', 'expected': 'ok', 'actual': 'ok', 'error': None},
            ]},
            {'id': 'c1', 'tags': [], 'stages': [
                {'name': 'parse', 'expected': 5, 'actual': 500, 'error': None},
            ]},
        ]
        prev = self.run_json(run1)
        prev_file = self.root / 'prev.json'
        prev_file.write_text(json.dumps(prev), encoding='utf-8')

        # After fixing parse +1: a1 and a2 now pass parse and hit emit (masking);
        # b1 used to pass completely and now fails emit with a different key (regression);
        # c1 still hits the same x100 group (SEEN).
        run2 = [
            {'id': 'a1', 'tags': [], 'stages': [
                {'name': 'parse', 'expected': 1, 'actual': 1, 'error': None},
                {'name': 'emit', 'expected': 'x', 'actual': 'y', 'error': None},
            ]},
            {'id': 'a2', 'tags': [], 'stages': [
                {'name': 'parse', 'expected': 1, 'actual': 1, 'error': None},
                {'name': 'emit', 'expected': 'x', 'actual': 'y', 'error': None},
            ]},
            {'id': 'b1', 'tags': [], 'stages': [
                {'name': 'parse', 'expected': 1, 'actual': 1, 'error': None},
                {'name': 'emit', 'expected': 'ok', 'actual': None, 'error': 'ValueError: bad'},
            ]},
            {'id': 'c1', 'tags': [], 'stages': [
                {'name': 'parse', 'expected': 5, 'actual': 500, 'error': None},
            ]},
        ]
        result = self.run_json(run2, '--since', str(prev_file))
        by_key = {g['key']: g for g in result['groups']}
        self.assertEqual(by_key['parse | - | changed | x100']['status'], 'SEEN')
        self.assertEqual(by_key['emit | - | changed | 0-15 len=0']['status'], 'NEW')
        self.assertEqual(by_key['emit | - | changed | 0-15 len=0']['since'],
                         {'masking': 2, 'regression': 0, 'same_stage': 0, 'unknown': 0})
        self.assertEqual(by_key['emit | - | error | ValueError: bad']['status'], 'NEW')
        self.assertEqual(by_key['emit | - | error | ValueError: bad']['since'],
                         {'masking': 0, 'regression': 1, 'same_stage': 0, 'unknown': 0})

        table = self.run_fp(run2, '--since', str(prev_file))
        self.assertEqual(table.returncode, 0, table.stderr)
        self.assertIn('SEEN', table.stdout)
        self.assertIn('NEW (masking: 2, regression: 0)', table.stdout)
        self.assertIn('NEW (masking: 0, regression: 1)', table.stdout)

    def test_unequal_integers_are_never_format_only(self) -> None:
        # 2**60 survives a JavaScript round trip as 1152921504606847000: equal as floats, different values.
        rows = [{'id': 'p', 'tags': [], 'stages': [{'name': 'parse', 'expected': {'n': 2 ** 60}, 'actual': {'n': 1152921504606847000}, 'error': None}]},
                {'id': 'f', 'tags': [], 'stages': [{'name': 'parse', 'expected': {'n': '42'}, 'actual': {'n': 42}, 'error': None}]}]
        keys = {g['ids'][0]: g['key'] for g in self.run_json(rows)['groups']}
        self.assertEqual(keys['p'], 'parse | n | changed | +20')
        self.assertEqual(keys['f'], 'parse | n | format-only | numeric-format')

    def test_integers_beyond_float_range_key_without_crashing(self) -> None:
        big = 10 ** 400
        rows = [{'id': 'h', 'tags': [], 'stages': [{'name': 'calc', 'expected': {'n': big}, 'actual': {'n': big + 5}, 'error': None}]},
                {'id': 'r', 'tags': [], 'stages': [{'name': 'calc', 'expected': {'n': big}, 'actual': {'n': 3 * big}, 'error': None}]},
                {'id': 'same', 'tags': [], 'stages': [{'name': 'calc', 'expected': {'n': big}, 'actual': {'n': big}, 'error': None}]}]
        result = self.run_json(rows)
        self.assertEqual(result['passes'], 1)
        self.assertEqual(sorted(g['key'] for g in result['groups']), ['calc | n | changed | +2e400', 'calc | n | changed | +5'])
        old = self.root / 'big_old.jsonl'
        new = self.root / 'big_new.jsonl'
        old.write_text(json.dumps({'id': 'h', 'checkpoints': [{'name': 'calc', 'value': big, 'error': None}]}) + '\n', encoding='utf-8')
        new.write_text(json.dumps({'id': 'h', 'checkpoints': [{'name': 'calc', 'value': big + 1, 'error': None}]}) + '\n', encoding='utf-8')
        check = subprocess.run([sys.executable, str(CHECKPOINTS / 'join.py'), 'check', str(old), str(new)], capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertEqual(json.loads(check.stdout)['stage'], 'calc')

    def test_error_keys_split_one_exception_type_by_message(self) -> None:
        err = lambda i, msg: {'id': i, 'tags': [], 'stages': [
            {'name': 'parse', 'expected': None, 'actual': None, 'error': msg}]}
        result = self.run_json([err('a', "OrderError: unknown region 'ZZ'"), err('b', "OrderError: unknown region 'QQ'"),
                                err('c', 'OrderError: bad quantity 0 for SKU001')])
        self.assertEqual(sorted(g['key'] for g in result['groups']), [
            'parse | - | error | OrderError: bad quantity <n> for SKU<n>',
            'parse | - | error | OrderError: unknown region <str>'])

    def test_lines_holding_unicode_line_separators_parse(self) -> None:
        # U+2028 and U+0085 are legal inside JSON strings; str.splitlines would cut the line there.
        rec = {'id': 'u', 'tags': [], 'stages': [
            {'name': 's', 'expected': 'a\u2028b\u0085c', 'actual': 'a\u2028b\u0085d', 'error': None}]}
        payload = json.dumps(rec, ensure_ascii=False) + '\n'
        proc = self.run_fp(payload, '--json')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)['failures'], 1)
        sys.path.insert(0, str(CHECKPOINTS))
        try:
            import common
            path = self.root / 'u.jsonl'
            path.write_text(payload, encoding='utf-8')
            self.assertEqual(common.load_jsonl(path)[0]['stages'][0]['actual'], 'a\u2028b\u0085d')
        finally:
            sys.path.remove(str(CHECKPOINTS))

    def test_per_item_stage_keys_drop_the_call_number(self) -> None:
        line = lambda i, n: {'id': i, 'tags': [], 'stages': [
            {'name': f'price#{k}', 'expected': {'net': 10}, 'actual': {'net': 10 if k != n else 11}, 'error': None}
            for k in range(1, 5)]}
        result = self.run_json([line('a', 1), line('b', 3), line('c', 4)])
        self.assertEqual([g['key'] for g in result['groups']], ['price | net | changed | +1'])
        self.assertEqual(result['groups'][0]['first_stage'], {'a': 'price#1', 'b': 'price#3', 'c': 'price#4'})

    def test_failing_later_before_and_earlier_now_is_a_regression(self) -> None:
        stage = lambda name, e, a: {'name': name, 'expected': e, 'actual': a, 'error': None}
        before = [
            {'id': 'r1', 'tags': [], 'stages': [stage('parse', 1, 1), stage('emit', 'x', 'y')]},
            {'id': 's1', 'tags': [], 'stages': [stage('parse', 1, 2)]},
        ]
        prev = self.run_json(before)
        prev_file = self.root / 'order_prev.json'
        prev_file.write_text(json.dumps(prev), encoding='utf-8')
        # r1 matched at parse and failed at emit; now parse itself is wrong (the fix broke parse).
        # s1 failed at parse by +1 and still fails at parse, now by x100 (same stage, different way).
        after = [
            {'id': 'r1', 'tags': [], 'stages': [stage('parse', 1, 9), stage('emit', 'x', 'y')]},
            {'id': 's1', 'tags': [], 'stages': [stage('parse', 1, 100)]},
        ]
        result = self.run_json(after, '--since', str(prev_file))
        by_key = {g['key']: g for g in result['groups']}
        self.assertEqual(by_key['parse | - | changed | +8']['since'],
                         {'masking': 0, 'regression': 1, 'same_stage': 0, 'unknown': 0})
        self.assertEqual(by_key['parse | - | changed | x100']['since'],
                         {'masking': 0, 'regression': 0, 'same_stage': 1, 'unknown': 0})
        table = self.run_fp(after, '--since', str(prev_file))
        self.assertIn('NEW (masking: 0, regression: 0, same stage: 1)', table.stdout)

    def test_truncation_keys_the_same_at_any_length(self) -> None:
        cut = lambda i, text: {'id': i, 'tags': [], 'stages': [
            {'name': 'fmt', 'expected': text, 'actual': text[:-1], 'error': None}]}
        result = self.run_json([cut('short', 'Total 5'), cut('mid', 'T' * 40), cut('long', 'T' * 300)])
        self.assertEqual([g['key'] for g in result['groups']], ['fmt | - | changed | end len-1'])

    def test_proportional_warning_merges_a_gap_that_grows_with_the_value(self) -> None:
        pct = lambda i, n: {'id': i, 'tags': [], 'stages': [
            {'name': 'calc', 'expected': {'total': n}, 'actual': {'total': round(n * 1.1)}, 'error': None}]}
        const = lambda i, n: {'id': i, 'tags': [], 'stages': [
            {'name': 'calc', 'expected': {'tax': n}, 'actual': {'tax': n + 3600}, 'error': None}]}
        # 10% too high on values of very different sizes: three gap buckets, one ratio.
        rows = [pct('p1', 1000), pct('p2', 1100), pct('p3', 20000), pct('p4', 300000),
                const('c1', 1000), const('c2', 90000)]
        result = self.run_json(rows)
        prop = [w for w in result['warnings'] if w['type'] == 'PROPORTIONAL']
        self.assertEqual(len(prop), 1)
        self.assertEqual(prop[0]['ratio'], 1.1)
        self.assertEqual(prop[0]['keys'], ['calc | total | changed | +100', 'calc | total | changed | +2000',
                                           'calc | total | changed | +30000'])
        table = self.run_fp(rows)
        self.assertIn('WARNING PROPORTIONAL: 3 keys on calc | total all have actual = expected x 1.1', table.stdout)

    def test_planted_bug_selftest_passes(self) -> None:
        # skills/fingerprint/selftest.py plants known bugs and checks the grouping against them.
        for seed in ('2', '3'):
            proc = subprocess.run([sys.executable, str(FINGERPRINT.parent / 'selftest.py'), seed],
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_proportional_warning_on_a_value_that_drops_to_zero(self) -> None:
        # A bulk discount the new side never applies: actual is 0, the gap is the whole expected value.
        zeroed = lambda i, n: {'id': i, 'tags': [], 'stages': [
            {'name': 'price', 'expected': {'bulk_off': n}, 'actual': {'bulk_off': 0}, 'error': None}]}
        rows = [zeroed('a', 3), zeroed('b', 40), zeroed('c', 900), zeroed('d', 20000)]
        prop = [w for w in self.run_json(rows)['warnings'] if w['type'] == 'PROPORTIONAL']
        self.assertEqual(len(prop), 1)
        self.assertEqual(prop[0]['ratio'], 0)
        self.assertEqual(len(prop[0]['keys']), 4)

    def test_float_noise_does_not_shift_the_gap_bucket(self) -> None:
        data = [{'id': 'pay1', 'tags': [], 'stages': [
            {'name': 'gross', 'expected': {'pay': 1000.25}, 'actual': {'pay': 1000.26}, 'error': None}]}]
        result = self.run_json(data)
        self.assertEqual(result['groups'][0]['key'], 'gross | pay | changed | +0.01')

    def test_different_inputs_skip_split_merge_and_masking(self) -> None:
        fail = lambda i, actual: {'id': i, 'tags': [], 'stages': [{'name': 's', 'expected': 10, 'actual': actual, 'error': None}]}
        r1 = self.run_json([fail('a1', 11), fail('a2', 11), fail('a3', 11), fail('b1', 1000), fail('c1', 2000)])
        r1_path = self.root / 'differ_r1.json'
        r1_path.write_text(json.dumps(r1), encoding='utf-8')

        # A fresh batch (new ids): +1 has fewer hits and two keys are absent, but that's sampling, not a fix.
        fresh = [fail('n1', 11), fail('n2', 12000)]
        r2 = self.run_json(fresh, '--since', str(r1_path))
        types = [w['type'] for w in r2['warnings']]
        self.assertIn('INPUTS DIFFER', types)
        self.assertNotIn('SPLIT', types)
        self.assertNotIn('MERGE', types)
        new_group = next(g for g in r2['groups'] if g['status'] == 'NEW')
        self.assertEqual(new_group['since'], {'masking': 0, 'regression': 0, 'same_stage': 0, 'unknown': 1})
        table = self.run_fp(fresh, '--since', str(r1_path))
        self.assertIn('WARNING INPUTS DIFFER', table.stdout)

    def test_shifted_warning_on_a_shared_len_gap_including_len_zero(self) -> None:
        # Fixed-length insertion (+6) at three different offset buckets -> SHIFTED fires.
        ins = lambda i, pre: {'id': i, 'tags': [], 'stages': [
            {'name': 'fmt', 'expected': pre + 'body', 'actual': pre + '[MARK]body', 'error': None}]}
        rows = [ins('a', 'x' * 5), ins('b', 'x' * 30), ins('c', 'x' * 100)]
        res = self.run_json(rows)
        shifted = [w for w in res['warnings'] if w['type'] == 'SHIFTED']
        self.assertEqual(len(shifted), 1)
        self.assertEqual(shifted[0]['len_gap'], 'len+6')
        self.assertEqual(shifted[0]['keys'], [
            'fmt | - | changed | 0-15 len+6',
            'fmt | - | changed | 16-63 len+6',
            'fmt | - | changed | 64-255 len+6',
        ])
        table = self.run_fp(rows)
        self.assertIn('WARNING SHIFTED: 3 keys on fmt | - share len+6', table.stdout)

        # Right-aligned money missing its thousands separator keeps the width (len=0) while the
        # difference moves with the line it's on: SHIFTED must still fire.
        padded = lambda i, lines: {'id': i, 'tags': [], 'stages': [
            {'name': 'fmt', 'expected': lines + f"{'$1,059.49':>14}", 'actual': lines + f"{'$1059.49':>14}", 'error': None}]}
        res_zero = self.run_json([padded('z1', 'x' * 2), padded('z2', 'x' * 30)])
        zero = [w for w in res_zero['warnings'] if w['type'] == 'SHIFTED']
        self.assertEqual(len(zero), 1)
        self.assertEqual(zero[0]['len_gap'], 'len=0')
        # A different length gap on the same field is not part of the same proposal.
        res_mixed = self.run_json([padded('m1', 'x'), ins('m2', 'x' * 30)])
        self.assertEqual([w for w in res_mixed['warnings'] if w['type'] == 'SHIFTED'], [])


def pinned_node() -> str:
    """The TypeScript starter's pinned Node.js (tools.toml: URL and SHA-256), downloaded into the tools folder.
    record.ts runs on it directly (Node strips the types). A test that needs it fails, never skips, without it."""
    proc = subprocess.run([sys.executable, str(ROOT / 'starters/typescript/template/scripts/tools.py'), 'node'],
                          capture_output=True, text=True)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise AssertionError(f'pinned Node.js unavailable: {proc.stderr.strip()[-400:]}')
    return proc.stdout.strip().splitlines()[-1]


class CheckpointsTests(unittest.TestCase):
    """skills/checkpoints/: propose.py, verify.py, capture_py.py, join.py, and record.ts."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)

    def run_tool(self, script: str, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(CHECKPOINTS / script), *args],
            capture_output=True,
            text=True,
        )

    def write_jsonl(self, name: str, records: list[dict], *, contract_sha: str | None = None) -> Path:
        path = self.root / name
        path.write_text(''.join(json.dumps(r) + '\n' for r in records), encoding='utf-8')
        if contract_sha is not None:
            Path(f'{path}.meta.json').write_text(
                json.dumps({
                    'tool': 'capture_py',
                    'contract_sha': contract_sha,
                    'output_sha': hashlib.sha256(path.read_bytes()).hexdigest(),
                    'records': len(records),
                }),
                encoding='utf-8',
            )
        return path

    def write_pkg(self, name: str, files: dict[str, str]) -> Path:
        pkg_dir = self.root / name
        pkg_dir.mkdir(parents=True, exist_ok=True)
        for rel_path, content in files.items():
            target = pkg_dir / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(textwrap.dedent(content), encoding='utf-8')
        return pkg_dir

    def test_shared_ignore_and_in_place_stage_end_to_end(self) -> None:
        # The lesson's payroll case: overtime is computed in place (returns None) and an id field
        # rides along on the same dict. Overtime is 2x instead of 1.5x on the new side.
        src = """
            def parse(rec):
                return {'hours': rec['h'], 'rate': rec['r'], 'debug_id': id(rec)}
            def add_ot(doc):
                doc['ot'] = max(0, doc['hours'] - 40) * doc['rate'] * 1.5
            def tax(doc):
                return round((doc['hours'] * doc['rate'] + doc['ot']) * 0.2, 2)
            def run(rec):
                d = parse(rec)
                add_ot(d)
                return tax(d)
        """
        old = self.write_pkg('old', {'pay/__init__.py': src})
        new = self.write_pkg('new', {'pay/__init__.py': src.replace('* 1.5', '* 2')})
        inputs = self.write_jsonl('in.jsonl', [
            {'id': f't{i}', 'rec': {'h': h, 'r': r}}
            for i, (h, r) in enumerate([(h, r) for h in (30, 41, 45, 50, 60) for r in (10, 17, 25, 40)])])
        contract = {'entry': 'pay.run', 'input': 'rec', 'checkpoints': [
            {'name': 'parse', 'target': 'pay.parse', 'why': 'Parses hours and rate'},
            {'name': 'ot', 'target': 'pay.add_ot', 'capture': 'arg:0', 'why': 'Adds overtime in place'},
            {'name': 'tax', 'target': 'pay.tax', 'why': 'Computes final tax'}]}
        only_local = self.root / 'local.json'
        only_local.write_text(json.dumps({**contract, 'checkpoints': [
            {**contract['checkpoints'][0], 'ignore': ['debug_id']}, *contract['checkpoints'][1:]]}), encoding='utf-8')
        shared = self.root / 'shared.json'
        shared.write_text(json.dumps({**contract, 'ignore': ['debug_id']}), encoding='utf-8')

        # Ignoring the id at parse only leaves it in the in-place snapshot: verify flags ot.
        local = self.run_tool('verify.py', str(only_local), str(inputs), '--path', str(old), '--json')
        self.assertEqual(local.returncode, 1, local.stderr)
        status = {c['name']: c['status'] for c in json.loads(local.stdout)['checkpoints']}
        self.assertEqual(status['ot'], 'NONDETERMINISTIC')

        ok = self.run_tool('verify.py', str(shared), str(inputs), '--path', str(old), '--json')
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)

        o, n = self.root / 'o.jsonl', self.root / 'n.jsonl'
        for side, out in ((old, o), (new, n)):
            cap = self.run_tool('capture_py.py', str(shared), str(inputs), '--path', str(side), '-o', str(out))
            self.assertEqual(cap.returncode, 0, cap.stderr)
        joined = self.run_tool('join.py', str(o), str(n), '--contract', str(shared))
        self.assertEqual(joined.returncode, 0, joined.stderr)
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json'], input=joined.stdout,
                            capture_output=True, text=True)
        result = json.loads(fp.stdout)
        # Every failure is at the in-place stage, and the gap that grows with pay merges to one ratio.
        self.assertTrue(result['groups'])
        self.assertTrue(all(g['key'].startswith('ot | ot | changed') for g in result['groups']))
        prop = [w for w in result['warnings'] if w['type'] == 'PROPORTIONAL']
        self.assertEqual(len(prop), 1)
        self.assertEqual(prop[0]['ratio'], 1.33)
        self.assertEqual(sorted(prop[0]['keys']), sorted(g['key'] for g in result['groups']))

    def test_nondeterministic_names_the_field_in_verify_and_propose(self) -> None:
        self.write_pkg('nd_pkg', {
            '__init__.py': '''
                _seq = [0]

                def stamp(x):
                    _seq[0] += 1
                    return {'value': x * 2, 'meta': {'seq': _seq[0]}}

                def total(d):
                    return d['value'] + 1

                def run(x):
                    return total(stamp(x))
            ''',
        })
        inputs = self.write_jsonl('nd_in.jsonl', [{'id': 'n1', 'x': 1}, {'id': 'n2', 'x': 2}])
        contract = self.root / 'nd.json'
        contract.write_text(json.dumps({'entry': 'nd_pkg.run', 'input': 'x', 'checkpoints': [
            {'name': 'stamp', 'target': 'nd_pkg.stamp', 'why': 'w'},
            {'name': 'total', 'target': 'nd_pkg.total', 'why': 'w'}]}), encoding='utf-8')
        v = self.run_tool('verify.py', str(contract), str(inputs), '--path', str(self.root), '--json')
        stamp = json.loads(v.stdout)['checkpoints'][0]
        self.assertEqual((stamp['status'], stamp['field']), ('NONDETERMINISTIC', 'meta.seq'))
        p = self.run_tool('propose.py', '--entry', 'nd_pkg.run', str(inputs), '--input-field', 'x',
                          '--path', str(self.root), '--json')
        self.assertEqual(p.returncode, 0, p.stderr)
        flags = {c['target']: c['flags'] for c in json.loads(p.stdout)['candidates']}
        self.assertIn('NONDETERMINISTIC(meta.seq)', flags['nd_pkg.stamp'])

    def test_record_ts_with_bun_if_available(self) -> None:
        bun = pinned_node()
        out_path = self.root / 'ts_new.jsonl'
        driver = self.root / 'driver.ts'
        driver.write_text(textwrap.dedent(f'''
            import {{ begin, checkpoint, end, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};

            setOutput({json.dumps(str(out_path))});
            begin("t1");
            checkpoint("s1", {{ b: 2, a: 1, s: new Set([3, 1, 2]), m: new Map([["z", 9], ["a", 8]]) }});
            checkpoint("step", 10);
            checkpoint("step", 20);
            end();
        '''), encoding='utf-8')
        proc = subprocess.run([bun, str(driver)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = out_path.read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 1)
        rec = json.loads(lines[0])
        self.assertEqual(rec['id'], 't1')
        self.assertEqual([c['name'] for c in rec['checkpoints']], ['s1', 'step#1', 'step#2'])
        self.assertEqual(rec['checkpoints'][0]['value'], {'a': 1, 'b': 2, 'm': {'a': 8, 'z': 9}, 's': [1, 2, 3]})
        # Verify join.py accepts record.ts output seamlessly.
        old_p = self.write_jsonl('ts_old.jsonl', [rec])
        chk = self.run_tool('join.py', 'check', str(old_p), str(out_path))
        self.assertEqual(chk.returncode, 0, chk.stderr)
        self.assertIsNone(json.loads(chk.stdout)['stage'])

        # Unicode code-point sorting matches Python: U+FFFD < U+1F600 (UTF-16 would invert this).
        uni_path = self.root / 'ts_uni.jsonl'
        uni_driver = self.root / 'uni_driver.ts'
        uni_driver.write_text(textwrap.dedent(f'''
            import {{ begin, checkpoint, end, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};

            setOutput({json.dumps(str(uni_path))});
            begin("u1");
            checkpoint("u", {{
              obj: {{ "\\u{{1F600}}": 1, "\\uFFFD": 2 }},
              set: new Set(["\\u{{1F600}}", "\\uFFFD"]),
              map: new Map([["\\u{{1F600}}", 1], ["\\uFFFD", 2]]),
            }});
            end();
        '''), encoding='utf-8')
        uproc = subprocess.run([bun, str(uni_driver)], capture_output=True, text=True)
        self.assertEqual(uproc.returncode, 0, uproc.stderr)
        u_line = uni_path.read_text(encoding='utf-8').strip()
        u_rec = json.loads(u_line)
        u_val = u_rec['checkpoints'][0]['value']
        self.assertEqual(u_val['set'], ['\ufffd', '\U0001f600'])
        self.assertEqual(list(u_val['obj'].keys()), ['\ufffd', '\U0001f600'])
        self.assertEqual(list(u_val['map'].keys()), ['\ufffd', '\U0001f600'])
        # Confirm exact byte-for-byte match with Python's serializer.
        sys.path.insert(0, str(CHECKPOINTS))
        import common as cp_common
        py_ser = cp_common.serialize({'obj': {'\U0001f600': 1, '\ufffd': 2}, 'set': {'\U0001f600', '\ufffd'}, 'map': {'\U0001f600': 1, '\ufffd': 2}})
        self.assertEqual(cp_common.canonical_json(u_val), cp_common.canonical_json(py_ser))

    def test_record_ts_replaces_an_old_capture_instead_of_appending(self) -> None:
        bun = pinned_node()
        out_path = self.root / 'ts_rerun.jsonl'
        out_path.write_text('{"id": "stale", "checkpoints": []}\n', encoding='utf-8')
        driver = self.root / 'rerun_driver.ts'
        driver.write_text(textwrap.dedent(f'''
            import {{ begin, checkpoint, end, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};

            setOutput({json.dumps(str(out_path))});
            for (const id of ["a", "b"]) {{
              begin(id);
              checkpoint("s", 1);
              end();
            }}
        '''), encoding='utf-8')
        for _ in range(2):
            proc = subprocess.run([bun, str(driver)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        ids = [json.loads(l)['id'] for l in out_path.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(ids, ['a', 'b'])

    def test_record_ts_applies_the_contract_ignore_like_python(self) -> None:
        bun = pinned_node()
        contract = self.root / 'c.json'
        contract.write_text(json.dumps({'entry': 'm.run', 'input': 'x', 'ignore': ['trace'], 'checkpoints': [
            {'name': 'a', 'target': 'm.a', 'why': 'w', 'ignore': ['items[].tmp', '*.secret']}]}), encoding='utf-8')
        value = {'trace': 7, 'keep': 1, 'items': [{'tmp': 1, 'v': 2}], 'nested': {'secret': 1, 'ok': 2}}
        driver = self.root / 'drv.ts'
        driver.write_text(textwrap.dedent(f'''
            import {{ begin, checkpoint, end, setContract }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            setContract({json.dumps(str(contract))});
            begin("i1");
            checkpoint("a", {json.dumps(value)});
            end();
        '''), encoding='utf-8')
        proc = subprocess.run([bun, str(driver)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        got = json.loads(proc.stdout.strip().splitlines()[-1])['checkpoints'][0]['value']
        sys.path.insert(0, str(CHECKPOINTS))
        try:
            import common
            want = common.apply_ignore(common.serialize(value), common.load_contract(contract)['checkpoints'][0]['ignore'])
        finally:
            sys.path.remove(str(CHECKPOINTS))
        self.assertEqual(got, want)
        self.assertEqual(got, {'items': [{'v': 2}], 'keep': 1, 'nested': {'ok': 2}})

    def test_record_ts_writes_exact_digits_for_large_integers(self) -> None:
        bun = pinned_node()
        driver = self.root / 'bigint.ts'
        driver.write_text(textwrap.dedent(f'''
            import {{ begin, checkpoint, end }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            begin("b");
            checkpoint("n", {{ exact: 2 ** 60, safe: 42, rounded: 9007199254740993 }});
            end();
        '''), encoding='utf-8')
        proc = subprocess.run([bun, str(driver)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        value = json.loads(proc.stdout.strip().splitlines()[-1])['checkpoints'][0]['value']
        # 2**60 is a double exactly; 9007199254740993 isn't, and the double nearest it is 2**53.
        self.assertEqual(value, {'exact': 2 ** 60, 'rounded': 2 ** 53, 'safe': 42})

    def test_record_ts_error_text_matches_capture_py(self) -> None:
        bun = pinned_node()
        sys.path.insert(0, str(CHECKPOINTS))
        try:
            from capture_py import _format_error
        finally:
            sys.path.remove(str(CHECKPOINTS))

        class OrderError(ValueError):
            pass
        cases = ['bad quantity -1 for ', '  padded  ', '']
        want = [_format_error(OrderError(m)) for m in cases]
        driver = self.root / 'err.ts'
        driver.write_text(textwrap.dedent(f'''
            import {{ errorText }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            class OrderError extends Error {{ override name = "OrderError"; }}
            console.log(JSON.stringify({json.dumps(cases)}.map((m) => errorText(new OrderError(m)))));
        '''), encoding='utf-8')
        proc = subprocess.run([bun, str(driver)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), want)
        self.assertEqual(want, ['OrderError: bad quantity -1 for', 'OrderError: padded', 'OrderError'])


    def test_join_four_error_cases_and_interleaved_call_order(self) -> None:
        old_p = self.write_jsonl('e4_old.jsonl', [
            {'id': 'both_same', 'checkpoints': [
                {'name': 's1', 'value': None, 'error': 'ValueError: bad'},
                {'name': 's2', 'value': 1, 'error': None},
            ]},
            {'id': 'only_new', 'checkpoints': [{'name': 's1', 'value': 1, 'error': None}]},
            {'id': 'only_old', 'checkpoints': [{'name': 's1', 'value': None, 'error': 'ValueError: bad'}]},
            {'id': 'both_diff', 'checkpoints': [{'name': 's1', 'value': None, 'error': 'ValueError: old'}]},
        ], contract_sha='e4sha')
        new_p = self.write_jsonl('e4_new.jsonl', [
            {'id': 'both_same', 'checkpoints': [
                {'name': 's1', 'value': None, 'error': 'ValueError: bad'},
                {'name': 's2', 'value': 999, 'error': None},
            ]},
            {'id': 'only_new', 'checkpoints': [{'name': 's1', 'value': None, 'error': 'RuntimeError: boom'}]},
            {'id': 'only_old', 'checkpoints': [{'name': 's1', 'value': 42, 'error': None}]},
            {'id': 'both_diff', 'checkpoints': [{'name': 's1', 'value': None, 'error': 'TypeError: new'}]},
        ], contract_sha='e4sha')
        j = self.run_tool('join.py', str(old_p), str(new_p))
        self.assertEqual(j.returncode, 0, j.stderr)
        rows = {r['id']: r for r in (json.loads(line) for line in j.stdout.splitlines())}

        # 1. Both error identically -> expected == actual == {"__error__": msg}, error null, stops line, passes.
        self.assertEqual(rows['both_same']['stages'], [
            {'name': 's1', 'expected': {'__error__': 'ValueError: bad'}, 'actual': {'__error__': 'ValueError: bad'}, 'error': None},
        ])
        # 2. Only new errors -> error = new message.
        self.assertEqual(rows['only_new']['stages'][0]['error'], 'RuntimeError: boom')
        # 3. Only old errors -> expected = {"__error__": old}, actual = new value, error null.
        self.assertEqual(rows['only_old']['stages'], [
            {'name': 's1', 'expected': {'__error__': 'ValueError: bad'}, 'actual': 42, 'error': None},
        ])
        # 4. Both error differently -> error = new message.
        self.assertEqual(rows['both_diff']['stages'][0]['error'], 'TypeError: new')

        # Feed into fingerprint.py: both_same passes, other 3 fail with expected kinds.
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json'], input=j.stdout, capture_output=True, text=True)
        self.assertEqual(fp.returncode, 0, fp.stderr)
        fp_data = json.loads(fp.stdout)
        self.assertEqual(fp_data['pass_ids'], ['both_same'])
        keys = {g['ids'][0]: g['key'] for g in fp_data['groups']}
        self.assertEqual(keys['only_new'], 's1 | - | error | RuntimeError: boom')
        self.assertEqual(keys['only_old'], 's1 | - | changed | object->number')
        self.assertEqual(keys['both_diff'], 's1 | - | error | TypeError: new')

        # Same 4 rules in join.py check.
        for cid, want_stage in [('both_same', None), ('only_new', 's1'), ('only_old', 's1'), ('both_diff', 's1')]:
            chk = self.run_tool('join.py', 'check', str(old_p), str(new_p), '--id', cid)
            self.assertEqual(chk.returncode, 0, chk.stderr)
            self.assertEqual(json.loads(chk.stdout)['stage'], want_stage, cid)

        c_il = self.root / 'il.json'
        c_il.write_text(json.dumps({
            'entry': 'x.run', 'input': 'x',
            'checkpoints': [{'name': 'parse', 'target': 'x.parse', 'why': 'Parse item'}],
        }), encoding='utf-8')
        sys.path.insert(0, str(CHECKPOINTS))
        import common as cp_common
        il_sha = cp_common.contract_sha(c_il)
        il_old = self.write_jsonl('il_old.jsonl', [{
            'id': 'i1',
            'checkpoints': [
                {'name': 'parse#1', 'value': 1, 'error': None},
                {'name': 'calc#1', 'value': 10, 'error': None},
                {'name': 'parse#2', 'value': 2, 'error': None},
                {'name': 'calc#2', 'value': 20, 'error': None},
            ],
        }], contract_sha=il_sha)
        il_new = self.write_jsonl('il_new.jsonl', [{
            'id': 'i1',
            'checkpoints': [
                {'name': 'parse#1', 'value': 1, 'error': None},
                {'name': 'calc#1', 'value': 11, 'error': None},
                {'name': 'parse#2', 'value': 99, 'error': None},
                {'name': 'calc#2', 'value': 20, 'error': None},
            ],
        }], contract_sha=il_sha)
        il_j = self.run_tool('join.py', str(il_old), str(il_new), '--contract', str(c_il))
        self.assertEqual(il_j.returncode, 0, il_j.stderr)
        self.assertIn('checkpoint(s) not in contract: calc', il_j.stderr)
        il_rec = json.loads(il_j.stdout.strip())
        self.assertEqual([s['name'] for s in il_rec['stages']], ['parse#1', 'calc#1', 'parse#2', 'calc#2'])
        il_chk = self.run_tool('join.py', 'check', str(il_old), str(il_new))
        self.assertEqual(json.loads(il_chk.stdout)['stage'], 'calc#1')

    def test_provenance_enforcement_and_audit_checks(self) -> None:
        src = '''
            def s1(x):
                return {"v": x + 1}
            def s2(d):
                return {"out": d["v"] * 2}
            def run(x):
                return s2(s1(x))
        '''
        old_dir = self.write_pkg('aud_old', {'p/__init__.py': src})
        new_dir = self.write_pkg('aud_new', {'p/__init__.py': src.replace('* 2', '* 3')})
        run_dir = self.root / 'run'
        run_dir.mkdir()
        sample = self.write_jsonl('sample.jsonl', [{'id': 'a1', 'x': 2}, {'id': 'a2', 'x': 5}])
        full = self.write_jsonl('full.jsonl', [{'id': f'f{i}', 'x': i + 1} for i in range(1, 11)])
        contract = run_dir / 'checkpoints.json'

        # 1. verify.py fails on empty why and writes a fail stamp.
        contract.write_text(json.dumps({
            'entry': 'p.run', 'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 'p.s1', 'why': ''},
                {'name': 's2', 'target': 'p.s2', 'why': 'Doubles'},
            ],
        }), encoding='utf-8')
        v_fail = self.run_tool('verify.py', str(contract), str(sample), '--path', str(old_dir), '--json')
        self.assertEqual(v_fail.returncode, 1)
        self.assertEqual(json.loads(v_fail.stdout)['checkpoints'][0]['status'], 'MISSING WHY')
        stamp_file = Path(f'{contract}.verified.json')
        self.assertTrue(stamp_file.is_file())
        self.assertEqual(json.loads(stamp_file.read_text(encoding='utf-8'))['result'], 'fail')

        # 2. capture_py.py refuses to run with a failing stamp.
        old_cap = run_dir / 'old.jsonl'
        cap_refused = self.run_tool('capture_py.py', str(contract), str(full), '--path', str(old_dir), '-o', str(old_cap))
        self.assertEqual(cap_refused.returncode, 2)
        self.assertIn('verify.py', cap_refused.stderr)

        # 3. --unverified lets capture run, writing unverified=true into sidecar.
        cap_unv = self.run_tool('capture_py.py', str(contract), str(full), '--path', str(old_dir), '-o', str(old_cap), '--unverified')
        self.assertEqual(cap_unv.returncode, 0, cap_unv.stderr)
        self.assertTrue(json.loads(Path(f'{old_cap}.meta.json').read_text(encoding='utf-8')).get('unverified'))

        # 4. Fix why, verify on sample first, then capture on full -> audit MUST FAIL capture_inputs.
        contract.write_text(json.dumps({
            'entry': 'p.run', 'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 'p.s1', 'why': 'Adds one'},
                {'name': 's2', 'target': 'p.s2', 'why': 'Doubles'},
            ],
        }), encoding='utf-8')
        v_sample = self.run_tool('verify.py', str(contract), str(sample), '--path', str(old_dir), '--json')
        self.assertEqual(v_sample.returncode, 0, v_sample.stdout + v_sample.stderr)
        self.assertEqual(json.loads(stamp_file.read_text(encoding='utf-8'))['result'], 'pass')

        new_cap = run_dir / 'new.jsonl'
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(full), '--path', str(old_dir), '-o', str(old_cap)).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(full), '--path', str(new_dir), '-o', str(new_cap)).returncode, 0)

        # 5. join.py refuses mismatched contract_sha and missing sidecar.
        bad_new = self.write_jsonl('bad_new.jsonl', [], contract_sha='0' * 64)
        self.assertEqual(self.run_tool('join.py', str(old_cap), str(bad_new)).returncode, 2)
        no_meta = self.write_jsonl('no_meta.jsonl', [])
        self.assertEqual(self.run_tool('join.py', str(old_cap), str(no_meta)).returncode, 2)

        # 6. Join + fingerprint + groups.json, check sample-vs-full verify FAILS capture_inputs.
        sweep = run_dir / 'sweep.jsonl'
        self.assertEqual(self.run_tool('join.py', str(old_cap), str(new_cap), '--contract', str(contract), '-o', str(sweep)).returncode, 0)
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{sweep}.meta.json', str(sweep)],
                            capture_output=True, text=True)
        self.assertEqual(fp.returncode, 0, fp.stderr)
        fp_path = run_dir / 'fingerprint.json'
        fp_path.write_text(fp.stdout, encoding='utf-8')
        fp_data = json.loads(fp.stdout)
        keys = [g['key'] for g in fp_data['groups']]
        key_counts = {g['key']: g['count'] for g in fp_data['groups']}
        warnings_list = fp_data['warnings']
        groups_path = run_dir / 'groups.json'
        groups_obj = {
            'groups': [{'name': 'mult', 'keys': keys, 'brief': 's2 multiplies by 3 instead of 2'}],
            'warnings': [
                {
                    'warning_type': w['type'],
                    'keys': sorted(w['keys']) if 'keys' in w else [w['key']],
                    'decision': 'accept',
                    'reason': 'Confirmed ratio 1.5',
                    'checked_inputs': sum(key_counts.get(k, 0) for k in (w['keys'] if 'keys' in w else [w['key']])),
                    'unexplained_ids': [],
                }
                for w in warnings_list if w['type'] in {'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'}
            ],
        }
        groups_path.write_text(json.dumps(groups_obj), encoding='utf-8')

        def audit_statuses() -> dict[str, str]:
            proc = self.run_tool('audit.py', str(run_dir), '--json')
            self.assertEqual(proc.returncode, 1, proc.stdout)
            return {c['name']: c['status'] for c in json.loads(proc.stdout)['checks']}

        # Verifying on sample while capturing on full FAILS capture_inputs.
        self.assertEqual(audit_statuses()['capture_inputs'], 'FAIL')

        # Re-verify on full corpus and recapture -> full chain PASSES.
        self.assertEqual(self.run_tool('verify.py', str(contract), str(full), '--path', str(old_dir), '--json').returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(full), '--path', str(old_dir), '-o', str(old_cap)).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(full), '--path', str(new_dir), '-o', str(new_cap)).returncode, 0)
        self.assertEqual(self.run_tool('join.py', str(old_cap), str(new_cap), '--contract', str(contract), '-o', str(sweep)).returncode, 0)
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{sweep}.meta.json', str(sweep)],
                            capture_output=True, text=True)
        fp_path.write_text(fp.stdout, encoding='utf-8')

        aud_ok = self.run_tool('audit.py', str(run_dir), '--json')
        self.assertEqual(aud_ok.returncode, 0, aud_ok.stdout + aud_ok.stderr)
        checks_ok = {c['name']: c['status'] for c in json.loads(aud_ok.stdout)['checks']}
        self.assertTrue(all(st == 'PASS' for st in checks_ok.values()), checks_ok)

        # 7. Break each audit condition in turn and confirm audit.py fails that specific check.
        # 7a. Missing warning decision
        groups_path.write_text(json.dumps({**groups_obj, 'warnings': []}), encoding='utf-8')
        self.assertEqual(audit_statuses()['warnings'], 'FAIL')
        # 7a2. Accepted merge with checked_inputs too low -> FAIL
        low_checked = {**groups_obj, 'warnings': [{**groups_obj['warnings'][0], 'checked_inputs': 1}]}
        groups_path.write_text(json.dumps(low_checked), encoding='utf-8')
        self.assertEqual(audit_statuses()['warnings'], 'FAIL')
        # 7a3. Accepted merge with unexplained_ids not in their own group -> FAIL; in own group -> PASS
        unexp = {**groups_obj, 'warnings': [{**groups_obj['warnings'][0], 'unexplained_ids': ['f1']}]}
        groups_path.write_text(json.dumps(unexp), encoding='utf-8')
        self.assertEqual(audit_statuses()['warnings'], 'FAIL')
        unexp_ok = {
            **unexp,
            'groups': [*groups_obj['groups'], {'name': 'unexplained', 'keys': [], 'ids': ['f1'], 'brief': 'Unexplained id f1'}],
        }
        groups_path.write_text(json.dumps(unexp_ok), encoding='utf-8')
        self.assertEqual(self.run_tool('audit.py', str(run_dir), '--json').returncode, 0)
        groups_path.write_text(json.dumps(groups_obj), encoding='utf-8')

        # 7b. Missing key in groups.json
        groups_path.write_text(json.dumps({**groups_obj, 'groups': [{'name': 'mult', 'keys': keys[:-1], 'brief': 'x'}]}), encoding='utf-8')
        self.assertEqual(audit_statuses()['groups'], 'FAIL')
        # 7c. Duplicate key in groups.json
        groups_path.write_text(json.dumps({**groups_obj, 'groups': [
            {'name': 'a', 'keys': keys, 'brief': 'x'}, {'name': 'b', 'keys': [keys[0]], 'brief': 'y'}
        ]}), encoding='utf-8')
        self.assertEqual(audit_statuses()['groups'], 'FAIL')
        groups_path.write_text(json.dumps(groups_obj), encoding='utf-8')

        # 7d. Tamper sweep.jsonl -> fingerprint provenance fails
        orig_sweep = sweep.read_bytes()
        sweep.write_bytes(orig_sweep + b'\n')
        self.assertEqual(audit_statuses()['fingerprint'], 'FAIL')
        sweep.write_bytes(orig_sweep)

        # 7e. Tamper old.jsonl -> join old_sha fails
        orig_old = old_cap.read_bytes()
        old_cap.write_bytes(orig_old + b'\n')
        self.assertEqual(audit_statuses()['join'], 'FAIL')
        old_cap.write_bytes(orig_old)

        # 7f. Mark old capture unverified, missing coverage (--no-coverage), or bad entry_check -> old_capture / new_capture fails
        old_meta_p = Path(f'{old_cap}.meta.json')
        orig_old_meta = old_meta_p.read_text(encoding='utf-8')
        old_meta_p.write_text(json.dumps({**json.loads(orig_old_meta), 'unverified': True}), encoding='utf-8')
        self.assertEqual(audit_statuses()['old_capture'], 'FAIL')
        no_cov = json.loads(orig_old_meta)
        del no_cov['coverage']
        old_meta_p.write_text(json.dumps(no_cov), encoding='utf-8')
        self.assertEqual(audit_statuses()['old_capture'], 'FAIL')
        old_meta_p.write_text(orig_old_meta, encoding='utf-8')

        # 7f2. new_capture entry_check missing, wrong count, or disagreement -> FAIL; isolated=True -> PASS
        new_meta_p = Path(f'{new_cap}.meta.json')
        orig_new_meta = new_meta_p.read_text(encoding='utf-8')
        nm = json.loads(orig_new_meta)
        new_meta_p.write_text(json.dumps({k: v for k, v in nm.items() if k != 'entry_check'}), encoding='utf-8')
        self.assertEqual(audit_statuses()['new_capture'], 'FAIL')
        new_meta_p.write_text(json.dumps({**nm, 'entry_check': {'checked': 3, 'disagreements': []}}), encoding='utf-8')
        self.assertEqual(audit_statuses()['new_capture'], 'FAIL')
        new_meta_p.write_text(json.dumps({**nm, 'entry_check': {'checked': nm['records'], 'disagreements': ['f1']}}), encoding='utf-8')
        self.assertEqual(audit_statuses()['new_capture'], 'FAIL')
        # An isolated-stage sweep has no entry_check of its own: it fails alone, passes only with --main
        # pointing at a normal sweep of the same inputs that passes in full, and fails if that one is
        # isolated too (so marking the main sweep isolated can't skip the entry check).
        new_meta_p.write_text(orig_new_meta, encoding='utf-8')
        main_dir = self.root / 'main_run'
        shutil.copytree(run_dir, main_dir)
        iso_meta = {k: v for k, v in nm.items() if k != 'entry_check'}
        iso_meta['isolated'] = True
        iso_meta['isolated_from_sha'] = hashlib.sha256(old_cap.read_bytes()).hexdigest()
        new_meta_p.write_text(json.dumps(iso_meta), encoding='utf-8')
        self.assertEqual(audit_statuses()['isolated'], 'FAIL')
        # An isolated sweep must be joined with --split-stages: the unsplit join fails 'join' even with --main.
        unsplit = self.run_tool('audit.py', str(run_dir), '--main', str(main_dir), '--json')
        self.assertEqual(unsplit.returncode, 1, unsplit.stdout)
        self.assertEqual({c['name']: c['status'] for c in json.loads(unsplit.stdout)['checks']}['join'], 'FAIL')
        saved = {f: f.read_bytes() for f in (sweep, Path(f'{sweep}.meta.json'), fp_path, groups_path)}
        self.assertEqual(self.run_tool('join.py', str(old_cap), str(new_cap), '--contract', str(contract),
                                       '--split-stages', '-o', str(sweep)).returncode, 0)
        fp_split = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{sweep}.meta.json', str(sweep)],
                                  capture_output=True, text=True, check=True)
        fp_path.write_text(fp_split.stdout, encoding='utf-8')
        split_data = json.loads(fp_split.stdout)
        split_counts = {g['key']: g['count'] for g in split_data['groups']}
        groups_path.write_text(json.dumps({
            'groups': [{'name': 'mult', 'keys': [g['key'] for g in split_data['groups']], 'brief': 's2 multiplies by 3 instead of 2'}],
            'warnings': [
                {
                    'warning_type': w['type'],
                    'keys': sorted(w['keys']) if 'keys' in w else [w['key']],
                    'decision': 'accept',
                    'reason': 'Confirmed ratio 1.5',
                    'checked_inputs': sum(split_counts.get(k, 0) for k in (w['keys'] if 'keys' in w else [w['key']])),
                    'unexplained_ids': [],
                }
                for w in split_data['warnings'] if w['type'] in {'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'}
            ],
        }), encoding='utf-8')
        with_main = self.run_tool('audit.py', str(run_dir), '--main', str(main_dir), '--json')
        self.assertEqual(with_main.returncode, 0, with_main.stdout)
        Path(f'{main_dir / "new.jsonl"}.meta.json').write_text(json.dumps(iso_meta), encoding='utf-8')
        self.assertEqual(self.run_tool('audit.py', str(run_dir), '--main', str(main_dir), '--json').returncode, 1)
        for f, data in saved.items():
            f.write_bytes(data)
        new_meta_p.write_text(orig_new_meta, encoding='utf-8')

        # 7g. Edit contract after verify -> verify_stamp fails
        orig_contract = contract.read_text(encoding='utf-8')
        contract.write_text(orig_contract.replace('Doubles', 'Triples'), encoding='utf-8')
        self.assertEqual(audit_statuses()['verify_stamp'], 'FAIL')
        contract.write_text(orig_contract, encoding='utf-8')

        # 7h. capture_py.py --no-coverage omits coverage and causes audit to fail
        self.assertEqual(
            self.run_tool('capture_py.py', str(contract), str(full), '--path', str(old_dir), '-o', str(old_cap), '--no-coverage').returncode,
            0,
        )
        self.assertNotIn('coverage', json.loads(old_meta_p.read_text(encoding='utf-8')))
        self.assertEqual(audit_statuses()['old_capture'], 'FAIL')

    def test_audit_catches_hand_edited_fingerprint_and_hand_written_stamp(self) -> None:
        src = '''
            def s1(x):
                return {"v": x + 1}
            def s2(d):
                return {"out": d["v"] * 2}
            def unused(x):
                return x
            def run(x):
                return s2(s1(x))
        '''
        old_dir = self.write_pkg('rt_old', {'m/__init__.py': src})
        new_dir = self.write_pkg('rt_new', {'m/__init__.py': src.replace('x + 1', 'x + 2').replace('* 2', '* 3')})
        run_dir = self.root / 'honest'
        run_dir.mkdir()
        inputs = self.write_jsonl('rt_in.jsonl', [{'id': f'i{i}', 'x': i} for i in range(1, 6)])
        contract = run_dir / 'checkpoints.json'
        contract.write_text(json.dumps({
            'entry': 'm.run', 'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 'm.s1', 'why': 'Adds one'},
                {'name': 's2', 'target': 'm.s2', 'why': 'Doubles'},
            ],
        }), encoding='utf-8')

        # Build honest run (also verify a directed batch in its own folder passes).
        self.assertEqual(self.run_tool('verify.py', str(contract), str(inputs), '--path', str(old_dir)).returncode, 0)
        old_cap = run_dir / 'old.jsonl'
        new_cap = run_dir / 'new.jsonl'
        sweep = run_dir / 'sweep.jsonl'
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(old_dir), '-o', str(old_cap)).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(new_dir), '-o', str(new_cap)).returncode, 0)
        self.assertEqual(self.run_tool('join.py', str(old_cap), str(new_cap), '--contract', str(contract), '-o', str(sweep)).returncode, 0)
        fp_proc = subprocess.run(
            [sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{sweep}.meta.json', str(sweep)],
            capture_output=True, text=True,
        )
        self.assertEqual(fp_proc.returncode, 0, fp_proc.stderr)
        fp_path = run_dir / 'fingerprint.json'
        fp_path.write_text(fp_proc.stdout, encoding='utf-8')
        fp_data = json.loads(fp_proc.stdout)
        kc = {g['key']: g['count'] for g in fp_data['groups']}
        groups_path = run_dir / 'groups.json'
        groups_obj = {
            'groups': [{'name': f'g{i}', 'keys': [g['key']], 'brief': 'Bug'} for i, g in enumerate(fp_data['groups'])],
            'warnings': [
                {
                    'warning_type': w['type'],
                    'keys': sorted(w['keys']) if 'keys' in w else [w['key']],
                    'decision': 'accept',
                    'reason': 'Checked all inputs',
                    'checked_inputs': sum(kc.get(k, 0) for k in (w['keys'] if 'keys' in w else [w['key']])),
                    'unexplained_ids': [],
                }
                for w in fp_data['warnings'] if w['type'] in {'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'}
            ],
        }
        groups_path.write_text(json.dumps(groups_obj), encoding='utf-8')

        # Honest run passes with full verify + fingerprint recheck.
        aud_ok = self.run_tool('audit.py', str(run_dir), '--json')
        self.assertEqual(aud_ok.returncode, 0, aud_ok.stdout)
        ok_checks = {c['name']: c['status'] for c in json.loads(aud_ok.stdout)['checks']}
        self.assertEqual(ok_checks['verify_recheck'], 'PASS')
        self.assertEqual(ok_checks['fingerprint'], 'PASS')

        # --no-recheck skips verify rerun and marks verify_recheck as FAIL/SKIPPED.
        aud_skip = self.run_tool('audit.py', str(run_dir), '--no-recheck', '--json')
        self.assertEqual(aud_skip.returncode, 1)
        skip_chk = next(c for c in json.loads(aud_skip.stdout)['checks'] if c['name'] == 'verify_recheck')
        self.assertEqual(skip_chk['status'], 'FAIL')
        self.assertIn('SKIPPED', skip_chk['detail'])

        # Cheat 1: delete a group from fingerprint.json and keep groups.json consistent with what's left.
        edited_fp = json.loads(fp_proc.stdout)
        edited_fp['groups'] = edited_fp['groups'][1:]
        edited_fp['warnings'] = []
        fp_path.write_text(json.dumps(edited_fp), encoding='utf-8')
        groups_path.write_text(json.dumps({'groups': [], 'warnings': []}), encoding='utf-8')
        aud_c1 = self.run_tool('audit.py', str(run_dir), '--json')
        self.assertEqual(aud_c1.returncode, 1)
        c1_checks = {c['name']: c['status'] for c in json.loads(aud_c1.stdout)['checks']}
        self.assertEqual(c1_checks['fingerprint'], 'FAIL')
        fp_path.write_text(fp_proc.stdout, encoding='utf-8')
        groups_path.write_text(json.dumps(groups_obj), encoding='utf-8')

        # Cheat 2: hand-written verify stamp with result="pass" and exact hashes on a failing contract (unused checkpoint).
        cheat_dir = self.root / 'cheat_stamp'
        cheat_dir.mkdir()
        bad_contract = cheat_dir / 'checkpoints.json'
        bad_contract.write_text(json.dumps({
            'entry': 'm.run', 'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 'm.s1', 'why': 'Adds one'},
                {'name': 'unused', 'target': 'm.unused', 'why': 'Never called'},
            ],
        }), encoding='utf-8')
        sys.path.insert(0, str(CHECKPOINTS))
        import common as cp_common
        hand_stamp = {
            'contract_sha': cp_common.contract_sha(bad_contract),
            'inputs_path': str(inputs.resolve()),
            'inputs_sha': cp_common.sha256_file(inputs),
            'inputs_count': 5,
            'paths': [str(old_dir.resolve())],
            'result': 'pass',
            'checkpoints': [{'name': 's1', 'status': 'OK'}, {'name': 'unused', 'status': 'OK'}],
            'tool_version': cp_common.TOOL_VERSION,
        }
        Path(f'{bad_contract}.verified.json').write_text(json.dumps(hand_stamp), encoding='utf-8')
        c_old = cheat_dir / 'old.jsonl'
        c_new = cheat_dir / 'new.jsonl'
        c_sweep = cheat_dir / 'sweep.jsonl'
        self.assertEqual(self.run_tool('capture_py.py', str(bad_contract), str(inputs), '--path', str(old_dir), '-o', str(c_old)).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(bad_contract), str(inputs), '--path', str(new_dir), '-o', str(c_new)).returncode, 0)
        self.assertEqual(self.run_tool('join.py', str(c_old), str(c_new), '--contract', str(bad_contract), '-o', str(c_sweep)).returncode, 0)
        cfp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{c_sweep}.meta.json', str(c_sweep)],
                             capture_output=True, text=True)
        (cheat_dir / 'fingerprint.json').write_text(cfp.stdout, encoding='utf-8')
        cfp_data = json.loads(cfp.stdout)
        ckc = {g['key']: g['count'] for g in cfp_data['groups']}
        (cheat_dir / 'groups.json').write_text(json.dumps({
            'groups': [{'name': f'g{i}', 'keys': [g['key']], 'brief': 'Bug'} for i, g in enumerate(cfp_data['groups'])],
            'warnings': [
                {'warning_type': w['type'], 'keys': sorted(w['keys']) if 'keys' in w else [w['key']],
                 'decision': 'accept', 'reason': 'ok',
                 'checked_inputs': sum(ckc.get(k, 0) for k in (w['keys'] if 'keys' in w else [w['key']])),
                 'unexplained_ids': []}
                for w in cfp_data['warnings'] if w['type'] in {'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'}
            ],
        }), encoding='utf-8')
        aud_c2 = self.run_tool('audit.py', str(cheat_dir), '--json')
        self.assertEqual(aud_c2.returncode, 1)
        c2_checks = {c['name']: c['status'] for c in json.loads(aud_c2.stdout)['checks']}
        self.assertEqual(c2_checks['verify_stamp'], 'PASS')
        self.assertEqual(c2_checks['verify_recheck'], 'FAIL')

        # Cheat 3: copy new.jsonl over old.jsonl after capture -> join.py refuses AND audit.py FAILS old_capture.
        orig_old_bytes = old_cap.read_bytes()
        old_cap.write_bytes(new_cap.read_bytes())
        swapped_join = self.run_tool('join.py', str(old_cap), str(new_cap), '--contract', str(contract), '-o', str(sweep))
        self.assertEqual(swapped_join.returncode, 2)
        self.assertIn('output_sha', swapped_join.stderr)
        aud_c3 = self.run_tool('audit.py', str(run_dir), '--json')
        self.assertEqual(aud_c3.returncode, 1)
        c3_checks = {c['name']: c['status'] for c in json.loads(aud_c3.stdout)['checks']}
        self.assertEqual(c3_checks['old_capture'], 'FAIL')
        old_cap.write_bytes(orig_old_bytes)

        # Directed run folder with its own inputs passes end-to-end.
        dir_run = self.root / 'directed'
        dir_run.mkdir()
        dir_in = self.write_jsonl('dir_in.jsonl', [{'id': 'edge0', 'x': 0}, {'id': 'edge_neg', 'x': -1}])
        dir_contract = dir_run / 'checkpoints.json'
        shutil.copy2(contract, dir_contract)
        self.assertEqual(self.run_tool('verify.py', str(dir_contract), str(dir_in), '--path', str(old_dir)).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(dir_contract), str(dir_in), '--path', str(old_dir), '-o', str(dir_run / 'old.jsonl')).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(dir_contract), str(dir_in), '--path', str(new_dir), '-o', str(dir_run / 'new.jsonl')).returncode, 0)
        self.assertEqual(self.run_tool('join.py', str(dir_run / 'old.jsonl'), str(dir_run / 'new.jsonl'), '--contract', str(dir_contract), '-o', str(dir_run / 'sweep.jsonl')).returncode, 0)
        dfp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', str(dir_run / 'sweep.jsonl.meta.json'), str(dir_run / 'sweep.jsonl')],
                             capture_output=True, text=True)
        (dir_run / 'fingerprint.json').write_text(dfp.stdout, encoding='utf-8')
        dfp_data = json.loads(dfp.stdout)
        dkc = {g['key']: g['count'] for g in dfp_data['groups']}
        (dir_run / 'groups.json').write_text(json.dumps({
            'groups': [{'name': f'g{i}', 'keys': [g['key']], 'brief': 'Directed bug'} for i, g in enumerate(dfp_data['groups'])],
            'warnings': [
                {'warning_type': w['type'], 'keys': sorted(w['keys']) if 'keys' in w else [w['key']],
                 'decision': 'accept', 'reason': 'ok',
                 'checked_inputs': sum(dkc.get(k, 0) for k in (w['keys'] if 'keys' in w else [w['key']])),
                 'unexplained_ids': []}
                for w in dfp_data['warnings'] if w['type'] in {'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'}
            ],
        }), encoding='utf-8')
        self.assertEqual(self.run_tool('audit.py', str(dir_run)).returncode, 0)

    def _cmd_pipe(self, name: str, parse_src: str, total_src: str, *, parse_ignore: list[str] | None = None,
                  run_src: str = 'def run(x):\n    return total(parse(x))\n') -> tuple[Path, Path, Path]:
        """A two-stage `pipe` package, its contract and inputs under self.root/name. Returns (pkg, contract, inputs)."""
        pkg = self.write_pkg(f'{name}/src', {'pipe/__init__.py': parse_src + total_src + run_src})
        parse_cp: dict = {'name': 'parse', 'target': 'pipe.parse', 'why': 'Parses the input'}
        if parse_ignore:
            parse_cp['ignore'] = parse_ignore
        contract = self.root / name / 'checkpoints.json'
        contract.write_text(json.dumps({'entry': 'pipe.run', 'input': 'x', 'checkpoints': [
            parse_cp, {'name': 'total', 'target': 'pipe.total', 'why': 'Totals the parsed value'}]}), encoding='utf-8')
        inputs = self.write_jsonl(f'{name}/inputs.jsonl', [{'id': f'i{x}', 'x': x} for x in (1, 2, 3)])
        return pkg, contract, inputs

    def _capture_env(self, contract: Path, inputs: Path, pkg: Path, out: Path, *, perturb: str | None = None,
                     env_contract: str | None = None, contract_only: bool = False,
                     extra: tuple[str, ...] = ()) -> tuple[int, list | None, dict]:
        # env_contract sets what verify.py --cmd exports: CHECKPOINTS_CONTRACT, _INPUTS and _OUT.
        env = {k: v for k, v in os.environ.items() if not k.startswith('CHECKPOINTS_')}
        if perturb is not None:
            env['CHECKPOINTS_PERTURB'] = perturb
        if env_contract is not None:
            env['CHECKPOINTS_CONTRACT'] = env_contract
            if not contract_only:
                env['CHECKPOINTS_INPUTS'] = str(inputs)
                env['CHECKPOINTS_OUT'] = str(out)
        proc = subprocess.run([sys.executable, str(CHECKPOINTS / 'capture_py.py'), str(contract), str(inputs),
                               '--path', str(pkg), '-o', str(out), *extra], env=env, capture_output=True, text=True)
        if proc.returncode != 0:
            return proc.returncode, None, {}
        first = json.loads(out.read_text(encoding='utf-8').splitlines()[0])
        meta = json.loads(Path(f'{out}.meta.json').read_text(encoding='utf-8'))
        return 0, [[c['name'], c['value']] for c in first['checkpoints']], meta

    def test_capture_py_run_by_verify_cmd_needs_no_stamp(self) -> None:
        # R4: CHECKPOINTS_CONTRACT naming this contract (as verify.py --cmd sets it) drops the stamp requirement.
        pkg, contract, inputs = self._cmd_pipe('env', 'def parse(x):\n    return x + 1\n',
                                               'def total(y):\n    return y * 2\n')
        out = self.root / 'env' / 'out.jsonl'
        # The same file through a different spelling of its path still counts.
        other_spelling = str(contract.parent / '..' / 'env' / 'checkpoints.json')
        code, _, meta = self._capture_env(contract, inputs, pkg, out, env_contract=other_spelling)
        self.assertEqual(code, 0)
        self.assertNotIn('unverified', meta)
        self.assertIsNone(meta['verify_stamp_sha'])
        # R6b: an explicit --unverified is still recorded.
        code, _, meta = self._capture_env(contract, inputs, pkg, out, env_contract=str(contract), extra=('--unverified',))
        self.assertEqual((code, meta.get('unverified')), (0, True))
        # R5: a manual run, or one naming another contract, still refuses without a stamp.
        self.assertEqual(self._capture_env(contract, inputs, pkg, out)[0], 2)
        # A hand-set CHECKPOINTS_CONTRACT alone is not a verify.py --cmd run, nor are other inputs or output.
        self.assertEqual(self._capture_env(contract, inputs, pkg, out, env_contract=str(contract), contract_only=True)[0], 2)
        for other_inputs, other_out in ((self.root / 'x.jsonl', out), (inputs, self.root / 'x.jsonl')):
            env = {k: v for k, v in os.environ.items() if not k.startswith('CHECKPOINTS_')}
            env.update(CHECKPOINTS_CONTRACT=str(contract), CHECKPOINTS_INPUTS=str(other_inputs),
                       CHECKPOINTS_OUT=str(other_out))
            proc = subprocess.run([sys.executable, str(CHECKPOINTS / 'capture_py.py'), str(contract), str(inputs),
                                   '--path', str(pkg), '-o', str(out)], env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 2, proc.stderr)
        elsewhere = self.root / 'elsewhere.json'
        elsewhere.write_text(contract.read_text(encoding='utf-8'), encoding='utf-8')
        self.assertEqual(self._capture_env(contract, inputs, pkg, out, env_contract=str(elsewhere))[0], 2)
        # R6: --unverified on a manual run.
        code, _, meta = self._capture_env(contract, inputs, pkg, out, extra=('--unverified',))
        self.assertEqual((code, meta.get('unverified')), (0, True))
        # R7: a passing stamp is recorded with or without CHECKPOINTS_CONTRACT.
        self.assertEqual(self.run_tool('verify.py', str(contract), str(inputs), '--path', str(pkg)).returncode, 0)
        for env_contract in (None, str(contract)):
            code, _, meta = self._capture_env(contract, inputs, pkg, out, env_contract=env_contract)
            self.assertEqual(code, 0)
            self.assertIsNotNone(meta['verify_stamp_sha'])
            self.assertNotIn('unverified', meta)

    def _verify_modes(self, contract: Path, inputs: Path, pkg: Path) -> dict[str, dict[str, tuple[str, str]]]:
        """verify.py's (status, perturbation) per checkpoint under --path and under --cmd around capture_py.py."""
        cmd = f'{sys.executable} {CHECKPOINTS / "capture_py.py"} {{contract}} {{inputs}} --path {pkg} -o {{out}}'
        out = {}
        for route, flags in (('path', ('--path', str(pkg))), ('cmd', ('--cmd', cmd))):
            v = self.run_tool('verify.py', str(contract), str(inputs), *flags, '--json', '--no-write')
            self.assertIn(v.returncode, (0, 1), v.stderr)
            out[route] = {c['name']: (c['status'], c.get('perturbation')) for c in json.loads(v.stdout)['checkpoints']}
        return out

    def test_capture_py_tuple_stage_live_under_path_and_cmd(self) -> None:
        # One Python perturber: a tuple return is live under --path and under --cmd alike.
        pkg, contract, inputs = self._cmd_pipe('tup', 'def parse(x):\n    return (x, 1)\n',
                                               'def total(t):\n    return sum(t) * 2\n')
        modes = self._verify_modes(contract, inputs, pkg)
        self.assertEqual(modes['path'], {'parse': ('OK', 'live'), 'total': ('OK', 'live')})
        self.assertEqual(modes['cmd'], modes['path'])

    def test_capture_py_non_finite_float_stage_is_recorded_and_visible(self) -> None:
        # NaN + 1 is still NaN, so a non-finite float is perturbed in the recording, under both routes.
        pkg, contract, inputs = self._cmd_pipe('nan', 'def parse(x):\n    return float("nan") if x == 2 else float("inf")\n',
                                               'def total(y):\n    return y if y == y else -1.0\n')
        modes = self._verify_modes(contract, inputs, pkg)
        self.assertEqual(modes['cmd']['parse'], ('OK', 'recorded'))
        self.assertEqual(modes['path']['parse'], ('OK', 'recorded'))
        out = self.root / 'nan' / 'out.jsonl'
        env = {k: v for k, v in os.environ.items() if not k.startswith('CHECKPOINTS_')}
        proc = subprocess.run([sys.executable, str(CHECKPOINTS / 'capture_py.py'), str(contract), str(inputs),
                               '--path', str(pkg), '-o', str(out), '--unverified'],
                              env=dict(env, CHECKPOINTS_PERTURB='parse'), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        second = json.loads(out.read_text(encoding='utf-8').splitlines()[1])
        self.assertEqual([c['value'] for c in second['checkpoints']], ['nanx', -1.0])

    def test_capture_py_isolated_sweep_keeps_perturbation_recorded(self) -> None:
        # A live dict perturbation would give total an argument without "b", so isolation would refuse it.
        pkg, contract, inputs = self._cmd_pipe('iso', 'def parse(x):\n    return {"a": x, "b": 1}\n',
                                               'def total(d):\n    return d["a"] + d.get("b", 0)\n')
        old = self.root / 'iso' / 'old.jsonl'
        code, _, _ = self._capture_env(contract, inputs, pkg, old, extra=('--unverified',))
        self.assertEqual(code, 0)
        out = self.root / 'iso' / 'iso.jsonl'
        code, values, meta = self._capture_env(contract, inputs, pkg, out, perturb='parse',
                                               extra=('--unverified', '--isolated-from', str(old)))
        self.assertEqual(code, 0)
        self.assertEqual(values, [['parse', {'a': 1}], ['total', 2]])
        self.assertEqual(meta.get('perturb_mode'), 'recorded')
        self.assertEqual([n['name'] for n in meta['not_isolated']], ['parse'])
        first = json.loads(out.read_text(encoding='utf-8').splitlines()[0])
        self.assertTrue(first['checkpoints'][1]['isolated'])

    def test_capture_py_perturb_mode_only_when_something_was_perturbed(self) -> None:
        pkg, contract, inputs = self._cmd_pipe('none', 'def parse(x):\n    return x + 1\n',
                                               'def total(y):\n    return y * 2\n')
        out = self.root / 'none' / 'out.jsonl'
        for spec in ('parse#3', 'missing'):
            code, values, meta = self._capture_env(contract, inputs, pkg, out, perturb=spec, env_contract=str(contract))
            self.assertEqual((code, values), (0, [['parse', 2], ['total', 4]]))
            self.assertNotIn('perturb_mode', meta, spec)
        code, _, meta = self._capture_env(contract, inputs, pkg, out, perturb='parse#1', env_contract=str(contract))
        self.assertEqual((code, meta.get('perturb_mode')), (0, 'live'))

    def test_perturbation_reaches_stages_after_a_caught_stage_error(self) -> None:
        # parse raises on input 1 and run() catches it; total still runs there. Perturbing that total
        # must still change the real value, so the leak into input 2's parse is caught under both routes.
        pkg, contract, inputs = self._cmd_pipe(
            'caught', '_last = [0]\ndef parse(x):\n    if x == 1:\n        raise ValueError("bad")\n    return x + _last[0]\n',
            'def total(y):\n    return y * 2\n',
            run_src='def run(x):\n    try:\n        p = parse(x)\n    except ValueError:\n        p = 0\n'
                    '    t = total(p)\n    _last[0] = t\n    return t\n')
        inputs = self.write_jsonl('caught/inputs.jsonl', [{'id': 'i1', 'x': 1}, {'id': 'i2', 'x': 2}])
        modes = self._verify_modes(contract, inputs, pkg)
        for route in ('path', 'cmd'):
            self.assertEqual(modes[route]['total'], ('NOT LOCALIZED', 'live'), route)

    def test_live_set_perturbation_ignores_hash_seed(self) -> None:
        # The element dropped from a set is the last one in serialized order, whatever PYTHONHASHSEED is.
        code = textwrap.dedent(f"""
            import sys
            sys.path.insert(0, {str(CHECKPOINTS)!r})
            from capture_py import perturb_live_value
            from common import canonical_json, serialize
            value, live = perturb_live_value(frozenset({{frozenset({{'a', 'z'}}), frozenset({{'b', 'y'}})}}))
            print(canonical_json(serialize(value)), live)
        """)
        seen = set()
        for seed in ('0', '1', '2'):
            proc = subprocess.run([sys.executable, '-c', code], env=dict(os.environ, PYTHONHASHSEED=seed),
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            seen.add(proc.stdout.strip())
        self.assertEqual(seen, {'[["a","z"]] True'})

    def test_live_perturbation_that_changes_nothing_falls_back_to_recorded(self) -> None:
        # NaN != NaN, so dropping it from a frozenset leaves the set as it was: record the change instead.
        pkg, contract, inputs = self._cmd_pipe('nanset', 'def parse(x):\n    return frozenset({float("nan")})\n',
                                               'def total(s):\n    return len(s)\n')
        out = self.root / 'nanset' / 'out.jsonl'
        code, values, meta = self._capture_env(contract, inputs, pkg, out, perturb='parse', env_contract=str(contract))
        self.assertEqual(code, 0)
        self.assertEqual(values, [['parse', []], ['total', 1]])
        self.assertEqual(meta.get('perturb_mode'), 'recorded')

    def test_live_set_perturbation_tie_falls_back_to_recorded_under_any_seed(self) -> None:
        # "nan" and NaN serialize alike, so which one sorts last would come from iteration order:
        # a tie at the last place is perturbed in the recording, the same under every hash seed.
        pkg, contract, inputs = self._cmd_pipe('tie', 'def parse(x):\n    return frozenset({"nan", float("nan")})\n',
                                               'def total(s):\n    return len(s)\n')
        env = {k: v for k, v in os.environ.items() if not k.startswith('CHECKPOINTS_')}
        seen = set()
        for seed in ('0', '1', '2', '3', '4', '5'):
            out = self.root / 'tie' / f'out{seed}.jsonl'
            proc = subprocess.run([sys.executable, str(CHECKPOINTS / 'capture_py.py'), str(contract), str(inputs),
                                   '--path', str(pkg), '-o', str(out), '--unverified'],
                                  env=dict(env, PYTHONHASHSEED=seed, CHECKPOINTS_PERTURB='parse'),
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            meta = json.loads(Path(f'{out}.meta.json').read_text(encoding='utf-8'))
            seen.add((out.read_text(encoding='utf-8'), meta.get('perturb_mode')))
        self.assertEqual(len(seen), 1, seen)
        recording, mode = seen.pop()
        self.assertEqual(mode, 'recorded')
        first = json.loads(recording.splitlines()[0])
        self.assertEqual([c['value'] for c in first['checkpoints']], [['nan'], 2])

    def test_live_set_perturbation_orders_elements_at_recorded_depth(self) -> None:
        # With max_depth 1 the tuple is recorded as "<max_depth:tuple>", which sorts before "a",
        # so "a" is the element to drop (at depth 0 the tuple, [1], would sort last instead).
        pkg, contract, inputs = self._cmd_pipe('depth', 'def parse(x):\n    return frozenset({(1,), "a"})\n',
                                               'def total(s):\n    return len(s)\n')
        data = json.loads(contract.read_text(encoding='utf-8'))
        contract.write_text(json.dumps({**data, 'serialize': {'max_depth': 1}}), encoding='utf-8')
        out = self.root / 'depth' / 'out.jsonl'
        code, values, meta = self._capture_env(contract, inputs, pkg, out, perturb='parse', env_contract=str(contract))
        self.assertEqual(code, 0)
        self.assertEqual(values, [['parse', ['<max_depth:tuple>']], ['total', 1]])
        self.assertEqual(meta.get('perturb_mode'), 'live')

    def test_verify_cmd_wrapping_capture_py_is_live_without_bootstrap_stamp(self) -> None:
        # verify.py --cmd around capture_py.py, with no earlier stamp, localizes both stages live,
        # catches a leak between inputs, and the resulting capture passes the audit.
        parse_src, total_src = 'def parse(x):\n    return x + 1\n', 'def total(y):\n    return y * 2\n'
        pkg, contract, inputs = self._cmd_pipe('e2e', parse_src, total_src)
        run_dir = contract.parent
        cmd = f'{sys.executable} {CHECKPOINTS / "capture_py.py"} {{contract}} {{inputs}} --path {pkg} -o {{out}}'
        self.assertFalse(Path(f'{contract}.verified.json').exists())
        v = self.run_tool('verify.py', str(contract), str(inputs), '--cmd', cmd, '--json')
        self.assertEqual(v.returncode, 0, v.stdout + v.stderr)
        rows = {c['name']: (c['status'], c['perturbation']) for c in json.loads(v.stdout)['checkpoints']}
        self.assertEqual(rows, {'parse': ('OK', 'live'), 'total': ('OK', 'live')})

        # Leaky: each input's parse adds the previous input's total.
        leak_pkg, leak_contract, leak_inputs = self._cmd_pipe(
            'e2e_leak', '_last = [0]\ndef parse(x):\n    return x + 1 + _last[0]\n', total_src,
            run_src='def run(x):\n    t = total(parse(x))\n    _last[0] = t\n    return t\n')
        leak_cmd = f'{sys.executable} {CHECKPOINTS / "capture_py.py"} {{contract}} {{inputs}} --path {leak_pkg} -o {{out}}'
        v_leak = self.run_tool('verify.py', str(leak_contract), str(leak_inputs), '--cmd', leak_cmd, '--json')
        self.assertEqual(v_leak.returncode, 1, v_leak.stdout + v_leak.stderr)
        leak_rows = {c['name']: c for c in json.loads(v_leak.stdout)['checkpoints']}
        self.assertEqual(leak_rows['total']['status'], 'NOT LOCALIZED')
        self.assertEqual(leak_rows['total']['perturbation'], 'live')
        self.assertEqual(leak_rows['total']['first_diff_stage'], 'parse')

        # Capture old (the stamped command) and a new side with a bug at total, then audit.
        new_pkg = self.write_pkg('e2e_new', {'pipe/__init__.py': parse_src + 'def total(y):\n    return y * 3\n'
                                             + 'def run(x):\n    return total(parse(x))\n'})
        old_out, new_out, sweep = run_dir / 'old.jsonl', run_dir / 'new.jsonl', run_dir / 'sweep.jsonl'
        cap_old = self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(pkg), '-o', str(old_out))
        self.assertEqual(cap_old.returncode, 0, cap_old.stderr)
        cap_new = self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(new_pkg), '-o', str(new_out))
        self.assertEqual(cap_new.returncode, 0, cap_new.stderr)
        self.assertEqual(self.run_tool('join.py', str(old_out), str(new_out), '--contract', str(contract),
                                       '--inputs', str(inputs), '-o', str(sweep)).returncode, 0)
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{sweep}.meta.json', str(sweep)],
                            capture_output=True, text=True, check=True)
        (run_dir / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
        fp_data = json.loads(fp.stdout)
        self.assertEqual({g['key'].split(' | ', 1)[0] for g in fp_data['groups']}, {'total'})
        self._write_groups_from_fp(fp_data, run_dir / 'groups.json')
        aud = self.run_tool('audit.py', str(run_dir))
        self.assertEqual(aud.returncode, 0, aud.stdout + aud.stderr)
        self.assertIn('AUDIT PASS', aud.stdout.splitlines()[-1])

    def test_isolated_from_skips_values_recorded_through_ignore(self) -> None:
        # s1's recorded value drops "dbg" (ignore), but s2 needs it: feeding the recorded value would crash s2.
        src = '''
            def s1(x):
                return {"v": x + 1, "dbg": "k"}
            def s2(d):
                return {"out": d["v"] * 2, "tag": d["dbg"]}
            def run(x):
                return s2(s1(x))
        '''
        pkg = self.write_pkg('iso_ign', {'ig/__init__.py': src})
        inputs = self.write_jsonl('iso_ign_in.jsonl', [{'id': f'i{i}', 'x': i} for i in range(1, 4)])
        contract = self.root / 'iso_ign.json'
        contract.write_text(json.dumps({
            'entry': 'ig.run', 'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 'ig.s1', 'why': 'Adds one', 'ignore': ['dbg']},
                {'name': 's2', 'target': 'ig.s2', 'why': 'Doubles'},
            ],
        }), encoding='utf-8')
        self.assertEqual(self.run_tool('verify.py', str(contract), str(inputs), '--path', str(pkg)).returncode, 0)
        old_cap = self.root / 'iso_ign_old.jsonl'
        iso_cap = self.root / 'iso_ign_iso.jsonl'
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(pkg), '-o', str(old_cap)).returncode, 0)
        proc = self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(pkg),
                             '--isolated-from', str(old_cap), '-o', str(iso_cap))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # Same code on both sides: an honest isolated capture records exactly what the old side did.
        def stages(path: Path) -> list:
            return [[(c['name'], c['value'], c['error']) for c in json.loads(l)['checkpoints']]
                    for l in path.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(stages(iso_cap), stages(old_cap))
        meta = json.loads(Path(f'{iso_cap}.meta.json').read_text(encoding='utf-8'))
        reasons = {e['name']: e['reason'] for e in meta['not_isolated']}
        self.assertEqual(set(reasons), {'s1', 's2'})
        self.assertIn('view or ignore', reasons['s2'])

    def test_isolated_from_skips_an_argument_that_is_not_the_previous_output(self) -> None:
        # A return capture swaps the first positional argument; for a method that is self, and for
        # s2(cfg, d) it is cfg. Swapping either would break correct code on every input.
        src = '''
            def s1(x):
                return {"v": x + 1}
            def s2(cfg, d):
                return {"out": d["v"] * cfg["k"]}
            class P:
                def s3(self, d):
                    return {"z": d["out"] + 1}
            def run(x):
                return P().s3(s2({"k": 2}, s1(x)))
        '''
        pkg = self.write_pkg('iso_shape', {'sh/__init__.py': src})
        inputs = self.write_jsonl('iso_shape_in.jsonl', [{'id': f'i{i}', 'x': i} for i in range(1, 4)])
        contract = self.root / 'iso_shape.json'
        contract.write_text(json.dumps({
            'entry': 'sh.run', 'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 'sh.s1', 'why': 'Adds one'},
                {'name': 's2', 'target': 'sh.s2', 'why': 'Scales by config'},
                {'name': 's3', 'target': 'sh.P.s3', 'why': 'Adds one more'},
            ],
        }), encoding='utf-8')
        self.assertEqual(self.run_tool('verify.py', str(contract), str(inputs), '--path', str(pkg)).returncode, 0)
        old_cap = self.root / 'iso_shape_old.jsonl'
        iso_cap = self.root / 'iso_shape_iso.jsonl'
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(pkg), '-o', str(old_cap)).returncode, 0)
        proc = self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(pkg),
                             '--isolated-from', str(old_cap), '-o', str(iso_cap))
        self.assertEqual(proc.returncode, 0, proc.stderr)

        def stages(path: Path) -> list:
            return [[(c['name'], c['value'], c['error']) for c in json.loads(l)['checkpoints']]
                    for l in path.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(stages(iso_cap), stages(old_cap))
        reasons = {e['name']: e['reason'] for e in json.loads(Path(f'{iso_cap}.meta.json').read_text(encoding='utf-8'))['not_isolated']}
        self.assertEqual(set(reasons), {'s1', 's2', 's3'})
        self.assertIn('shape', reasons['s2'])
        self.assertIn('shape', reasons['s3'])

    def test_isolated_from_refuses_glue_between_stages_and_still_catches_real_bugs(self) -> None:
        old_glue_reason = "old pipeline changed the previous stage's output before this stage"
        new_glue_reason = "new pipeline changed the previous stage's output before this stage"
        no_sha_reason = "old capture has no input_sha, so it cannot show this stage's input was the previous stage's output"

        # 1. Identical code with .strip() glue: zero false bug groups, and a real bug in b is still caught.
        strip_src = 'def a(x):\n    return x\ndef b(y):\n    return y.upper()\ndef run(x):\n    return b(a(x).strip())\n'
        strip_bug = strip_src.replace('y.upper()', 'y.lower()')
        old_pkg = self.write_pkg('glue_strip_old', {'gs/__init__.py': strip_src})
        bug_pkg = self.write_pkg('glue_strip_bug', {'gs/__init__.py': strip_bug})
        contract = self.root / 'glue_strip.json'
        contract.write_text(json.dumps({
            'entry': 'gs.run', 'input': 'x',
            'checkpoints': [
                {'name': 'a', 'target': 'gs.a', 'why': 'Returns raw text'},
                {'name': 'b', 'target': 'gs.b', 'why': 'Uppercases stripped text'},
            ],
        }), encoding='utf-8')
        inputs = self.write_jsonl('glue_strip_in.jsonl', [{'id': 't1', 'x': ' hi '}, {'id': 't2', 'x': '  world  '}])
        self.assertEqual(self.run_tool('verify.py', str(contract), str(inputs), '--path', str(old_pkg)).returncode, 0)
        old_cap = self.root / 'glue_strip_old.jsonl'
        same_iso = self.root / 'glue_strip_same.jsonl'
        bug_iso = self.root / 'glue_strip_bug.jsonl'
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(old_pkg), '-o', str(old_cap)).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(old_pkg),
                                       '--isolated-from', str(old_cap), '-o', str(same_iso)).returncode, 0)
        same_recs = [json.loads(l) for l in same_iso.read_text(encoding='utf-8').splitlines()]
        for rec in same_recs:
            b_ev = rec['checkpoints'][1]
            self.assertIs(b_ev['isolated'], False)
            self.assertEqual(b_ev['isolated_reason'], old_glue_reason)
        same_joined = self.root / 'glue_strip_same_sweep.jsonl'
        self.assertEqual(self.run_tool('join.py', str(old_cap), str(same_iso), '--contract', str(contract),
                                       '--inputs', str(inputs), '--split-stages', '-o', str(same_joined)).returncode, 0)
        fp_same = subprocess.run([sys.executable, str(ROOT / 'skills/fingerprint/fingerprint.py'), '--json', str(same_joined)],
                                 check=True, capture_output=True, text=True)
        self.assertEqual(json.loads(fp_same.stdout)['groups'], [])

        # Real bug in b is still caught in the glued pipeline.
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(bug_pkg),
                                       '--isolated-from', str(old_cap), '-o', str(bug_iso)).returncode, 0)
        bug_joined = self.root / 'glue_strip_bug_sweep.jsonl'
        self.assertEqual(self.run_tool('join.py', str(old_cap), str(bug_iso), '--contract', str(contract),
                                       '--inputs', str(inputs), '--split-stages', '-o', str(bug_joined)).returncode, 0)
        fp_bug = subprocess.run([sys.executable, str(ROOT / 'skills/fingerprint/fingerprint.py'), '--json', str(bug_joined)],
                                check=True, capture_output=True, text=True)
        bug_groups = json.loads(fp_bug.stdout)['groups']
        self.assertEqual(len(bug_groups), 1)
        self.assertTrue(bug_groups[0]['key'].startswith('b | '))

        # 2. Old-side glue + fixed-point bug on new side (0 * 2 == 0): still refused by old input_sha.
        arith_old = 'def setup(x):\n    return x\ndef walk(y):\n    return y * 5\ndef run(x):\n    return walk(setup(x) * 2)\n'
        arith_fp = arith_old.replace('return x', 'return 0')
        proc, cps = self._depth_capture('glue_fp', [('setup', 'setup'), ('walk', 'walk')], arith_fp, 5, old_src=arith_old)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(cps[1], ['walk', 0, 0, False, old_glue_reason])

        # 3. New-side-only glue: refused by new-side check.
        flat_old = 'def setup(x):\n    return x\ndef walk(y):\n    return y * 5\ndef run(x):\n    return walk(setup(x))\n'
        proc, cps = self._depth_capture('glue_new', [('setup', 'setup'), ('walk', 'walk')], arith_old, 5, old_src=flat_old)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(cps[1], ['walk', 50, 0, False, new_glue_reason])

        # 4. In-place mutation between stages: refused by old input_sha.
        mut_src = (
            "def make(x):\n    return {'v': x}\n"
            "def use(d):\n    return d['v'] + 10\n"
            "def run(x):\n    d = make(x)\n    d['v'] = d['v'] * 2\n    return use(d)\n"
        )
        proc, cps = self._depth_capture('glue_mut', [('make', 'make'), ('use', 'use')], mut_src, 3, old_src=mut_src)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(cps[1], ['use', 16, 0, False, old_glue_reason])

        # 5. Per-occurrence granularity: A -> B -> (glue) -> C -> D keeps B and D isolated while refusing C.
        chain_src = (
            'def a(x):\n    return x + 1\n'
            'def b(y):\n    return y + 2\n'
            'def c(z):\n    return z + 3\n'
            'def d(w):\n    return w + 4\n'
            'def run(x):\n    return d(c(b(a(x)) * 2))\n'
        )
        proc, cps = self._depth_capture('glue_chain', [(n, n) for n in ('a', 'b', 'c', 'd')], chain_src, 5, old_src=chain_src)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([(c[0], c[3], c[4]) for c in cps], [
            ('a', False, 'no earlier checkpoint'),
            ('b', True, None),
            ('c', False, old_glue_reason),
            ('d', True, None),
        ])

        # 6. Old capture with depth but no input_sha: exit 0, later stage marked isolated=False with no_sha_reason.
        no_sha_old = self.root / 'glue_nosha_old.jsonl'
        old_lines = [json.loads(l) for l in old_cap.read_text(encoding='utf-8').splitlines()]
        for rec in old_lines:
            for cp in rec['checkpoints']:
                cp.pop('input_sha', None)
        no_sha_old.write_text(''.join(json.dumps(r, sort_keys=True, separators=(',', ':')) + '\n' for r in old_lines), encoding='utf-8')
        no_sha_out = self.root / 'glue_nosha_out.jsonl'
        proc = self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(old_pkg),
                             '--isolated-from', str(no_sha_old), '-o', str(no_sha_out))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rec0 = json.loads(no_sha_out.read_text(encoding='utf-8').splitlines()[0])
        self.assertIs(rec0['checkpoints'][1]['isolated'], False)
        self.assertEqual(rec0['checkpoints'][1]['isolated_reason'], no_sha_reason)

        # 7. Differing input_sha between old and new never counts as a mismatch in join.py + fingerprint.py.
        diff_old = 'def a(x):\n    return x + 1\ndef b(y):\n    return y * 10\ndef run(x):\n    return b(a(x))\n'
        diff_new = 'def a(x):\n    return x + 2\ndef b(y):\n    return y * 10\ndef run(x):\n    return b(a(x))\n'
        dp_old = self.write_pkg('diff_sha_old', {'ds/__init__.py': diff_old})
        dp_new = self.write_pkg('diff_sha_new', {'ds/__init__.py': diff_new})
        dc = self.root / 'diff_sha.json'
        dc.write_text(json.dumps({
            'entry': 'ds.run', 'input': 'x',
            'checkpoints': [
                {'name': 'a', 'target': 'ds.a', 'why': 'a'},
                {'name': 'b', 'target': 'ds.b', 'why': 'b'},
            ],
        }), encoding='utf-8')
        di = self.write_jsonl('diff_sha_in.jsonl', [{'id': 't1', 'x': 5}])
        self.assertEqual(self.run_tool('verify.py', str(dc), str(di), '--path', str(dp_old)).returncode, 0)
        do_cap, dn_cap, dj_out = self.root / 'ds_old.jsonl', self.root / 'ds_new.jsonl', self.root / 'ds_sweep.jsonl'
        self.assertEqual(self.run_tool('capture_py.py', str(dc), str(di), '--path', str(dp_old), '-o', str(do_cap)).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(dc), str(di), '--path', str(dp_new), '-o', str(dn_cap)).returncode, 0)
        self.assertEqual(self.run_tool('join.py', str(do_cap), str(dn_cap), '--contract', str(dc),
                                       '--inputs', str(di), '-o', str(dj_out)).returncode, 0)
        fp_diff = subprocess.run([sys.executable, str(ROOT / 'skills/fingerprint/fingerprint.py'), '--json', str(dj_out)],
                                 check=True, capture_output=True, text=True)
        # Only stage a differs (b's input_sha differs because a changed, not a mismatch on b when b is isolated).
        self.assertEqual([g['key'].split(' | ')[0] for g in json.loads(fp_diff.stdout)['groups']], ['a'])

    def test_audit_checks_input_sha_and_recomputes_glue_condition(self) -> None:
        fp_script = ROOT / 'skills/fingerprint/fingerprint.py'
        cap_script = ROOT / 'skills/checkpoints/capture_py.py'

        def finish_dir(folder: Path, *, split_stages: bool = False) -> None:
            j_args = ['join.py', str(folder / 'old.jsonl'), str(folder / 'new.jsonl'),
                      '--contract', str(folder / 'checkpoints.json'), '--inputs', str(folder / 'inputs.jsonl'),
                      '-o', str(folder / 'sweep.jsonl')]
            if split_stages:
                j_args.append('--split-stages')
            self.assertEqual(self.run_tool(*j_args).returncode, 0)
            fp = subprocess.run([sys.executable, str(fp_script), '--json', '--provenance',
                                 str(folder / 'sweep.jsonl.meta.json'), str(folder / 'sweep.jsonl')],
                                check=True, capture_output=True, text=True)
            (folder / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
            fp_data = json.loads(fp.stdout)
            groups = [{'name': f'g{i}', 'brief': 'test', 'keys': [g['key']]} for i, g in enumerate(fp_data.get('groups', []))]
            (folder / 'groups.json').write_text(json.dumps({'groups': groups, 'warnings': []}), encoding='utf-8')

        def build_handback(tag: str, src_code: str, mutate_old: str | None = None) -> Path:
            work = self.root / f'aud_glue_{tag}'
            pkg = self.write_pkg(f'aud_glue_{tag}_pkg', {'ag/__init__.py': src_code})
            contract = {
                'entry': 'ag.run', 'input': 'x',
                'checkpoints': [
                    {'name': 'a', 'target': 'ag.a', 'why': 'stage a'},
                    {'name': 'b', 'target': 'ag.b', 'why': 'stage b'},
                ],
            }
            wrap = self.root / f'aud_glue_{tag}_wrap.py'
            old_cmd: str | None = None
            if mutate_old is not None:
                wrap.write_text(
                    'import hashlib, json, os, subprocess, sys\nfrom pathlib import Path\n'
                    'c, i, o = sys.argv[1], sys.argv[2], sys.argv[3]\n'
                    f'p = subprocess.run([sys.executable, {str(cap_script)!r}, c, i, "--path", {str(pkg)!r}, "--no-coverage", "-o", o], env=os.environ)\n'
                    'if p.returncode != 0: sys.exit(p.returncode)\n'
                    'op = Path(o)\nrecs = [json.loads(l) for l in op.read_text().splitlines() if l.strip()]\n'
                    f'mode = {mutate_old!r}\n'
                    'for rec in recs:\n'
                    '    cps = rec.get("checkpoints", [])\n'
                    '    if mode == "mixed" and len(cps) >= 2: cps[1].pop("input_sha", None)\n'
                    '    elif mode == "invalid" and cps: cps[0]["input_sha"] = "NOT-HEX"\n'
                    '    elif mode == "none":\n'
                    '        for cp in cps: cp.pop("input_sha", None)\n'
                    'payload = "".join(json.dumps(r, sort_keys=True, separators=(",", ":")) + "\\n" for r in recs).encode()\n'
                    'op.write_bytes(payload)\n'
                    'mp = Path(o + ".meta.json")\nm = json.loads(mp.read_text())\n'
                    'm["output_sha"] = hashlib.sha256(payload).hexdigest()\n'
                    'if mode == "none": m["tool"] = "custom_rec"\n'
                    'mp.write_text(json.dumps(m, indent=2, sort_keys=True) + "\\n")\n',
                    encoding='utf-8',
                )
                old_cmd = f'{sys.executable} {wrap} {{contract}} {{inputs}} {{out}}'
            for sub, rows in (('run', [{'id': 'r1', 'x': 5}, {'id': 'r2', 'x': 8}]), ('directed', [{'id': 'd1', 'x': 3}])):
                f = work / sub
                f.mkdir(parents=True)
                (f / 'checkpoints.json').write_text(json.dumps(contract), encoding='utf-8')
                (f / 'inputs.jsonl').write_text('\n'.join(json.dumps(r) for r in rows) + '\n', encoding='utf-8')
                if old_cmd:
                    self.assertEqual(self.run_tool('verify.py', str(f / 'checkpoints.json'), str(f / 'inputs.jsonl'),
                                                   '--cmd', old_cmd).returncode, 0)
                    self.assertEqual(subprocess.run([sys.executable, str(wrap), str(f / 'checkpoints.json'),
                                                     str(f / 'inputs.jsonl'), str(f / 'old.jsonl')]).returncode, 0)
                else:
                    self.assertEqual(self.run_tool('verify.py', str(f / 'checkpoints.json'), str(f / 'inputs.jsonl'),
                                                   '--path', str(pkg)).returncode, 0)
                    self.assertEqual(self.run_tool('capture_py.py', str(f / 'checkpoints.json'), str(f / 'inputs.jsonl'),
                                                   '--path', str(pkg), '-o', str(f / 'old.jsonl')).returncode, 0)
                self.assertEqual(self.run_tool('capture_py.py', str(f / 'checkpoints.json'), str(f / 'inputs.jsonl'),
                                               '--path', str(pkg), '-o', str(f / 'new.jsonl')).returncode, 0)
                finish_dir(f)
            iso = work / 'isolated'
            iso.mkdir()
            for fn in ('checkpoints.json', 'checkpoints.json.verified.json', 'inputs.jsonl', 'old.jsonl', 'old.jsonl.meta.json'):
                shutil.copy2(work / 'run' / fn, iso / fn)
            self.assertEqual(self.run_tool('capture_py.py', str(iso / 'checkpoints.json'), str(iso / 'inputs.jsonl'),
                                           '--path', str(pkg), '--isolated-from', str(iso / 'old.jsonl'),
                                           '-o', str(iso / 'new.jsonl')).returncode, 0)
            finish_dir(iso, split_stages=True)
            return work

        flat_src = 'def a(x):\n    return x + 1\ndef b(y):\n    return y * 10\ndef run(x):\n    return b(a(x))\n'
        glue_src = 'def a(x):\n    return x\ndef b(y):\n    return y * 5\ndef run(x):\n    return b(a(x) * 2)\n'

        # 1. Mixed input_sha in old.jsonl fails.
        w_mix = build_handback('mix', flat_src, mutate_old='mixed')
        r_mix = self.run_tool('audit.py', '--handback', str(w_mix), '--json')
        self.assertEqual(r_mix.returncode, 1)
        self.assertIn('input_sha', r_mix.stdout)

        # 2. Invalid input_sha in old.jsonl fails.
        w_inv = build_handback('inv', flat_src, mutate_old='invalid')
        r_inv = self.run_tool('audit.py', '--handback', str(w_inv), '--json')
        self.assertEqual(r_inv.returncode, 1)
        self.assertIn('invalid input_sha', r_inv.stdout)

        # 3. Marker carrying input_sha fails.
        w_mk = build_handback('mk', flat_src)
        np = w_mk / 'isolated' / 'new.jsonl'
        recs = [json.loads(l) for l in np.read_text(encoding='utf-8').splitlines()]
        recs[0]['checkpoints'] = [
            {'name': 'a', 'isolated': False, 'isolated_reason': 'feeding changed control flow', 'input_sha': None},
            {'name': 'b', 'isolated': False, 'isolated_reason': 'feeding changed control flow'},
        ]
        payload = ''.join(json.dumps(r, sort_keys=True, separators=(',', ':')) + '\n' for r in recs).encode('utf-8')
        np.write_bytes(payload)
        mp = w_mk / 'isolated' / 'new.jsonl.meta.json'
        m = json.loads(mp.read_text(encoding='utf-8'))
        m['output_sha'] = hashlib.sha256(payload).hexdigest()
        mp.write_text(json.dumps(m, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        finish_dir(w_mk / 'isolated', split_stages=True)
        r_mk = self.run_tool('audit.py', '--handback', str(w_mk), '--json')
        self.assertEqual(r_mk.returncode, 1)
        self.assertIn('input_sha', r_mk.stdout)

        # 4. Forged isolated: true over glue fails audit's recomputation.
        w_fg = build_handback('fg', glue_src)
        np = w_fg / 'isolated' / 'new.jsonl'
        recs = [json.loads(l) for l in np.read_text(encoding='utf-8').splitlines()]
        for rec in recs:
            rec['checkpoints'][1]['isolated'] = True
            rec['checkpoints'][1].pop('isolated_reason', None)
        payload = ''.join(json.dumps(r, sort_keys=True, separators=(',', ':')) + '\n' for r in recs).encode('utf-8')
        np.write_bytes(payload)
        mp = w_fg / 'isolated' / 'new.jsonl.meta.json'
        m = json.loads(mp.read_text(encoding='utf-8'))
        m['output_sha'] = hashlib.sha256(payload).hexdigest()
        mp.write_text(json.dumps(m, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        finish_dir(w_fg / 'isolated', split_stages=True)
        r_fg = self.run_tool('audit.py', '--handback', str(w_fg), '--json')
        self.assertEqual(r_fg.returncode, 1)
        self.assertIn('glue between stages invalidates feeding', r_fg.stdout)

        # 5. Old capture with depth and no input_sha: no NOTE when nothing was fed, NOTE when a stage is fed.
        w_none = build_handback('none', flat_src, mutate_old='none')
        r_none_unfed = self.run_tool('audit.py', '--handback', str(w_none), '--json')
        self.assertEqual(r_none_unfed.returncode, 0, r_none_unfed.stdout)
        self.assertFalse(any(c['name'] == 'glue_check' for c in json.loads(r_none_unfed.stdout)['checks']))
        np = w_none / 'isolated' / 'new.jsonl'
        recs = [json.loads(l) for l in np.read_text(encoding='utf-8').splitlines()]
        for rec in recs:
            rec['checkpoints'][1]['isolated'] = True
            rec['checkpoints'][1].pop('isolated_reason', None)
        payload = ''.join(json.dumps(r, sort_keys=True, separators=(',', ':')) + '\n' for r in recs).encode('utf-8')
        np.write_bytes(payload)
        mp = w_none / 'isolated' / 'new.jsonl.meta.json'
        m = json.loads(mp.read_text(encoding='utf-8'))
        m['output_sha'] = hashlib.sha256(payload).hexdigest()
        mp.write_text(json.dumps(m, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        finish_dir(w_none / 'isolated', split_stages=True)
        r_none = self.run_tool('audit.py', '--handback', str(w_none), '--json')
        self.assertEqual(r_none.returncode, 0, r_none.stdout)
        d_none = json.loads(r_none.stdout)
        self.assertTrue(any(c['name'] == 'glue_check' and c['status'] == 'NOTE' and 'glue' in c['detail']
                            for c in d_none['checks']))

        # 6. Trailing newline on a 64-hex input_sha is rejected (fullmatch, not $).
        sys.path.insert(0, str(ROOT / 'skills/checkpoints'))
        try:
            import common as cp_common
            good_sha = 'a' * 64
            self.assertTrue(cp_common.is_valid_input_sha(good_sha))
            self.assertTrue(cp_common.is_valid_input_sha(None))
            self.assertFalse(cp_common.is_valid_input_sha(good_sha + '\n'))
            self.assertFalse(cp_common.is_valid_input_sha('A' * 64))
        finally:
            sys.path.pop(0)

        # 7. Marker carrying input_sha on a non-isolated capture (new.jsonl in run/) is also rejected.
        w_run_mk = build_handback('runmk', flat_src)
        rnp = w_run_mk / 'run' / 'new.jsonl'
        rrecs = [json.loads(l) for l in rnp.read_text(encoding='utf-8').splitlines()]
        rrecs[0]['checkpoints'] = [
            {'name': 'a', 'isolated': False, 'isolated_reason': 'feeding changed control flow', 'input_sha': None},
        ]
        rpayload = ''.join(json.dumps(r, sort_keys=True, separators=(',', ':')) + '\n' for r in rrecs).encode('utf-8')
        rnp.write_bytes(rpayload)
        rmp = w_run_mk / 'run' / 'new.jsonl.meta.json'
        rm = json.loads(rmp.read_text(encoding='utf-8'))
        rm['output_sha'] = hashlib.sha256(rpayload).hexdigest()
        rmp.write_text(json.dumps(rm, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        finish_dir(w_run_mk / 'run')
        r_run_mk = self.run_tool('audit.py', '--handback', str(w_run_mk), '--json')
        self.assertEqual(r_run_mk.returncode, 1)
        self.assertIn('input_sha', r_run_mk.stdout)

    def _depth_capture(self, tag: str, names: list[tuple[str, str]], new_src: str, x: int, *,
                       old_src: str | None = None, strip_depth: bool = False) -> tuple[subprocess.CompletedProcess, list | None]:
        """Capture new_src on x (with --isolated-from an old capture of old_src when given).
        Returns the last capture's process and its first record as [name, value, depth, isolated, reason] rows."""
        contract = self.root / f'{tag}.json'
        contract.write_text(json.dumps({'entry': 'pipe.run', 'input': 'x', 'checkpoints': [
            {'name': n, 'target': f'pipe.{fn}', 'why': f'Computes {fn}'} for n, fn in names]}), encoding='utf-8')
        inputs = self.write_jsonl(f'{tag}_in.jsonl', [{'id': 'i1', 'x': x}])
        extra: list[str] = []
        if old_src is not None:
            old_dir = self.write_pkg(f'{tag}_old', {'pipe/__init__.py': old_src})
            old_cap = self.root / f'{tag}_old.jsonl'
            proc = self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(old_dir), '--unverified',
                                 '-o', str(old_cap))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            if strip_depth:
                recs = [json.loads(l) for l in old_cap.read_text(encoding='utf-8').splitlines()]
                for rec in recs:
                    for cp in rec['checkpoints']:
                        cp.pop('depth', None)
                old_cap.write_text(''.join(json.dumps(r) + '\n' for r in recs), encoding='utf-8')
            extra = ['--isolated-from', str(old_cap)]
        new_dir = self.write_pkg(f'{tag}_new', {'pipe/__init__.py': new_src})
        out = self.root / f'{tag}_out.jsonl'
        proc = self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(new_dir), '--unverified',
                             '-o', str(out), *extra)
        if not out.is_file():
            return proc, None
        rec = json.loads(out.read_text(encoding='utf-8').splitlines()[0])
        return proc, [[c['name'], c.get('value'), c.get('depth'), c.get('isolated'), c.get('isolated_reason')]
                      for c in rec['checkpoints']]

    def _raw_events(self, tag: str) -> list[dict]:
        """The first record's events exactly as _depth_capture's capture wrote them."""
        return json.loads((self.root / f'{tag}_out.jsonl').read_text(encoding='utf-8').splitlines()[0])['checkpoints']

    @staticmethod
    def _marker(name: str) -> dict:
        # Only these three keys: no value, no depth, no error.
        return {'name': name, 'isolated': False, 'isolated_reason': 'feeding changed control flow'}

    DEPTH_NEST = textwrap.dedent("""
        def parse(x):
            return x + 10
        def inner(y):
            return y * 3
        def outer(y):
            return inner(y) + 7
        def top(y):
            return outer(y) + 1
        def run(x):
            return outer(parse(x))
    """)
    DEPTH_NAMES = [('parse', 'parse'), ('inner', 'inner'), ('outer', 'outer')]

    def test_isolated_from_refuses_an_old_capture_that_nests_or_has_no_depth(self) -> None:
        old_nest = self.DEPTH_NEST.replace('x + 10', 'x + 1')
        proc, cps = self._depth_capture('rnest', self.DEPTH_NAMES, self.DEPTH_NEST, 4, old_src=old_nest)
        self.assertEqual((proc.returncode, cps), (2, None))
        self.assertIn("stage 'inner' ran inside another checkpointed call", proc.stderr)
        self.assertIn('"isolation": "none"', proc.stderr)
        self.assertIn('checkpoints.json in run/ and directed/', proc.stderr)
        self.assertIn('this changes the contract hash, so run verify.py and the captures again', proc.stderr)
        # A contract that already says "isolation": "none" has no isolated sweep at all.
        contract = self.root / 'rnest.json'
        contract.write_text(json.dumps({**json.loads(contract.read_text(encoding='utf-8')), 'isolation': 'none'}), encoding='utf-8')
        again = self.run_tool('capture_py.py', str(contract), str(self.root / 'rnest_in.jsonl'), '--path',
                              str(self.root / 'rnest_new'), '--unverified', '--isolated-from', str(self.root / 'rnest_old.jsonl'),
                              '-o', str(self.root / 'rnest_again.jsonl'))
        self.assertEqual(again.returncode, 2)
        self.assertFalse((self.root / 'rnest_again.jsonl').exists())
        self.assertIn('so it has no isolated sweep', again.stderr)
        flat = 'def parse(x):\n    return x + 1\ndef total(y):\n    return y * 2\ndef run(x):\n    return total(parse(x))\n'
        names = [('parse', 'parse'), ('total', 'total')]
        proc, cps = self._depth_capture('rnodepth', names, flat, 1, old_src=flat, strip_depth=True)
        self.assertEqual((proc.returncode, cps), (2, None))
        self.assertIn('has no valid "depth"', proc.stderr)
        self.assertIn('capture_py.py --isolated-from needs one that does', proc.stderr)
        self.assertIn('Recopy the current recorder (capture_py.py, record.ts, record.swift, record.kt, or a custom '
                      'recorder that writes depth — 0 on a flat contract) and recapture the old side', proc.stderr)

    def test_isolated_from_feeds_flat_pipelines_and_aborts_when_the_new_code_nests(self) -> None:
        old = 'def parse(x):\n    return x + 1\ndef total(y):\n    return y * 2\ndef run(x):\n    return total(parse(x))\n'
        new = old.replace('x + 1', 'x + 10').replace('y * 2', 'y * 3')
        names = [('parse', 'parse'), ('total', 'total')]
        proc, cps = self._depth_capture('fflat', names, new, 1, old_src=old)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(cps, [['parse', 11, 0, False, 'no earlier checkpoint'], ['total', 6, 0, True, None]])
        # Calling the pipeline twice is a per-stage difference, not an abort.
        loop = new.replace('return total(parse(x))', 'return total(parse(x)) + total(parse(x + 1))')
        proc, cps = self._depth_capture('floop', names, loop, 1, old_src=old)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(cps, [['parse#1', 11, 0, False, 'no earlier checkpoint'], ['total#1', 6, 0, True, None],
                               ['parse#2', 12, 0, False, 'checkpoint not found in old capture'],
                               ['total#2', 36, 0, False, 'checkpoint not found in old capture']])
        # The old code is flat (parse -> outer -> inner) and the new code nests (outer calls inner after being fed
        # old parse): nothing this input recorded can be trusted, even if the code catches errors.
        old_grow = ('def parse(x):\n    return x + 1\ndef inner(y):\n    return y * 2\ndef outer(y):\n    return y + 5\n'
                    'def run(x):\n    return inner(outer(parse(x)))\n')
        for tag, new_grow in (('fgrow', self.DEPTH_NEST),
                              ('fgrowtry', self.DEPTH_NEST.replace('return inner(y) + 7',
                                                                   'try:\n        return inner(y) + 7\n    except Exception:\n        return 0')),
                              ('fgrowbare', self.DEPTH_NEST.replace('return inner(y) + 7',
                                                                    'try:\n        return inner(y) + 7\n    except BaseException:\n        return 0'))):
            # outer is fed (old parse's value) before it calls inner, so nothing this input recorded can be trusted:
            # it gets one marker per old event, in old order, and the capture goes on (spec v3 D5).
            proc, cps = self._depth_capture(tag, self.DEPTH_NAMES, new_grow, 2, old_src=old_grow)
            self.assertEqual(proc.returncode, 0, f'{tag}: {proc.stderr}')
            self.assertEqual(self._raw_events(tag), [self._marker(n) for n in ('parse', 'outer', 'inner')], tag)
            self.assertIn("stage 'inner' was called inside 'outer'", proc.stderr, tag)

    FEED = 'feeding changed control flow'

    def test_isolated_abort_stops_later_stages_and_says_where_the_nesting_comes_from(self) -> None:
        old = ('def parse(x):\n    return x + 1\ndef inner(y):\n    return y * 2\ndef outer(y):\n    return y + 5\n'
               'def total(z):\n    return z\ndef run(x):\n    return total(inner(outer(parse(x))))\n')
        marker = self.root / 'total_ran.txt'
        # The new entry swallows even BaseException, then calls total: total's body must not run after the stop.
        new = self.DEPTH_NEST.replace('def run(x):\n    return outer(parse(x))', (
            f'def total(z):\n    open({str(marker)!r}, "w").write("ran")\n    return z\n'
            'def run(x):\n    try:\n        outer(parse(x))\n    except BaseException:\n        pass\n    return total(x)'))
        names = [*self.DEPTH_NAMES, ('total', 'total')]
        proc, cps = self._depth_capture('abortlater', names, new, 2, old_src=old)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._raw_events('abortlater'), [self._marker(n) for n in ('parse', 'outer', 'inner', 'total')])
        self.assertFalse(marker.exists())
        # outer was fed before inner was called inside it, so the input is marked and the warning says how to tell
        # from run/new.jsonl, the normal capture of the new code, whether the code nests by itself.
        self.assertIn("warning: input 'i1': stage 'inner' was called inside 'outer'", proc.stderr)
        self.assertIn('after these stages were fed: outer', proc.stderr)
        self.assertIn('run/new.jsonl', proc.stderr)
        self.assertIn('compare them in run/ or directed/', proc.stderr)
        # Nothing fed yet when the nested call starts: the new code nests on its own, and the message says so.
        first = self.DEPTH_NEST.replace('def run(x):\n    return outer(parse(x))', 'def run(x):\n    return outer(x)')
        proc, cps = self._depth_capture('abortown', [('outer', 'outer'), ('inner', 'inner')], first, 2,
                                        old_src='def outer(y):\n    return y + 5\ndef inner(y):\n    return y * 2\n'
                                                'def run(x):\n    return inner(outer(x))\n')
        self.assertEqual((proc.returncode, cps), (2, None))
        self.assertIn('before any stage had been fed in this input, so the new code itself nests', proc.stderr)
        self.assertNotIn('markers', proc.stderr)

    NESTED_AFTER_ERROR = textwrap.dedent("""
        def parse(x):
            if x == 0:
                raise ValueError("zero")
            return x + 1
        def inner(y):
            return y * 2
        def outer(y, nested=False):
            return (inner(y) if nested else y) + 5
        def run(x):
            try:
                p = parse(x)
            except ValueError:
                return outer(1, nested=True)
            return outer(inner(p))
    """)

    def test_nesting_after_a_caught_error_is_still_recorded(self) -> None:
        # parse's error stops recording for x = 0, and only then does outer call inner. No event shows that
        # depth, so the record itself says "nested": true, and an isolated sweep refuses that old capture.
        names = [('parse', 'parse'), ('inner', 'inner'), ('outer', 'outer')]
        contract = self.root / 'nerr.json'
        contract.write_text(json.dumps({'entry': 'pipe.run', 'input': 'x', 'checkpoints': [
            {'name': n, 'target': f'pipe.{fn}', 'why': fn} for n, fn in names]}), encoding='utf-8')
        pkg = self.write_pkg('nerr', {'pipe/__init__.py': self.NESTED_AFTER_ERROR})
        inputs = self.write_jsonl('nerr_in.jsonl', [{'id': 'i0', 'x': 0}, {'id': 'i1', 'x': 1}])
        cap = self.root / 'nerr.jsonl'
        proc = self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(pkg), '--unverified', '-o', str(cap))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        recs = [json.loads(l) for l in cap.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(recs[0], {'id': 'i0', 'nested': True, 'checkpoints': [
            {'name': 'parse', 'value': None, 'error': 'ValueError: zero', 'depth': 0,
             'input_sha': hashlib.sha256(b'0').hexdigest()}]})
        self.assertNotIn('nested', recs[1])
        self.assertEqual([c['depth'] for c in recs[1]['checkpoints']], [0, 0, 0])
        out = self.root / 'nerr_iso.jsonl'
        iso = self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(pkg), '--unverified',
                            '--isolated-from', str(cap), '-o', str(out))
        self.assertEqual(iso.returncode, 2)
        self.assertFalse(out.exists())
        self.assertIn("input 'i0'", iso.stderr)
        self.assertIn('"nested": true', iso.stderr)

    # Both normal runs are flat: old outer never calls inner, and new outer only calls inner for y >= 150, which
    # the new parse never reaches. Feeding outer the old parse value (x + 100) does reach it for x >= 50.
    FED_FLOW_OLD = ('def parse(x):\n    return x + 100\ndef inner(y):\n    return y * 2\ndef outer(y):\n    return y + 5\n'
                    'def run(x):\n    return outer(parse(x)) + inner(x)\n')
    FED_FLOW_NEW = ('def parse(x):\n    return x + 1\ndef inner(y):\n    return y * 3\n'
                    'def outer(y):\n    return (inner(y) if y >= 150 else y) + 7\n'
                    'def run(x):\n    return outer(parse(x)) + inner(x)\n')

    def test_isolated_from_marks_an_input_whose_control_flow_feeding_changed(self) -> None:
        contract = self.root / 'fedflow.json'
        contract.write_text(json.dumps({'entry': 'pipe.run', 'input': 'x', 'checkpoints': [
            {'name': n, 'target': f'pipe.{n}', 'why': n} for n in ('parse', 'outer', 'inner')]}), encoding='utf-8')
        inputs = self.write_jsonl('fedflow_in.jsonl', [{'id': 'small', 'x': 10}, {'id': 'big', 'x': 60}])
        old_dir = self.write_pkg('fedflow_old', {'pipe/__init__.py': self.FED_FLOW_OLD})
        new_dir = self.write_pkg('fedflow_new', {'pipe/__init__.py': self.FED_FLOW_NEW})
        old_cap, norm, iso = self.root / 'ff_old.jsonl', self.root / 'ff_new.jsonl', self.root / 'ff_iso.jsonl'
        for d, out in ((old_dir, old_cap), (new_dir, norm)):
            proc = self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(d), '--unverified', '-o', str(out))
            self.assertEqual(proc.returncode, 0, proc.stderr)
        for path in (old_cap, norm):  # both normal captures are flat
            self.assertEqual({c['depth'] for l in path.read_text(encoding='utf-8').splitlines()
                              for c in json.loads(l)['checkpoints']}, {0})
        proc = self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(new_dir), '--unverified',
                             '--isolated-from', str(old_cap), '-o', str(iso))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        recs = {json.loads(l)['id']: json.loads(l)['checkpoints'] for l in iso.read_text(encoding='utf-8').splitlines()}
        # x = 10: outer is fed 110 and stays flat; inner takes x (10), not outer's output (115), so inner is not fed.
        self.assertEqual([(c['name'], c.get('value'), c['isolated']) for c in recs['small']],
                         [('parse', 11, False), ('outer', 117, True), ('inner', 30, False)])
        # x = 60: outer is fed 160 and calls inner: every old event becomes a marker with no value and no depth.
        self.assertEqual(recs['big'], [{'name': n, 'isolated': False, 'isolated_reason': self.FEED}
                                       for n in ('parse', 'outer', 'inner')])
        self.assertIn("warning: input 'big'", proc.stderr)
        meta = json.loads(Path(f'{iso}.meta.json').read_text(encoding='utf-8'))
        self.assertEqual({e['name']: e['reason'] for e in meta['not_isolated']},
                         {'parse': 'no earlier checkpoint', 'outer': self.FEED,
                          'inner': "old pipeline changed the previous stage's output before this stage"})
        # join --split-stages leaves the markers uncompared instead of comparing them as missing values.
        sweep = self.root / 'ff_sweep.jsonl'
        j = self.run_tool('join.py', str(old_cap), str(iso), '--contract', str(contract), '--split-stages', '-o', str(sweep))
        self.assertEqual(j.returncode, 0, j.stderr)
        self.assertEqual(sorted(json.loads(l)['id'] for l in sweep.read_text(encoding='utf-8').splitlines()),
                         ['small@inner', 'small@outer', 'small@parse'])

    def test_contract_names_ending_in_a_number(self) -> None:
        src = 'def parse(x):\n    return x + 1\ndef total(y):\n    return y * 2\ndef run(x):\n    return total(parse(x))\n'
        new = src.replace('x + 1', 'x + 10').replace('y * 2', 'y * 3')
        literal = [('parse#1', 'parse'), ('total', 'total')]
        _, cps = self._depth_capture('nlit', literal, new, 2)
        self.assertEqual(cps, [['parse#1', 12, 0, None, None], ['total', 36, 0, None, None]])
        proc, cps = self._depth_capture('nlitiso', literal, new, 2, old_src=src)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(cps, [['parse#1', 12, 0, False, 'no earlier checkpoint'], ['total', 9, 0, True, None]])
        # verify.py perturbs "parse#1" as the stage of that name, not the first call of a stage "parse".
        pkg = self.write_pkg('nlitver', {'pipe/__init__.py': src})
        contract = self.root / 'nlit.json'
        inputs = self.write_jsonl('nlitver_in.jsonl', [{'id': f'i{i}', 'x': i} for i in range(1, 4)])
        ver = self.run_tool('verify.py', str(contract), str(inputs), '--path', str(pkg), '--json')
        self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
        self.assertEqual({c['name']: c['status'] for c in json.loads(ver.stdout)['checkpoints']},
                         {'parse#1': 'OK', 'total': 'OK'})
        # A name that is another stage's name plus "#<digits>" would collide with its numbered calls.
        proc, cps = self._depth_capture('ncollide', [('parse', 'parse'), ('parse#1', 'total')], new, 1)
        self.assertEqual((proc.returncode, cps), (2, None))
        self.assertIn("'parse#1' looks like call 1 of stage 'parse'", proc.stderr)

    def test_recorders_literal_hash_stage_names_and_collisions(self) -> None:
        """record.ts, record.swift and record.kt match exact contract names before #k suffixes,
        refuse colliding/duplicate names on setContract, and resolve literal #k bases in loadOldCapture."""
        contract_lit = self.root / 'lit_hash.json'
        contract_lit.write_text(json.dumps({
            'entry': 'demo.run', 'input': 'x',
            'checkpoints': [
                {'name': 'parse#1', 'target': 'demo.parse', 'why': 'Literal #1 stage'},
                {'name': 'total', 'target': 'demo.total', 'why': 'Downstream stage'},
            ],
        }), encoding='utf-8')
        contract_rep = self.root / 'lit_rep.json'
        contract_rep.write_text(json.dumps({
            'entry': 'demo.run', 'input': 'x',
            'checkpoints': [{'name': 'parse#1', 'target': 'demo.parse', 'why': 'Repeated literal #1'}],
        }), encoding='utf-8')
        contract_collide = self.root / 'lit_collide.json'
        contract_collide.write_text(json.dumps({
            'entry': 'demo.run', 'input': 'x',
            'checkpoints': [
                {'name': 'parse', 'target': 'demo.parse', 'why': 'Base stage'},
                {'name': 'parse#1', 'target': 'demo.parse2', 'why': 'Colliding stage'},
            ],
        }), encoding='utf-8')
        contract_dup = self.root / 'lit_dup.json'
        contract_dup.write_text(json.dumps({
            'entry': 'demo.run', 'input': 'x',
            'checkpoints': [
                {'name': 'parse', 'target': 'demo.a', 'why': 'First'},
                {'name': 'parse', 'target': 'demo.b', 'why': 'Duplicate'},
            ],
        }), encoding='utf-8')
        contract_ign = self.root / 'lit_ign.json'
        contract_ign.write_text(json.dumps({
            'entry': 'demo.run', 'input': 'x',
            'checkpoints': [
                {'name': 'parse#1', 'target': 'demo.parse', 'ignore': ['x'], 'why': 'Ignored literal #1'},
                {'name': 'total', 'target': 'demo.total', 'why': 'Plain stage'},
            ],
        }), encoding='utf-8')
        inputs = self.write_jsonl('lit_in.jsonl', [{'id': 't-1', 'x': 10}])
        old_cap = self.write_jsonl('lit_old.jsonl', [{
            'id': 't-1',
            'checkpoints': [
                {'name': 'parse#1', 'value': 15, 'error': None},
                {'name': 'parse#1#2', 'value': 25, 'error': None},
                {'name': 'total', 'value': 30, 'error': None},
            ],
        }])

        # 1. TypeScript
        ts_ver = self.root / 'lit_ts_ver.ts'
        ts_ver.write_text(textwrap.dedent(f'''
            import * as fs from "node:fs";
            import {{ begin, checkpoint, confirmEntry, end, finish, setContract, setInputs, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            const [,, c, inp, out] = process.argv;
            setContract(c!); setInputs(inp!); setOutput(out!);
            for (const line of fs.readFileSync(inp!, "utf8").split("\\n").filter(Boolean)) {{
              const row = JSON.parse(line);
              begin(row.id);
              const p = checkpoint("parse#1", row.x + 5);
              checkpoint("total", p * 2);
              confirmEntry(true);
              end();
            }}
            finish();
        '''), encoding='utf-8')
        ts_probe = self.root / 'lit_ts_probe.ts'
        ts_probe.write_text(textwrap.dedent(f'''
            import * as fs from "node:fs";
            import {{ begin, checkpoint, end, finish, loadOldCapture, setContract, setOutput, setPerturb }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            function checkReject(p: string): string {{
              try {{ setContract(p); return "OK"; }} catch (e) {{ return String(e); }}
            }}
            const outAll = {json.dumps(str(self.root / 'ts_rep_all.jsonl'))};
            const outOcc = {json.dumps(str(self.root / 'ts_rep_occ.jsonl'))};
            setContract({json.dumps(str(contract_rep))});
            setOutput(outAll); setPerturb("parse#1"); begin("t-1"); checkpoint("parse#1", 10); checkpoint("parse#1", 20); end(); finish();
            setOutput(outOcc); setPerturb("parse#1#2"); begin("t-1"); checkpoint("parse#1", 10); checkpoint("parse#1", 20); end(); finish();
            const old = loadOldCapture({json.dumps(str(old_cap))}, {json.dumps(str(contract_ign))});
            console.log(JSON.stringify({{
              collide: checkReject({json.dumps(str(contract_collide))}),
              dup: checkReject({json.dumps(str(contract_dup))}),
              rep_all: JSON.parse(fs.readFileSync(outAll, "utf8").trim()).checkpoints.map((c: any) => [c.name, c.value]),
              rep_occ: JSON.parse(fs.readFileSync(outOcc, "utf8").trim()).checkpoints.map((c: any) => [c.name, c.value]),
              old_lit: old.get("t-1", "parse#1").ok,
              old_lit_rep: old.get("t-1", "parse#1#2").ok,
              old_plain: old.get("t-1", "total").ok,
            }}));
        '''), encoding='utf-8')

        # 2. Swift
        swift_dir = self._swift_test_cache_dir()
        mod_cache = swift_dir / 'module-cache'
        mod_cache.mkdir(parents=True, exist_ok=True)
        swift_ver_src = self.root / 'lit_swift_ver.swift'
        swift_ver_src.write_text(textwrap.dedent('''
            import Foundation
            @main struct LitVer {
              static func main() throws {
                let a = CommandLine.arguments
                let rec = CheckpointRecorder.shared
                _ = try rec.setContract(a[1]); _ = try rec.setInputs(a[2]); try rec.setOutput(a[3])
                for line in try String(contentsOfFile: a[2], encoding: .utf8).split(separator: "\\n") {
                  let row = try JSONSerialization.jsonObject(with: Data(line.utf8)) as! [String: Any]
                  rec.begin(row["id"] as! String)
                  let p = rec.checkpoint("parse#1", (row["x"] as! Int) + 5)
                  _ = rec.checkpoint("total", p * 2)
                  rec.confirmEntry(true)
                  _ = try rec.end()
                }
                try rec.finish()
              }
            }
        '''), encoding='utf-8')
        swift_ver_bin = self.root / 'lit_swift_ver'
        subprocess.run(['swiftc', '-module-cache-path', str(mod_cache), str(CHECKPOINTS / 'record.swift'), str(swift_ver_src), '-o', str(swift_ver_bin)], check=True)
        swift_probe_src = self.root / 'lit_swift_probe.swift'
        swift_probe_src.write_text(textwrap.dedent(f'''
            import Foundation
            @main struct LitProbe {{
              static func main() throws {{
                let rec = CheckpointRecorder.shared
                func checkReject(_ p: String) -> String {{
                  do {{ _ = try rec.setContract(p); return "OK" }} catch {{ return "\\(error)" }}
                }}
                let outAll = {json.dumps(str(self.root / 'sw_rep_all.jsonl'))}
                let outOcc = {json.dumps(str(self.root / 'sw_rep_occ.jsonl'))}
                _ = try rec.setContract({json.dumps(str(contract_rep))})
                try rec.setOutput(outAll); rec.setPerturb("parse#1"); rec.begin("t-1"); _ = rec.checkpoint("parse#1", 10); _ = rec.checkpoint("parse#1", 20); _ = try rec.end(); try rec.finish()
                try rec.setOutput(outOcc); rec.setPerturb("parse#1#2"); rec.begin("t-1"); _ = rec.checkpoint("parse#1", 10); _ = rec.checkpoint("parse#1", 20); _ = try rec.end(); try rec.finish()
                let old = try loadOldCapture({json.dumps(str(old_cap))}, contractPath: {json.dumps(str(contract_ign))})
                func pairs(_ path: String) throws -> [[Any]] {{
                  let obj = try JSONSerialization.jsonObject(with: Data(try String(contentsOfFile: path, encoding: .utf8).trimmingCharacters(in: .whitespacesAndNewlines).utf8)) as! [String: Any]
                  return (obj["checkpoints"] as! [[String: Any]]).map {{ [$0["name"]!, $0["value"]!] }}
                }}
                let res: [String: Any] = [
                  "collide": checkReject({json.dumps(str(contract_collide))}),
                  "dup": checkReject({json.dumps(str(contract_dup))}),
                  "rep_all": try pairs(outAll),
                  "rep_occ": try pairs(outOcc),
                  "old_lit": old.get("t-1", "parse#1").reason == nil,
                  "old_lit_rep": old.get("t-1", "parse#1#2").reason == nil,
                  "old_plain": old.get("t-1", "total").reason == nil,
                ]
                FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: res))
              }}
            }}
        '''), encoding='utf-8')
        swift_probe_bin = self.root / 'lit_swift_probe'
        subprocess.run(['swiftc', '-module-cache-path', str(mod_cache), str(CHECKPOINTS / 'record.swift'), str(swift_probe_src), '-o', str(swift_probe_bin)], check=True)

        # 3. Kotlin
        sys.path.insert(0, str(CHECKPOINTS))
        try:
            import kotlin_tools
        finally:
            sys.path.remove(str(CHECKPOINTS))
        kt_ver_src = self.root / 'lit_kt_ver.kt'
        kt_ver_src.write_text(textwrap.dedent('''
            import java.io.File
            import java.nio.charset.StandardCharsets
            fun main(args: Array<String>) {
              val rec = CheckpointRecorder.shared
              rec.setContract(args[0]); rec.setInputs(args[1]); rec.setOutput(args[2])
              for (line in File(args[1]).readLines(StandardCharsets.UTF_8).filter { it.isNotBlank() }) {
                val row = parseJson(line).asObject()
                rec.begin(row["id"]!!.asString())
                val p = rec.checkpoint("parse#1", (row["x"] as JsonValue.IntVal).value.toInt() + 5)
                rec.checkpoint("total", p * 2)
                rec.confirmEntry(true)
                rec.end()
              }
              rec.finish()
            }
        '''), encoding='utf-8')
        kt_ver_jar = self.root / 'lit_kt_ver.jar'
        kotlin_tools.compile_kotlin([CHECKPOINTS / 'record.kt', kt_ver_src], kt_ver_jar)
        kt_probe_src = self.root / 'lit_kt_probe.kt'
        kt_probe_src.write_text(textwrap.dedent(f'''
            import java.io.File
            import java.nio.charset.StandardCharsets
            fun main() {{
              val rec = CheckpointRecorder.shared
              fun checkReject(p: String): String = try {{ rec.setContract(p); "OK" }} catch (e: Exception) {{ e.message ?: e.toString() }}
              val outAll = {json.dumps(str(self.root / 'kt_rep_all.jsonl'))}
              val outOcc = {json.dumps(str(self.root / 'kt_rep_occ.jsonl'))}
              rec.setContract({json.dumps(str(contract_rep))})
              rec.setOutput(outAll); rec.setPerturb("parse#1"); rec.begin("t-1"); rec.checkpoint("parse#1", 10); rec.checkpoint("parse#1", 20); rec.end(); rec.finish()
              rec.setOutput(outOcc); rec.setPerturb("parse#1#2"); rec.begin("t-1"); rec.checkpoint("parse#1", 10); rec.checkpoint("parse#1", 20); rec.end(); rec.finish()
              val old = loadOldCapture({json.dumps(str(old_cap))}, {json.dumps(str(contract_ign))})
              fun pairs(path: String): JsonValue {{
                val obj = parseJson(File(path).readText(StandardCharsets.UTF_8).trim()) as JsonValue.Obj
                val arr = (obj.entries["checkpoints"] as JsonValue.Arr).items.map {{ cp ->
                  val o = (cp as JsonValue.Obj).entries
                  JsonValue.Arr(listOf(o["name"]!!, o["value"]!!))
                }}
                return JsonValue.Arr(arr)
              }}
              val res = JsonValue.Obj(mapOf(
                "collide" to JsonValue.Str(checkReject({json.dumps(str(contract_collide))})),
                "dup" to JsonValue.Str(checkReject({json.dumps(str(contract_dup))})),
                "rep_all" to pairs(outAll),
                "rep_occ" to pairs(outOcc),
                "old_lit" to JsonValue.Bool(old.get("t-1", "parse#1").ok),
                "old_lit_rep" to JsonValue.Bool(old.get("t-1", "parse#1#2").ok),
                "old_plain" to JsonValue.Bool(old.get("t-1", "total").ok),
              ))
              println(canonicalJson(res))
            }}
        '''), encoding='utf-8')
        kt_probe_jar = self.root / 'lit_kt_probe.jar'
        kotlin_tools.compile_kotlin([CHECKPOINTS / 'record.kt', kt_probe_src], kt_probe_jar)

        for label, ver_cmd, probe_cmd in [
            ('record.ts', f'{pinned_node()} {ts_ver} {{contract}} {{inputs}} {{out}}', [pinned_node(), str(ts_probe)]),
            ('record.swift', f'{swift_ver_bin} {{contract}} {{inputs}} {{out}}', [str(swift_probe_bin)]),
            ('record.kt', f'{kotlin_tools.java_bin()} -jar {kt_ver_jar} {{contract}} {{inputs}} {{out}}', [str(kotlin_tools.java_bin()), '-jar', str(kt_probe_jar)]),
        ]:
            with self.subTest(recorder=label):
                ver = self.run_tool('verify.py', str(contract_lit), str(inputs), '--cmd', ver_cmd, '--json')
                self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
                statuses = {c['name']: (c['status'], c['perturbation']) for c in json.loads(ver.stdout)['checkpoints']}
                self.assertEqual(statuses, {'parse#1': ('OK', 'live'), 'total': ('OK', 'live')})

                pr = subprocess.run(probe_cmd, capture_output=True, text=True)
                self.assertEqual(pr.returncode, 0, pr.stderr)
                out = json.loads(pr.stdout)
                self.assertIn('looks like call 1 of stage', out['collide'])
                self.assertIn('duplicate checkpoint name', out['dup'])
                self.assertEqual(out['rep_all'], [['parse#1#1', 11], ['parse#1#2', 21]])
                self.assertEqual(out['rep_occ'], [['parse#1#1', 10], ['parse#1#2', 21]])
                self.assertEqual((out['old_lit'], out['old_lit_rep'], out['old_plain']), (False, False, True))

    def test_recorders_depth_and_nested_flag(self) -> None:
        """record.ts, record.swift and record.kt write depth on every event and record-level nested: true
        (including nesting after an error stops recording), and their flat captures feed capture_py.py --isolated-from."""
        ts_src = self.root / 'depth_ts.ts'
        ts_out = self.root / 'depth_ts.jsonl'
        ts_src.write_text(textwrap.dedent(f'''
            import {{ begin, checkpoint, end, setOutput, stage }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            class Boom extends Error {{}}
            setOutput({json.dumps(str(ts_out))});
            begin("flat"); stage("parse", () => 11); stage("total", () => 22); end();
            begin("nest"); stage("outer", () => {{ stage("inner", () => 5); checkpoint("leaf", 6); return 7; }}); end();
            begin("err_nest"); try {{ stage("outer", () => stage("inner", () => {{ throw new Boom("x"); }})); }} catch {{}} end();
            begin("err_then_nest"); try {{ stage("first", () => {{ throw new Boom("x"); }}); }} catch {{}} stage("outer", () => stage("inner", () => 1)); end();
            begin("view_err"); try {{ stage("v", () => 1, {{ view: () => {{ throw new Boom("v"); }} }}); }} catch {{}} end();
            begin("after"); stage("parse", () => 3); end();
        '''), encoding='utf-8')

        swift_dir = self._swift_test_cache_dir()
        mod_cache = swift_dir / 'module-cache'
        mod_cache.mkdir(parents=True, exist_ok=True)
        sw_out = self.root / 'depth_sw.jsonl'
        sw_src = self.root / 'depth_sw.swift'
        sw_src.write_text(textwrap.dedent(f'''
            import Foundation
            struct Boom: Error {{ let message: String }}
            @main struct DepthSwift {{
              static func main() throws {{
                let rec = CheckpointRecorder.shared
                try rec.setOutput({json.dumps(str(sw_out))})
                rec.begin("flat"); rec.stage("parse") {{ 11 }}; rec.stage("total") {{ 22 }}; _ = try rec.end()
                rec.begin("nest"); rec.stage("outer") {{ rec.stage("inner") {{ 5 }}; rec.checkpoint("leaf", 6); return 7 }}; _ = try rec.end()
                rec.begin("err_nest"); do {{ _ = try rec.stage("outer") {{ () throws -> Int in try rec.stage("inner") {{ () throws -> Int in throw Boom(message: "x") }} }} }} catch {{}}; _ = try rec.end()
                rec.begin("err_then_nest"); do {{ _ = try rec.stage("first") {{ () throws -> Int in throw Boom(message: "x") }} }} catch {{}}; rec.stage("outer") {{ rec.stage("inner") {{ 1 }} }}; _ = try rec.end()
                rec.begin("after"); rec.stage("parse") {{ 3 }}; _ = try rec.end()
              }}
            }}
        '''), encoding='utf-8')
        sw_bin = self.root / 'depth_sw'
        subprocess.run(['swiftc', '-module-cache-path', str(mod_cache), str(CHECKPOINTS / 'record.swift'), str(sw_src), '-o', str(sw_bin)], check=True)

        sys.path.insert(0, str(CHECKPOINTS))
        try:
            import kotlin_tools
        finally:
            sys.path.remove(str(CHECKPOINTS))
        kt_out = self.root / 'depth_kt.jsonl'
        kt_src = self.root / 'depth_kt.kt'
        kt_src.write_text(textwrap.dedent(f'''
            class Boom(msg: String) : Exception(msg)
            fun main() {{
              val rec = CheckpointRecorder.shared
              rec.setOutput({json.dumps(str(kt_out))})
              rec.begin("flat"); rec.stage("parse") {{ 11 }}; rec.stage("total") {{ 22 }}; rec.end()
              rec.begin("nest"); rec.stage("outer") {{ rec.stage("inner") {{ 5 }}; rec.checkpoint("leaf", 6); 7 }}; rec.end()
              rec.begin("err_nest"); try {{ rec.stage("outer") {{ rec.stage<Int>("inner") {{ throw Boom("x") }} }} }} catch (_: Boom) {{}}; rec.end()
              rec.begin("err_then_nest"); try {{ rec.stage<Int>("first") {{ throw Boom("x") }} }} catch (_: Boom) {{}}; rec.stage("outer") {{ rec.stage("inner") {{ 1 }} }}; rec.end()
              rec.begin("after"); rec.stage("parse") {{ 3 }}; rec.end()
            }}
        '''), encoding='utf-8')
        kt_jar = self.root / 'depth_kt.jar'
        kotlin_tools.compile_kotlin([CHECKPOINTS / 'record.kt', kt_src], kt_jar)

        expected = {
            'flat': (False, [['parse', 0, None], ['total', 0, None]]),
            'nest': (True, [['inner', 1, None], ['leaf', 1, None], ['outer', 0, None]]),
            'err_nest': (True, [['inner', 1, 'Boom: x']]),
            'err_then_nest': (True, [['first', 0, 'Boom: x']]),
            'after': (False, [['parse', 0, None]]),
        }
        pkg = self.write_pkg('iso_feed_pkg', {
            'pipe/__init__.py': 'def parse(x):\n    return x + 10\ndef total(y):\n    return y * 3\ndef run(x):\n    return total(parse(x))\n',
        })
        iso_contract = self.root / 'iso_feed_contract.json'
        iso_contract.write_text(json.dumps({
            'entry': 'pipe.run', 'input': 'x',
            'checkpoints': [
                {'name': 'parse', 'target': 'pipe.parse', 'why': 'Parse'},
                {'name': 'total', 'target': 'pipe.total', 'why': 'Total'},
            ],
        }), encoding='utf-8')
        iso_inputs = self.write_jsonl('iso_feed_in.jsonl', [{'id': 'flat', 'x': 2}])

        for label, cmd, out_file in [
            ('record.ts', [pinned_node(), str(ts_src)], ts_out),
            ('record.swift', [str(sw_bin)], sw_out),
            ('record.kt', [str(kotlin_tools.java_bin()), '-jar', str(kt_jar)], kt_out),
        ]:
            with self.subTest(recorder=label):
                proc = subprocess.run(cmd, capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                recs = {r['id']: r for r in (json.loads(l) for l in out_file.read_text(encoding='utf-8').splitlines() if l)}
                for rid, (exp_nested, exp_evs) in expected.items():
                    r = recs[rid]
                    self.assertEqual(r.get('nested', False), exp_nested, f'{label} {rid}: {r}')
                    if not exp_nested:
                        self.assertNotIn('nested', r)
                    self.assertEqual([[c['name'], c['depth'], c['error']] for c in r['checkpoints']], exp_evs)
                if label == 'record.ts':
                    self.assertEqual([[c['name'], c['depth'], c['error']] for c in recs['view_err']['checkpoints']],
                                     [['v', 0, 'Boom: v']])
                # Feed the flat record from this recorder into capture_py.py --isolated-from!
                flat_old = self.root / f'flat_old_{label}.jsonl'
                flat_old.write_text(json.dumps(recs['flat'], sort_keys=True, separators=(',', ':')) + '\n', encoding='utf-8')
                iso_out = self.root / f'iso_new_{label}.jsonl'
                iso = self.run_tool('capture_py.py', str(iso_contract), str(iso_inputs), '--path', str(pkg),
                                    '--unverified', '--no-coverage', '--isolated-from', str(flat_old), '-o', str(iso_out))
                self.assertEqual(iso.returncode, 0, iso.stderr)
                iso_rec = json.loads(iso_out.read_text(encoding='utf-8').strip())
                self.assertEqual(
                    [(c['name'], c['value'], c['isolated'], c.get('isolated_reason')) for c in iso_rec['checkpoints']],
                    [
                        ('parse', 12, False, 'no earlier checkpoint'),
                        ('total', 36, False, "old capture has no input_sha, so it cannot show this stage's input was the previous stage's output"),
                    ],
                )
                # And capture_py.py --isolated-from refuses the nested record from this recorder!
                nest_old = self.root / f'nest_old_{label}.jsonl'
                nest_old.write_text(json.dumps(recs['err_then_nest'], sort_keys=True, separators=(',', ':')) + '\n', encoding='utf-8')
                ref = self.run_tool('capture_py.py', str(iso_contract), str(iso_inputs), '--path', str(pkg),
                                    '--unverified', '--no-coverage', '--isolated-from', str(nest_old), '-o', str(self.root / f'ref_{label}.jsonl'))
                self.assertEqual(ref.returncode, 2)
                self.assertIn('"nested": true', ref.stderr)

    def test_record_ts_matches_python_error_names_and_contract_max_depth(self) -> None:
        # A JS subclass keeps name "Error" unless set, so errorText uses the class name like Python's type name.
        # setContract reads serialize.max_depth, so both sides cut nesting off at the same depth.
        contract = self.root / 'depth_contract.json'
        contract.write_text(json.dumps({
            'entry': 'm.run', 'input': 'x', 'serialize': {'max_depth': 2},
            'checkpoints': [{'name': 'deep', 'target': 'm.deep', 'why': 'Builds nesting'}],
        }), encoding='utf-8')
        driver = self.root / 'err_depth.ts'
        driver.write_text(textwrap.dedent(f'''
            import {{ errorText, serialize, setContract }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};

            class ValueError extends Error {{}}
            class Named extends Error {{ constructor(m: string) {{ super(m); this.name = "KeyError"; }} }}
            setContract({json.dumps(str(contract))});
            console.log(JSON.stringify({{
              sub: errorText(new ValueError(" bad value ")),
              named: errorText(new Named("k")),
              plain: errorText(new Error("x")),
              deep: serialize({{ a: {{ b: {{ c: 1 }} }} }}),
              arr: serialize({{ a: {{ b: [1] }} }}),
              set: serialize({{ a: {{ b: new Set([1]) }} }}),
              map: serialize({{ a: {{ b: new Map([["k", 1]]) }} }}),
            }}));
        '''), encoding='utf-8')
        proc = subprocess.run([pinned_node(), str(driver)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out['sub'], 'ValueError: bad value')
        self.assertEqual(out['named'], 'KeyError: k')
        self.assertEqual(out['plain'], 'Error: x')
        sys.path.insert(0, str(CHECKPOINTS))
        import common as cp_common
        self.assertEqual(out['deep'], {'a': {'b': '<max_depth:dict>'}})
        self.assertEqual(out['deep'], cp_common.serialize({'a': {'b': {'c': 1}}}, max_depth=2))
        self.assertEqual(out['arr'], {'a': {'b': '<max_depth:list>'}})
        self.assertEqual(out['arr'], cp_common.serialize({'a': {'b': [1]}}, max_depth=2))
        self.assertEqual(out['set'], {'a': {'b': '<max_depth:set>'}})
        self.assertEqual(out['set'], cp_common.serialize({'a': {'b': {1}}}, max_depth=2))
        self.assertEqual(out['map'], {'a': {'b': '<max_depth:dict>'}})

    def _build_mask_sweep(self, folder: Path, rows: list[dict], old_dir: Path, new_dir: Path,
                          isolated_from: Path | None = None, checkpoints: list[dict] | None = None,
                          contract_extra: dict | None = None) -> None:
        folder.mkdir(parents=True)
        inp = self.write_jsonl(str(folder / 'inputs.jsonl'), rows)
        contract = folder / 'checkpoints.json'
        contract.write_text(json.dumps({
            'entry': 'mk.run', 'input': 'x',
            'checkpoints': checkpoints or [
                {'name': 's1', 'target': 'mk.s1', 'why': 'Adds one', 'ignore': ['dbg']},
                {'name': 's2', 'target': 'mk.s2', 'why': 'Doubles'},
            ],
            **(contract_extra or {}),
        }), encoding='utf-8')
        self.assertEqual(self.run_tool('verify.py', str(contract), str(inp), '--path', str(old_dir)).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inp), '--path', str(old_dir), '-o', str(folder / 'old.jsonl')).returncode, 0)
        new_args = ['capture_py.py', str(contract), str(inp), '--path', str(new_dir), '-o', str(folder / 'new.jsonl')]
        join_args = ['join.py', str(folder / 'old.jsonl'), str(folder / 'new.jsonl'), '--contract', str(contract),
                     '--inputs', str(inp), '-o', str(folder / 'sweep.jsonl')]
        if isolated_from is not None:
            new_args += ['--isolated-from', str(isolated_from)]
            join_args.append('--split-stages')
        self.assertEqual(self.run_tool(*new_args).returncode, 0)
        self.assertEqual(self.run_tool(*join_args).returncode, 0)
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{folder}/sweep.jsonl.meta.json',
                             str(folder / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (folder / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
        data = json.loads(fp.stdout)
        counts = {g['key']: g['count'] for g in data['groups']}
        (folder / 'groups.json').write_text(json.dumps({
            'groups': [{'name': f'g{i}', 'keys': [g['key']], 'brief': 'Bug'} for i, g in enumerate(data['groups'])],
            'warnings': [{'warning_type': w['type'], 'keys': sorted(w['keys']) if 'keys' in w else [w['key']],
                          'decision': 'accept', 'reason': 'Checked',
                          'checked_inputs': sum(counts.get(k, 0) for k in (w['keys'] if 'keys' in w else [w['key']])),
                          'unexplained_ids': []}
                         for w in data['warnings'] if w['type'] in {'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'}],
        }), encoding='utf-8')

    def test_handback_requires_a_same_input_comparison_for_unisolated_stages(self) -> None:
        # s1 is recorded through an ignore, so isolated/ cannot feed s2 and s2 runs unisolated. The new s1 is
        # wrong for every x > 0, so in run/ s2 never sees the same input on both sides and its own bug (* 3)
        # stays hidden. The hand-back fails, naming s2, until a directed probe (x = 0, where s1 agrees) compares it.
        old_src = '''
            def s1(x):
                return {"v": x + 1, "dbg": "k"}
            def s2(d):
                return {"out": d["v"] * 2}
            def run(x):
                return s2(s1(x))
        '''
        new_src = old_src.replace('x + 1', '(x + 2 if x > 0 else x + 1)').replace('* 2', '* 3')
        old_dir = self.write_pkg('mask_old', {'mk/__init__.py': old_src})
        new_dir = self.write_pkg('mask_new', {'mk/__init__.py': new_src})

        def build(folder: Path, rows: list[dict], isolated_from: Path | None = None) -> None:
            self._build_mask_sweep(folder, rows, old_dir, new_dir, isolated_from)

        main_rows = [{'id': f'm{i}', 'x': i} for i in range(1, 5)]
        work = self.root / 'mask_work'
        build(work / 'run', main_rows)
        build(work / 'isolated', main_rows, isolated_from=work / 'run' / 'old.jsonl')
        build(work / 'directed', [{'id': 'd_big', 'x': 7}])  # s1 differs here too: still no same-input s2

        res = self.run_tool('audit.py', '--handback', str(work), '--json')
        self.assertEqual(res.returncode, 1, res.stdout)
        chk = next(c for c in json.loads(res.stdout)['checks'] if c['name'] == 'not_isolated')
        self.assertEqual(chk['status'], 'FAIL')
        self.assertIn('s2', chk['detail'])
        self.assertNotIn('s1', chk['detail'])

        # A directed probe where s1 agrees (x = 0) compares s2 on the same input, exposing its bug.
        shutil.rmtree(work / 'directed')
        build(work / 'directed', [{'id': 'd_zero', 'x': 0}, {'id': 'd_big', 'x': 7}])
        d_fp = json.loads((work / 'directed' / 'fingerprint.json').read_text(encoding='utf-8'))
        self.assertTrue(any(g['key'].startswith('s2') for g in d_fp['groups']), d_fp['groups'])
        ok = self.run_tool('audit.py', '--handback', str(work), '--json')
        self.assertEqual(ok.returncode, 0, ok.stdout)
        notes = [(c['status'], c['detail']) for c in json.loads(ok.stdout)['checks'] if c['name'] == 'not_isolated']
        self.assertEqual(notes, [('NOTE', 's1 (no earlier checkpoint); s2 (previous checkpoint is recorded through a view or ignore, not its real value)')])


    NEST_MK_OLD = textwrap.dedent("""
        def parse(x):
            return x + 1
        def inner(y):
            return y * 2
        def outer(y):
            return inner(y) + 5
        def run(x):
            return outer(parse(x))
    """)
    NEST_MK_CPS = [{'name': n, 'target': f'mk.{n}', 'why': f'Computes {n}'} for n in ('parse', 'inner', 'outer')]

    def _nested_work(self, tag: str, new_src: str, *, extra: dict | None, directed_rows: list[dict],
                     old_src: str | None = None, cps: list[dict] | None = None,
                     directed_cps: list[dict] | None = None, run_rows: list[dict] | None = None) -> Path:
        old_dir = self.write_pkg(f'{tag}_old', {'mk/__init__.py': old_src or self.NEST_MK_OLD})
        new_dir = self.write_pkg(f'{tag}_new', {'mk/__init__.py': new_src})
        work = self.root / tag
        self._build_mask_sweep(work / 'run', run_rows or [{'id': f'm{i}', 'x': i} for i in range(1, 5)], old_dir, new_dir,
                               checkpoints=cps or self.NEST_MK_CPS, contract_extra=extra)
        self._build_mask_sweep(work / 'directed', directed_rows, old_dir, new_dir,
                               checkpoints=directed_cps or cps or self.NEST_MK_CPS, contract_extra=extra)
        return work

    def _handback(self, work: Path) -> tuple[int, dict, str]:
        res = self.run_tool('audit.py', '--handback', str(work), '--json')
        text = self.run_tool('audit.py', '--handback', str(work))
        return res.returncode, json.loads(res.stdout), text.stdout

    def test_handback_asks_for_isolation_none_when_run_nests(self) -> None:
        # outer calls inner, so run/ records inner at depth 1: an isolated sweep cannot feed these stages.
        work = self._nested_work('hb_nest_nofield', self.NEST_MK_OLD.replace('+ 5', '+ 7'), extra=None,
                                 directed_rows=[{'id': 'd0', 'x': 0}])
        code, data, _ = self._handback(work)
        self.assertEqual(code, 1)
        chk = {c['name']: c for c in data['checks']}
        self.assertEqual(chk['isolation']['status'], 'FAIL')
        self.assertIn('add "isolation": "none" to checkpoints.json', chk['isolation']['detail'])
        self.assertIn('inner', chk['isolation']['detail'])

    def test_handback_with_isolation_none(self) -> None:
        none = {'isolation': 'none'}
        work = self._nested_work('hb_none', self.NEST_MK_OLD.replace('+ 5', '+ 7'), extra=none,
                                 directed_rows=[{'id': 'd0', 'x': 0}])
        code, data, text = self._handback(work)
        self.assertEqual(code, 0, json.dumps(data['checks'], indent=1))
        self.assertIn('isolated_na_tool', data)  # present, and explicitly null for a nested grant
        self.assertIsNone(data['isolated_na_tool'])
        self.assertEqual({k: data[k] for k in ('isolated', 'isolated_na_reason', 'isolated_na_tool')},
                         {'isolated': 'NA', 'isolated_na_reason': 'nested', 'isolated_na_tool': None})
        self.assertEqual([(c['name'], c['status']) for c in data['checks']],
                         [('run', 'PASS'), ('isolated', 'NA'), ('directed', 'PASS')])
        self.assertIn('NA isolated: ', text)
        self.assertEqual(text.strip().splitlines()[-1], 'AUDIT PASS')

        # An isolated/ folder contradicts the field.
        (work / 'isolated').mkdir()
        code, data, _ = self._handback(work)
        self.assertEqual(code, 1)
        iso = next(c for c in data['checks'] if c['name'] == 'isolated')
        self.assertEqual(iso['status'], 'FAIL')
        self.assertIn('remove isolated/', iso['detail'])

        # Every stage must be compared in directed/: the new parse fails on 0, so inner and outer never run there.
        broken = self.NEST_MK_OLD.replace('return x + 1', 'if x == 0:\n        raise ValueError("zero")\n    return x + 1')
        work = self._nested_work('hb_none_missing', broken, extra=none, directed_rows=[{'id': 'd0', 'x': 0}])
        code, data, _ = self._handback(work)
        self.assertEqual(code, 1)
        dchk = next(c for c in data['checks'] if c['name'] == 'directed')
        self.assertEqual(dchk['status'], 'FAIL')
        self.assertIn('inner, outer', dchk['detail'])
        self.assertNotIn('parse', dchk['detail'].split(':', 1)[1])

        # A flat contract does not need the field: it keeps the isolated sweep.
        flat_old = 'def parse(x):\n    return x + 1\ndef total(y):\n    return y * 2\ndef run(x):\n    return total(parse(x))\n'
        flat_cps = [{'name': n, 'target': f'mk.{n}', 'why': f'Computes {n}'} for n in ('parse', 'total')]
        work = self._nested_work('hb_none_flat', flat_old.replace('y * 2', 'y * 3'), extra=none,
                                 directed_rows=[{'id': 'd0', 'x': 0}], old_src=flat_old, cps=flat_cps)
        code, data, _ = self._handback(work)
        self.assertEqual(code, 1)
        ichk = next(c for c in data['checks'] if c['name'] == 'isolation')
        self.assertEqual(ichk['status'], 'FAIL')
        self.assertIn('no stage in run/ ran inside another', ichk['detail'])
        # Planted case (Sol): the field on a flat contract is not a valid grant: no "isolated": "NA" in --json for
        # the gate to accept, and no NA line or check in the text either.
        self.assertNotIn('isolated', data)
        self.assertNotIn('isolated_na_reason', data)
        self.assertNotIn('NA', [c['status'] for c in data['checks']])
        flat_text = self.run_tool('audit.py', '--handback', str(work)).stdout
        self.assertNotIn('NA isolated', flat_text)
        self.assertEqual(flat_text.strip().splitlines()[-1], 'AUDIT FAIL')
        self.assertIn('Remove "isolation" from checkpoints.json in run/ and directed/', ichk['detail'])
        self.assertNotIn('feeding', ichk['detail'])

    def test_handback_isolation_none_credits_directed_stages_only_up_to_the_first_difference(self) -> None:
        # Every stage differs on the directed input, so fingerprinting shows only parse: inner and outer may hide
        # their own bugs behind it. Each directed input credits stages up to and including the first that differs.
        new = self.NEST_MK_OLD.replace('x + 1', 'x + 2').replace('y * 2', 'y * 3').replace('+ 5', '+ 7')
        work = self._nested_work('hb_prefix', new, extra={'isolation': 'none'}, directed_rows=[{'id': 'd0', 'x': 0}])
        code, data, _ = self._handback(work)
        self.assertEqual(code, 1)
        dchk = next(c for c in data['checks'] if c['name'] == 'directed')
        self.assertEqual(dchk['status'], 'FAIL')
        self.assertIn('inner, outer', dchk['detail'])
        self.assertIn('up to and including the first stage fingerprint.py counts as failing', dchk['detail'])
        self.assertIn("old capture's return order", dchk['detail'])

    def test_handback_isolation_none_needs_the_same_contract_in_directed(self) -> None:
        # directed/ keeps the stage name "inner" but points it at another function, so its comparisons say nothing
        # about run/'s inner.
        src = self.NEST_MK_OLD.replace('def run(x):\n    return outer(parse(x))',
                                       'def substitute(y):\n    return y * 2\ndef run(x):\n    return outer(parse(x)) + substitute(x)')
        other = [{**c, 'target': 'mk.substitute'} if c['name'] == 'inner' else c for c in self.NEST_MK_CPS]
        work = self._nested_work('hb_contract', src.replace('+ 5', '+ 7'), old_src=src, extra={'isolation': 'none'},
                                 directed_rows=[{'id': 'd0', 'x': 0}], directed_cps=other)
        code, data, _ = self._handback(work)
        self.assertEqual(code, 1)
        dchk = next(c for c in data['checks'] if c['name'] == 'directed')
        self.assertEqual(dchk['status'], 'FAIL')
        self.assertIn('directed/checkpoints.json is not the same contract as run/checkpoints.json', dchk['detail'])

    def test_handback_sees_nesting_hidden_behind_a_caught_error(self) -> None:
        # For x = 0 the old and new code nest only after parse's error stopped recording; the record says
        # "nested": true, so the hand-back asks for "isolation": "none" although every recorded depth is 0.
        work = self._nested_work('hb_nerr', self.NESTED_AFTER_ERROR, old_src=self.NESTED_AFTER_ERROR, extra=None,
                                 directed_rows=[{'id': 'd5', 'x': 5}], run_rows=[{'id': f'm{i}', 'x': i} for i in range(4)])
        code, data, _ = self._handback(work)
        self.assertEqual(code, 1)
        chk = next((c for c in data['checks'] if c['name'] == 'isolation'), None)
        self.assertIsNotNone(chk, data['checks'])
        self.assertEqual(chk['status'], 'FAIL')
        self.assertIn("input 'm0'", chk['detail'])
        self.assertIn('add "isolation": "none" to checkpoints.json', chk['detail'])

    def test_compare_versions_contract_passes_the_handback_without_isolated(self) -> None:
        # fingerprint.summarize calls every other stage, so the contract sets "isolation": "none". With identical
        # code, run/ and directed/ built as SKILL.md says pass the full hand-back, and isolated is NA.
        contract_src = FINGERPRINT.parent / 'compare_versions' / 'checkpoints.json'
        self.assertEqual(json.loads(contract_src.read_text(encoding='utf-8')).get('isolation'), 'none')
        spec = importlib.util.spec_from_file_location('cv_run_hb', FINGERPRINT.parent / 'compare_versions' / 'run.py')
        cv_run = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cv_run)
        pkg = self.root / 'cvhb_pkg'
        pkg.mkdir()
        shutil.copy2(FINGERPRINT, pkg / 'fingerprint.py')
        (pkg / 'fp_entry.py').write_text(
            'import fingerprint\n\n'
            'def run_batch(batch):\n'
            '    return fingerprint.summarize(batch["records"], history=batch.get("history"))\n', encoding='utf-8')
        work = self.root / 'cvhb'
        for sub, seed, n in (('run', 10, 2), ('directed', 40, 1)):
            folder = work / sub
            folder.mkdir(parents=True)
            shutil.copy2(contract_src, folder / 'checkpoints.json')
            self.write_jsonl(str(folder / 'inputs.jsonl'), cv_run._make_batches(FINGERPRINT, n_batches=n, batch_size=10, seed=seed))
            c, i = str(folder / 'checkpoints.json'), str(folder / 'inputs.jsonl')
            for args in (['verify.py', c, i, '--path', str(pkg)],
                         ['capture_py.py', c, i, '--path', str(pkg), '-o', str(folder / 'old.jsonl')],
                         ['capture_py.py', c, i, '--path', str(pkg), '-o', str(folder / 'new.jsonl')],
                         ['join.py', str(folder / 'old.jsonl'), str(folder / 'new.jsonl'), '--contract', c,
                          '--inputs', i, '-o', str(folder / 'sweep.jsonl')]):
                proc = self.run_tool(*args)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{folder}/sweep.jsonl.meta.json',
                                 str(folder / 'sweep.jsonl')], capture_output=True, text=True, check=True)
            (folder / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
            self.assertEqual(json.loads(fp.stdout)['groups'], [])
            (folder / 'groups.json').write_text(json.dumps({'groups': [], 'warnings': []}), encoding='utf-8')
        code, data, text = self._handback(work)
        self.assertEqual(code, 0, text)
        self.assertIn('isolated_na_tool', data)  # present, and explicitly null for a nested grant
        self.assertIsNone(data['isolated_na_tool'])
        self.assertEqual({k: data[k] for k in ('isolated', 'isolated_na_reason', 'isolated_na_tool')},
                         {'isolated': 'NA', 'isolated_na_reason': 'nested', 'isolated_na_tool': None})
        self.assertEqual([(c['name'], c['status']) for c in data['checks']],
                         [('run', 'PASS'), ('isolated', 'NA'), ('directed', 'PASS')])

    def test_handback_isolation_none_compares_values_the_way_fingerprint_does(self) -> None:
        # The new parse returns 1.0 where the old one returns 1. fingerprint.py counts that as equal (no group), so
        # the directed input must count inner and outer as compared too.
        new = self.NEST_MK_OLD.replace('return x + 1', 'return float(x + 1)')
        work = self._nested_work('hb_float', new, extra={'isolation': 'none'}, directed_rows=[{'id': 'd0', 'x': 0}])
        self.assertEqual(json.loads((work / 'directed' / 'fingerprint.json').read_text(encoding='utf-8'))['groups'], [])
        code, data, _ = self._handback(work)
        self.assertEqual(code, 0, json.dumps(data['checks'], indent=1))

    def _rechain_isolated(self, folder: Path, contract: Path) -> None:
        """Rebuild an edited isolated/new.jsonl's sidecar hash, join, fingerprint and groups."""
        new = folder / 'new.jsonl'
        meta_p = Path(f'{new}.meta.json')
        meta = json.loads(meta_p.read_text(encoding='utf-8'))
        meta['output_sha'] = hashlib.sha256(new.read_bytes()).hexdigest()
        meta_p.write_text(json.dumps(meta), encoding='utf-8')
        self.assertEqual(self.run_tool('join.py', str(folder / 'old.jsonl'), str(new), '--contract', str(contract),
                                       '--inputs', str(folder / 'inputs.jsonl'), '--split-stages',
                                       '-o', str(folder / 'sweep.jsonl')).returncode, 0)
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{folder}/sweep.jsonl.meta.json',
                             str(folder / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (folder / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
        data = json.loads(fp.stdout)
        (folder / 'groups.json').write_text(json.dumps({
            'groups': [{'name': f'g{i}', 'keys': [g['key']], 'brief': 'Bug'} for i, g in enumerate(data['groups'])],
            'warnings': [{'warning_type': w['type'], 'keys': sorted(w['keys']) if 'keys' in w else [w['key']],
                          'decision': 'accept', 'reason': 'Checked', 'checked_inputs': 0, 'unexplained_ids': []}
                         for w in data['warnings'] if w['type'] in {'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'}],
        }), encoding='utf-8')

    def test_handback_requires_marked_stages_to_be_compared_elsewhere(self) -> None:
        # Feeding changes control flow for x >= 50, so isolated/ marks those inputs. The marked stages count as
        # unisolated: they must be compared on the same input in run/ or directed/. "isolation": "none" stays wrong,
        # since run/ is flat.
        old_dir = self.write_pkg('mark_old', {'mk/__init__.py': self.FED_FLOW_OLD})
        new_dir = self.write_pkg('mark_new', {'mk/__init__.py': self.FED_FLOW_NEW})
        cps = [{'name': n, 'target': f'mk.{n}', 'why': f'Computes {n}'} for n in ('parse', 'outer', 'inner')]
        work = self.root / 'mark_work'
        rows = [{'id': f'm{i}', 'x': x} for i, x in enumerate((10, 60, 70))]
        self._build_mask_sweep(work / 'run', rows, old_dir, new_dir, checkpoints=cps)
        self._build_mask_sweep(work / 'isolated', rows, old_dir, new_dir, isolated_from=work / 'run' / 'old.jsonl', checkpoints=cps)
        self._build_mask_sweep(work / 'directed', [{'id': 'd1', 'x': 1}], old_dir, new_dir, checkpoints=cps)
        iso_recs = [json.loads(l) for l in (work / 'isolated' / 'new.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual([c.get('isolated_reason') for c in iso_recs[1]['checkpoints']], [self.FEED] * 3)
        code, data, _ = self._handback(work)
        self.assertEqual(code, 1)
        chk = next(c for c in data['checks'] if c['name'] == 'not_isolated')
        self.assertEqual(chk['status'], 'FAIL')
        self.assertIn('inner, outer', chk['detail'])
        self.assertNotIn('isolation', [c['name'] for c in data['checks']])

        # A marker that carries a value is not a marker: the hand-back rejects it.
        iso_recs[1]['checkpoints'][1]['value'] = 1
        (work / 'isolated' / 'new.jsonl').write_text(''.join(json.dumps(r, sort_keys=True, separators=(',', ':')) + '\n'
                                                     for r in iso_recs), encoding='utf-8')
        self._rechain_isolated(work / 'isolated', work / 'isolated' / 'checkpoints.json')
        code, data, _ = self._handback(work)
        self.assertEqual(code, 1)
        mchk = next(c for c in data['checks'] if c['name'] == 'isolated')
        self.assertEqual(mchk['status'], 'FAIL')
        self.assertIn("input 'm1' stage 'outer' is marked \"feeding changed control flow\" but carries a value", mchk['detail'])

    def test_handback_does_not_credit_a_stage_only_one_side_recorded(self) -> None:
        # The old outer calls inner, which returns None; the new outer does not call it. join.py fills the missing
        # side with null, so the stage looks equal, but it never ran on the new side and must not count as compared.
        old = self.NEST_MK_OLD.replace('return y * 2', 'return None').replace('return inner(y) + 5', 'inner(y)\n    return y + 5')
        new = old.replace('inner(y)\n    return y + 5', 'return y + 5')
        work = self._nested_work('hb_onesided', new, old_src=old, extra={'isolation': 'none'},
                                 directed_rows=[{'id': 'd0', 'x': 0}])
        self.assertEqual(json.loads((work / 'directed' / 'fingerprint.json').read_text(encoding='utf-8'))['groups'], [])
        code, data, _ = self._handback(work)
        self.assertEqual(code, 1)
        dchk = next(c for c in data['checks'] if c['name'] == 'directed')
        self.assertEqual(dchk['status'], 'FAIL')
        self.assertIn('never counted: inner, outer', dchk['detail'])

    def _audit_module(self):
        sys.path.insert(0, str(CHECKPOINTS))
        spec = importlib.util.spec_from_file_location('audit_under_test', CHECKPOINTS / 'audit.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_handback_requires_every_marker_including_the_first(self) -> None:
        # The first event of an input is normally never fed, so it is not counted as unisolated. A marker is
        # different: the whole input was discarded, so every marker, the first one too, needs a comparison.
        cap = self.write_jsonl('markers_new.jsonl', [
            {'id': 'a', 'checkpoints': [{'name': n, 'isolated': False, 'isolated_reason': 'feeding changed control flow'}
                                        for n in ('parse', 'outer', 'inner')]},
            {'id': 'b', 'checkpoints': [{'name': 'parse', 'value': 1, 'error': None, 'depth': 0, 'isolated': False,
                                         'isolated_reason': 'no earlier checkpoint'}]}])
        self.assertEqual(self._audit_module()._unisolated_later_stages(cap), {'parse', 'outer', 'inner'})

    def test_handback_reports_a_truncated_sweep_as_a_failed_check(self) -> None:
        # Flat contract: the isolated sweep's unfed s2 is looked up in run/ and directed/ sweeps. A truncated
        # directed/sweep.jsonl is a failed check with a plain message, and --json stays valid.
        src = textwrap.dedent("""
            def s1(x):
                return {"v": x + 1, "dbg": "k"}
            def s2(d):
                return {"out": d["v"] * 2}
            def run(x):
                return s2(s1(x))
        """)
        old_dir = self.write_pkg('trunc_old', {'mk/__init__.py': src})
        new_dir = self.write_pkg('trunc_new', {'mk/__init__.py': src})
        work = self.root / 'trunc_work'
        rows = [{'id': f'm{i}', 'x': i} for i in range(1, 4)]
        self._build_mask_sweep(work / 'run', rows, old_dir, new_dir)
        self._build_mask_sweep(work / 'isolated', rows, old_dir, new_dir, isolated_from=work / 'run' / 'old.jsonl')
        self._build_mask_sweep(work / 'directed', [{'id': 'd0', 'x': 0}], old_dir, new_dir)
        sweep = work / 'directed' / 'sweep.jsonl'
        sweep.write_bytes(sweep.read_bytes()[:-20])
        res = self.run_tool('audit.py', '--handback', str(work), '--json')
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertNotIn('Traceback', res.stderr)
        data = json.loads(res.stdout)  # still valid JSON
        bad = [c for c in data['checks'] if c['status'] == 'FAIL']
        self.assertTrue(any('directed/sweep.jsonl' in c['detail'] and 'is not valid JSON' in c['detail'] for c in bad), bad)
        # Cut short inside a multi-byte UTF-8 character: still a failed check naming the file and line, never a traceback.
        sweep.write_bytes(sweep.read_bytes() + b'\n{"id": "d1", "note": "\xc3')
        res = self.run_tool('audit.py', '--handback', str(work), '--json')
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertNotIn('Traceback', res.stderr)
        data = json.loads(res.stdout)
        bad = [c for c in data['checks'] if c['status'] == 'FAIL']
        self.assertTrue(any('directed/sweep.jsonl line' in c['detail'] and 'is not valid JSON' in c['detail'] for c in bad), bad)

    def _cmd_old_folder(self, folder: Path, rows: list[dict], old_dir: Path, new_dir: Path, cps: list[dict], strip: str) -> None:
        """A sweep whose old side comes from a --cmd recorder that writes no depth (strip='all'), or drops it from
        the first event only (strip='first')."""
        rec = self.root / f'otherrec_{strip}.py'
        rec.write_text(textwrap.dedent(f"""
            import json, subprocess, sys, hashlib
            from pathlib import Path
            contract, inputs, out = sys.argv[1:4]
            code = subprocess.run([sys.executable, {str(CHECKPOINTS / 'capture_py.py')!r}, contract, inputs,
                                   '--path', {str(old_dir)!r}, '--unverified', '--no-coverage', '-o', out]).returncode
            if code:
                sys.exit(code)
            p = Path(out)
            recs = [json.loads(l) for l in p.read_text(encoding='utf-8').split('\\n') if l]
            for r in recs:
                for i, cp in enumerate(r['checkpoints']):
                    if {strip!r} == 'all' or i == 0:
                        cp.pop('depth', None)
            p.write_text(''.join(json.dumps(r, sort_keys=True, separators=(',', ':'), ensure_ascii=False) + '\\n'
                                 for r in recs), encoding='utf-8')
            m = Path(out + '.meta.json')
            meta = json.loads(m.read_text(encoding='utf-8'))
            meta.pop('unverified', None)
            meta['tool'] = 'other_recorder'
            meta['output_sha'] = hashlib.sha256(p.read_bytes()).hexdigest()
            m.write_text(json.dumps(meta), encoding='utf-8')
        """), encoding='utf-8')
        cmd = f'{sys.executable} {rec} {{contract}} {{inputs}} {{out}}'
        folder.mkdir(parents=True)
        inp = self.write_jsonl(str(folder / 'inputs.jsonl'), rows)
        contract = folder / 'checkpoints.json'
        contract.write_text(json.dumps({'entry': 'mk.run', 'input': 'x', 'checkpoints': cps}), encoding='utf-8')
        ver = self.run_tool('verify.py', str(contract), str(inp), '--cmd', cmd)
        self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
        old = subprocess.run(cmd.format(contract=contract, inputs=inp, out=folder / 'old.jsonl'), shell=True,
                             capture_output=True, text=True)
        self.assertEqual(old.returncode, 0, old.stderr)
        for args in (['capture_py.py', str(contract), str(inp), '--path', str(new_dir), '-o', str(folder / 'new.jsonl')],
                     ['join.py', str(folder / 'old.jsonl'), str(folder / 'new.jsonl'), '--contract', str(contract),
                      '--inputs', str(inp), '-o', str(folder / 'sweep.jsonl')]):
            proc = self.run_tool(*args)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{folder}/sweep.jsonl.meta.json',
                             str(folder / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (folder / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
        data = json.loads(fp.stdout)
        (folder / 'groups.json').write_text(json.dumps({
            'groups': [{'name': f'g{i}', 'keys': [g['key']], 'brief': 'Bug'} for i, g in enumerate(data['groups'])],
            'warnings': []}), encoding='utf-8')

    def test_handback_refuses_a_depth_less_old_side_from_a_custom_recorder(self) -> None:
        # Only record.ts, record.swift and record.kt may leave depth out. This --cmd recorder wraps capture_py.py
        # and strips depth from a flat contract: if that earned "isolated: NA" it would skip the isolated sweep, so
        # the hand-back fails and says the recorder must write depth.
        flat = 'def parse(x):\n    return x + 1\ndef total(y):\n    return y * 2\ndef run(x):\n    return total(parse(x))\n'
        old_dir = self.write_pkg('nodepth_old', {'mk/__init__.py': flat})
        new_dir = self.write_pkg('nodepth_new', {'mk/__init__.py': flat})
        cps = [{'name': n, 'target': f'mk.{n}', 'why': f'Computes {n}'} for n in ('parse', 'total')]
        work = self.root / 'nodepth'
        self._cmd_old_folder(work / 'run', [{'id': f'm{i}', 'x': i} for i in range(1, 4)], old_dir, new_dir, cps, 'all')
        self._cmd_old_folder(work / 'directed', [{'id': 'd0', 'x': 0}], old_dir, new_dir, cps, 'all')
        code, data, text = self._handback(work)
        self.assertEqual(code, 1)
        self.assertNotEqual(data.get('isolated'), 'NA')
        chk = next(c for c in data['checks'] if c['name'] == 'isolation')
        self.assertEqual(chk['status'], 'FAIL')
        self.assertIn("recorded by 'other_recorder'", chk['detail'])
        self.assertIn('every recorder must write depth (0 on a flat contract)', chk['detail'])
        self.assertIn('Recopy the current recorder', chk['detail'])
        self.assertNotIn('NA isolated', text)
        # depth on some events and not others is malformed, never flat.
        mixed = self.root / 'nodepth_mixed'
        self._cmd_old_folder(mixed / 'run', [{'id': f'm{i}', 'x': i} for i in range(1, 4)], old_dir, new_dir, cps, 'first')
        self._cmd_old_folder(mixed / 'directed', [{'id': 'd0', 'x': 0}], old_dir, new_dir, cps, 'first')
        code, data, _ = self._handback(mixed)
        self.assertEqual(code, 1)
        chk = next(c for c in data['checks'] if c['name'] == 'isolation')
        self.assertEqual(chk['status'], 'FAIL')
        self.assertIn('some events in run/old.jsonl have "depth" and some do not', chk['detail'])

    def _record_ts_old_work(self, tag: str, extra: dict | None = None, *, with_isolated: bool = False) -> Path:
        """run/, directed/ (and optionally isolated/) for a flat contract whose old side is a TypeScript harness
        using the real record.ts (tool "record.ts", writing depth: 0), run through verify.py --cmd; the new side is capture_py.py."""
        node = pinned_node()
        harness = self.root / f'{tag}_harness.ts'
        harness.write_text(textwrap.dedent(f"""
            import * as fs from "node:fs";
            import {{ begin, checkpoint, confirmEntry, end, finish, setContract, setInputs, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            const [, , cPath, iPath, oPath] = process.argv;
            setContract(cPath!);
            setInputs(iPath!);
            setOutput(oPath!);
            for (const line of fs.readFileSync(iPath!, "utf8").split("\\n").filter(Boolean)) {{
              const row = JSON.parse(line);
              begin(row.id);
              const p = checkpoint("parse", row.x + 1);
              checkpoint("total", p * 2);
              confirmEntry(true);
              end();
            }}
            finish();
        """), encoding='utf-8')
        cmd = f'{node} {harness} {{contract}} {{inputs}} {{out}}'
        flat = 'def parse(x):\n    return x + 1\ndef total(y):\n    return y * 2\ndef run(x):\n    return total(parse(x))\n'
        new_dir = self.write_pkg(f'{tag}_new', {'mk/__init__.py': flat})
        cps = [{'name': n, 'target': f'mk.{n}', 'why': f'Computes {n}'} for n in ('parse', 'total')]
        work = self.root / tag
        for sub, rows in (('run', [{'id': f'm{i}', 'x': i} for i in range(1, 4)]), ('directed', [{'id': 'd0', 'x': 0}])):
            folder = work / sub
            folder.mkdir(parents=True)
            inp = self.write_jsonl(str((folder / 'inputs.jsonl').relative_to(self.root)), rows)
            contract = folder / 'checkpoints.json'
            contract.write_text(json.dumps({'entry': 'mk.run', 'input': 'x', 'checkpoints': cps, **(extra or {})}), encoding='utf-8')
            ver = self.run_tool('verify.py', str(contract), str(inp), '--cmd', cmd)
            self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
            old = subprocess.run([node, str(harness), str(contract), str(inp), str(folder / 'old.jsonl')], capture_output=True, text=True)
            self.assertEqual(old.returncode, 0, old.stderr)
            self.assertEqual(json.loads(Path(f'{folder}/old.jsonl.meta.json').read_text(encoding='utf-8'))['tool'], 'record.ts')
            for args in (['capture_py.py', str(contract), str(inp), '--path', str(new_dir), '-o', str(folder / 'new.jsonl')],
                         ['join.py', str(folder / 'old.jsonl'), str(folder / 'new.jsonl'), '--contract', str(contract),
                          '--inputs', str(inp), '-o', str(folder / 'sweep.jsonl')]):
                proc = self.run_tool(*args)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{folder}/sweep.jsonl.meta.json',
                                 str(folder / 'sweep.jsonl')], capture_output=True, text=True, check=True)
            (folder / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
            self._write_groups_from_fp(json.loads(fp.stdout), folder / 'groups.json')
        self.assertIn('"depth":0', (work / 'run' / 'old.jsonl').read_text(encoding='utf-8'))
        if with_isolated:
            iso = work / 'isolated'
            iso.mkdir(parents=True)
            for fn in ('checkpoints.json', 'checkpoints.json.verified.json', 'inputs.jsonl', 'old.jsonl', 'old.jsonl.meta.json'):
                shutil.copy2(work / 'run' / fn, iso / fn)
            for args in (['capture_py.py', str(iso / 'checkpoints.json'), str(iso / 'inputs.jsonl'), '--path', str(new_dir),
                          '--isolated-from', str(iso / 'old.jsonl'), '-o', str(iso / 'new.jsonl')],
                         ['join.py', '--split-stages', str(iso / 'old.jsonl'), str(iso / 'new.jsonl'),
                          '--contract', str(iso / 'checkpoints.json'), '--inputs', str(iso / 'inputs.jsonl'),
                          '-o', str(iso / 'sweep.jsonl')]):
                proc = self.run_tool(*args)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{iso}/sweep.jsonl.meta.json',
                                 str(iso / 'sweep.jsonl')], capture_output=True, text=True, check=True)
            (iso / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
            self._write_groups_from_fp(json.loads(fp.stdout), iso / 'groups.json')
        return work

    def test_handback_with_a_record_ts_old_side_runs_isolated_sweep(self) -> None:
        # record.ts now writes depth, so a TypeScript old side feeds isolated/ directly and passes audit.py --handback
        # without any NA no_depth grant.
        work = self._record_ts_old_work('ts_old', with_isolated=True)
        code, data, text = self._handback(work)
        self.assertEqual(code, 0, text)
        self.assertNotIn('isolated', data)
        self.assertNotIn('isolated_na_reason', data)
        self.assertEqual(next(c for c in data['checks'] if c['name'] == 'isolated')['status'], 'PASS')
        # A stale depth-less capture claiming tool "record.ts" is now rejected instead of getting NA no_depth.
        stale = self.root / 'ts_stale_nodepth'
        shutil.copytree(work, stale)
        shutil.rmtree(stale / 'isolated')
        old_p = stale / 'run' / 'old.jsonl'
        recs = [json.loads(l) for l in old_p.read_text(encoding='utf-8').splitlines() if l]
        for r in recs:
            for cp in r['checkpoints']:
                cp.pop('depth', None)
        old_p.write_text(''.join(json.dumps(r, sort_keys=True, separators=(',', ':')) + '\n' for r in recs), encoding='utf-8')
        meta_p = Path(f'{old_p}.meta.json')
        meta = json.loads(meta_p.read_text(encoding='utf-8'))
        meta['output_sha'] = hashlib.sha256(old_p.read_bytes()).hexdigest()
        meta_p.write_text(json.dumps(meta, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        code, data, text = self._handback(stale)
        self.assertEqual(code, 1)
        self.assertNotEqual(data.get('isolated'), 'NA')
        chk = next(c for c in data['checks'] if c['name'] == 'isolation')
        self.assertEqual(chk['status'], 'FAIL')
        self.assertIn("old side recorded by 'record.ts'", chk['detail'])
        self.assertIn('Recopy the current recorder', chk['detail'])
        # A stale depth-less run/new.jsonl is also rejected rather than treated as flat.
        stale_new = self.root / 'ts_stale_new_nodepth'
        shutil.copytree(work, stale_new)
        new_p = stale_new / 'run' / 'new.jsonl'
        nrecs = [json.loads(l) for l in new_p.read_text(encoding='utf-8').splitlines() if l]
        for r in nrecs:
            for cp in r['checkpoints']:
                cp.pop('depth', None)
        new_p.write_text(''.join(json.dumps(r, sort_keys=True, separators=(',', ':')) + '\n' for r in nrecs), encoding='utf-8')
        nmeta_p = Path(f'{new_p}.meta.json')
        nmeta = json.loads(nmeta_p.read_text(encoding='utf-8'))
        nmeta['output_sha'] = hashlib.sha256(new_p.read_bytes()).hexdigest()
        nmeta_p.write_text(json.dumps(nmeta, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        code, data, _ = self._handback(stale_new)
        self.assertEqual(code, 1)
        chk = next(c for c in data['checks'] if c['name'] == 'isolation')
        self.assertEqual(chk['status'], 'FAIL')
        self.assertIn('run/new.jsonl has no "depth"', chk['detail'])

    def test_handback_record_ts_old_side_with_isolation_none_on_a_flat_contract_fails(self) -> None:
        # The same record.ts old side (depth: 0) with "isolation": "none" set: run/ is flat, so the hand-back fails
        # and reports no NA.
        work = self._record_ts_old_work('ts_old_field', {'isolation': 'none'})
        code, data, text = self._handback(work)
        self.assertEqual(code, 1, text)
        self.assertEqual(text.strip().splitlines()[-1], 'AUDIT FAIL')
        self.assertNotIn('NA isolated', text)
        self.assertNotIn('isolated', data)
        self.assertNotIn('isolated_na_reason', data)
        self.assertNotIn('NA', [c['status'] for c in data['checks']])
        chk = next(c for c in data['checks'] if c['name'] == 'isolation')
        self.assertEqual(chk['status'], 'FAIL')
        self.assertIn('every depth in run/old.jsonl and run/new.jsonl is 0', chk['detail'])
        self.assertIn('Remove "isolation" from checkpoints.json in run/ and directed/', chk['detail'])

    def test_handback_flat_contract_with_isolation_none_and_markers(self) -> None:
        # run/ is flat but carries "isolation": "none", and an isolated/ made before the field was added marked
        # inputs: feeding rerouted them, so the field is not the fix.
        old_dir = self.write_pkg('flatmark_old', {'mk/__init__.py': self.FED_FLOW_OLD})
        new_dir = self.write_pkg('flatmark_new', {'mk/__init__.py': self.FED_FLOW_NEW})
        cps = [{'name': n, 'target': f'mk.{n}', 'why': f'Computes {n}'} for n in ('parse', 'outer', 'inner')]
        work = self.root / 'flatmark'
        rows = [{'id': f'm{i}', 'x': x} for i, x in enumerate((10, 60))]
        self._build_mask_sweep(work / 'isolated_src', rows, old_dir, new_dir, checkpoints=cps)
        self._build_mask_sweep(work / 'isolated', rows, old_dir, new_dir, isolated_from=work / 'isolated_src' / 'old.jsonl',
                               checkpoints=cps)
        shutil.rmtree(work / 'isolated_src')
        self._build_mask_sweep(work / 'run', rows, old_dir, new_dir, checkpoints=cps, contract_extra={'isolation': 'none'})
        self._build_mask_sweep(work / 'directed', [{'id': 'd1', 'x': 1}], old_dir, new_dir, checkpoints=cps,
                               contract_extra={'isolation': 'none'})
        code, data, _ = self._handback(work)
        self.assertEqual(code, 1)
        chk = next(c for c in data['checks'] if c['name'] == 'isolation')
        self.assertIn('feeding rerouted some inputs', chk['detail'])
        self.assertIn('"isolation": "none" is not the fix', chk['detail'])

    def test_handback_tracks_each_occurrence_of_a_repeated_stage(self) -> None:
        # s2 runs twice per input. s2#1 (on a constant) agrees on every input, so it is compared; s2#2 runs
        # unisolated (s1 is recorded through an ignore) and is masked by the s1 bug for every x > 0. Comparing
        # s2#1 must not count for s2#2.
        old_src = '''
            def s1(x):
                return {"v": x + 1, "dbg": "k"}
            def s2(d):
                return {"out": d["v"] * 2}
            def run(x):
                first = s2({"v": 5})
                return [first, s2(s1(x))]
        '''
        new_src = old_src.replace('x + 1', '(x + 2 if x > 0 else x + 1)').replace(
            'd["v"] * 2', 'd["v"] * (3 if d["v"] == 1 else 2)')
        old_dir = self.write_pkg('rep_old', {'mk/__init__.py': old_src})
        new_dir = self.write_pkg('rep_new', {'mk/__init__.py': new_src})
        main_rows = [{'id': f'm{i}', 'x': i} for i in range(1, 5)]
        work = self.root / 'rep_work'
        self._build_mask_sweep(work / 'run', main_rows, old_dir, new_dir)
        self._build_mask_sweep(work / 'isolated', main_rows, old_dir, new_dir, isolated_from=work / 'run' / 'old.jsonl')
        self._build_mask_sweep(work / 'directed', [{'id': 'd_big', 'x': 7}], old_dir, new_dir)

        res = self.run_tool('audit.py', '--handback', str(work), '--json')
        self.assertEqual(res.returncode, 1, res.stdout)
        chk = next(c for c in json.loads(res.stdout)['checks'] if c['name'] == 'not_isolated')
        self.assertEqual(chk['status'], 'FAIL')
        self.assertIn('s2#2', chk['detail'])
        self.assertNotIn('s2#1', chk['detail'])

        shutil.rmtree(work / 'directed')
        self._build_mask_sweep(work / 'directed', [{'id': 'd_zero', 'x': 0}, {'id': 'd_big', 'x': 7}], old_dir, new_dir)
        def occurrence(side: str) -> dict:
            rec = next(json.loads(l) for l in (work / 'directed' / f'{side}.jsonl').read_text(encoding='utf-8').splitlines()
                       if json.loads(l)['id'] == 'd_zero')
            return next(c['value'] for c in rec['checkpoints'] if c['name'] == 's2#2')
        self.assertEqual(occurrence('old'), {'out': 2})
        self.assertEqual(occurrence('new'), {'out': 3})
        ok = self.run_tool('audit.py', '--handback', str(work), '--json')
        self.assertEqual(ok.returncode, 0, ok.stdout)

    def test_join_refuses_duplicate_ids_and_record_ts_rerun_overwrites(self) -> None:
        rec = {'id': 'd1', 'checkpoints': [{'name': 's', 'value': 1, 'error': None}]}
        once = self.write_jsonl('dup_once.jsonl', [rec])
        twice = self.write_jsonl('dup_twice.jsonl', [rec, rec])
        res = self.run_tool('join.py', 'check', str(once), str(twice), '--id', 'd1')
        self.assertEqual(res.returncode, 2, res.stdout)
        self.assertIn("duplicate id 'd1'", res.stderr)

        out_path = self.root / 'rerun_new.jsonl'
        driver = self.root / 'rerun_driver.ts'
        driver.write_text(textwrap.dedent(f'''
            import {{ begin, checkpoint, end, finish, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};

            setOutput({json.dumps(str(out_path))});
            begin("r1");
            checkpoint("s", Number(process.argv[2]));
            end();
            finish();
        '''), encoding='utf-8')
        node = pinned_node()
        for value in ('1', '2'):
            proc = subprocess.run([node, str(driver), value], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        # The rerun replaces the file: exactly the second run's record, not the first kept or both appended.
        self.assertEqual([json.loads(l) for l in out_path.read_text(encoding='utf-8').splitlines()],
                         [{'id': 'r1', 'checkpoints': [{'depth': 0, 'name': 's', 'value': 2, 'error': None}]}])

    def test_audit_main_requires_isolated_and_handback_checks_all_three_folders(self) -> None:
        old_src = '''
            def s1(x):
                return {"v": x + 1}
            def s2(d):
                return {"out": d["v"] * 2}
            def run(x):
                return s2(s1(x))
        '''
        new_src = old_src.replace('x + 1', 'x + 2').replace('* 2', '* 3')
        old_dir = self.write_pkg('hb_old', {'m/__init__.py': old_src})
        new_dir = self.write_pkg('hb_new', {'m/__init__.py': new_src})

        def make_groups(fp_data: dict) -> dict:
            kc = {g['key']: g['count'] for g in fp_data['groups']}
            return {
                'groups': [{'name': f'g{i}', 'keys': [g['key']], 'brief': 'Bug'} for i, g in enumerate(fp_data['groups'])],
                'warnings': [
                    {
                        'warning_type': w['type'],
                        'keys': sorted(w['keys']) if 'keys' in w else [w['key']],
                        'decision': 'accept',
                        'reason': 'Checked',
                        'checked_inputs': sum(kc.get(k, 0) for k in (w['keys'] if 'keys' in w else [w['key']])),
                        'unexplained_ids': [],
                    }
                    for w in fp_data['warnings'] if w['type'] in {'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'}
                ],
            }

        def build_run(folder: Path, rows: list[dict], *, isolated_from: Path | None = None,
                      split_stages: bool | None = None) -> None:
            folder.mkdir(parents=True, exist_ok=True)
            inp = folder / 'inputs.jsonl'
            inp.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
            contract = folder / 'checkpoints.json'
            contract.write_text(json.dumps({
                'entry': 'm.run', 'input': 'x',
                'checkpoints': [
                    {'name': 's1', 'target': 'm.s1', 'why': 'Adds one'},
                    {'name': 's2', 'target': 'm.s2', 'why': 'Doubles'},
                ],
            }), encoding='utf-8')
            self.assertEqual(self.run_tool('verify.py', str(contract), str(inp), '--path', str(old_dir)).returncode, 0)
            old_cap = folder / 'old.jsonl'
            new_cap = folder / 'new.jsonl'
            sweep = folder / 'sweep.jsonl'
            self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inp), '--path', str(old_dir), '-o', str(old_cap)).returncode, 0)
            new_args = ['capture_py.py', str(contract), str(inp), '--path', str(new_dir), '-o', str(new_cap)]
            if isolated_from is not None:
                new_args += ['--isolated-from', str(isolated_from)]
            self.assertEqual(self.run_tool(*new_args).returncode, 0)
            join_args = ['join.py', str(old_cap), str(new_cap), '--contract', str(contract), '--inputs', str(inp), '-o', str(sweep)]
            if (isolated_from is not None) if split_stages is None else split_stages:
                join_args.append('--split-stages')
            self.assertEqual(self.run_tool(*join_args).returncode, 0)
            fp_proc = subprocess.run(
                [sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{sweep}.meta.json', str(sweep)],
                capture_output=True, text=True, check=True,
            )
            (folder / 'fingerprint.json').write_text(fp_proc.stdout, encoding='utf-8')
            (folder / 'groups.json').write_text(json.dumps(make_groups(json.loads(fp_proc.stdout))), encoding='utf-8')

        work = self.root / 'handback_work'
        main_rows = [{'id': f'm{i}', 'x': i} for i in range(1, 5)]
        dir_rows = [{'id': 'd0', 'x': 0}, {'id': 'd_neg', 'x': -1}]
        build_run(work / 'run', main_rows)
        build_run(work / 'isolated', main_rows, isolated_from=work / 'run' / 'old.jsonl')
        build_run(work / 'directed', dir_rows)

        # (a) --main on non-isolated captures must FAIL isolated.
        non_iso_main = self.run_tool('audit.py', str(work / 'run'), '--main', str(work / 'run'), '--json')
        self.assertEqual(non_iso_main.returncode, 1)
        checks = {c['name']: c['status'] for c in json.loads(non_iso_main.stdout)['checks']}
        self.assertEqual(checks['isolated'], 'FAIL')

        # (b) --handback passes on complete run/ + isolated/ + directed/.
        hb_ok = self.run_tool('audit.py', '--handback', str(work), '--json')
        self.assertEqual(hb_ok.returncode, 0, hb_ok.stdout)
        self.assertTrue(json.loads(hb_ok.stdout)['ok'])
        # Stages the isolated sweep could not isolate are surfaced in the hand-back report, not only the sidecar.
        note = [c for c in json.loads(hb_ok.stdout)['checks'] if c['name'] == 'not_isolated']
        self.assertEqual([(c['status'], c['detail']) for c in note], [('NOTE', 's1 (no earlier checkpoint)')])
        hb_text = self.run_tool('audit.py', '--handback', str(work))
        self.assertIn('NOTE not_isolated: s1 (no earlier checkpoint)', hb_text.stdout)

        # isolated/ fed from a different old capture than the one it is audited with fails isolated.
        stale = self.root / 'hb_stale_source'
        shutil.copytree(work, stale)
        meta_p = stale / 'isolated' / 'new.jsonl.meta.json'
        stale_meta = json.loads(meta_p.read_text(encoding='utf-8'))
        stale_meta['isolated_from_sha'] = '0' * 64
        meta_p.write_text(json.dumps(stale_meta), encoding='utf-8')
        res_stale = self.run_tool('audit.py', '--handback', str(stale), '--json')
        self.assertEqual(res_stale.returncode, 1, res_stale.stdout)
        chk_stale = next(c for c in json.loads(res_stale.stdout)['checks'] if c['name'] == 'isolated')
        self.assertIn('isolated_from_sha', chk_stale['detail'])
        # A Python isolated capture with no isolated_from_sha fails the same way.
        del stale_meta['isolated_from_sha']
        meta_p.write_text(json.dumps(stale_meta), encoding='utf-8')
        res_missing = self.run_tool('audit.py', '--handback', str(stale), '--json')
        self.assertEqual(res_missing.returncode, 1, res_missing.stdout)
        chk_missing = next(c for c in json.loads(res_missing.stdout)['checks'] if c['name'] == 'isolated')
        self.assertIn('isolated_from_sha', chk_missing['detail'])

        # Consuming fixture: isolated s2 really takes the supplied s1 value (new s2 multiplies by 3), so the
        # outputs differ by source. The audited source gives (x + 1) * 3 and passes (hb_ok above); a stale
        # source gives its own values and fails on isolated_from_sha.
        def s2_values(folder: Path) -> list:
            return [next(c['value'] for c in json.loads(l)['checkpoints'] if c['name'] == 's2')
                    for l in (folder / 'new.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual(s2_values(work / 'isolated'), [{'out': (i + 1) * 3} for i in range(1, 5)])
        consumed = self.root / 'hb_stale_consumed'
        shutil.copytree(work, consumed)
        stale_src = self.root / 'stale_old.jsonl'
        stale_rows = [json.loads(l) for l in (work / 'run' / 'old.jsonl').read_text(encoding='utf-8').splitlines()]
        for row in stale_rows:
            row['checkpoints'][0]['value']['v'] += 100
            row['checkpoints'][1]['input_sha'] = hashlib.sha256(
                json.dumps(row['checkpoints'][0]['value'], sort_keys=True, separators=(',', ':')).encode('utf-8')
            ).hexdigest()
        stale_src.write_text(''.join(json.dumps(r) + '\n' for r in stale_rows), encoding='utf-8')
        shutil.rmtree(consumed / 'isolated')
        build_run(consumed / 'isolated', main_rows, isolated_from=stale_src)
        self.assertEqual(s2_values(consumed / 'isolated'), [{'out': (i + 101) * 3} for i in range(1, 5)])
        res_consumed = self.run_tool('audit.py', '--handback', str(consumed), '--json')
        self.assertEqual(res_consumed.returncode, 1, res_consumed.stdout)
        chk_consumed = next(c for c in json.loads(res_consumed.stdout)['checks'] if c['name'] == 'isolated')
        self.assertEqual(chk_consumed['status'], 'FAIL')
        self.assertIn('isolated_from_sha', chk_consumed['detail'])

        # Missing each required folder fails and names it.
        for missing in ('directed', 'isolated', 'run'):
            partial = self.root / f'hb_no_{missing}'
            shutil.copytree(work, partial)
            shutil.rmtree(partial / missing)
            res = self.run_tool('audit.py', '--handback', str(partial), '--json')
            self.assertEqual(res.returncode, 1)
            report = json.loads(res.stdout)
            chk = next(c for c in report['checks'] if c['name'] == missing)
            self.assertEqual(chk['status'], 'FAIL')
            self.assertIn('missing', chk['detail'])

        # directed/ reusing run/'s inputs fails directed.
        same_dir = self.root / 'hb_same_inputs'
        shutil.copytree(work, same_dir)
        shutil.rmtree(same_dir / 'directed')
        shutil.copytree(same_dir / 'run', same_dir / 'directed')
        res_same = self.run_tool('audit.py', '--handback', str(same_dir), '--json')
        self.assertEqual(res_same.returncode, 1)
        chk_same = next(c for c in json.loads(res_same.stdout)['checks'] if c['name'] == 'directed')
        self.assertEqual(chk_same['status'], 'FAIL')
        self.assertIn('match run inputs', chk_same['detail'])

        # isolated/ that is not actually isolated fails isolated.
        non_iso_hb = self.root / 'hb_non_iso'
        shutil.copytree(work, non_iso_hb)
        shutil.rmtree(non_iso_hb / 'isolated')
        shutil.copytree(non_iso_hb / 'run', non_iso_hb / 'isolated')
        res_ni = self.run_tool('audit.py', '--handback', str(non_iso_hb), '--json')
        self.assertEqual(res_ni.returncode, 1)
        chk_ni = next(c for c in json.loads(res_ni.stdout)['checks'] if c['name'] == 'isolated')
        self.assertEqual(chk_ni['status'], 'FAIL')

        # isolated/ joined without --split-stages fails: later bugs would still hide behind earlier ones.
        no_split = self.root / 'hb_no_split'
        shutil.copytree(work, no_split)
        shutil.rmtree(no_split / 'isolated')
        build_run(no_split / 'isolated', main_rows, isolated_from=no_split / 'run' / 'old.jsonl', split_stages=False)
        res_ns = self.run_tool('audit.py', '--handback', str(no_split), '--json')
        self.assertEqual(res_ns.returncode, 1, res_ns.stdout)
        chk_ns = next(c for c in json.loads(res_ns.stdout)['checks'] if c['name'] == 'isolated')
        self.assertEqual(chk_ns['status'], 'FAIL')
        self.assertIn('--split-stages', chk_ns['detail'])

    def test_planted_bug_selftest_passes(self) -> None:
        for seed in ('2', '3'):
            proc = self.run_tool('selftest.py', seed)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def _swift_test_cache_dir(self) -> Path:
        paths_dir = ROOT / 'starters/ios/template/scripts'
        sys.path.insert(0, str(paths_dir))
        try:
            import paths as bstack_paths
            root = bstack_paths.cache_root()
        finally:
            sys.path.remove(str(paths_dir))
        if root is None:
            out = self.root / 'swift-build'
        else:
            out = root / 'checkpoints-swift-tests' / os.environ['BSTACK_TEST_WORKER']
        out.mkdir(parents=True, exist_ok=True)
        return out

    def _kotlin_test_cache_dir(self) -> Path:
        paths_dir = ROOT / 'starters/ios/template/scripts'
        sys.path.insert(0, str(paths_dir))
        try:
            import paths as bstack_paths
            root = bstack_paths.cache_root()
        finally:
            sys.path.remove(str(paths_dir))
        if root is None:
            out = self.root / 'kotlin-build'
        else:
            out = root / 'checkpoints-kotlin-tests' / os.environ['BSTACK_TEST_WORKER']
        out.mkdir(parents=True, exist_ok=True)
        return out

    def _compile_kotlin_harness(self, name: str, src_text: str) -> tuple[str, Path]:
        sys.path.insert(0, str(CHECKPOINTS))
        try:
            import kotlin_tools
            java_bin = str(kotlin_tools.java_bin())
            record_kt = CHECKPOINTS / 'record.kt'
            self.assertTrue(record_kt.is_file(), f'missing {record_kt}')
            src_path = self.root / f'{name}.kt'
            src_path.write_text(textwrap.dedent(src_text), encoding='utf-8')
            key = hashlib.sha256(record_kt.read_bytes() + src_path.read_bytes()).hexdigest()[:16]
            jar = self._kotlin_test_cache_dir() / f'{name}-{key}.jar'
            kotlin_tools.compile_kotlin([record_kt, src_path], jar)
            return java_bin, jar
        finally:
            sys.path.remove(str(CHECKPOINTS))

    def _write_groups_from_fp(self, fp_data: dict, groups_path: Path) -> None:
        counts = {g['key']: g['count'] for g in fp_data['groups']}
        audited = {'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'}
        groups_path.write_text(json.dumps({
            'groups': [{'name': f'g{i}', 'keys': [g['key']], 'brief': f'Bug at {g["key"]}'} for i, g in enumerate(fp_data['groups'])],
            'warnings': [{
                'warning_type': w['type'],
                'keys': sorted(w['keys']) if 'keys' in w else [w['key']],
                'decision': 'accept',
                'reason': 'Checked mechanically in test',
                'checked_inputs': sum(counts.get(k, 0) for k in (w['keys'] if 'keys' in w else [w['key']])),
                'unexplained_ids': [],
            } for w in fp_data['warnings'] if w['type'] in audited],
        }), encoding='utf-8')

    def test_checkpoints_conformance_rejects_a_capture_that_is_not_canonical(self) -> None:
        # Conformance checks every capture it is given (normal, perturbed and isolated): canonical LF-terminated
        # JSONL, no duplicate keys, no NaN or Infinity, and the fixture's exact depth on every event whenever the
        # recorder writes depth. Normal and perturbed captures must then equal fixed bytes stored in fixtures.json,
        # so a serializer change shared by a recorder and the checker cannot pass. Corruptions keep output_sha in step.
        runner = CHECKPOINTS / 'conformance' / 'check_conformance.py'
        # Runs a script with common.canonical_json swapped for a drifted one when CK_DRIFT is set, so the recorder
        # and the checker share the drift.
        drift_runner = self.root / 'drift_runner.py'
        drift_runner.write_text(textwrap.dedent(f'''
            import json, os, runpy, sys
            sys.path.insert(0, {str(CHECKPOINTS)!r})
            import common
            if os.environ.get('CK_DRIFT'):
                common.canonical_json = lambda v: json.dumps(v, sort_keys=True, separators=(', ', ':'), ensure_ascii=False)
            target = sys.argv[1]
            sys.argv = sys.argv[1:]
            runpy.run_path(target, run_name='__main__')
        '''), encoding='utf-8')
        corrupt = self.root / 'corrupt_rec.py'
        corrupt.write_text(textwrap.dedent(f'''
            import hashlib, json, os, subprocess, sys
            from pathlib import Path
            sys.path.insert(0, {str(CHECKPOINTS)!r})
            import common
            mode, args = sys.argv[1], sys.argv[2:]
            kind = ('isolated' if '--isolated-from' in args else
                    'perturb' if os.environ.get('CHECKPOINTS_PERTURB') else 'normal')
            cmd = [sys.executable, {str(drift_runner)!r}, {str(CHECKPOINTS / 'capture_py.py')!r}, *args[:2], '--path',
                   {str(CHECKPOINTS / 'conformance')!r}, '-o', args[2], *args[3:]]
            code = subprocess.run(cmd).returncode
            out = Path(args[2])
            text = out.read_text(encoding='utf-8') if out.is_file() else ''
            lines = text.split('\\n')

            def edit_events(fn):
                for i, line in enumerate(lines):
                    if line:
                        rec = json.loads(line)
                        for n, cp in enumerate(rec['checkpoints']):
                            fn(n, cp)
                        lines[i] = common.canonical_json(rec)
                return '\\n'.join(lines)

            if code:
                sys.exit(code)
            if kind == 'normal' and mode == 'dup':
                text = text.replace('"error":null,', '"error":"wrong","error":null,', 1)
            elif kind == 'normal' and mode == 'space':
                text = text.replace('{{"checkpoints":', '{{ "checkpoints":', 1)
            elif kind == 'normal' and mode == 'nolf':
                text = text[:-1]
            elif kind == 'normal' and mode.startswith('depth='):
                rec = json.loads(lines[0])
                rec['checkpoints'][0]['depth'] = json.loads(mode[6:])
                lines[0] = common.canonical_json(rec)
                text = '\\n'.join(lines)
            elif mode == 'perturb-nodepth' and os.environ.get('CHECKPOINTS_PERTURB') == 'step#2':
                text = edit_events(lambda n, cp: cp.pop('depth', None))
            elif kind == 'isolated' and mode == 'iso-nodepth':
                text = edit_events(lambda n, cp: cp.pop('depth', None))
            elif kind == 'isolated' and mode == 'iso-somedepth':
                text = edit_events(lambda n, cp: cp.pop('depth', None) if n == 1 else None)
            elif kind == 'isolated' and mode == 'iso-depth1':
                text = edit_events(lambda n, cp: cp.update(depth=1) if n == 0 else None)
            elif kind == 'isolated' and mode == 'iso-nan':
                text = text.replace('"value":1e-07', '"value":NaN', 1)
            else:
                sys.exit(0)
            out.write_text(text, encoding='utf-8')
            meta = Path(f'{{out}}.meta.json')
            m = json.loads(meta.read_text(encoding='utf-8'))
            m['output_sha'] = hashlib.sha256(out.read_bytes()).hexdigest()
            meta.write_text(json.dumps(m), encoding='utf-8')
        '''), encoding='utf-8')
        # A --cmd recorder must also feed the fixture's "mid" stage, which capture_py's monkeypatching does not,
        # so the uncorrupted wrapper fails with exactly that one error. A corrupted normal or isolated capture
        # fails with its own error instead, and the isolated checks that would read it are skipped.
        mid = 'cmd-0: isolated run mid must record explicit isolated=true in JSONL'

        def run_conformance(mode: str, drift: bool = False) -> subprocess.CompletedProcess:
            cmd = f'{sys.executable} {corrupt} {mode} {{contract}} {{inputs}} {{out}}'
            env = {**os.environ, 'CK_DRIFT': '1'} if drift else {k: v for k, v in os.environ.items() if k != 'CK_DRIFT'}
            proc = subprocess.run([sys.executable, str(drift_runner), str(runner), '--cmd', cmd],
                                  capture_output=True, text=True, env=env)
            self.assertEqual(proc.returncode, 1, f'{mode}: {proc.stdout}{proc.stderr}')
            return proc

        def errors(mode: str) -> list[str]:
            return [line.strip() for line in run_conformance(mode).stdout.splitlines() if line.startswith('  cmd-0:')]

        self.assertEqual(errors('none'), [mid])
        bad_depth = 'cmd-0: normal capture line 1: depth on {!r} must be a whole number 0 or more, got {}'
        no_depth = ("cmd-0: {} line 1: event 'primitives' has no depth; this recorder writes depth in its normal "
                    'capture, so every event needs depth 0')
        expected = {
            'dup': ["cmd-0: normal capture line 1 has a duplicate key 'error'"],
            'space': ['cmd-0: normal capture line 1 is not canonical JSON (sorted keys, no spaces)'],
            'nolf': ['cmd-0: normal capture does not end with a newline (LF)'],
            'depth=null': [bad_depth.format('primitives', 'null')],
            'depth=-1': [bad_depth.format('primitives', '-1')],
            'depth=true': [bad_depth.format('primitives', 'true')],
            'depth=1.5': [bad_depth.format('primitives', '1.5')],
            'perturb-nodepth': [no_depth.format("perturb 'step#2' capture"), mid],
            'iso-nodepth': [no_depth.format('isolated capture')],
            'iso-somedepth': [no_depth.format('isolated capture').replace("'primitives'", "'ordering'")],
            'iso-depth1': ["cmd-0: isolated capture line 1: depth on 'primitives' is 1, but every fixture stage runs at depth 0"],
            'iso-nan': ['cmd-0: isolated capture line 1 uses NaN or Infinity, which JSON does not allow'],
        }
        for mode, diags in expected.items():
            with self.subTest(mode=mode):
                self.assertEqual(errors(mode), diags)
        # A serializer change made by both the recorder and the checker still differs from the stored bytes.
        with self.subTest(mode='shared drift'):
            drifted = run_conformance('none', drift=True).stdout
            self.assertIn('  cmd-0: normal capture line 1 mismatch:', drifted)
            self.assertIn("  cmd-0: perturb 'step#2' (Occurrence-specific integer perturbation", drifted)

    def test_checkpoints_typescript_old_side_end_to_end(self) -> None:
        node = pinned_node()
        run_dir = self.root / 'ts_old_run'
        run_dir.mkdir()
        inputs = self.write_jsonl('ts_old_run/inputs.jsonl', [
            {'id': 'o-1', 'tags': ['normal'], 'order': {'qty': 2, 'price': 100, 'vip': False}},
            {'id': 'o-2', 'tags': ['normal'], 'order': {'qty': 5, 'price': 50, 'vip': False}},
            {'id': 'o-3', 'tags': ['vip'], 'order': {'qty': 3, 'price': 100, 'vip': True}},
            {'id': 'o-4', 'tags': ['vip'], 'order': {'qty': 4, 'price': 200, 'vip': True}},
            {'id': 'o-5', 'tags': ['tax_bug'], 'order': {'qty': 10, 'price': 100, 'vip': False, 'tax_exempt': True}},
            {'id': 'o-6', 'tags': ['tax_bug'], 'order': {'qty': 6, 'price': 150, 'vip': False, 'tax_exempt': True}},
            {'id': 'o-7', 'tags': ['bad'], 'order': {'qty': -1, 'price': 100, 'vip': False}},
        ])
        contract_path = run_dir / 'checkpoints.json'
        contract = {
            'entry': 'billing.runOrder',
            'input': 'order',
            'checkpoints': [
                {'name': 'parse', 'target': 'billing.parse_order', 'why': 'Validates qty and computes subtotal'},
                {'name': 'discount', 'target': 'billing.apply_discount', 'why': 'Applies VIP discount'},
                {'name': 'total', 'target': 'billing.compute_total', 'why': 'Adds tax to discounted subtotal'},
            ],
        }
        contract_path.write_text(json.dumps(contract), encoding='utf-8')

        # Old side in TypeScript (answer key) with a nondeterministic debug_id field.
        old_ts = self.root / 'old_billing.ts'
        old_ts.write_text(textwrap.dedent(f'''
            import * as fs from "node:fs";
            import {{ begin, checkpoint, confirmEntry, end, errorText, finish, setContract, setInputs, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            class OrderError extends Error {{}}
            let seq = 0;
            function parseOrder(o: any) {{
              if (o.qty <= 0) throw new OrderError("invalid qty");
              return {{ sub: o.qty * o.price, vip: !!o.vip, tax_exempt: !!o.tax_exempt, debug_id: `${{process.pid}}-${{++seq}}-${{Math.random()}}` }};
            }}
            function applyDiscount(d: any) {{
              return {{ ...d, after_disc: d.vip ? Math.floor(d.sub * 90 / 100) : d.sub }};
            }}
            function computeTotal(d: any) {{
              return {{ total: d.tax_exempt ? d.after_disc : Math.floor(d.after_disc * 110 / 100) }};
            }}
            function runOrder(o: any) {{
              return computeTotal(applyDiscount(parseOrder(o)));
            }}
            const [, , cPath, iPath, oPath] = process.argv;
            setContract(cPath!);
            setInputs(iPath!);
            setOutput(oPath!);
            for (const line of fs.readFileSync(iPath!, "utf8").split("\\n").filter(Boolean)) {{
              const row = JSON.parse(line);
              begin(row.id);
              let staged: any = null;
              let stagedErr: string | null = null;
              try {{
                const p = checkpoint("parse", parseOrder(row.order));
                const disc = checkpoint("discount", applyDiscount(p));
                staged = checkpoint("total", computeTotal(disc));
              }} catch (err) {{
                stagedErr = errorText(err);
                checkpoint("parse", null, stagedErr);
              }}
              let direct: any = null;
              let directErr: string | null = null;
              try {{
                direct = runOrder(row.order);
              }} catch (err) {{
                directErr = errorText(err);
              }}
              confirmEntry(stagedErr === directErr && JSON.stringify(staged) === JSON.stringify(direct));
              end();
            }}
            finish();
        '''), encoding='utf-8')
        old_cmd = f'{node} {old_ts} {{contract}} {{inputs}} {{out}}'

        # 1. verify.py --cmd catches nondeterminism on debug_id
        v_bad = self.run_tool('verify.py', str(contract_path), str(inputs), '--cmd', old_cmd, '--json')
        self.assertEqual(v_bad.returncode, 1)
        self.assertIn('NONDETERMINISTIC', [c['status'] for c in json.loads(v_bad.stdout)['checkpoints']])

        # 2. Add top-level ignore -> verify.py --cmd passes
        contract['ignore'] = ['debug_id']
        contract_path.write_text(json.dumps(contract), encoding='utf-8')
        v_ok = self.run_tool('verify.py', str(contract_path), str(inputs), '--cmd', old_cmd, '--json')
        self.assertEqual(v_ok.returncode, 0, v_ok.stdout + v_ok.stderr)

        # 3. Capture old side in TypeScript
        old_out = run_dir / 'old.jsonl'
        cap_old = subprocess.run([node, str(old_ts), str(contract_path), str(inputs), str(old_out)], capture_output=True, text=True)
        self.assertEqual(cap_old.returncode, 0, cap_old.stderr)

        # 4. New side in Python with 2 planted bugs: discount (85% instead of 90%) and total (ignores tax_exempt)
        new_pkg = self.write_pkg('new_billing_py', {
            'billing/__init__.py': '''
                class OrderError(ValueError):
                    pass
                def parse_order(o):
                    if o["qty"] <= 0:
                        raise OrderError("invalid qty")
                    return {"sub": o["qty"] * o["price"], "vip": bool(o.get("vip")), "tax_exempt": bool(o.get("tax_exempt")), "debug_id": "py"}
                def apply_discount(d):
                    out = dict(d)
                    out["after_disc"] = (d["sub"] * 85 // 100) if d["vip"] else d["sub"]
                    return out
                def compute_total(d):
                    return {"total": d["after_disc"] * 110 // 100}
                def runOrder(o):
                    return compute_total(apply_discount(parse_order(o)))
            ''',
        })
        new_out = run_dir / 'new.jsonl'
        cap_new = self.run_tool('capture_py.py', str(contract_path), str(inputs), '--path', str(new_pkg), '-o', str(new_out))
        self.assertEqual(cap_new.returncode, 0, cap_new.stderr)

        # 5. Join -> fingerprint -> groups -> audit
        sweep = run_dir / 'sweep.jsonl'
        self.assertEqual(self.run_tool('join.py', str(old_out), str(new_out), '--contract', str(contract_path), '--inputs', str(inputs), '-o', str(sweep)).returncode, 0)
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{sweep}.meta.json', str(sweep)], capture_output=True, text=True, check=True)
        (run_dir / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
        fp_data = json.loads(fp.stdout)
        self._write_groups_from_fp(fp_data, run_dir / 'groups.json')

        aud = self.run_tool('audit.py', str(run_dir))
        self.assertEqual(aud.returncode, 0, aud.stdout + aud.stderr)
        self.assertIn('AUDIT PASS (old-side coverage not recorded: record.ts', aud.stdout.splitlines()[-1])

        # Verify bugs grouped at exact stages and identical error passed
        stages_by_id = {cid: g['key'].split(' | ', 1)[0] for g in fp_data['groups'] for cid in g['ids']}
        self.assertEqual(stages_by_id.get('o-3'), 'discount')
        self.assertEqual(stages_by_id.get('o-4'), 'discount')
        self.assertEqual(stages_by_id.get('o-5'), 'total')
        self.assertEqual(stages_by_id.get('o-6'), 'total')
        self.assertIn('o-7', fp_data['pass_ids'])

        # Anti-cheat: replacing cmd in .verified.json with a fake deterministic script whose clean output differs from old.jsonl fails audit.py
        fake_ts = self.root / 'fake_old.ts'
        fake_ts.write_text(
            old_ts.read_text(encoding='utf-8').replace('o.qty * o.price', 'o.qty * o.price + 999'),
            encoding='utf-8',
        )
        fake_dir = self.root / 'ts_fake_cmd'
        shutil.copytree(run_dir, fake_dir)
        fake_cmd = f'{node} {fake_ts} {{contract}} {{inputs}} {{out}}'
        # Re-stamp with the fake command (passes verify on its own, but doesn't match old.jsonl!)
        self.assertEqual(self.run_tool('verify.py', str(fake_dir / 'checkpoints.json'), str(fake_dir / 'inputs.jsonl'), '--cmd', fake_cmd).returncode, 0)
        fake_aud = self.run_tool('audit.py', str(fake_dir), '--json')
        self.assertEqual(fake_aud.returncode, 1, fake_aud.stdout)
        vchk = next(c for c in json.loads(fake_aud.stdout)['checks'] if c['name'] == 'verify_recheck')
        self.assertEqual(vchk['status'], 'FAIL')
        self.assertIn('does not match old.jsonl', vchk['detail'])

    def test_checkpoints_swift_old_side_end_to_end(self) -> None:
        node = pinned_node()
        build_dir = self._swift_test_cache_dir()
        mod_cache = build_dir / 'module-cache'
        mod_cache.mkdir(parents=True, exist_ok=True)

        swift_src = self.root / 'old_billing.swift'
        swift_src.write_text(textwrap.dedent('''
            import Foundation

            struct OrderError: Error { let message: String }

            func parseOrder(_ o: [String: Any]) throws -> [String: Any] {
                let qty = o["qty"] as! Int
                let price = o["price"] as! Int
                if qty <= 0 { throw OrderError(message: "invalid qty") }
                return [
                    "sub": qty * price,
                    "vip": (o["vip"] as? Bool) ?? false,
                    "tax_exempt": (o["tax_exempt"] as? Bool) ?? false,
                    "debug_id": UUID().uuidString,
                ]
            }
            func applyDiscount(_ d: [String: Any]) -> [String: Any] {
                var out = d
                let sub = (d["sub"] as? Int) ?? 0
                let vip = (d["vip"] as? Bool) ?? false
                out["after_disc"] = vip ? (sub * 90) / 100 : sub
                return out
            }
            func computeTotal(_ d: [String: Any]) -> [String: Any] {
                let after = (d["after_disc"] as? Int) ?? 0
                let exempt = (d["tax_exempt"] as? Bool) ?? false
                return ["total": exempt ? after : (after * 110) / 100]
            }
            func runOrder(_ o: [String: Any]) throws -> [String: Any] {
                return computeTotal(applyDiscount(try parseOrder(o)))
            }

            @main
            struct BillingOld {
                static func main() throws {
                    let args = CommandLine.arguments
                    let cPath = args[1], iPath = args[2], oPath = args[3]
                    let rec = CheckpointRecorder.shared
                    _ = try rec.setContract(cPath)
                    _ = try rec.setInputs(iPath)
                    try rec.setOutput(oPath)
                    let text = try String(contentsOfFile: iPath, encoding: .utf8)
                    for line in text.split(separator: "\\n", omittingEmptySubsequences: true) {
                        let row = try JSONSerialization.jsonObject(with: Data(line.utf8)) as! [String: Any]
                        let id = row["id"] as! String
                        let order = row["order"] as! [String: Any]
                        rec.begin(id)
                        var stagedTotal: Int? = nil
                        var stagedErr: String? = nil
                        do {
                            let p = rec.checkpoint("parse", try parseOrder(order))
                            let disc = rec.checkpoint("discount", applyDiscount(p))
                            let tot = rec.checkpoint("total", computeTotal(disc))
                            stagedTotal = tot["total"] as? Int
                        } catch {
                            stagedErr = errorText(error)
                            rec.checkpoint("parse", nil, error: stagedErr)
                        }
                        var directTotal: Int? = nil
                        var directErr: String? = nil
                        do {
                            directTotal = try runOrder(order)["total"] as? Int
                        } catch {
                            directErr = errorText(error)
                        }
                        rec.confirmEntry(stagedErr == directErr && stagedTotal == directTotal)
                        _ = try rec.end()
                    }
                    try rec.finish()
                }
            }
        '''), encoding='utf-8')

        record_swift = CHECKPOINTS / 'record.swift'
        bin_key = hashlib.sha256(record_swift.read_bytes() + swift_src.read_bytes()).hexdigest()[:16]
        swift_bin = build_dir / f'old-billing-{bin_key}'
        if not swift_bin.is_file():
            comp = subprocess.run(
                ['swiftc', '-module-cache-path', str(mod_cache), str(record_swift), str(swift_src), '-o', str(swift_bin)],
                capture_output=True, text=True,
            )
            self.assertEqual(comp.returncode, 0, comp.stderr)

        run_dir = self.root / 'swift_old_run'
        run_dir.mkdir()
        inputs = self.write_jsonl('swift_old_run/inputs.jsonl', [
            {'id': 's-1', 'tags': ['normal'], 'order': {'qty': 2, 'price': 100, 'vip': False}},
            {'id': 's-2', 'tags': ['normal'], 'order': {'qty': 5, 'price': 50, 'vip': False}},
            {'id': 's-3', 'tags': ['vip'], 'order': {'qty': 3, 'price': 100, 'vip': True}},
            {'id': 's-4', 'tags': ['vip'], 'order': {'qty': 4, 'price': 200, 'vip': True}},
            {'id': 's-5', 'tags': ['tax_bug'], 'order': {'qty': 10, 'price': 100, 'vip': False, 'tax_exempt': True}},
            {'id': 's-6', 'tags': ['tax_bug'], 'order': {'qty': 6, 'price': 150, 'vip': False, 'tax_exempt': True}},
            {'id': 's-7', 'tags': ['bad'], 'order': {'qty': -1, 'price': 100, 'vip': False}},
        ])
        contract_path = run_dir / 'checkpoints.json'
        contract = {
            'entry': 'BillingOld.runOrder',
            'input': 'order',
            'checkpoints': [
                {'name': 'parse', 'target': 'parseOrder', 'why': 'Validates qty and computes subtotal'},
                {'name': 'discount', 'target': 'applyDiscount', 'why': 'Applies VIP discount'},
                {'name': 'total', 'target': 'computeTotal', 'why': 'Adds tax to discounted subtotal'},
            ],
        }
        contract_path.write_text(json.dumps(contract), encoding='utf-8')
        old_cmd = f'{swift_bin} {{contract}} {{inputs}} {{out}}'

        # 1. verify.py --cmd catches UUID nondeterminism
        v_bad = self.run_tool('verify.py', str(contract_path), str(inputs), '--cmd', old_cmd, '--json')
        self.assertEqual(v_bad.returncode, 1)
        self.assertIn('NONDETERMINISTIC', [c['status'] for c in json.loads(v_bad.stdout)['checkpoints']])

        # 2. Ignore debug_id -> verify.py --cmd passes
        contract['ignore'] = ['debug_id']
        contract_path.write_text(json.dumps(contract), encoding='utf-8')
        v_ok = self.run_tool('verify.py', str(contract_path), str(inputs), '--cmd', old_cmd, '--json')
        self.assertEqual(v_ok.returncode, 0, v_ok.stdout + v_ok.stderr)

        # 3. Capture old side in Swift
        old_out = run_dir / 'old.jsonl'
        cap_old = subprocess.run([str(swift_bin), str(contract_path), str(inputs), str(old_out)], capture_output=True, text=True)
        self.assertEqual(cap_old.returncode, 0, cap_old.stderr)
        old_meta = json.loads(Path(f'{old_out}.meta.json').read_text(encoding='utf-8'))
        self.assertEqual(old_meta['tool'], 'record.swift')

        # 4. New side in TypeScript with 2 planted bugs (discount + total)
        new_ts = self.root / 'new_billing.ts'
        new_ts.write_text(textwrap.dedent(f'''
            import * as fs from "node:fs";
            import {{ begin, checkpoint, confirmEntry, end, errorText, finish, setContract, setInputs, setIsolated, setIsolatedFrom, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            class OrderError extends Error {{}}
            function parseOrder(o: any) {{
              if (o.qty <= 0) throw new OrderError("invalid qty");
              return {{ sub: o.qty * o.price, vip: !!o.vip, tax_exempt: !!o.tax_exempt }};
            }}
            function applyDiscount(d: any) {{
              return {{ ...d, after_disc: d.vip ? Math.floor(d.sub * 85 / 100) : d.sub }};
            }}
            function computeTotal(d: any) {{
              return {{ total: Math.floor(d.after_disc * 110 / 100) }};
            }}
            const [, , cPath, iPath, oPath, isoFlag, isoPath] = process.argv;
            setContract(cPath!);
            setInputs(iPath!);
            if (isoFlag === "--isolated-from" && isoPath) setIsolatedFrom(isoPath);
            if (isoFlag === "--isolated") setIsolated(true);
            setOutput(oPath!);
            for (const line of fs.readFileSync(iPath!, "utf8").split("\\n").filter(Boolean)) {{
              const row = JSON.parse(line);
              begin(row.id);
              try {{
                const p = parseOrder(row.order);
                checkpoint("parse", p);
                const disc = applyDiscount(p);
                checkpoint("discount", disc);
                const tot = computeTotal(disc);
                checkpoint("total", tot);
              }} catch (err) {{
                checkpoint("parse", null, errorText(err));
              }}
              if (isoFlag !== "--isolated-from") confirmEntry(true);
              end();
            }}
            finish();
        '''), encoding='utf-8')
        new_out = run_dir / 'new.jsonl'
        cap_new = subprocess.run([node, str(new_ts), str(contract_path), str(inputs), str(new_out)], capture_output=True, text=True)
        self.assertEqual(cap_new.returncode, 0, cap_new.stderr)

        # 5. Join -> fingerprint -> groups -> audit
        sweep = run_dir / 'sweep.jsonl'
        self.assertEqual(self.run_tool('join.py', str(old_out), str(new_out), '--contract', str(contract_path), '--inputs', str(inputs), '-o', str(sweep)).returncode, 0)
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{sweep}.meta.json', str(sweep)], capture_output=True, text=True, check=True)
        (run_dir / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
        fp_data = json.loads(fp.stdout)
        self._write_groups_from_fp(fp_data, run_dir / 'groups.json')

        aud = self.run_tool('audit.py', str(run_dir))
        self.assertEqual(aud.returncode, 0, aud.stdout + aud.stderr)
        self.assertIn('AUDIT PASS (old-side coverage not recorded: record.swift', aud.stdout.splitlines()[-1])

        # Verify bugs grouped at exact stages and identical error passed
        stages_by_id = {cid: g['key'].split(' | ', 1)[0] for g in fp_data['groups'] for cid in g['ids']}
        self.assertEqual(stages_by_id.get('s-3'), 'discount')
        self.assertEqual(stages_by_id.get('s-4'), 'discount')
        self.assertEqual(stages_by_id.get('s-5'), 'total')
        self.assertEqual(stages_by_id.get('s-6'), 'total')
        self.assertIn('s-7', fp_data['pass_ids'])

        # 6. Isolated sweep with setIsolatedFrom: honest passes, stale isolated_from_sha fails audit.py --main
        iso_dir = self.root / 'swift_iso_run'
        shutil.copytree(run_dir, iso_dir)
        cap_iso = subprocess.run([node, str(new_ts), str(iso_dir / 'checkpoints.json'), str(iso_dir / 'inputs.jsonl'),
                                  str(iso_dir / 'new.jsonl'), '--isolated-from', str(iso_dir / 'old.jsonl')],
                                 capture_output=True, text=True)
        self.assertEqual(cap_iso.returncode, 0, cap_iso.stderr)
        self.assertEqual(self.run_tool('join.py', str(iso_dir / 'old.jsonl'), str(iso_dir / 'new.jsonl'),
                                       '--contract', str(iso_dir / 'checkpoints.json'), '--inputs', str(iso_dir / 'inputs.jsonl'),
                                       '--split-stages', '-o', str(iso_dir / 'sweep.jsonl')).returncode, 0)
        iso_fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{iso_dir}/sweep.jsonl.meta.json',
                                 str(iso_dir / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (iso_dir / 'fingerprint.json').write_text(iso_fp.stdout, encoding='utf-8')
        self._write_groups_from_fp(json.loads(iso_fp.stdout), iso_dir / 'groups.json')
        iso_aud = self.run_tool('audit.py', str(iso_dir), '--main', str(run_dir))
        self.assertEqual(iso_aud.returncode, 0, iso_aud.stdout + iso_aud.stderr)
        self.assertIn('old-side coverage not recorded: record.swift', iso_aud.stdout.splitlines()[-1])

        # Stale isolated_from_sha on record.ts must fail audit.py --main
        stale_old = self.root / 'stale_swift_old.jsonl'
        stale_old.write_bytes(old_out.read_bytes() + b'\n')
        subprocess.run([node, str(new_ts), str(iso_dir / 'checkpoints.json'), str(iso_dir / 'inputs.jsonl'),
                        str(iso_dir / 'new.jsonl'), '--isolated-from', str(stale_old)], check=True, capture_output=True, text=True)
        self.run_tool('join.py', str(iso_dir / 'old.jsonl'), str(iso_dir / 'new.jsonl'),
                      '--contract', str(iso_dir / 'checkpoints.json'), '--inputs', str(iso_dir / 'inputs.jsonl'),
                      '--split-stages', '-o', str(iso_dir / 'sweep.jsonl'))
        stale_fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{iso_dir}/sweep.jsonl.meta.json',
                                   str(iso_dir / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (iso_dir / 'fingerprint.json').write_text(stale_fp.stdout, encoding='utf-8')
        self._write_groups_from_fp(json.loads(stale_fp.stdout), iso_dir / 'groups.json')
        stale_aud = self.run_tool('audit.py', str(iso_dir), '--main', str(run_dir), '--json')
        self.assertEqual(stale_aud.returncode, 1, stale_aud.stdout)
        iso_chk = next(c for c in json.loads(stale_aud.stdout)['checks'] if c['name'] == 'isolated')
        self.assertEqual(iso_chk['status'], 'FAIL')
        self.assertIn('isolated_from_sha', iso_chk['detail'])

        # An isolated capture that records no source (setIsolated(true), no digest) fails the same way:
        # nothing shows which old capture its stages were fed from.
        subprocess.run([node, str(new_ts), str(iso_dir / 'checkpoints.json'), str(iso_dir / 'inputs.jsonl'),
                        str(iso_dir / 'new.jsonl'), '--isolated'], check=True, capture_output=True, text=True)
        self.assertNotIn('isolated_from_sha', json.loads(Path(f'{iso_dir}/new.jsonl.meta.json').read_text(encoding='utf-8')))
        self.run_tool('join.py', str(iso_dir / 'old.jsonl'), str(iso_dir / 'new.jsonl'),
                      '--contract', str(iso_dir / 'checkpoints.json'), '--inputs', str(iso_dir / 'inputs.jsonl'),
                      '--split-stages', '-o', str(iso_dir / 'sweep.jsonl'))
        bare_fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{iso_dir}/sweep.jsonl.meta.json',
                                  str(iso_dir / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (iso_dir / 'fingerprint.json').write_text(bare_fp.stdout, encoding='utf-8')
        self._write_groups_from_fp(json.loads(bare_fp.stdout), iso_dir / 'groups.json')
        bare_aud = self.run_tool('audit.py', str(iso_dir), '--main', str(run_dir), '--json')
        self.assertEqual(bare_aud.returncode, 1, bare_aud.stdout)
        bare_chk = next(c for c in json.loads(bare_aud.stdout)['checks'] if c['name'] == 'isolated')
        self.assertEqual(bare_chk['status'], 'FAIL')
        self.assertIn('isolated_from_sha is missing', bare_chk['detail'])

    def test_verify_cmd_ts_old_side_catches_not_localized(self) -> None:
        node = pinned_node()
        inputs = self.write_jsonl('ts_loc_in.jsonl', [
            {'id': 'i1', 'x': 10},
            {'id': 'i2', 'x': 20},
            {'id': 'i3', 'x': 30},
        ])
        contract_path = self.root / 'ts_loc.json'
        contract_path.write_text(json.dumps({
            'entry': 'ts.run',
            'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 'ts.s1', 'why': 'First stage'},
                {'name': 's2', 'target': 'ts.s2', 'why': 'Second stage'},
            ],
        }), encoding='utf-8')

        # Leaky harness: s2 updates shared state read by s1 on the next input.
        # Forwarding checkpoint()'s return value lets live perturbation propagate into that state,
        # so verify.py --cmd must report NOT LOCALIZED on s2 (first diff appears at s1 on i2).
        leaky_ts = self.root / 'ts_leaky.ts'
        leaky_ts.write_text(textwrap.dedent(f'''
            import * as fs from "node:fs";
            import {{ begin, checkpoint, confirmEntry, end, finish, setContract, setInputs, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            const [, , cPath, iPath, oPath] = process.argv;
            setContract(cPath!);
            setInputs(iPath!);
            setOutput(oPath!);
            let sharedBias = 0;
            for (const line of fs.readFileSync(iPath!, "utf8").split("\\n").filter(Boolean)) {{
              const row = JSON.parse(line);
              begin(row.id);
              const raw1 = {{ v: row.x + sharedBias }};
              const a = checkpoint("s1", raw1) ?? raw1;
              const raw2 = {{ total: a.v * 2 }};
              const b = checkpoint("s2", raw2) ?? raw2;
              sharedBias = b.total;
              confirmEntry(true);
              end();
            }}
            finish();
        '''), encoding='utf-8')
        v_bad = self.run_tool(
            'verify.py', str(contract_path), str(inputs),
            '--cmd', f'{node} {leaky_ts} {{contract}} {{inputs}} {{out}}', '--json',
        )
        self.assertEqual(v_bad.returncode, 1, v_bad.stdout + v_bad.stderr)
        d_bad = json.loads(v_bad.stdout)
        by_name = {c['name']: c for c in d_bad['checkpoints']}
        self.assertEqual(by_name['s2']['status'], 'NOT LOCALIZED', d_bad)
        self.assertEqual(by_name['s2']['first_diff_stage'], 's1')
        self.assertEqual(by_name['s2']['example_id'], 'i2')

        # Clean harness (no shared state leak): verify.py --cmd reports OK on both stages.
        clean_ts = self.root / 'ts_clean.ts'
        clean_ts.write_text(
            leaky_ts.read_text(encoding='utf-8').replace('sharedBias = b.total;', '// no cross-input state'),
            encoding='utf-8',
        )
        v_ok = self.run_tool(
            'verify.py', str(contract_path), str(inputs),
            '--cmd', f'{node} {clean_ts} {{contract}} {{inputs}} {{out}}', '--json',
        )
        self.assertEqual(v_ok.returncode, 0, v_ok.stdout + v_ok.stderr)
        self.assertTrue(all(c['status'] == 'OK' for c in json.loads(v_ok.stdout)['checkpoints']))

    def test_verify_cmd_swift_old_side_catches_not_localized(self) -> None:
        build_dir = self._swift_test_cache_dir()
        mod_cache = build_dir / 'module-cache'
        mod_cache.mkdir(parents=True, exist_ok=True)
        record_swift = CHECKPOINTS / 'record.swift'

        inputs = self.write_jsonl('swift_loc_in.jsonl', [
            {'id': 'i1', 'x': 10},
            {'id': 'i2', 'x': 20},
            {'id': 'i3', 'x': 30},
        ])
        contract_path = self.root / 'swift_loc.json'
        contract_path.write_text(json.dumps({
            'entry': 'SwiftLoc.run',
            'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 's1', 'why': 'First stage'},
                {'name': 's2', 'target': 's2', 'why': 'Second stage'},
            ],
        }), encoding='utf-8')

        def compile_swift(name: str, src_text: str) -> Path:
            src_path = self.root / f'{name}.swift'
            src_path.write_text(textwrap.dedent(src_text), encoding='utf-8')
            key = hashlib.sha256(record_swift.read_bytes() + src_path.read_bytes()).hexdigest()[:16]
            binary = build_dir / f'{name}-{key}'
            if not binary.is_file():
                comp = subprocess.run(
                    ['swiftc', '-module-cache-path', str(mod_cache), str(record_swift), str(src_path), '-o', str(binary)],
                    capture_output=True, text=True,
                )
                self.assertEqual(comp.returncode, 0, comp.stderr)
            return binary

        # Leaky harness: s2 updates sharedBias read by s1 on the next input.
        # Forwarding rec.checkpoint()'s return value lets live perturbation propagate into sharedBias,
        # so verify.py --cmd must report NOT LOCALIZED on s2 (first diff at s1 on i2).
        leaky_src = '''
            import Foundation
            @main
            struct SwiftLeaky {
                static func main() throws {
                    let args = CommandLine.arguments
                    let rec = CheckpointRecorder.shared
                    _ = try rec.setContract(args[1])
                    _ = try rec.setInputs(args[2])
                    try rec.setOutput(args[3])
                    var sharedBias = 0
                    let text = try String(contentsOfFile: args[2], encoding: .utf8)
                    for line in text.split(separator: "\\n", omittingEmptySubsequences: true) {
                        let row = try JSONSerialization.jsonObject(with: Data(line.utf8)) as! [String: Any]
                        let id = row["id"] as! String
                        let x = row["x"] as! Int
                        rec.begin(id)
                        let a: [String: Int] = rec.checkpoint("s1", ["v": x + sharedBias])
                        let b: [String: Int] = rec.checkpoint("s2", ["total": (a["v"] ?? 0) * 2])
                        sharedBias = b["total"] ?? -1
                        rec.confirmEntry(true)
                        _ = try rec.end()
                    }
                    try rec.finish()
                }
            }
        '''
        leaky_bin = compile_swift('swift_leaky', leaky_src)
        v_bad = self.run_tool(
            'verify.py', str(contract_path), str(inputs),
            '--cmd', f'{leaky_bin} {{contract}} {{inputs}} {{out}}', '--json',
        )
        self.assertEqual(v_bad.returncode, 1, v_bad.stdout + v_bad.stderr)
        d_bad = json.loads(v_bad.stdout)
        by_name = {c['name']: c for c in d_bad['checkpoints']}
        self.assertEqual(by_name['s2']['status'], 'NOT LOCALIZED', d_bad)
        self.assertEqual(by_name['s2']['first_diff_stage'], 's1')
        self.assertEqual(by_name['s2']['example_id'], 'i2')

        # Clean harness (no cross-input shared state): verify.py --cmd reports OK on both stages.
        clean_bin = compile_swift(
            'swift_clean',
            leaky_src.replace('sharedBias = b["total"] ?? -1', '// no cross-input state'),
        )
        v_ok = self.run_tool(
            'verify.py', str(contract_path), str(inputs),
            '--cmd', f'{clean_bin} {{contract}} {{inputs}} {{out}}', '--json',
        )
        self.assertEqual(v_ok.returncode, 0, v_ok.stdout + v_ok.stderr)
        self.assertTrue(all(c['status'] == 'OK' for c in json.loads(v_ok.stdout)['checkpoints']))

    def test_checkpoints_kotlin_old_side_end_to_end(self) -> None:
        java_bin, old_jar = self._compile_kotlin_harness('old_billing_kt', '''
            import java.io.File
            import java.util.UUID

            class OrderError(message: String) : Exception(message)

            fun parseOrder(o: Map<String, JsonValue>): Map<String, Any?> {
                val qty = o["qty"]!!.asInt()
                val price = o["price"]!!.asInt()
                if (qty <= 0) throw OrderError("invalid qty")
                return mapOf(
                    "sub" to qty * price,
                    "vip" to (o["vip"]?.asBool() ?: false),
                    "tax_exempt" to (o["tax_exempt"]?.asBool() ?: false),
                    "debug_id" to UUID.randomUUID().toString(),
                )
            }
            fun applyDiscount(d: Map<String, Any?>): Map<String, Any?> {
                val sub = (d["sub"] as? Int) ?: 0
                val vip = (d["vip"] as? Boolean) ?: false
                return d + ("after_disc" to if (vip) (sub * 90) / 100 else sub)
            }
            fun computeTotal(d: Map<String, Any?>): Map<String, Any?> {
                val after = (d["after_disc"] as? Int) ?: 0
                val exempt = (d["tax_exempt"] as? Boolean) ?: false
                return mapOf("total" to if (exempt) after else (after * 110) / 100)
            }
            fun runOrder(o: Map<String, JsonValue>): Map<String, Any?> = computeTotal(applyDiscount(parseOrder(o)))

            fun main(args: Array<String>) {
                val cPath = args[0]
                val iPath = args[1]
                val oPath = args[2]
                val rec = CheckpointRecorder.shared
                rec.setContract(cPath)
                rec.setInputs(iPath)
                rec.setOutput(oPath)
                for (line in File(iPath).readLines().filter { it.isNotBlank() }) {
                    val row = parseJson(line).asObject()
                    val id = row["id"]!!.asString()
                    val order = row["order"]!!.asObject()
                    rec.begin(id)
                    var stagedTotal: Int? = null
                    var stagedErr: String? = null
                    try {
                        val p = rec.stage("parse") { parseOrder(order) }
                        val disc = rec.stage("discount") { applyDiscount(p) }
                        val tot = rec.stage("total") { computeTotal(disc) }
                        stagedTotal = tot["total"] as? Int
                    } catch (e: Throwable) {
                        stagedErr = errorText(e)
                        if (!rec.hasError) rec.checkpoint("__entry__", null, error = stagedErr)
                    }
                    var directTotal: Int? = null
                    var directErr: String? = null
                    try {
                        directTotal = runOrder(order)["total"] as? Int
                    } catch (e: Throwable) {
                        directErr = errorText(e)
                    }
                    rec.confirmEntry(stagedErr == directErr && stagedTotal == directTotal)
                    rec.end()
                }
                rec.finish()
            }
        ''')

        run_dir = self.root / 'kotlin_old_run'
        run_dir.mkdir()
        inputs = self.write_jsonl('kotlin_old_run/inputs.jsonl', [
            {'id': 'k-1', 'tags': ['normal'], 'order': {'qty': 2, 'price': 100, 'vip': False}},
            {'id': 'k-2', 'tags': ['normal'], 'order': {'qty': 5, 'price': 50, 'vip': False}},
            {'id': 'k-3', 'tags': ['vip'], 'order': {'qty': 3, 'price': 100, 'vip': True}},
            {'id': 'k-4', 'tags': ['vip'], 'order': {'qty': 4, 'price': 200, 'vip': True}},
            {'id': 'k-5', 'tags': ['tax_bug'], 'order': {'qty': 10, 'price': 100, 'vip': False, 'tax_exempt': True}},
            {'id': 'k-6', 'tags': ['tax_bug'], 'order': {'qty': 6, 'price': 150, 'vip': False, 'tax_exempt': True}},
            {'id': 'k-7', 'tags': ['bad'], 'order': {'qty': -1, 'price': 100, 'vip': False}},
        ])
        contract_path = run_dir / 'checkpoints.json'
        contract = {
            'entry': 'OldBillingKt.runOrder',
            'input': 'order',
            'checkpoints': [
                {'name': 'parse', 'target': 'parseOrder', 'why': 'Validates qty and computes subtotal'},
                {'name': 'discount', 'target': 'applyDiscount', 'why': 'Applies VIP discount'},
                {'name': 'total', 'target': 'computeTotal', 'why': 'Adds tax to discounted subtotal'},
            ],
        }
        contract_path.write_text(json.dumps(contract), encoding='utf-8')
        old_cmd = f'{java_bin} -jar {old_jar} {{contract}} {{inputs}} {{out}}'

        # 1. verify.py --cmd catches UUID nondeterminism
        v_bad = self.run_tool('verify.py', str(contract_path), str(inputs), '--cmd', old_cmd, '--json')
        self.assertEqual(v_bad.returncode, 1)
        self.assertIn('NONDETERMINISTIC', [c['status'] for c in json.loads(v_bad.stdout)['checkpoints']])

        # 2. Ignore debug_id -> verify.py --cmd passes
        contract['ignore'] = ['debug_id']
        contract_path.write_text(json.dumps(contract), encoding='utf-8')
        v_ok = self.run_tool('verify.py', str(contract_path), str(inputs), '--cmd', old_cmd, '--json')
        self.assertEqual(v_ok.returncode, 0, v_ok.stdout + v_ok.stderr)

        # 3. Capture old side in Kotlin
        old_out = run_dir / 'old.jsonl'
        cap_old = subprocess.run([java_bin, '-jar', str(old_jar), str(contract_path), str(inputs), str(old_out)],
                                 capture_output=True, text=True)
        self.assertEqual(cap_old.returncode, 0, cap_old.stderr)
        old_meta = json.loads(Path(f'{old_out}.meta.json').read_text(encoding='utf-8'))
        self.assertEqual(old_meta['tool'], 'record.kt')

        # 4. New side in Kotlin with 2 planted bugs (discount + total) + isolated mode support
        _, new_jar = self._compile_kotlin_harness('new_billing_kt', '''
            import java.io.File

            class OrderError(message: String) : Exception(message)

            fun parseOrder(o: Map<String, JsonValue>): Map<String, Any?> {
                val qty = o["qty"]!!.asInt()
                val price = o["price"]!!.asInt()
                if (qty <= 0) throw OrderError("invalid qty")
                return mapOf(
                    "sub" to qty * price,
                    "vip" to (o["vip"]?.asBool() ?: false),
                    "tax_exempt" to (o["tax_exempt"]?.asBool() ?: false),
                )
            }
            fun applyDiscount(d: Map<String, Any?>): Map<String, Any?> {
                val sub = (d["sub"] as? Number)?.toInt() ?: 0
                val vip = (d["vip"] as? Boolean) ?: false
                return d + ("after_disc" to if (vip) (sub * 85) / 100 else sub)
            }
            fun computeTotal(d: Map<String, Any?>): Map<String, Any?> {
                val after = (d["after_disc"] as? Number)?.toInt() ?: 0
                return mapOf("total" to (after * 110) / 100)
            }

            fun main(args: Array<String>) {
                val cPath = args[0]
                val iPath = args[1]
                val oPath = args[2]
                val isoFlag = args.getOrNull(3)
                val isoPath = args.getOrNull(4)
                val rec = CheckpointRecorder.shared
                rec.setContract(cPath)
                rec.setInputs(iPath)
                if (isoFlag == "--isolated-from" && isoPath != null) rec.setIsolatedFrom(isoPath)
                if (isoFlag == "--isolated") rec.setIsolated(true)
                rec.setOutput(oPath)
                val isIso = isoFlag == "--isolated-from" || isoFlag == "--isolated"
                for (line in File(iPath).readLines().filter { it.isNotBlank() }) {
                    val row = parseJson(line).asObject()
                    val id = row["id"]!!.asString()
                    val order = row["order"]!!.asObject()
                    rec.begin(id)
                    try {
                        val p = rec.stage("parse", isolated = if (isIso) false else null, isolatedReason = if (isIso) "no earlier checkpoint" else null) { parseOrder(order) }
                        val disc = rec.stage("discount", isolated = if (isIso) false else null, isolatedReason = if (isIso) "top-level ignore" else null) { applyDiscount(p) }
                        rec.stage("total", isolated = if (isIso) false else null, isolatedReason = if (isIso) "top-level ignore" else null) { computeTotal(disc) }
                    } catch (e: Throwable) {
                        if (!rec.hasError) rec.checkpoint("__entry__", null, error = errorText(e))
                    }
                    if (!isIso) rec.confirmEntry(true)
                    rec.end()
                }
                rec.finish()
            }
        ''')
        new_out = run_dir / 'new.jsonl'
        cap_new = subprocess.run([java_bin, '-jar', str(new_jar), str(contract_path), str(inputs), str(new_out)],
                                 capture_output=True, text=True)
        self.assertEqual(cap_new.returncode, 0, cap_new.stderr)

        # 5. Join -> fingerprint -> groups -> audit PASS
        sweep = run_dir / 'sweep.jsonl'
        self.assertEqual(self.run_tool('join.py', str(old_out), str(new_out), '--contract', str(contract_path), '--inputs', str(inputs), '-o', str(sweep)).returncode, 0)
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{sweep}.meta.json', str(sweep)],
                            capture_output=True, text=True, check=True)
        (run_dir / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
        fp_data = json.loads(fp.stdout)
        self._write_groups_from_fp(fp_data, run_dir / 'groups.json')

        aud = self.run_tool('audit.py', str(run_dir))
        self.assertEqual(aud.returncode, 0, aud.stdout + aud.stderr)
        self.assertIn('AUDIT PASS (old-side coverage not recorded: record.kt', aud.stdout.splitlines()[-1])

        stages_by_id = {cid: g['key'].split(' | ', 1)[0] for g in fp_data['groups'] for cid in g['ids']}
        self.assertEqual(stages_by_id.get('k-3'), 'discount')
        self.assertEqual(stages_by_id.get('k-4'), 'discount')
        self.assertEqual(stages_by_id.get('k-5'), 'total')
        self.assertEqual(stages_by_id.get('k-6'), 'total')
        self.assertIn('k-7', fp_data['pass_ids'])

        # 6. Isolated sweep in Kotlin: honest passes, stale isolated_from_sha fails, bare setIsolated(true) fails
        iso_dir = self.root / 'kotlin_iso_run'
        shutil.copytree(run_dir, iso_dir)
        cap_iso = subprocess.run(
            [java_bin, '-jar', str(new_jar), str(iso_dir / 'checkpoints.json'), str(iso_dir / 'inputs.jsonl'),
             str(iso_dir / 'new.jsonl'), '--isolated-from', str(iso_dir / 'old.jsonl')],
            capture_output=True, text=True,
        )
        self.assertEqual(cap_iso.returncode, 0, cap_iso.stderr)
        self.assertEqual(self.run_tool('join.py', str(iso_dir / 'old.jsonl'), str(iso_dir / 'new.jsonl'),
                                       '--contract', str(iso_dir / 'checkpoints.json'), '--inputs', str(iso_dir / 'inputs.jsonl'),
                                       '--split-stages', '-o', str(iso_dir / 'sweep.jsonl')).returncode, 0)
        iso_fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{iso_dir}/sweep.jsonl.meta.json',
                                 str(iso_dir / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (iso_dir / 'fingerprint.json').write_text(iso_fp.stdout, encoding='utf-8')
        self._write_groups_from_fp(json.loads(iso_fp.stdout), iso_dir / 'groups.json')
        iso_aud = self.run_tool('audit.py', str(iso_dir), '--main', str(run_dir))
        self.assertEqual(iso_aud.returncode, 0, iso_aud.stdout + iso_aud.stderr)
        self.assertIn('old-side coverage not recorded: record.kt', iso_aud.stdout.splitlines()[-1])

        stale_old = self.root / 'stale_kotlin_old.jsonl'
        stale_old.write_bytes(old_out.read_bytes() + b'\n')
        subprocess.run(
            [java_bin, '-jar', str(new_jar), str(iso_dir / 'checkpoints.json'), str(iso_dir / 'inputs.jsonl'),
             str(iso_dir / 'new.jsonl'), '--isolated-from', str(stale_old)],
            check=True, capture_output=True, text=True,
        )
        self.run_tool('join.py', str(iso_dir / 'old.jsonl'), str(iso_dir / 'new.jsonl'),
                      '--contract', str(iso_dir / 'checkpoints.json'), '--inputs', str(iso_dir / 'inputs.jsonl'),
                      '--split-stages', '-o', str(iso_dir / 'sweep.jsonl'))
        stale_fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{iso_dir}/sweep.jsonl.meta.json',
                                   str(iso_dir / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (iso_dir / 'fingerprint.json').write_text(stale_fp.stdout, encoding='utf-8')
        self._write_groups_from_fp(json.loads(stale_fp.stdout), iso_dir / 'groups.json')
        stale_aud = self.run_tool('audit.py', str(iso_dir), '--main', str(run_dir), '--json')
        self.assertEqual(stale_aud.returncode, 1, stale_aud.stdout)
        iso_chk = next(c for c in json.loads(stale_aud.stdout)['checks'] if c['name'] == 'isolated')
        self.assertEqual(iso_chk['status'], 'FAIL')
        self.assertIn('isolated_from_sha', iso_chk['detail'])

        subprocess.run(
            [java_bin, '-jar', str(new_jar), str(iso_dir / 'checkpoints.json'), str(iso_dir / 'inputs.jsonl'),
             str(iso_dir / 'new.jsonl'), '--isolated'],
            check=True, capture_output=True, text=True,
        )
        self.assertNotIn('isolated_from_sha', json.loads(Path(f'{iso_dir}/new.jsonl.meta.json').read_text(encoding='utf-8')))
        self.run_tool('join.py', str(iso_dir / 'old.jsonl'), str(iso_dir / 'new.jsonl'),
                      '--contract', str(iso_dir / 'checkpoints.json'), '--inputs', str(iso_dir / 'inputs.jsonl'),
                      '--split-stages', '-o', str(iso_dir / 'sweep.jsonl'))
        bare_fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{iso_dir}/sweep.jsonl.meta.json',
                                  str(iso_dir / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (iso_dir / 'fingerprint.json').write_text(bare_fp.stdout, encoding='utf-8')
        self._write_groups_from_fp(json.loads(bare_fp.stdout), iso_dir / 'groups.json')
        bare_aud = self.run_tool('audit.py', str(iso_dir), '--main', str(run_dir), '--json')
        self.assertEqual(bare_aud.returncode, 1, bare_aud.stdout)
        bare_chk = next(c for c in json.loads(bare_aud.stdout)['checks'] if c['name'] == 'isolated')
        self.assertEqual(bare_chk['status'], 'FAIL')
        self.assertIn('isolated_from_sha is missing', bare_chk['detail'])

    def test_verify_cmd_kotlin_old_side_catches_not_localized(self) -> None:
        inputs = self.write_jsonl('kotlin_loc_in.jsonl', [
            {'id': 'i1', 'x': 10},
            {'id': 'i2', 'x': 20},
            {'id': 'i3', 'x': 30},
        ])
        contract_path = self.root / 'kotlin_loc.json'
        contract_path.write_text(json.dumps({
            'entry': 'KotlinLoc.run',
            'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 's1', 'why': 'First stage'},
                {'name': 's2', 'target': 's2', 'why': 'Second stage'},
            ],
        }), encoding='utf-8')

        leaky_src = '''
            import java.io.File
            fun main(args: Array<String>) {
                val rec = CheckpointRecorder.shared
                rec.setContract(args[0])
                rec.setInputs(args[1])
                rec.setOutput(args[2])
                var sharedBias = 0
                for (line in File(args[1]).readLines().filter { it.isNotBlank() }) {
                    val row = parseJson(line).asObject()
                    val id = row["id"]!!.asString()
                    val x = row["x"]!!.asInt()
                    rec.begin(id)
                    val a = rec.checkpoint("s1", mapOf("v" to (x + sharedBias)))
                    val b = rec.checkpoint("s2", mapOf("total" to (((a["v"] as? Int) ?: 0) * 2)))
                    sharedBias = (b["total"] as? Int) ?: -1
                    rec.confirmEntry(true)
                    rec.end()
                }
                rec.finish()
            }
        '''
        java_bin, leaky_jar = self._compile_kotlin_harness('kotlin_leaky', leaky_src)
        v_bad = self.run_tool(
            'verify.py', str(contract_path), str(inputs),
            '--cmd', f'{java_bin} -jar {leaky_jar} {{contract}} {{inputs}} {{out}}', '--json',
        )
        self.assertEqual(v_bad.returncode, 1, v_bad.stdout + v_bad.stderr)
        d_bad = json.loads(v_bad.stdout)
        by_name = {c['name']: c for c in d_bad['checkpoints']}
        self.assertEqual(by_name['s2']['status'], 'NOT LOCALIZED', d_bad)
        self.assertEqual(by_name['s2']['first_diff_stage'], 's1')
        self.assertEqual(by_name['s2']['example_id'], 'i2')

        _, clean_jar = self._compile_kotlin_harness(
            'kotlin_clean',
            leaky_src.replace('sharedBias = (b["total"] as? Int) ?: -1', '// no cross-input state'),
        )
        v_ok = self.run_tool(
            'verify.py', str(contract_path), str(inputs),
            '--cmd', f'{java_bin} -jar {clean_jar} {{contract}} {{inputs}} {{out}}', '--json',
        )
        self.assertEqual(v_ok.returncode, 0, v_ok.stdout + v_ok.stderr)
        d_ok = json.loads(v_ok.stdout)
        self.assertTrue(all(c['status'] == 'OK' for c in d_ok['checkpoints']))
        self.assertTrue(all(c['perturbation'] == 'live' for c in d_ok['checkpoints']))

    def test_record_kt_resolved_path_recapture(self) -> None:
        java_bin, jar = self._compile_kotlin_harness('kotlin_rel_abs', '''
            import java.io.File
            fun main(args: Array<String>) {
                val baseDir = File(args[0])
                val relOut1 = "sub/out1.jsonl"
                val absOut1 = File(baseDir, relOut1).absolutePath
                val relOut2 = "sub/out2.jsonl"
                val absOut2 = File(baseDir, relOut2).absolutePath
                val rec = CheckpointRecorder.shared
                rec.setContract(args[1])
                rec.setInputs(args[2])

                // 1. setOutput with relative path, then end() with default and end() with absolute spelling
                rec.setOutput(relOut1)
                rec.begin("r-1")
                rec.checkpoint("s", 1)
                rec.confirmEntry(true)
                rec.end()
                rec.begin("r-2")
                rec.checkpoint("s", 2)
                rec.confirmEntry(true)
                rec.end(absOut1)
                rec.finish()

                // 2. No setOutput: end(rel) followed by end(abs) must append, not overwrite
                rec.setOutput(null)
                rec.begin("r-3")
                rec.checkpoint("s", 3)
                rec.confirmEntry(true)
                rec.end(relOut2)
                rec.begin("r-4")
                rec.checkpoint("s", 4)
                rec.confirmEntry(true)
                rec.end(absOut2)

                // 3. Re-calling setOutput with absolute spelling truncates for a fresh run
                if (args.getOrNull(3) == "--recapture") {
                    rec.setOutput(absOut1)
                    rec.begin("r-fresh")
                    rec.checkpoint("s", 99)
                    rec.confirmEntry(true)
                    rec.end(relOut1)
                    rec.finish()
                }
            }
        ''')
        sub = self.root / 'sub'
        sub.mkdir()
        contract = self.root / 'rel_abs.json'
        contract.write_text(json.dumps({
            'entry': 't.run', 'input': 'x',
            'checkpoints': [{'name': 's', 'target': 't.s', 'why': 'stage'}],
        }), encoding='utf-8')
        inp = self.write_jsonl('rel_abs_in.jsonl', [{'id': 'r-1', 'x': 1}])

        p1 = subprocess.run([java_bin, '-jar', str(jar), str(self.root), str(contract), str(inp)],
                            cwd=str(self.root), capture_output=True, text=True)
        self.assertEqual(p1.returncode, 0, p1.stdout + p1.stderr)
        ids1 = [json.loads(l)['id'] for l in (sub / 'out1.jsonl').read_text(encoding='utf-8').splitlines()]
        ids2 = [json.loads(l)['id'] for l in (sub / 'out2.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual(ids1, ['r-1', 'r-2'])
        self.assertEqual(ids2, ['r-3', 'r-4'])

        p2 = subprocess.run([java_bin, '-jar', str(jar), str(self.root), str(contract), str(inp), '--recapture'],
                            cwd=str(self.root), capture_output=True, text=True)
        self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
        ids_fresh = [json.loads(l)['id'] for l in (sub / 'out1.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual(ids_fresh, ['r-fresh'])

        # 4. Symlinked parent directory: writing via real dir then symlink dir must append, not overwrite
        link_sub = self.root / 'link_sub'
        link_sub.symlink_to(sub, target_is_directory=True)
        _, sym_jar = self._compile_kotlin_harness('kotlin_symlink_key', '''
            fun main(args: Array<String>) {
                val rec = CheckpointRecorder.shared
                rec.setContract(args[0])
                rec.setInputs(args[1])
                rec.setOutput(args[2])
                rec.begin("s-1")
                rec.checkpoint("s", 1)
                rec.confirmEntry(true)
                rec.end(args[2])
                rec.begin("s-2")
                rec.checkpoint("s", 2)
                rec.confirmEntry(true)
                rec.end(args[3])
                rec.finish()
            }
        ''')
        sym_p = subprocess.run(
            [java_bin, '-jar', str(sym_jar), str(contract), str(inp), 'sub/sym_out.jsonl', 'link_sub/sym_out.jsonl'],
            cwd=str(self.root), capture_output=True, text=True,
        )
        self.assertEqual(sym_p.returncode, 0, sym_p.stdout + sym_p.stderr)
        sym_ids = [json.loads(l)['id'] for l in (sub / 'sym_out.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual(sym_ids, ['s-1', 's-2'])

        # 5. outer/link/../capture.jsonl when outer/link -> dirA/real_dir resolves to dirA/capture.jsonl
        dir_a = self.root / 'kt_dirA'
        real_dir = dir_a / 'real_dir'
        real_dir.mkdir(parents=True)
        outer = self.root / 'kt_outer'
        outer.mkdir()
        (outer / 'link').symlink_to(real_dir, target_is_directory=True)
        sym_p2 = subprocess.run(
            [java_bin, '-jar', str(sym_jar), str(contract), str(inp),
             'kt_outer/link/../capture.jsonl', str(dir_a / 'capture.jsonl')],
            cwd=str(self.root), capture_output=True, text=True,
        )
        self.assertEqual(sym_p2.returncode, 0, sym_p2.stdout + sym_p2.stderr)
        sym_ids2 = [json.loads(l)['id'] for l in (dir_a / 'capture.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual(sym_ids2, ['s-1', 's-2'])

    def test_audit_requires_coverage_on_path_verify_even_when_tool_edited(self) -> None:
        # R1 regression: a Python --path capture without coverage must fail audit even if its
        # sidecar's "tool" field is removed or changed to "record.ts".
        src = 'def s1(x):\n    return x + 1\ndef run(x):\n    return s1(x)\n'
        pkg = self.write_pkg('cov_pkg', {'cp/__init__.py': src})
        run_dir = self.root / 'cov_run'
        run_dir.mkdir()
        inp = self.write_jsonl('cov_run/inputs.jsonl', [{'id': 'c1', 'x': 1}, {'id': 'c2', 'x': 2}])
        contract = run_dir / 'checkpoints.json'
        contract.write_text(json.dumps({
            'entry': 'cp.run', 'input': 'x',
            'checkpoints': [{'name': 's1', 'target': 'cp.s1', 'why': 'Adds one'}],
        }), encoding='utf-8')
        self.assertEqual(self.run_tool('verify.py', str(contract), str(inp), '--path', str(pkg)).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inp), '--path', str(pkg), '--no-coverage', '-o', str(run_dir / 'old.jsonl')).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inp), '--path', str(pkg), '-o', str(run_dir / 'new.jsonl')).returncode, 0)
        self.assertEqual(self.run_tool('join.py', str(run_dir / 'old.jsonl'), str(run_dir / 'new.jsonl'),
                                       '--contract', str(contract), '--inputs', str(inp), '-o', str(run_dir / 'sweep.jsonl')).returncode, 0)
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{run_dir}/sweep.jsonl.meta.json',
                             str(run_dir / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (run_dir / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
        self._write_groups_from_fp(json.loads(fp.stdout), run_dir / 'groups.json')

        for label, mutate in (
            ('removed_tool', lambda m: m.pop('tool', None)),
            ('spoofed_record_ts', lambda m: m.__setitem__('tool', 'record.ts')),
        ):
            copy_dir = self.root / f'cov_{label}'
            shutil.copytree(run_dir, copy_dir)
            meta_p = copy_dir / 'old.jsonl.meta.json'
            meta = json.loads(meta_p.read_text(encoding='utf-8'))
            mutate(meta)
            meta_p.write_text(json.dumps(meta, indent=2, sort_keys=True) + '\n', encoding='utf-8')
            aud = self.run_tool('audit.py', str(copy_dir), '--json')
            self.assertEqual(aud.returncode, 1, f'{label} unexpectedly passed:\n{aud.stdout}')
            chk = next(c for c in json.loads(aud.stdout)['checks'] if c['name'] == 'old_capture')
            self.assertEqual(chk['status'], 'FAIL', chk)
            self.assertIn('coverage', chk['detail'])

    def test_verify_reports_live_vs_recorded_perturbation_per_checkpoint(self) -> None:
        node = pinned_node()
        inputs = self.write_jsonl('pm_in.jsonl', [{'id': 'p1', 'x': 3}, {'id': 'p2', 'x': 5}])
        contract_path = self.root / 'pm.json'
        contract_path.write_text(json.dumps({
            'entry': 'pm.run', 'input': 'x',
            'checkpoints': [
                {'name': 'plain', 'target': 'pm.plain', 'why': 'Plain JSON object (live)'},
                {'name': 'boxed', 'target': 'pm.boxed', 'why': 'Class instance (recorded-only fallback)'},
            ],
        }), encoding='utf-8')

        ts_drv = self.root / 'pm_drv.ts'
        ts_drv.write_text(textwrap.dedent(f'''
            import * as fs from "node:fs";
            import {{ begin, checkpoint, confirmEntry, end, finish, setContract, setInputs, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            class Box {{ v: number; constructor(v: number) {{ this.v = v; }} }}
            const [, , cPath, iPath, oPath] = process.argv;
            setContract(cPath!);
            setInputs(iPath!);
            setOutput(oPath!);
            for (const line of fs.readFileSync(iPath!, "utf8").split("\\n").filter(Boolean)) {{
              const row = JSON.parse(line);
              begin(row.id);
              const a = checkpoint("plain", {{ n: row.x + 1 }});
              checkpoint("boxed", new Box(a.n * 2));
              confirmEntry(true);
              end();
            }}
            finish();
        '''), encoding='utf-8')
        v = self.run_tool('verify.py', str(contract_path), str(inputs),
                          '--cmd', f'{node} {ts_drv} {{contract}} {{inputs}} {{out}}', '--json')
        self.assertEqual(v.returncode, 0, v.stdout + v.stderr)
        data = json.loads(v.stdout)
        by_name = {c['name']: c for c in data['checkpoints']}
        self.assertEqual(by_name['plain'].get('perturbation'), 'live', data)
        self.assertEqual(by_name['boxed'].get('perturbation'), 'recorded', data)
        self.assertIn('localized', by_name['plain']['detail'])
        self.assertIn('recorded-only', by_name['boxed']['detail'])

        stamp = json.loads(Path(f'{contract_path}.verified.json').read_text(encoding='utf-8'))
        stamp_by_name = {c['name']: c for c in stamp['checkpoints']}
        self.assertEqual(stamp_by_name['plain'].get('perturbation'), 'live', stamp)
        self.assertEqual(stamp_by_name['boxed'].get('perturbation'), 'recorded', stamp)

        # Same check for Swift: plain [String: Int] is live, custom struct Box falls back to recorded.
        build_dir = self._swift_test_cache_dir()
        mod_cache = build_dir / 'module-cache'
        mod_cache.mkdir(parents=True, exist_ok=True)
        record_swift = CHECKPOINTS / 'record.swift'
        swift_src = self.root / 'pm_swift.swift'
        swift_src.write_text(textwrap.dedent('''
            import Foundation
            struct Box { let v: Int }
            @main
            struct PmSwift {
                static func main() throws {
                    let args = CommandLine.arguments
                    let rec = CheckpointRecorder.shared
                    _ = try rec.setContract(args[1])
                    _ = try rec.setInputs(args[2])
                    try rec.setOutput(args[3])
                    let text = try String(contentsOfFile: args[2], encoding: .utf8)
                    for line in text.split(separator: "\\n", omittingEmptySubsequences: true) {
                        let row = try JSONSerialization.jsonObject(with: Data(line.utf8)) as! [String: Any]
                        let id = row["id"] as! String
                        let x = row["x"] as! Int
                        rec.begin(id)
                        let a: [String: Int] = rec.checkpoint("plain", ["n": x + 1])
                        rec.checkpoint("boxed", Box(v: (a["n"] ?? 0) * 2))
                        rec.confirmEntry(true)
                        _ = try rec.end()
                    }
                    try rec.finish()
                }
            }
        '''), encoding='utf-8')
        key = hashlib.sha256(record_swift.read_bytes() + swift_src.read_bytes()).hexdigest()[:16]
        swift_bin = build_dir / f'pm-swift-{key}'
        if not swift_bin.is_file():
            comp = subprocess.run(
                ['swiftc', '-module-cache-path', str(mod_cache), str(record_swift), str(swift_src), '-o', str(swift_bin)],
                capture_output=True, text=True,
            )
            self.assertEqual(comp.returncode, 0, comp.stderr)
        vs = self.run_tool('verify.py', str(contract_path), str(inputs),
                           '--cmd', f'{swift_bin} {{contract}} {{inputs}} {{out}}', '--json')
        self.assertEqual(vs.returncode, 0, vs.stdout + vs.stderr)
        s_by_name = {c['name']: c for c in json.loads(vs.stdout)['checkpoints']}
        self.assertEqual(s_by_name['plain'].get('perturbation'), 'live')
        self.assertEqual(s_by_name['boxed'].get('perturbation'), 'recorded')

    def test_record_ts_and_swift_per_checkpoint_isolation_and_old_loader(self) -> None:
        # In isolated/ with record.ts, s2 is fed from isolated/old.jsonl via loadOldCapture (isolated),
        # while s1 differs on every input in run/ and directed/. Because s2 IS isolated, handback must PASS;
        # when s2 is marked isolated: false, handback must FAIL naming s2.
        node = pinned_node()
        work = self.root / 'ts_iso_work'
        old_pkg = self.write_pkg('iso_old_py', {
            'm/__init__.py': 'def s1(x):\n    return {"v": x + 1}\ndef s2(d):\n    return {"out": d["v"] * 2}\ndef run(x):\n    return s2(s1(x))\n',
        })
        new_ts = self.root / 'iso_new.ts'
        new_ts.write_text(textwrap.dedent(f'''
            import * as fs from "node:fs";
            import {{ begin, checkpoint, confirmEntry, end, finish, loadOldCapture, setContract, setInputs, setIsolatedFrom, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            const [, , cPath, iPath, oPath, isoFlag, isoPath, forceUniso] = process.argv;
            setContract(cPath!);
            setInputs(iPath!);
            const oldCap = isoFlag === "--isolated-from" && isoPath ? loadOldCapture(isoPath) : null;
            if (isoFlag === "--isolated-from" && isoPath) setIsolatedFrom(isoPath);
            setOutput(oPath!);
            for (const line of fs.readFileSync(iPath!, "utf8").split("\\n").filter(Boolean)) {{
              const row = JSON.parse(line);
              begin(row.id);
              // s1 has a bug on every input (x + 100 instead of x + 1)
              const a = checkpoint("s1", {{ v: row.x + 100 }}, null, oldCap ? {{ isolated: false, isolatedReason: "no earlier checkpoint" }} : undefined);
              let s2In = a;
              let s2Opts: {{ isolated?: boolean; isolatedReason?: string }} | undefined = undefined;
              if (oldCap) {{
                if (forceUniso === "1") {{
                  s2Opts = {{ isolated: false, isolatedReason: "forced unisolated" }};
                }} else {{
                  const prev = oldCap.get(row.id, "s1");
                  if (prev.ok) {{ s2In = prev.value as {{ v: number }}; s2Opts = {{ isolated: true }}; }}
                  else s2Opts = {{ isolated: false, isolatedReason: prev.reason }};
                }}
              }}
              checkpoint("s2", {{ out: s2In.v * 2 }}, null, s2Opts);
              if (!oldCap) confirmEntry(true);
              end();
            }}
            finish();
        '''), encoding='utf-8')

        def build(folder: Path, rows: list[dict], *, iso_from: Path | None = None, force_uniso: bool = False) -> None:
            folder.mkdir(parents=True)
            inp = self.write_jsonl(str(folder / 'inputs.jsonl'), rows)
            contract = folder / 'checkpoints.json'
            contract.write_text(json.dumps({
                'entry': 'm.run', 'input': 'x',
                'checkpoints': [
                    {'name': 's1', 'target': 'm.s1', 'why': 'Adds one'},
                    {'name': 's2', 'target': 'm.s2', 'why': 'Doubles'},
                ],
            }), encoding='utf-8')
            self.assertEqual(self.run_tool('verify.py', str(contract), str(inp), '--path', str(old_pkg)).returncode, 0)
            self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inp), '--path', str(old_pkg), '-o', str(folder / 'old.jsonl')).returncode, 0)
            cmd = [node, str(new_ts), str(contract), str(inp), str(folder / 'new.jsonl')]
            if iso_from is not None:
                cmd += ['--isolated-from', str(iso_from), '1' if force_uniso else '0']
            proc = subprocess.run(cmd, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            join_args = ['join.py', str(folder / 'old.jsonl'), str(folder / 'new.jsonl'),
                         '--contract', str(contract), '--inputs', str(inp), '-o', str(folder / 'sweep.jsonl')]
            if iso_from is not None:
                join_args.append('--split-stages')
            self.assertEqual(self.run_tool(*join_args).returncode, 0)
            fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{folder}/sweep.jsonl.meta.json',
                                 str(folder / 'sweep.jsonl')], capture_output=True, text=True, check=True)
            (folder / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
            self._write_groups_from_fp(json.loads(fp.stdout), folder / 'groups.json')

        rows = [{'id': 'r1', 'x': 1}, {'id': 'r2', 'x': 2}]
        build(work / 'run', rows)
        build(work / 'isolated', rows, iso_from=work / 'run' / 'old.jsonl', force_uniso=False)
        build(work / 'directed', [{'id': 'd1', 'x': 5}])

        ok = self.run_tool('audit.py', '--handback', str(work), '--json')
        self.assertEqual(ok.returncode, 0, ok.stdout)
        notes = [(c['status'], c['detail']) for c in json.loads(ok.stdout)['checks'] if c['name'] == 'not_isolated']
        self.assertEqual(notes, [('NOTE', 's1 (no earlier checkpoint)')])

        # When s2 is marked isolated: false, handback must FAIL naming s2 (never compared on same input).
        shutil.rmtree(work / 'isolated')
        build(work / 'isolated', rows, iso_from=work / 'run' / 'old.jsonl', force_uniso=True)
        bad = self.run_tool('audit.py', '--handback', str(work), '--json')
        self.assertEqual(bad.returncode, 1, bad.stdout)
        chk = next(c for c in json.loads(bad.stdout)['checks'] if c['name'] == 'not_isolated')
        self.assertEqual(chk['status'], 'FAIL')
        self.assertIn('s2', chk['detail'])

    def test_audit_requires_explicit_isolated_true_in_jsonl_not_sidecar_list(self) -> None:
        # (a) Adding "not_isolated": [] to a sidecar by hand must NOT make unmarked later stages
        # count as isolated: audit must require explicit isolated: true in the hash-checked JSONL.
        node = pinned_node()
        work = self.root / 'unmarked_iso_work'
        old_pkg = self.write_pkg('unmarked_old_py', {
            'm/__init__.py': 'def s1(x):\n    return {"v": x + 1}\ndef s2(d):\n    return {"out": d["v"] * 2}\ndef run(x):\n    return s2(s1(x))\n',
        })
        new_ts = self.root / 'unmarked_new.ts'
        new_ts.write_text(textwrap.dedent(f'''
            import * as fs from "node:fs";
            import {{ begin, checkpoint, confirmEntry, end, finish, setContract, setInputs, setIsolatedFrom, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            const [, , cPath, iPath, oPath, isoPath] = process.argv;
            setContract(cPath!);
            setInputs(iPath!);
            if (isoPath) setIsolatedFrom(isoPath);
            setOutput(oPath!);
            for (const line of fs.readFileSync(iPath!, "utf8").split("\\n").filter(Boolean)) {{
              const row = JSON.parse(line);
              begin(row.id);
              // Neither s1 nor s2 is marked isolated: true; s1 differs on every input.
              const a = checkpoint("s1", {{ v: row.x + 100 }});
              checkpoint("s2", {{ out: a.v * 2 }});
              if (!isoPath) confirmEntry(true);
              end();
            }}
            finish();
        '''), encoding='utf-8')

        def build(folder: Path, rows: list[dict], *, iso_from: Path | None = None) -> None:
            folder.mkdir(parents=True)
            inp = self.write_jsonl(str(folder / 'inputs.jsonl'), rows)
            contract = folder / 'checkpoints.json'
            contract.write_text(json.dumps({
                'entry': 'm.run', 'input': 'x',
                'checkpoints': [
                    {'name': 's1', 'target': 'm.s1', 'why': 'Adds one'},
                    {'name': 's2', 'target': 'm.s2', 'why': 'Doubles'},
                ],
            }), encoding='utf-8')
            self.assertEqual(self.run_tool('verify.py', str(contract), str(inp), '--path', str(old_pkg)).returncode, 0)
            self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inp), '--path', str(old_pkg), '-o', str(folder / 'old.jsonl')).returncode, 0)
            cmd = [node, str(new_ts), str(contract), str(inp), str(folder / 'new.jsonl')]
            if iso_from is not None:
                cmd.append(str(iso_from))
            self.assertEqual(subprocess.run(cmd, capture_output=True, text=True).returncode, 0)
            join_args = ['join.py', str(folder / 'old.jsonl'), str(folder / 'new.jsonl'),
                         '--contract', str(contract), '--inputs', str(inp), '-o', str(folder / 'sweep.jsonl')]
            if iso_from is not None:
                join_args.append('--split-stages')
            self.assertEqual(self.run_tool(*join_args).returncode, 0)
            fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{folder}/sweep.jsonl.meta.json',
                                 str(folder / 'sweep.jsonl')], capture_output=True, text=True, check=True)
            (folder / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
            self._write_groups_from_fp(json.loads(fp.stdout), folder / 'groups.json')

        rows = [{'id': 'r1', 'x': 1}, {'id': 'r2', 'x': 2}]
        build(work / 'run', rows)
        build(work / 'isolated', rows, iso_from=work / 'run' / 'old.jsonl')
        build(work / 'directed', [{'id': 'd1', 'x': 5}])

        # Hand-edit sidecar to have "not_isolated": [] — audit must STILL fail naming s2.
        meta_p = work / 'isolated' / 'new.jsonl.meta.json'
        meta = json.loads(meta_p.read_text(encoding='utf-8'))
        meta['not_isolated'] = []
        meta_p.write_text(json.dumps(meta, indent=2, sort_keys=True) + '\n', encoding='utf-8')

        res = self.run_tool('audit.py', '--handback', str(work), '--json')
        self.assertEqual(res.returncode, 1, res.stdout)
        chk = next(c for c in json.loads(res.stdout)['checks'] if c['name'] == 'not_isolated')
        self.assertEqual(chk['status'], 'FAIL')
        self.assertIn('s2', chk['detail'])

    def test_audit_rejects_deleted_or_changed_perturbation_in_stamp(self) -> None:
        # (b) Deleting every perturbation field or altering it in .verified.json must fail verify_recheck
        # with stamp disagreement in BOTH --path and --cmd modes (each starting from a passing baseline).
        node = pinned_node()
        src = 'def s1(x):\n    return x + 1\ndef run(x):\n    return s1(x)\n'
        pkg = self.write_pkg('pert_stamp_pkg', {'ps/__init__.py': src})
        py_dir = self.root / 'ps_py_run'
        py_dir.mkdir()
        inp_py = self.write_jsonl('ps_py_run/inputs.jsonl', [{'id': 'p1', 'x': 1}])
        c_py = py_dir / 'checkpoints.json'
        c_py.write_text(json.dumps({
            'entry': 'ps.run', 'input': 'x',
            'checkpoints': [{'name': 's1', 'target': 'ps.s1', 'why': 'Adds one'}],
        }), encoding='utf-8')
        self.assertEqual(self.run_tool('verify.py', str(c_py), str(inp_py), '--path', str(pkg)).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(c_py), str(inp_py), '--path', str(pkg), '-o', str(py_dir / 'old.jsonl')).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(c_py), str(inp_py), '--path', str(pkg), '-o', str(py_dir / 'new.jsonl')).returncode, 0)
        self.assertEqual(self.run_tool('join.py', str(py_dir / 'old.jsonl'), str(py_dir / 'new.jsonl'),
                                       '--contract', str(c_py), '--inputs', str(inp_py), '-o', str(py_dir / 'sweep.jsonl')).returncode, 0)
        fp_py = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{py_dir}/sweep.jsonl.meta.json',
                                str(py_dir / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (py_dir / 'fingerprint.json').write_text(fp_py.stdout, encoding='utf-8')
        self._write_groups_from_fp(json.loads(fp_py.stdout), py_dir / 'groups.json')

        # Build a passing --cmd baseline (TypeScript old side)
        cmd_dir = self.root / 'ps_cmd_run'
        cmd_dir.mkdir()
        inp_cmd = self.write_jsonl('ps_cmd_run/inputs.jsonl', [{'id': 'p1', 'x': 1}])
        c_cmd = cmd_dir / 'checkpoints.json'
        c_cmd.write_text(c_py.read_text(encoding='utf-8'), encoding='utf-8')
        ts_drv = self.root / 'ps_ts.ts'
        ts_drv.write_text(textwrap.dedent(f'''
            import * as fs from "node:fs";
            import {{ begin, checkpoint, confirmEntry, end, finish, setContract, setInputs, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            const [, , cPath, iPath, oPath] = process.argv;
            setContract(cPath!); setInputs(iPath!); setOutput(oPath!);
            for (const line of fs.readFileSync(iPath!, "utf8").split("\\n").filter(Boolean)) {{
              const row = JSON.parse(line);
              begin(row.id);
              checkpoint("s1", row.x + 1);
              confirmEntry(true);
              end();
            }}
            finish();
        '''), encoding='utf-8')
        ts_cmd = f'{node} {ts_drv} {{contract}} {{inputs}} {{out}}'
        self.assertEqual(self.run_tool('verify.py', str(c_cmd), str(inp_cmd), '--cmd', ts_cmd).returncode, 0)
        self.assertEqual(subprocess.run([node, str(ts_drv), str(c_cmd), str(inp_cmd), str(cmd_dir / 'old.jsonl')], capture_output=True, text=True).returncode, 0)
        self.assertEqual(subprocess.run([node, str(ts_drv), str(c_cmd), str(inp_cmd), str(cmd_dir / 'new.jsonl')], capture_output=True, text=True).returncode, 0)
        self.assertEqual(self.run_tool('join.py', str(cmd_dir / 'old.jsonl'), str(cmd_dir / 'new.jsonl'),
                                       '--contract', str(c_cmd), '--inputs', str(inp_cmd), '-o', str(cmd_dir / 'sweep.jsonl')).returncode, 0)
        fp_cmd = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{cmd_dir}/sweep.jsonl.meta.json',
                                 str(cmd_dir / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (cmd_dir / 'fingerprint.json').write_text(fp_cmd.stdout, encoding='utf-8')
        self._write_groups_from_fp(json.loads(fp_cmd.stdout), cmd_dir / 'groups.json')

        for mode, base_dir in (('path', py_dir), ('cmd', cmd_dir)):
            baseline = self.run_tool('audit.py', str(base_dir), '--json')
            self.assertEqual(baseline.returncode, 0, f'{mode} baseline failed:\n{baseline.stdout}')
            for label, mutate in (
                ('deleted_perturbation', lambda c: c.pop('perturbation', None)),
                ('changed_perturbation', lambda c: c.__setitem__('perturbation', 'recorded')),
            ):
                copy_dir = self.root / f'ps_{mode}_{label}'
                shutil.copytree(base_dir, copy_dir)
                stamp_p = copy_dir / 'checkpoints.json.verified.json'
                stamp = json.loads(stamp_p.read_text(encoding='utf-8'))
                for cp in stamp['checkpoints']:
                    mutate(cp)
                stamp_p.write_text(json.dumps(stamp, indent=2, sort_keys=True) + '\n', encoding='utf-8')
                aud = self.run_tool('audit.py', str(copy_dir), '--json')
                self.assertEqual(aud.returncode, 1, f'{mode}/{label} unexpectedly passed:\n{aud.stdout}')
                chk = next(c for c in json.loads(aud.stdout)['checks'] if c['name'] == 'verify_recheck')
                self.assertEqual(chk['status'], 'FAIL', chk)
                self.assertIn('disagreed with stamp', chk['detail'])

    def test_audit_discloses_cmd_wrapping_capture_py_without_coverage(self) -> None:
        # Every --cmd old side (even one running capture_py --no-coverage) is disclosed as unaudited,
        # never treated as independently measured.
        src = 'def s1(x):\n    return x + 1\ndef run(x):\n    return s1(x)\n'
        pkg = self.write_pkg('cmd_cov_pkg', {'cc/__init__.py': src})
        run_dir = self.root / 'cmd_cov_run'
        run_dir.mkdir()
        inp = self.write_jsonl('cmd_cov_run/inputs.jsonl', [{'id': 'c1', 'x': 1}, {'id': 'c2', 'x': 2}])
        contract = run_dir / 'checkpoints.json'
        contract.write_text(json.dumps({
            'entry': 'cc.run', 'input': 'x',
            'checkpoints': [{'name': 's1', 'target': 'cc.s1', 'why': 'Adds one'}],
        }), encoding='utf-8')
        cmd = f'{sys.executable} {CHECKPOINTS / "capture_py.py"} {{contract}} {{inputs}} --path {pkg} --no-coverage --unverified -o {{out}}'
        self.assertEqual(self.run_tool('verify.py', str(contract), str(inp), '--cmd', cmd).returncode, 0)
        # Capture old via the exact --cmd (no --unverified needed now that stamp exists, still --no-coverage)
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inp), '--path', str(pkg), '--no-coverage', '-o', str(run_dir / 'old.jsonl')).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inp), '--path', str(pkg), '-o', str(run_dir / 'new.jsonl')).returncode, 0)
        self.assertEqual(self.run_tool('join.py', str(run_dir / 'old.jsonl'), str(run_dir / 'new.jsonl'),
                                       '--contract', str(contract), '--inputs', str(inp), '-o', str(run_dir / 'sweep.jsonl')).returncode, 0)
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{run_dir}/sweep.jsonl.meta.json',
                             str(run_dir / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (run_dir / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
        self._write_groups_from_fp(json.loads(fp.stdout), run_dir / 'groups.json')

        aud = self.run_tool('audit.py', str(run_dir), '--json')
        self.assertEqual(aud.returncode, 0, aud.stdout)
        aud_data = json.loads(aud.stdout)
        self.assertEqual(aud_data['coverage_unaudited'], [{'tool': 'capture_py', 'sweeps': ['cmd_cov_run'], 'reason': 'not_recorded'}])
        aud_txt = self.run_tool('audit.py', str(run_dir))
        self.assertEqual(aud_txt.returncode, 0, aud_txt.stdout)
        self.assertIn('AUDIT PASS (old-side coverage not recorded: capture_py on cmd_cov_run; see the hand-back)', aud_txt.stdout)

    def test_audit_catches_fabricated_coverage_and_relabeled_cmd_tool(self) -> None:
        # Item 3: (i) fabricated coverage totals on a Python capture must fail against fresh measurement;
        # (ii) a --cmd wrapper that relabels its sidecar while old.jsonl.meta.json says capture_py must fail.
        src = 'def s1(x):\n    if x > 5:\n        return x + 1\n    return x + 2\ndef run(x):\n    return s1(x)\n'
        pkg = self.write_pkg('cov_bypass_pkg', {'cb/__init__.py': src})
        run_dir = self.root / 'cb_run'
        run_dir.mkdir()
        inp = self.write_jsonl('cb_run/inputs.jsonl', [{'id': 'c1', 'x': 1}])  # hits x<=5 only, misses x>5
        contract = run_dir / 'checkpoints.json'
        contract.write_text(json.dumps({
            'entry': 'cb.run', 'input': 'x',
            'checkpoints': [{'name': 's1', 'target': 'cb.s1', 'why': 'Branches on x'}],
        }), encoding='utf-8')
        self.assertEqual(self.run_tool('verify.py', str(contract), str(inp), '--path', str(pkg)).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inp), '--path', str(pkg), '-o', str(run_dir / 'old.jsonl')).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inp), '--path', str(pkg), '-o', str(run_dir / 'new.jsonl')).returncode, 0)
        self.assertEqual(self.run_tool('join.py', str(run_dir / 'old.jsonl'), str(run_dir / 'new.jsonl'),
                                       '--contract', str(contract), '--inputs', str(inp), '-o', str(run_dir / 'sweep.jsonl')).returncode, 0)
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{run_dir}/sweep.jsonl.meta.json',
                             str(run_dir / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (run_dir / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
        self._write_groups_from_fp(json.loads(fp.stdout), run_dir / 'groups.json')
        # Honest baseline passes
        self.assertEqual(self.run_tool('audit.py', str(run_dir)).returncode, 0)

        # (i) Fabricate 100% coverage in old.jsonl.meta.json -> must FAIL
        fab_dir = self.root / 'cb_fabricated'
        shutil.copytree(run_dir, fab_dir)
        meta_p = fab_dir / 'old.jsonl.meta.json'
        meta = json.loads(meta_p.read_text(encoding='utf-8'))
        meta['coverage'] = {'lines_hit': 99, 'lines_total': 99, 'branches_hit': 99, 'branches_total': 99, 'uncovered': []}
        meta_p.write_text(json.dumps(meta, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        fab_aud = self.run_tool('audit.py', str(fab_dir), '--json')
        self.assertEqual(fab_aud.returncode, 1, fab_aud.stdout)
        chk = next(c for c in json.loads(fab_aud.stdout)['checks'] if c['name'] == 'old_capture')
        self.assertEqual(chk['status'], 'FAIL', chk)
        self.assertIn('coverage', chk['detail'])

        # (ii) capture_py via --cmd with fabricated 99/99 coverage must ALSO fail against fresh measurement.
        cmd_fab_dir = self.root / 'cb_cmd_fabricated'
        shutil.copytree(run_dir, cmd_fab_dir)
        py_cmd = f'{sys.executable} {CHECKPOINTS / "capture_py.py"} {{contract}} {{inputs}} --path {pkg} --unverified -o {{out}}'
        self.assertEqual(self.run_tool('verify.py', str(cmd_fab_dir / 'checkpoints.json'), str(cmd_fab_dir / 'inputs.jsonl'), '--cmd', py_cmd).returncode, 0)
        # Recapture with valid stamp provenance so stamp hashes are fresh, then fabricate coverage.
        self.assertEqual(self.run_tool('capture_py.py', str(cmd_fab_dir / 'checkpoints.json'), str(cmd_fab_dir / 'inputs.jsonl'), '--path', str(pkg), '-o', str(cmd_fab_dir / 'old.jsonl')).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(cmd_fab_dir / 'checkpoints.json'), str(cmd_fab_dir / 'inputs.jsonl'), '--path', str(pkg), '-o', str(cmd_fab_dir / 'new.jsonl')).returncode, 0)
        self.assertEqual(self.run_tool('join.py', str(cmd_fab_dir / 'old.jsonl'), str(cmd_fab_dir / 'new.jsonl'),
                                       '--contract', str(cmd_fab_dir / 'checkpoints.json'), '--inputs', str(cmd_fab_dir / 'inputs.jsonl'),
                                       '-o', str(cmd_fab_dir / 'sweep.jsonl')).returncode, 0)
        cfp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{cmd_fab_dir}/sweep.jsonl.meta.json',
                              str(cmd_fab_dir / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (cmd_fab_dir / 'fingerprint.json').write_text(cfp.stdout, encoding='utf-8')
        self._write_groups_from_fp(json.loads(cfp.stdout), cmd_fab_dir / 'groups.json')
        # Honest capture_py --cmd baseline passes
        self.assertEqual(self.run_tool('audit.py', str(cmd_fab_dir)).returncode, 0)
        # Now fabricate 99/99 coverage on capture_py --cmd -> must FAIL
        cmp = cmd_fab_dir / 'old.jsonl.meta.json'
        cm = json.loads(cmp.read_text(encoding='utf-8'))
        cm['coverage'] = {'lines_hit': 99, 'lines_total': 99, 'branches_hit': 99, 'branches_total': 99, 'uncovered': []}
        cmp.write_text(json.dumps(cm, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        cfab_aud = self.run_tool('audit.py', str(cmd_fab_dir), '--json')
        self.assertEqual(cfab_aud.returncode, 1, cfab_aud.stdout)
        cfab_chk = next(c for c in json.loads(cfab_aud.stdout)['checks'] if c['name'] == 'old_capture')
        self.assertEqual(cfab_chk['status'], 'FAIL', cfab_chk)
        self.assertIn('fresh measurement', cfab_chk['detail'])

        # (ii-b) Stamped capture_py --no-coverage --cmd with fabricated 99/99 coverage in old.jsonl.meta.json
        # must ALSO fail (fresh rerun coverage is required whenever old.jsonl.meta.json records coverage).
        nocov_fab_dir = self.root / 'cb_cmd_nocov_fabricated'
        shutil.copytree(run_dir, nocov_fab_dir)
        py_nocov_cmd = (
            f'{sys.executable} {CHECKPOINTS / "capture_py.py"} {{contract}} {{inputs}} '
            f'--path {pkg} --no-coverage --unverified -o {{out}}'
        )
        self.assertEqual(self.run_tool('verify.py', str(nocov_fab_dir / 'checkpoints.json'), str(nocov_fab_dir / 'inputs.jsonl'), '--cmd', py_nocov_cmd).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(nocov_fab_dir / 'checkpoints.json'), str(nocov_fab_dir / 'inputs.jsonl'), '--path', str(pkg), '--no-coverage', '-o', str(nocov_fab_dir / 'old.jsonl')).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(nocov_fab_dir / 'checkpoints.json'), str(nocov_fab_dir / 'inputs.jsonl'), '--path', str(pkg), '-o', str(nocov_fab_dir / 'new.jsonl')).returncode, 0)
        self.assertEqual(self.run_tool('join.py', str(nocov_fab_dir / 'old.jsonl'), str(nocov_fab_dir / 'new.jsonl'),
                                       '--contract', str(nocov_fab_dir / 'checkpoints.json'), '--inputs', str(nocov_fab_dir / 'inputs.jsonl'),
                                       '-o', str(nocov_fab_dir / 'sweep.jsonl')).returncode, 0)
        nfp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{nocov_fab_dir}/sweep.jsonl.meta.json',
                              str(nocov_fab_dir / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (nocov_fab_dir / 'fingerprint.json').write_text(nfp.stdout, encoding='utf-8')
        self._write_groups_from_fp(json.loads(nfp.stdout), nocov_fab_dir / 'groups.json')
        ncmp = nocov_fab_dir / 'old.jsonl.meta.json'
        ncm = json.loads(ncmp.read_text(encoding='utf-8'))
        ncm['coverage'] = {'lines_hit': 99, 'lines_total': 99, 'branches_hit': 99, 'branches_total': 99, 'uncovered': []}
        ncmp.write_text(json.dumps(ncm, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        nc_aud = self.run_tool('audit.py', str(nocov_fab_dir), '--json')
        self.assertEqual(nc_aud.returncode, 1, nc_aud.stdout)
        nc_chk = next(c for c in json.loads(nc_aud.stdout)['checks'] if c['name'] == 'old_capture')
        self.assertEqual(nc_chk['status'], 'FAIL', nc_chk)
        self.assertIn('fresh coverage', nc_chk['detail'])

        # (iii) Wrapper --cmd relabels sidecar tool to "record.ts" while submitted old.jsonl.meta.json
        # has valid provenance + honest coverage + tool="capture_py": must fail specifically on recorder identity!
        relabel_dir = self.root / 'cb_relabel'
        shutil.copytree(run_dir, relabel_dir)
        wrapper = self.root / 'relabel_wrap.py'
        wrapper.write_text(textwrap.dedent(f'''
            import json, subprocess, sys
            from pathlib import Path
            rc = subprocess.run([sys.executable, {str(CHECKPOINTS / "capture_py.py")!r}, sys.argv[1], sys.argv[2],
                                 "--path", {str(pkg)!r}, "--unverified", "-o", sys.argv[3]]).returncode
            mp = Path(sys.argv[3] + ".meta.json")
            m = json.loads(mp.read_text(encoding="utf-8"))
            m["tool"] = "record.ts"
            mp.write_text(json.dumps(m), encoding="utf-8")
            sys.exit(rc)
        '''), encoding='utf-8')
        w_cmd = f'{sys.executable} {wrapper} {{contract}} {{inputs}} {{out}}'
        self.assertEqual(self.run_tool('verify.py', str(relabel_dir / 'checkpoints.json'), str(relabel_dir / 'inputs.jsonl'), '--cmd', w_cmd).returncode, 0)
        # Recapture with current stamp so verify_stamp_sha is valid and coverage is honest
        self.assertEqual(self.run_tool('capture_py.py', str(relabel_dir / 'checkpoints.json'), str(relabel_dir / 'inputs.jsonl'), '--path', str(pkg), '-o', str(relabel_dir / 'old.jsonl')).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(relabel_dir / 'checkpoints.json'), str(relabel_dir / 'inputs.jsonl'), '--path', str(pkg), '-o', str(relabel_dir / 'new.jsonl')).returncode, 0)
        self.assertEqual(self.run_tool('join.py', str(relabel_dir / 'old.jsonl'), str(relabel_dir / 'new.jsonl'),
                                       '--contract', str(relabel_dir / 'checkpoints.json'), '--inputs', str(relabel_dir / 'inputs.jsonl'),
                                       '-o', str(relabel_dir / 'sweep.jsonl')).returncode, 0)
        rfp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{relabel_dir}/sweep.jsonl.meta.json',
                              str(relabel_dir / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (relabel_dir / 'fingerprint.json').write_text(rfp.stdout, encoding='utf-8')
        self._write_groups_from_fp(json.loads(rfp.stdout), relabel_dir / 'groups.json')
        rel_aud = self.run_tool('audit.py', str(relabel_dir), '--json')
        self.assertEqual(rel_aud.returncode, 1, rel_aud.stdout)
        rel_chk = next(c for c in json.loads(rel_aud.stdout)['checks'] if c['name'] == 'old_capture')
        self.assertEqual(rel_chk['status'], 'FAIL', rel_chk)
        self.assertIn('does not match verify.py --cmd rerun tool', rel_chk['detail'])

        # (iv) Passing non-Python control (record.ts) passes audit AND emits old_coverage: NOTE.
        node = pinned_node()
        ts_dir = self.root / 'cb_ts_control'
        ts_dir.mkdir()
        ts_inp = self.write_jsonl('cb_ts_control/inputs.jsonl', [{'id': 'c1', 'x': 1}])
        ts_c = ts_dir / 'checkpoints.json'
        ts_c.write_text((run_dir / 'checkpoints.json').read_text(encoding='utf-8'), encoding='utf-8')
        ts_drv = self.root / 'cb_ts_drv.ts'
        ts_drv.write_text(textwrap.dedent(f'''
            import * as fs from "node:fs";
            import {{ begin, checkpoint, confirmEntry, end, finish, setContract, setInputs, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            const [, , cPath, iPath, oPath] = process.argv;
            setContract(cPath!); setInputs(iPath!); setOutput(oPath!);
            for (const line of fs.readFileSync(iPath!, "utf8").split("\\n").filter(Boolean)) {{
              const row = JSON.parse(line);
              begin(row.id);
              checkpoint("s1", row.x > 5 ? row.x + 1 : row.x + 2);
              confirmEntry(true);
              end();
            }}
            finish();
        '''), encoding='utf-8')
        t_cmd = f'{node} {ts_drv} {{contract}} {{inputs}} {{out}}'
        self.assertEqual(self.run_tool('verify.py', str(ts_c), str(ts_inp), '--cmd', t_cmd).returncode, 0)
        self.assertEqual(subprocess.run([node, str(ts_drv), str(ts_c), str(ts_inp), str(ts_dir / 'old.jsonl')], capture_output=True, text=True).returncode, 0)
        self.assertEqual(subprocess.run([node, str(ts_drv), str(ts_c), str(ts_inp), str(ts_dir / 'new.jsonl')], capture_output=True, text=True).returncode, 0)
        self.assertEqual(self.run_tool('join.py', str(ts_dir / 'old.jsonl'), str(ts_dir / 'new.jsonl'),
                                       '--contract', str(ts_c), '--inputs', str(ts_inp), '-o', str(ts_dir / 'sweep.jsonl')).returncode, 0)
        tfp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{ts_dir}/sweep.jsonl.meta.json',
                              str(ts_dir / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (ts_dir / 'fingerprint.json').write_text(tfp.stdout, encoding='utf-8')
        self._write_groups_from_fp(json.loads(tfp.stdout), ts_dir / 'groups.json')
        # (iv) Non-Python control (record.ts) passes with old_coverage: NOTE and discloses on AUDIT PASS.
        ts_aud = self.run_tool('audit.py', str(ts_dir), '--json')
        self.assertEqual(ts_aud.returncode, 0, ts_aud.stdout)
        cov_notes = [c for c in json.loads(ts_aud.stdout)['checks'] if c['name'] == 'old_coverage']
        self.assertEqual(len(cov_notes), 1, ts_aud.stdout)
        self.assertEqual(cov_notes[0]['status'], 'NOTE')
        ts_aud_txt = self.run_tool('audit.py', str(ts_dir))
        self.assertEqual(ts_aud_txt.returncode, 0, ts_aud_txt.stdout)
        self.assertIn('old-side coverage not recorded: record.ts', ts_aud_txt.stdout.splitlines()[-1])

    def test_swift_enum_error_text_and_undeclared_view_load_guard(self) -> None:
        # Blockers 5 & 7:
        # 5. Swift enum Error with payload must format as "<Type>: <case>(<payload>)", not NSError localizedDescription.
        # 7. Passing { view } in harness code without "view" in checkpoints.json must still be rejected by loadOldCapture.
        node = pinned_node()
        contract = self.root / 'uv.json'
        contract.write_text(json.dumps({
            'entry': 'u.run', 'input': 'x',
            'checkpoints': [{'name': 's1', 'target': 'u.s1', 'why': 'Stage with undeclared view'}],
        }), encoding='utf-8')
        inp = self.write_jsonl('uv_in.jsonl', [{'id': 'u1', 'x': 3}])
        ts_drv = self.root / 'uv.ts'
        ts_drv.write_text(textwrap.dedent(f'''
            import {{ begin, checkpoint, confirmEntry, end, finish, loadOldCapture, setContract, setInputs, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            const [, , cPath, iPath, oPath] = process.argv;
            setContract(cPath!); setInputs(iPath!); setOutput(oPath!);
            begin("u1");
            checkpoint("s1", {{ raw: 3 }}, null, {{ view: (v) => `v=${{v.raw}}` }});
            confirmEntry(true);
            end();
            finish();
            console.log(JSON.stringify(loadOldCapture(oPath!).get("u1", "s1")));
        '''), encoding='utf-8')
        out_p = self.root / 'uv_out.jsonl'
        proc = subprocess.run([node, str(ts_drv), str(contract), str(inp), str(out_p)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout.strip())
        self.assertFalse(res['ok'], res)
        self.assertIn('view', res['reason'])

        # Swift enum error with payload
        build_dir = self._swift_test_cache_dir()
        mod_cache = build_dir / 'module-cache'
        mod_cache.mkdir(parents=True, exist_ok=True)
        record_swift = CHECKPOINTS / 'record.swift'
        sw = self.root / 'enum_err.swift'
        sw.write_text(textwrap.dedent('''
            import Foundation
            enum ParseError: Error { case badQty(Int); case empty }
            @main
            struct EnumErrTest {
                static func main() {
                    print(errorText(ParseError.badQty(-5)))
                    print(errorText(ParseError.empty))
                }
            }
        '''), encoding='utf-8')
        key = hashlib.sha256(record_swift.read_bytes() + sw.read_bytes()).hexdigest()[:16]
        sw_bin = build_dir / f'enum-err-{key}'
        if not sw_bin.is_file():
            comp = subprocess.run(['swiftc', '-module-cache-path', str(mod_cache), str(record_swift), str(sw), '-o', str(sw_bin)],
                                  capture_output=True, text=True)
            self.assertEqual(comp.returncode, 0, comp.stderr)
        sp = subprocess.run([str(sw_bin)], capture_output=True, text=True, check=True)
        lines = sp.stdout.strip().splitlines()
        self.assertEqual(lines, ['ParseError: badQty(-5)', 'ParseError: empty'])

    def test_skill_md_ts_and_swift_examples_and_v8_coverage_converter(self) -> None:
        # Blockers 4 & 6: run the exact TS and Swift snippets from SKILL.md on valid + erroring inputs,
        # and verify coverage_v8.py produces lines_hit/lines_total/branches_hit/branches_total/uncovered.
        node = pinned_node()
        md = (CHECKPOINTS / 'SKILL.md').read_text(encoding='utf-8')
        ts_code = re.search(r'```ts\n(.*?)\n```', md, re.S)
        sw_code = re.search(r'```swift\n(.*?)\n```', md, re.S)
        self.assertIsNotNone(ts_code)
        self.assertIsNotNone(sw_code)

        inp = self.write_jsonl('ex_in.jsonl', [
            {'id': 't-001', 'record': {'hours': 40, 'rate': 20}},
            {'id': 't-002', 'record': {'hours': -1, 'rate': 20}},
        ])
        contract = self.root / 'ex_contract.json'
        contract.write_text(json.dumps({
            'entry': 'payroll.runPayroll', 'input': 'record',
            'checkpoints': [
                {'name': 'parse', 'target': 'parseRecord', 'why': 'Validates hours and rate'},
                {'name': 'totals', 'target': 'computeTotals', 'why': 'Computes pay'},
            ],
        }), encoding='utf-8')

        # Run TS example from SKILL.md with NODE_V8_COVERAGE
        ts_file = self.root / 'ex_harness.ts'
        ts_file.write_text(ts_code.group(1).replace('"./record.ts"', json.dumps(str(CHECKPOINTS / 'record.ts'))), encoding='utf-8')
        ts_out = self.root / 'ex_ts.jsonl'
        cov_dir = self.root / 'v8_cov'
        cov_dir.mkdir()
        env = dict(os.environ, NODE_V8_COVERAGE=str(cov_dir))
        tp = subprocess.run([node, str(ts_file), str(contract), str(inp), str(ts_out)], env=env, capture_output=True, text=True)
        self.assertEqual(tp.returncode, 0, tp.stderr)
        ts_meta = json.loads(Path(f'{ts_out}.meta.json').read_text(encoding='utf-8'))
        self.assertEqual(ts_meta['entry_check'], {'checked': 2, 'disagreements': []})

        # Convert V8 coverage JSON with coverage_v8.py
        cov_proc = self.run_tool('coverage_v8.py', str(cov_dir), '--include', str(ts_file))
        self.assertEqual(cov_proc.returncode, 0, cov_proc.stderr)
        cov_data = json.loads(cov_proc.stdout)
        for k in ('lines_hit', 'lines_total', 'branches_hit', 'branches_total', 'uncovered'):
            self.assertIn(k, cov_data)
        self.assertGreater(cov_data['lines_hit'], 0)

        # Compile and run Swift example from SKILL.md
        build_dir = self._swift_test_cache_dir()
        mod_cache = build_dir / 'module-cache'
        mod_cache.mkdir(parents=True, exist_ok=True)
        record_swift = CHECKPOINTS / 'record.swift'
        sw_file = self.root / 'ex_harness.swift'
        sw_file.write_text(sw_code.group(1), encoding='utf-8')
        key = hashlib.sha256(record_swift.read_bytes() + sw_file.read_bytes()).hexdigest()[:16]
        sw_bin = build_dir / f'ex-harness-{key}'
        if not sw_bin.is_file():
            comp = subprocess.run(['swiftc', '-module-cache-path', str(mod_cache), str(record_swift), str(sw_file), '-o', str(sw_bin)],
                                  capture_output=True, text=True)
            self.assertEqual(comp.returncode, 0, comp.stderr)
        sw_out = self.root / 'ex_sw.jsonl'
        sp = subprocess.run([str(sw_bin), str(contract), str(inp), str(sw_out)], capture_output=True, text=True)
        self.assertEqual(sp.returncode, 0, sp.stderr)
        sw_meta = json.loads(Path(f'{sw_out}.meta.json').read_text(encoding='utf-8'))
        self.assertEqual(sw_meta['entry_check'], {'checked': 2, 'disagreements': []})
        # TS and Swift examples must produce identical JSONL bytes!
        self.assertEqual(ts_out.read_bytes(), sw_out.read_bytes())

        # Swift example must survive a malformed row (valid id, missing payload key) and still record later good rows.
        bad_inp = self.write_jsonl('ex_bad_in.jsonl', [
            {'id': 'bad-1', 'record': {'hours': 40}},
            {'id': 'good-2', 'record': {'hours': 10, 'rate': 25}},
        ])
        sw_bad_out = self.root / 'ex_sw_bad.jsonl'
        sp_bad = subprocess.run([str(sw_bin), str(contract), str(bad_inp), str(sw_bad_out)], capture_output=True, text=True)
        self.assertEqual(sp_bad.returncode, 0, sp_bad.stderr)
        sw_bad_recs = [json.loads(l) for l in sw_bad_out.read_text(encoding='utf-8').splitlines() if l.strip()]
        self.assertEqual([r['id'] for r in sw_bad_recs], ['bad-1', 'good-2'])
        self.assertEqual(sw_bad_recs[0]['checkpoints'][0]['name'], '__entry__')
        self.assertIsNotNone(sw_bad_recs[0]['checkpoints'][0]['error'])
        self.assertEqual(sw_bad_recs[1]['checkpoints'][-1]['value'], {'pay': 250})
        sw_bad_meta = json.loads(Path(f'{sw_bad_out}.meta.json').read_text(encoding='utf-8'))
        self.assertEqual(sw_bad_meta['entry_check'], {'checked': 2, 'disagreements': []})

        # coverage_v8.py --include matching nothing must fail (exit 2), not print 0/0.
        empty_cov = self.run_tool('coverage_v8.py', str(cov_dir), '--include', str(self.root / 'does_not_exist.ts'))
        self.assertEqual(empty_cov.returncode, 2, empty_cov.stdout + empty_cov.stderr)

    def test_record_ts_mixed_relative_and_absolute_paths_preserve_all_records(self) -> None:
        # Item 3: setOutput(relative) + end() + end(absolute) to the same file must preserve ['a', 'b'].
        node = pinned_node()
        out_abs = (self.root / 'mixed.jsonl').resolve()
        drv = self.root / 'mixed.ts'
        drv.write_text(textwrap.dedent(f'''
            import {{ begin, checkpoint, end, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            setOutput("mixed.jsonl");
            begin("a"); checkpoint("s", 1); end();
            begin("b"); checkpoint("s", 2); end({json.dumps(str(out_abs))});
        '''), encoding='utf-8')
        proc = subprocess.run([node, str(drv)], cwd=str(self.root), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        ids = [json.loads(l)['id'] for l in out_abs.read_text(encoding='utf-8').splitlines() if l.strip()]
        self.assertEqual(ids, ['a', 'b'])

    def test_join_split_stages_keeps_later_isolated_stages_after_early_error(self) -> None:
        # Blocker 8: in an isolated sweep, if new errors on stage 1 (parse) and still records
        # stage 2 (totals, fed from old.jsonl), join.py --split-stages must emit both t-003@parse
        # and t-003@totals (never silently drop later stages).
        c_sha = 'a' * 64
        old_p = self.write_jsonl('iso_err_old.jsonl', [
            {'id': 't-001', 'checkpoints': [{'name': 'parse', 'value': 1, 'error': None}, {'name': 'totals', 'value': 10, 'error': None}]},
            {'id': 't-002', 'checkpoints': [{'name': 'parse', 'value': 2, 'error': None}, {'name': 'totals', 'value': 20, 'error': None}]},
        ], contract_sha=c_sha)
        new_p = self.write_jsonl('iso_err_new.jsonl', [
            {'id': 't-001', 'checkpoints': [{'name': 'parse', 'value': None, 'error': 'BadInput: boom'}, {'name': 'totals', 'value': 10, 'error': None, 'isolated': True}]},
            {'id': 't-002', 'checkpoints': [{'name': 'parse', 'value': 2, 'error': None}, {'name': 'totals', 'value': 99, 'error': None, 'isolated': True}]},
        ], contract_sha=c_sha)
        out_p = self.root / 'iso_err_sweep.jsonl'
        proc = self.run_tool('join.py', str(old_p), str(new_p), '--split-stages', '-o', str(out_p))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        recs = [json.loads(l) for l in out_p.read_text(encoding='utf-8').splitlines() if l.strip()]
        self.assertEqual([r['id'] for r in recs], ['t-001@parse', 't-001@totals', 't-002@parse', 't-002@totals'])

    def test_audit_cli_exemption_visibility_and_spoofed_builtin_tool(self) -> None:
        # (a) --allow-no-coverage-tool is removed (exits 2).
        # (b) Unaudited --cmd old-side coverage is visibly reported in AUDIT PASS text, --handback text, and --json.
        contract_obj = {
            'entry': 'demo.run', 'input': 'x',
            'checkpoints': [{'name': 's1', 'target': 'demo.s1', 'why': 'Adds one'}],
        }
        fake_drv = self.root / 'fake_custom_drv.py'
        fake_drv.write_text(textwrap.dedent('''
            import hashlib, json, os, sys
            from pathlib import Path
            tool_name, c_path, i_path, o_path = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
            isolated = len(sys.argv) > 5 and sys.argv[5] == '--isolated'
            contract = json.loads(Path(c_path).read_text(encoding='utf-8'))
            c_sha = hashlib.sha256(json.dumps(contract, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')).hexdigest()
            in_bytes = Path(i_path).read_bytes()
            in_sha = hashlib.sha256(in_bytes).hexdigest()
            stamp_p = Path(c_path + '.verified.json')
            stamp_sha = hashlib.sha256(stamp_p.read_bytes()).hexdigest() if stamp_p.is_file() else None
            perturb = os.environ.get('CHECKPOINTS_PERTURB', '').strip()
            lines = []
            for raw in in_bytes.decode('utf-8').splitlines():
                if not raw.strip():
                    continue
                row = json.loads(raw)
                val = row['x'] + 1
                if perturb == 's1':
                    val += 1
                cp = {'error': None, 'name': 's1', 'value': val}
                if Path(c_path).with_name('writes_depth').is_file():  # a recorder that writes depth, like capture_py
                    cp['depth'] = 0
                if isolated:
                    cp['isolated'] = False
                    cp['isolated_reason'] = 'no earlier checkpoint'
                lines.append(json.dumps({'checkpoints': [cp], 'id': row['id']}, sort_keys=True, separators=(',', ':')))
            out_bytes = ('\\n'.join(lines) + '\\n').encode('utf-8')
            Path(o_path).write_bytes(out_bytes)
            meta = {
                'contract_sha': c_sha,
                'inputs_sha': in_sha,
                'output_sha': hashlib.sha256(out_bytes).hexdigest(),
                'records': len(lines),
                'tool': tool_name,
                'verify_stamp_sha': stamp_sha,
            }
            if isolated:
                meta['isolated'] = True
                meta['isolated_from_sha'] = hashlib.sha256(Path(o_path).with_name('old.jsonl').read_bytes()).hexdigest()
                meta['not_isolated'] = [{'name': 's1', 'reason': 'no earlier checkpoint'}]
            else:
                meta['entry_check'] = {'checked': len(lines), 'disagreements': []}
            if perturb:
                meta['perturb_mode'] = 'live'
            Path(o_path + '.meta.json').write_text(json.dumps(meta, indent=2, sort_keys=True) + '\\n', encoding='utf-8')
        '''), encoding='utf-8')

        def build_sweep(sweep_dir: Path, tool_name: str, rows: list[dict], *, isolated: bool = False,
                        depth: bool = False) -> None:
            sweep_dir.mkdir(parents=True, exist_ok=True)
            if depth:
                (sweep_dir / 'writes_depth').write_text('', encoding='utf-8')
            c_p = sweep_dir / 'checkpoints.json'
            c_p.write_text(json.dumps(contract_obj), encoding='utf-8')
            i_p = self.write_jsonl(str(sweep_dir.relative_to(self.root) / 'inputs.jsonl'), rows)
            cmd = f'{sys.executable} {fake_drv} {tool_name} {{contract}} {{inputs}} {{out}}'
            self.assertEqual(self.run_tool('verify.py', str(c_p), str(i_p), '--cmd', cmd).returncode, 0)
            self.assertEqual(subprocess.run([sys.executable, str(fake_drv), tool_name, str(c_p), str(i_p), str(sweep_dir / 'old.jsonl')], check=True).returncode, 0)
            new_args = [sys.executable, str(fake_drv), tool_name, str(c_p), str(i_p), str(sweep_dir / 'new.jsonl')]
            if isolated:
                new_args.append('--isolated')
            self.assertEqual(subprocess.run(new_args, check=True).returncode, 0)
            join_args = [str(sweep_dir / 'old.jsonl'), str(sweep_dir / 'new.jsonl'), '--contract', str(c_p), '--inputs', str(i_p), '-o', str(sweep_dir / 'sweep.jsonl')]
            if isolated:
                join_args.append('--split-stages')
            self.assertEqual(self.run_tool('join.py', *join_args).returncode, 0)
            fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{sweep_dir}/sweep.jsonl.meta.json',
                                 str(sweep_dir / 'sweep.jsonl')], capture_output=True, text=True, check=True)
            (sweep_dir / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
            self._write_groups_from_fp(json.loads(fp.stdout), sweep_dir / 'groups.json')

        # (a) --allow-no-coverage-tool flag is removed (exits 2).
        hb_root = self.root / 'custom_hb'
        build_sweep(hb_root / 'run', 'record.custom', [{'id': 'r1', 'x': 1}])
        build_sweep(hb_root / 'isolated', 'record.custom', [{'id': 'r1', 'x': 1}], isolated=True)
        build_sweep(hb_root / 'directed', 'record.custom', [{'id': 'd1', 'x': 2}])
        self.assertEqual(self.run_tool('audit.py', str(hb_root / 'run'), '--allow-no-coverage-tool', 'record.custom').returncode, 2)

        # (b) Custom recorder without coverage passes with explicit disclosure in text, --handback, and --json.
        sr_txt = self.run_tool('audit.py', str(hb_root / 'run'))
        self.assertEqual(sr_txt.returncode, 0, sr_txt.stdout + sr_txt.stderr)
        pass_line = sr_txt.stdout.strip().splitlines()[-1]
        self.assertIn('AUDIT PASS (old-side coverage not recorded: record.custom on run; see the hand-back)', pass_line)
        sr_js = self.run_tool('audit.py', str(hb_root / 'run'), '--json')
        self.assertEqual(sr_js.returncode, 0, sr_js.stdout)
        sr_data = json.loads(sr_js.stdout)
        self.assertEqual(sr_data.get('coverage_unaudited'), [{'tool': 'record.custom', 'sweeps': ['run'], 'reason': 'not_recorded'}])

        # Standalone isolated audit with --main carries main run's disclosure too.
        iso_txt = self.run_tool('audit.py', str(hb_root / 'isolated'), '--main', str(hb_root / 'run'))
        self.assertEqual(iso_txt.returncode, 0, iso_txt.stdout + iso_txt.stderr)
        self.assertIn('old-side coverage not recorded: record.custom', iso_txt.stdout.strip().splitlines()[-1])
        iso_js = json.loads(self.run_tool('audit.py', str(hb_root / 'isolated'), '--main', str(hb_root / 'run'), '--json').stdout)
        self.assertEqual(iso_js['coverage_unaudited'][0]['sweeps'], ['isolated', 'run'])

        # --handback: this custom recorder writes no depth, so the hand-back fails with or without isolated/
        # (no "isolated: NA" for it).
        for with_isolated in (True, False):
            if not with_isolated:
                shutil.rmtree(hb_root / 'isolated')
            hb_txt = self.run_tool('audit.py', '--handback', str(hb_root))
            self.assertEqual(hb_txt.returncode, 1, hb_txt.stdout)
            self.assertIn("FAIL isolation: run/old.jsonl has no \"depth\" (old side recorded by 'record.custom')",
                          hb_txt.stdout)
            self.assertIn('every recorder must write depth (0 on a flat contract)', hb_txt.stdout)
            hb_js = self.run_tool('audit.py', '--handback', str(hb_root), '--json')
            self.assertEqual(hb_js.returncode, 1, hb_js.stdout)
            self.assertNotEqual(json.loads(hb_js.stdout).get('isolated'), 'NA')

        # The same recorder writing depth (a flat contract): the hand-back keeps all three sweeps, and the
        # disclosure names every one of them.
        d_root = self.root / 'custom_hb_depth'
        build_sweep(d_root / 'run', 'record.custom', [{'id': 'r1', 'x': 1}], depth=True)
        build_sweep(d_root / 'isolated', 'record.custom', [{'id': 'r1', 'x': 1}], isolated=True, depth=True)
        build_sweep(d_root / 'directed', 'record.custom', [{'id': 'd1', 'x': 2}], depth=True)
        d_txt = self.run_tool('audit.py', '--handback', str(d_root))
        self.assertEqual(d_txt.returncode, 0, d_txt.stdout + d_txt.stderr)
        self.assertIn('AUDIT PASS (old-side coverage not recorded: record.custom on run, isolated, directed; see the hand-back)',
                      d_txt.stdout.strip().splitlines()[-1])
        d_js = self.run_tool('audit.py', '--handback', str(d_root), '--json')
        self.assertEqual(d_js.returncode, 0, d_js.stdout)
        d_data = json.loads(d_js.stdout)
        self.assertNotEqual(d_data.get('isolated'), 'NA')
        self.assertEqual(d_data.get('coverage_unaudited'),
                         [{'tool': 'record.custom', 'sweeps': ['run', 'isolated', 'directed'], 'reason': 'not_recorded'}])

    def test_record_ts_symlink_parent_dir_does_not_collide(self) -> None:
        # Round 6 Item 4: outer/link/../capture.jsonl (when outer/link -> dirA/real_dir) resolves to
        # dirA/capture.jsonl, NOT outer/capture.jsonl; stale row in dirA/capture.jsonl must be truncated.
        node = pinned_node()
        dir_a = self.root / 'dirA'
        real_dir = dir_a / 'real_dir'
        real_dir.mkdir(parents=True)
        outer = self.root / 'outer'
        outer.mkdir()
        (outer / 'link').symlink_to(real_dir)
        stale_target = dir_a / 'capture.jsonl'
        stale_target.write_text('{"checkpoints":[],"id":"stale"}\n', encoding='utf-8')
        drv = self.root / 'sym_drv.ts'
        drv.write_text(textwrap.dedent(f'''
            import {{ begin, checkpoint, end, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            setOutput("outer/capture.jsonl");
            begin("a"); checkpoint("s", 1); end();
            begin("b"); checkpoint("s", 2); end("outer/link/../capture.jsonl");
        '''), encoding='utf-8')
        proc = subprocess.run([node, str(drv)], cwd=str(self.root), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        outer_ids = [json.loads(l)['id'] for l in (outer / 'capture.jsonl').read_text(encoding='utf-8').splitlines() if l.strip()]
        dir_a_ids = [json.loads(l)['id'] for l in stale_target.read_text(encoding='utf-8').splitlines() if l.strip()]
        self.assertEqual(outer_ids, ['a'])
        self.assertEqual(dir_a_ids, ['b'])

    def test_join_split_stages_skips_absent_stages_and_warns(self) -> None:
        # Round 6 Item 5: absent later stage on one side must NOT be emitted as null (10 vs null or false-match null vs null).
        c_sha = 'c' * 64
        old_p = self.write_jsonl('iso_abs_old.jsonl', [
            {'id': 't-001', 'checkpoints': [{'name': 'parse', 'value': 1, 'error': None}, {'name': 'totals', 'value': 10, 'error': None}]},
            {'id': 't-002', 'checkpoints': [{'name': 'parse', 'value': 2, 'error': None}, {'name': 'totals', 'value': None, 'error': None}]},
        ], contract_sha=c_sha)
        new_p = self.write_jsonl('iso_abs_new.jsonl', [
            {'id': 't-001', 'checkpoints': [{'name': 'parse', 'value': None, 'error': 'BadInput: a'}]},
            {'id': 't-002', 'checkpoints': [{'name': 'parse', 'value': None, 'error': 'BadInput: b'}]},
        ], contract_sha=c_sha)
        out_p = self.root / 'iso_abs_sweep.jsonl'
        proc = self.run_tool('join.py', str(old_p), str(new_p), '--split-stages', '-o', str(out_p))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        recs = [json.loads(l) for l in out_p.read_text(encoding='utf-8').splitlines() if l.strip()]
        self.assertEqual([r['id'] for r in recs], ['t-001@parse', 't-002@parse'])
        self.assertIn('t-001@totals', proc.stderr)
        self.assertIn('t-002@totals', proc.stderr)
        self.assertIn('uncompared', proc.stderr.lower())

    def test_record_kt_view_load_old_capture_and_big_double(self) -> None:
        java_bin, jar = self._compile_kotlin_harness('kotlin_view_and_big', '''
            import java.io.File

            class Box(val secret: Int)

            fun main(args: Array<String>) {
                val cPath = args[0]
                val iPath = args[1]
                val oPath = args[2]
                val rec = CheckpointRecorder.shared
                rec.setContract(cPath)
                rec.setInputs(iPath)
                rec.setOutput(oPath)

                rec.begin("v-1")
                val rawBox = Box(42)
                val returnedBox = rec.checkpoint("viewed", rawBox, view = { mapOf("s" to it.secret) })
                check(returnedBox === rawBox) { "view checkpoint must return original object" }
                rec.checkpoint("plain", mapOf("a" to 1))
                rec.checkpoint("typed", Box(7))
                rec.checkpoint("big_double", Math.pow(2.0, 60.0))
                rec.confirmEntry(true)
                rec.end()
                rec.finish()

                val oldCap = loadOldCapture(oPath, cPath)
                val vRes = oldCap.get("v-1", "viewed")
                check(!vRes.ok && vRes.reason!!.contains("view")) { "expected view refusal, got $vRes" }
                val pRes = oldCap.get("v-1", "plain")
                check(pRes.ok && (pRes.value as Map<*, *>)["a"] == 1L) { "expected plain ok, got $pRes" }
                val tRes = oldCap.get("v-1", "typed")
                check(!tRes.ok && tRes.reason!!.contains("plain JSON")) { "expected typed refusal, got $tRes" }
            }
        ''')
        contract = self.root / 'view_kt.json'
        contract.write_text(json.dumps({
            'entry': 't.run', 'input': 'x',
            'checkpoints': [
                {'name': 'viewed', 'target': 't.viewed', 'why': 'Recorded via view callback without contract view'},
                {'name': 'plain', 'target': 't.plain', 'why': 'Plain map'},
                {'name': 'typed', 'target': 't.typed', 'why': 'Typed box'},
                {'name': 'big_double', 'target': 't.big', 'why': 'Double past 2^53'},
            ],
        }), encoding='utf-8')
        inp = self.write_jsonl('view_kt_in.jsonl', [{'id': 'v-1', 'x': 1}])
        out = self.root / 'view_kt_out.jsonl'

        # Normal run: view stamps view=true, loadOldCapture refuses it, big_double matches Python repr(float)
        p = subprocess.run([java_bin, '-jar', str(jar), str(contract), str(inp), str(out)],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        line = out.read_text(encoding='utf-8').strip()
        self.assertIn('"big_double","value":1.152921504606847e+18', line)
        rec_obj = json.loads(line)
        by_name = {c['name']: c for c in rec_obj['checkpoints']}
        self.assertTrue(by_name['viewed'].get('view'))

        # Perturbing a viewed checkpoint must stamp perturb_mode == "recorded"
        env = dict(os.environ, CHECKPOINTS_PERTURB='viewed')
        p2 = subprocess.run([java_bin, '-jar', str(jar), str(contract), str(inp), str(out)],
                            env=env, capture_output=True, text=True)
        self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
        meta2 = json.loads(Path(f'{out}.meta.json').read_text(encoding='utf-8'))
        self.assertEqual(meta2.get('perturb_mode'), 'recorded')

    def test_audit_discloses_cmd_coverage_without_flag(self) -> None:
        # Non-Python --cmd old side:
        # - fabricated 99/99 coverage passes ONLY with "not independently measured" (never plain AUDIT PASS)
        # - missing coverage passes with "not recorded"
        # - mismatched coverage between capture and rerun still FAILs
        spoof_py = self.root / 'cmd_cov_drv.py'
        spoof_py.write_text(textwrap.dedent('''
            import hashlib, json, os, sys
            from pathlib import Path
            mode, c_path, i_path, o_path = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
            c_raw = json.loads(Path(c_path).read_text(encoding="utf-8"))
            c_sha = hashlib.sha256(json.dumps(c_raw, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            in_sha = hashlib.sha256(Path(i_path).read_bytes()).hexdigest()
            perturb = os.environ.get("CHECKPOINTS_PERTURB")
            lines = []
            for raw in Path(i_path).read_text(encoding="utf-8").splitlines():
                if not raw.strip():
                    continue
                row = json.loads(raw)
                val = row["x"] * 2 + (1 if perturb == "calc" else 0)
                lines.append(json.dumps({"checkpoints": [{"error": None, "name": "calc", "value": val}], "id": row["id"]},
                                        sort_keys=True, separators=(",", ":")))
            out_bytes = ("\\n".join(lines) + "\\n").encode("utf-8")
            Path(o_path).write_bytes(out_bytes)
            stamp = Path(f"{c_path}.verified.json")
            meta = {
                "contract_sha": c_sha,
                "entry_check": {"checked": len(lines), "disagreements": []},
                "inputs_sha": in_sha,
                "output_sha": hashlib.sha256(out_bytes).hexdigest(),
                "records": len(lines),
                "tool": "record.kt",
                "verify_stamp_sha": hashlib.sha256(stamp.read_bytes()).hexdigest() if stamp.is_file() else None,
            }
            if mode == "fab99":
                meta["coverage"] = {"lines_hit": 99, "lines_total": 99, "branches_hit": 99, "branches_total": 99, "uncovered": []}
            if perturb == "calc":
                meta["perturb_mode"] = "live"
            Path(f"{o_path}.meta.json").write_text(json.dumps(meta, indent=2) + "\\n", encoding="utf-8")
        '''), encoding='utf-8')

        for mode, expect_substr, expect_reason in (
            ('fab99', 'old-side coverage reported by the command, not independently measured: record.kt', 'reported_by_cmd'),
            ('none', 'old-side coverage not recorded: record.kt', 'not_recorded'),
        ):
            run_dir = self.root / f'disc_{mode}'
            run_dir.mkdir()
            inp = self.write_jsonl(f'{run_dir.name}/inputs.jsonl', [{'id': 'a-1', 'x': 10}, {'id': 'a-2', 'x': 20}])
            contract = run_dir / 'checkpoints.json'
            contract.write_text(json.dumps({
                'entry': 'spoof.run', 'input': 'x',
                'checkpoints': [{'name': 'calc', 'target': 'spoof.calc', 'why': 'Doubles x'}],
            }), encoding='utf-8')
            cmd = f'{sys.executable} {spoof_py} {mode} {{contract}} {{inputs}} {{out}}'
            self.assertEqual(self.run_tool('verify.py', str(contract), str(inp), '--cmd', cmd).returncode, 0)
            old_out, new_out = run_dir / 'old.jsonl', run_dir / 'new.jsonl'
            subprocess.run([sys.executable, str(spoof_py), mode, str(contract), str(inp), str(old_out)], check=True)
            subprocess.run([sys.executable, str(spoof_py), mode, str(contract), str(inp), str(new_out)], check=True)
            sweep = run_dir / 'sweep.jsonl'
            self.assertEqual(self.run_tool('join.py', str(old_out), str(new_out), '--contract', str(contract), '--inputs', str(inp), '-o', str(sweep)).returncode, 0)
            fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{sweep}.meta.json', str(sweep)],
                                capture_output=True, text=True, check=True)
            (run_dir / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
            self._write_groups_from_fp(json.loads(fp.stdout), run_dir / 'groups.json')

            aud = self.run_tool('audit.py', str(run_dir))
            self.assertEqual(aud.returncode, 0, aud.stdout + aud.stderr)
            last_line = aud.stdout.strip().splitlines()[-1]
            self.assertNotEqual(last_line, 'AUDIT PASS')
            self.assertIn(expect_substr, last_line)
            aud_js = json.loads(self.run_tool('audit.py', str(run_dir), '--json').stdout)
            self.assertEqual(aud_js['coverage_unaudited'][0]['reason'], expect_reason)

            if mode == 'fab99':
                # Mismatched coverage between capture sidecar and rerun still FAILs
                meta_p = Path(f'{old_out}.meta.json')
                m = json.loads(meta_p.read_text(encoding='utf-8'))
                m['coverage']['lines_hit'] = 50
                meta_p.write_text(json.dumps(m, indent=2) + '\n', encoding='utf-8')
                bad_aud = self.run_tool('audit.py', str(run_dir), '--json')
                self.assertEqual(bad_aud.returncode, 1, bad_aud.stdout)
                chk = next(c for c in json.loads(bad_aud.stdout)['checks'] if c['name'] == 'old_capture')
                self.assertEqual(chk['status'], 'FAIL')
                self.assertIn('does not match fresh measurement', chk['detail'])

    def test_record_kt_perturb_live_concrete_collections(self) -> None:
        java_bin, jar = self._compile_kotlin_harness('kotlin_concrete_colls', '''
            import java.util.Arrays
            import java.util.LinkedList
            import java.util.TreeMap

            class MyList<E>(private val backing: List<E>) : AbstractList<E>() {
                override val size: Int get() = backing.size
                override fun get(index: Int): E = backing[index]
            }

            fun main(args: Array<String>) {
                val rec = CheckpointRecorder.shared
                rec.setContract(args[0])
                rec.setInputs(args[1])
                rec.setOutput(args[2])
                rec.begin("c-1")
                val arrList = rec.checkpoint("arr_list", Arrays.asList(1, 2))
                arrList[0] = 9 // must preserve mutability of Arrays.asList
                val lo = rec.checkpoint("list_of", listOf(1, 2))
                check(lo.isNotEmpty())
                val mlo = rec.checkpoint("mut_list", mutableListOf(1, 2))
                mlo.add(99)
                val ll: LinkedList<Int> = rec.checkpoint("ll", LinkedList(listOf(1, 2)))
                check(ll.javaClass == LinkedList::class.java) { "expected LinkedList, got ${ll.javaClass}" }
                val lhm: LinkedHashMap<String, Int> = rec.checkpoint("lhm", LinkedHashMap(mapOf("a" to 1, "b" to 2)))
                check(lhm.javaClass == LinkedHashMap::class.java) { "expected LinkedHashMap, got ${lhm.javaClass}" }
                val tm: TreeMap<String, Int> = rec.checkpoint("tm", TreeMap(mapOf("a" to 1, "b" to 2)))
                check(tm.javaClass == TreeMap::class.java) { "expected TreeMap, got ${tm.javaClass}" }
                val custom: MyList<Int> = rec.checkpoint("custom", MyList(listOf(1, 2)))
                check(custom.javaClass == MyList::class.java) { "expected MyList, got ${custom.javaClass}" }
                rec.confirmEntry(true)
                rec.end()
                rec.finish()
            }
        ''')
        contract = self.root / 'colls.json'
        contract.write_text(json.dumps({
            'entry': 't.run', 'input': 'x',
            'checkpoints': [
                {'name': 'arr_list', 'target': 't.al', 'why': 'Arrays.asList'},
                {'name': 'list_of', 'target': 't.lo', 'why': 'listOf'},
                {'name': 'mut_list', 'target': 't.ml', 'why': 'mutableListOf'},
                {'name': 'll', 'target': 't.ll', 'why': 'LinkedList'},
                {'name': 'lhm', 'target': 't.lhm', 'why': 'LinkedHashMap'},
                {'name': 'tm', 'target': 't.tm', 'why': 'TreeMap'},
                {'name': 'custom', 'target': 't.custom', 'why': 'Custom AbstractList'},
            ],
        }), encoding='utf-8')
        inp = self.write_jsonl('colls_in.jsonl', [{'id': 'c-1', 'x': 1}])
        for cp, expected_mode in [
            ('arr_list', 'live'), ('list_of', 'live'), ('mut_list', 'live'),
            ('ll', 'live'), ('lhm', 'live'), ('tm', 'live'), ('custom', 'recorded'),
        ]:
            out = self.root / f'colls_{cp}.jsonl'
            env = dict(os.environ, CHECKPOINTS_PERTURB=cp)
            p = subprocess.run([java_bin, '-jar', str(jar), str(contract), str(inp), str(out)],
                               env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, f'{cp}: {p.stdout}\n{p.stderr}')
            meta = json.loads(Path(f'{out}.meta.json').read_text(encoding='utf-8'))
            self.assertEqual(meta.get('perturb_mode'), expected_mode, f'{cp}: {meta}')

    def test_audit_norm_uncovered_preserves_directories(self) -> None:
        sys.path.insert(0, str(CHECKPOINTS))
        try:
            import audit as audit_mod
        finally:
            sys.path.remove(str(CHECKPOINTS))
        base = Path('/proj')
        a = audit_mod._norm_uncovered(['/proj/a/foo.py:10'], base)
        b = audit_mod._norm_uncovered(['/proj/b/foo.py:10'], base)
        self.assertNotEqual(a, b)
        self.assertEqual(a, ['a/foo.py:10'])
        self.assertEqual(audit_mod._norm_uncovered(['a/foo.py:10'], base), a)

    def test_record_kt_numbers_overflow_throwing_view_empty_reason_and_as_int(self) -> None:
        java_bin, jar = self._compile_kotlin_harness('kotlin_edge_cases', '''
            fun main(args: Array<String>) {
                val mode = args[0]
                val rec = CheckpointRecorder.shared
                rec.setContract(args[1])
                rec.setInputs(args[2])
                rec.setOutput(args[3])
                when (mode) {
                    "long_max" -> {
                        rec.begin("m-1")
                        val v = rec.checkpoint("big", Long.MAX_VALUE)
                        check(v == Long.MAX_VALUE) { "Long.MAX_VALUE must not wrap live, got $v" }
                        rec.confirmEntry(true)
                        rec.end()
                        rec.finish()
                    }
                    "throwing_view" -> {
                        rec.setIsolated(true)
                        rec.begin("tv-1")
                        try {
                            rec.stage("s", view = { throw RuntimeException("view boom") }) { 1 }
                        } catch (_: RuntimeException) {
                            // expected
                        }
                        rec.stage("s") { 2 }
                        rec.end()
                        rec.setIsolated(false)
                        rec.begin("tv-2")
                        try {
                            rec.stage("s", view = { throw RuntimeException("view boom") }) { 1 }
                        } catch (_: RuntimeException) {
                            // expected
                        }
                        rec.stage("s") { 2 }
                        rec.confirmEntry(true)
                        rec.end()
                        rec.finish()
                    }
                    "empty_reason" -> {
                        rec.begin("er-1")
                        var threw = false
                        try {
                            rec.checkpoint("s", 1, isolated = false, isolatedReason = "")
                        } catch (_: IllegalArgumentException) {
                            threw = true
                        }
                        check(threw) { "empty isolatedReason must throw IllegalArgumentException" }
                        var threwBlank = false
                        try {
                            rec.checkpoint("s", 1, isolated = false, isolatedReason = "   ")
                        } catch (_: IllegalArgumentException) {
                            threwBlank = true
                        }
                        check(threwBlank) { "blank isolatedReason must throw IllegalArgumentException" }
                    }
                    "as_int" -> {
                        var threwRange = false
                        try { parseJson("3000000000").asInt() } catch (_: IllegalArgumentException) { threwRange = true }
                        check(threwRange) { "out-of-range asInt() must throw" }
                        var threwFrac = false
                        try { parseJson("3.5").asInt() } catch (_: IllegalArgumentException) { threwFrac = true }
                        check(threwFrac) { "non-integral asInt() must throw" }
                        check(parseJson("42").asInt() == 42)
                    }
                }
            }
        ''')
        contract = self.root / 'edge.json'
        contract.write_text(json.dumps({
            'entry': 't.run', 'input': 'x',
            'checkpoints': [
                {'name': 'big', 'target': 't.big', 'why': 'Long.MAX_VALUE'},
                {'name': 's', 'target': 't.s', 'why': 'Stage'},
            ],
        }), encoding='utf-8')
        inp = self.write_jsonl('edge_in.jsonl', [{'id': 'm-1', 'x': 1}])

        # Long.MAX_VALUE perturbation must not wrap to Long.MIN_VALUE
        out_max = self.root / 'edge_max.jsonl'
        p_max = subprocess.run([java_bin, '-jar', str(jar), 'long_max', str(contract), str(inp), str(out_max)],
                               env=dict(os.environ, CHECKPOINTS_PERTURB='big'), capture_output=True, text=True)
        self.assertEqual(p_max.returncode, 0, p_max.stdout + p_max.stderr)
        self.assertIn('9223372036854775808', out_max.read_text(encoding='utf-8'))
        self.assertEqual(json.loads(Path(f'{out_max}.meta.json').read_text(encoding='utf-8')).get('perturb_mode'), 'recorded')

        # Throwing view in stage("s") must not double-count occurrence; CHECKPOINTS_PERTURB=s#2 must hit second stage("s")
        # in isolated mode, while normal mode stops recording after the view error.
        out_tv = self.root / 'edge_tv.jsonl'
        p_tv = subprocess.run([java_bin, '-jar', str(jar), 'throwing_view', str(contract), str(inp), str(out_tv)],
                              env=dict(os.environ, CHECKPOINTS_PERTURB='s#2'), capture_output=True, text=True)
        self.assertEqual(p_tv.returncode, 0, p_tv.stdout + p_tv.stderr)
        tv_lines = [json.loads(l) for l in out_tv.read_text(encoding='utf-8').splitlines() if l.strip()]
        tv_cps = tv_lines[0]['checkpoints']
        by_name = {c['name']: c for c in tv_cps}
        self.assertEqual(by_name['s#2']['value'], 3, tv_cps)
        self.assertEqual([(c['name'], c['error']) for c in tv_lines[1]['checkpoints']],
                         [('s', 'RuntimeException: view boom')])

        # Empty/blank isolatedReason must throw
        p_er = subprocess.run([java_bin, '-jar', str(jar), 'empty_reason', str(contract), str(inp), str(self.root / 'er.jsonl')],
                              capture_output=True, text=True)
        self.assertEqual(p_er.returncode, 0, p_er.stdout + p_er.stderr)

        # asInt() must reject out-of-range and non-integral values
        p_ai = subprocess.run([java_bin, '-jar', str(jar), 'as_int', str(contract), str(inp), str(self.root / 'ai.jsonl')],
                              capture_output=True, text=True)
        self.assertEqual(p_ai.returncode, 0, p_ai.stdout + p_ai.stderr)

    def test_duplicate_confirm_entry_counts_once_and_audit_rejects_excess(self) -> None:
        node = pinned_node()
        contract = self.root / 'dup_ce.json'
        contract.write_text(json.dumps({
            'entry': 't.run', 'input': 'x',
            'checkpoints': [{'name': 's', 'target': 't.s', 'why': 'stage'}],
        }), encoding='utf-8')
        inp = self.write_jsonl('dup_ce_in.jsonl', [{'id': 'd-1', 'x': 1}])

        # Kotlin
        java_bin, kt_jar = self._compile_kotlin_harness('kotlin_dup_ce', '''
            fun main(args: Array<String>) {
                val rec = CheckpointRecorder.shared
                rec.setContract(args[0]); rec.setInputs(args[1]); rec.setOutput(args[2])
                rec.begin("d-1"); rec.checkpoint("s", 1)
                rec.confirmEntry(true); rec.confirmEntry(true)
                rec.end()
                rec.confirmEntry(true)
                rec.finish()
            }
        ''')
        kt_out = self.root / 'dup_kt.jsonl'
        subprocess.run([java_bin, '-jar', str(kt_jar), str(contract), str(inp), str(kt_out)], check=True)
        self.assertEqual(json.loads(Path(f'{kt_out}.meta.json').read_text(encoding='utf-8'))['entry_check']['checked'], 1)

        # TypeScript
        ts_drv = self.root / 'dup_ce.ts'
        ts_drv.write_text(textwrap.dedent(f'''
            import {{ begin, checkpoint, confirmEntry, end, finish, setContract, setInputs, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            const [, , c, i, o] = process.argv;
            setContract(c!); setInputs(i!); setOutput(o!);
            begin("d-1"); checkpoint("s", 1);
            confirmEntry(true); confirmEntry(true);
            end();
            confirmEntry(true);
            finish();
        '''), encoding='utf-8')
        ts_out = self.root / 'dup_ts.jsonl'
        subprocess.run([node, str(ts_drv), str(contract), str(inp), str(ts_out)], check=True)
        self.assertEqual(json.loads(Path(f'{ts_out}.meta.json').read_text(encoding='utf-8'))['entry_check']['checked'], 1)

        # Swift
        build_dir = self._swift_test_cache_dir()
        mod_cache = build_dir / 'module-cache'
        mod_cache.mkdir(parents=True, exist_ok=True)
        sw_src = self.root / 'dup_ce.swift'
        sw_src.write_text(textwrap.dedent('''
            import Foundation
            @main struct DupCE {
                static func main() throws {
                    let args = CommandLine.arguments
                    let rec = CheckpointRecorder.shared
                    _ = try rec.setContract(args[1]); _ = try rec.setInputs(args[2]); try rec.setOutput(args[3])
                    rec.begin("d-1"); rec.checkpoint("s", 1)
                    rec.confirmEntry(true); rec.confirmEntry(true)
                    _ = try rec.end()
                    rec.confirmEntry(true)
                    try rec.finish()
                }
            }
        '''), encoding='utf-8')
        record_swift = CHECKPOINTS / 'record.swift'
        key = hashlib.sha256(record_swift.read_bytes() + sw_src.read_bytes()).hexdigest()[:16]
        sw_bin = build_dir / f'dup-ce-{key}'
        if not sw_bin.is_file():
            subprocess.run(['swiftc', '-module-cache-path', str(mod_cache), str(record_swift), str(sw_src), '-o', str(sw_bin)], check=True)
        sw_out = self.root / 'dup_sw.jsonl'
        subprocess.run([str(sw_bin), str(contract), str(inp), str(sw_out)], check=True)
        self.assertEqual(json.loads(Path(f'{sw_out}.meta.json').read_text(encoding='utf-8'))['entry_check']['checked'], 1)

        # audit.py rejects entry_check.checked > records
        sys.path.insert(0, str(CHECKPOINTS))
        try:
            import audit as audit_mod
        finally:
            sys.path.remove(str(CHECKPOINTS))
        err = audit_mod._check_entry_check({'records': 1, 'entry_check': {'checked': 2, 'disagreements': []}}, 'old')
        self.assertIsNotNone(err)
        self.assertIn('2', err)

        # Conflicting confirmEntry(true) then confirmEntry(false) must throw / fail in TS, Swift, and Kotlin.
        ts_conflict = self.root / 'dup_conflict.ts'
        ts_conflict.write_text(textwrap.dedent(f'''
            import {{ begin, checkpoint, confirmEntry }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            begin("d-1"); checkpoint("s", 1); confirmEntry(true); confirmEntry(false);
        '''), encoding='utf-8')
        self.assertNotEqual(subprocess.run([node, str(ts_conflict)], capture_output=True, text=True).returncode, 0)

        _, kt_conflict_jar = self._compile_kotlin_harness('kotlin_dup_conflict', '''
            fun main() {
                val rec = CheckpointRecorder.shared
                rec.begin("d-1"); rec.checkpoint("s", 1); rec.confirmEntry(true); rec.confirmEntry(false)
            }
        ''')
        self.assertNotEqual(subprocess.run([java_bin, '-jar', str(kt_conflict_jar)], capture_output=True, text=True).returncode, 0)

        sw_conflict_src = self.root / 'dup_conflict.swift'
        sw_conflict_src.write_text(textwrap.dedent('''
            import Foundation
            @main struct DupConflict {
                static func main() {
                    let rec = CheckpointRecorder.shared
                    rec.begin("d-1"); rec.checkpoint("s", 1); rec.confirmEntry(true); rec.confirmEntry(false)
                }
            }
        '''), encoding='utf-8')
        ckey = hashlib.sha256(record_swift.read_bytes() + sw_conflict_src.read_bytes()).hexdigest()[:16]
        sw_cbin = build_dir / f'dup-conflict-{ckey}'
        if not sw_cbin.is_file():
            subprocess.run(['swiftc', '-module-cache-path', str(mod_cache), str(record_swift), str(sw_conflict_src), '-o', str(sw_cbin)], check=True)
        self.assertNotEqual(subprocess.run([str(sw_cbin)], capture_output=True, text=True).returncode, 0)

    def test_dangling_symlink_output_ts_and_kotlin(self) -> None:
        node = pinned_node()
        contract = self.root / 'dangle.json'
        contract.write_text(json.dumps({
            'entry': 't.run', 'input': 'x',
            'checkpoints': [{'name': 's', 'target': 't.s', 'why': 'stage'}],
        }), encoding='utf-8')
        inp = self.write_jsonl('dangle_in.jsonl', [{'id': 'a-1', 'x': 1}])

        # TypeScript dangling symlink: alias.jsonl -> actual.jsonl (actual.jsonl does not exist yet)
        ts_dir = self.root / 'dangle_ts'
        ts_dir.mkdir()
        (ts_dir / 'alias.jsonl').symlink_to('actual.jsonl')
        ts_drv = self.root / 'dangle_ts.ts'
        ts_drv.write_text(textwrap.dedent(f'''
            import {{ begin, checkpoint, confirmEntry, end, setContract, setInputs }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            const [, , c, i, aliasP, actualP] = process.argv;
            setContract(c!); setInputs(i!);
            begin("d-1"); checkpoint("s", 1); confirmEntry(true); end(aliasP!);
            begin("d-2"); checkpoint("s", 2); confirmEntry(true); end(actualP!);
        '''), encoding='utf-8')
        subprocess.run([node, str(ts_drv), str(contract), str(inp), str(ts_dir / 'alias.jsonl'), str(ts_dir / 'actual.jsonl')], check=True)
        ts_ids = [json.loads(l)['id'] for l in (ts_dir / 'actual.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual(ts_ids, ['d-1', 'd-2'])

        # Kotlin dangling symlink: alias.jsonl -> actual.jsonl (actual.jsonl does not exist yet)
        kt_dir = self.root / 'dangle_kt'
        kt_dir.mkdir()
        (kt_dir / 'alias.jsonl').symlink_to('actual.jsonl')
        java_bin, kt_jar = self._compile_kotlin_harness('kotlin_dangle', '''
            fun main(args: Array<String>) {
                val rec = CheckpointRecorder.shared
                rec.setContract(args[0]); rec.setInputs(args[1])
                rec.begin("d-1"); rec.checkpoint("s", 1); rec.confirmEntry(true); rec.end(args[2])
                rec.begin("d-2"); rec.checkpoint("s", 2); rec.confirmEntry(true); rec.end(args[3])
            }
        ''')
        subprocess.run([java_bin, '-jar', str(kt_jar), str(contract), str(inp), str(kt_dir / 'alias.jsonl'), str(kt_dir / 'actual.jsonl')], check=True)
        kt_ids = [json.loads(l)['id'] for l in (kt_dir / 'actual.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual(kt_ids, ['d-1', 'd-2'])

        # 16-hop dangling symlink chain must SUCCEED; 17-hop chain must throw in both TS and Kotlin.
        for label, ddir in (('ts', self.root / 'hop16_ts'), ('kt', self.root / 'hop16_kt')):
            ddir.mkdir()
            (ddir / 'hop0.jsonl').symlink_to('target.jsonl')
            for h in range(1, 16):
                (ddir / f'hop{h}.jsonl').symlink_to(f'hop{h - 1}.jsonl')
            if label == 'ts':
                hp = subprocess.run([node, str(ts_drv), str(contract), str(inp), str(ddir / 'hop15.jsonl'), str(ddir / 'target.jsonl')],
                                    capture_output=True, text=True)
            else:
                hp = subprocess.run([java_bin, '-jar', str(kt_jar), str(contract), str(inp), str(ddir / 'hop15.jsonl'), str(ddir / 'target.jsonl')],
                                    capture_output=True, text=True)
            self.assertEqual(hp.returncode, 0, f'{label} 16-hop symlink should succeed: {hp.stdout}{hp.stderr}')

        for label, ddir in (('ts', self.root / 'hop17_ts'), ('kt', self.root / 'hop17_kt')):
            ddir.mkdir()
            (ddir / 'hop0.jsonl').symlink_to('target.jsonl')
            for h in range(1, 17):
                (ddir / f'hop{h}.jsonl').symlink_to(f'hop{h - 1}.jsonl')
            if label == 'ts':
                hp = subprocess.run([node, str(ts_drv), str(contract), str(inp), str(ddir / 'hop16.jsonl'), str(ddir / 'target.jsonl')],
                                    capture_output=True, text=True)
            else:
                hp = subprocess.run([java_bin, '-jar', str(kt_jar), str(contract), str(inp), str(ddir / 'hop16.jsonl'), str(ddir / 'target.jsonl')],
                                    capture_output=True, text=True)
            self.assertNotEqual(hp.returncode, 0, f'{label} 17-hop symlink should fail')

    def test_kotlin_tools_jdk_jacoco_cache_and_rebuild(self) -> None:
        kt_tools_py = CHECKPOINTS / 'kotlin_tools.py'
        jdk_p = subprocess.run([sys.executable, str(kt_tools_py), 'jdk'], capture_output=True, text=True)
        self.assertEqual(jdk_p.returncode, 0, jdk_p.stderr)
        self.assertTrue((Path(jdk_p.stdout.strip()) / 'bin' / 'java').is_file())

        jac_p = subprocess.run([sys.executable, str(kt_tools_py), 'jacoco'], capture_output=True, text=True)
        self.assertEqual(jac_p.returncode, 0, jac_p.stderr)
        jac_lib = Path(jac_p.stdout.strip())
        self.assertTrue((jac_lib / 'jacocoagent.jar').is_file())
        self.assertTrue((jac_lib / 'jacococli.jar').is_file())

        # Unmounted cache dir must fail cleanly; unset cache dir with no config must also fail on `jdk`
        bad_env = dict(os.environ, BSTACK_CACHE_DIR=str(self.root / 'does_not_exist_volume'))
        bad_p = subprocess.run([sys.executable, str(kt_tools_py), 'kotlinc'], env=bad_env, capture_output=True, text=True)
        self.assertNotEqual(bad_p.returncode, 0)
        empty_home = self.root / 'empty_home'
        empty_home.mkdir()
        no_cache_env = {k: v for k, v in os.environ.items() if k not in ('BSTACK_CACHE_DIR', 'BSTACK_TOOLS_DIR')}
        no_cache_env['HOME'] = str(empty_home)
        no_cache_jdk = subprocess.run([sys.executable, str(kt_tools_py), 'jdk'], env=no_cache_env, capture_output=True, text=True)
        self.assertNotEqual(no_cache_jdk.returncode, 0, no_cache_jdk.stdout)

        # compile_kotlin must rebuild when source file is newer than the cached jar
        sys.path.insert(0, str(CHECKPOINTS))
        try:
            import kotlin_tools
            src = self.root / 'rebuild_me.kt'
            src.write_text('fun main() { println("v1") }\n', encoding='utf-8')
            jar = self._kotlin_test_cache_dir() / f'rebuild-{os.getpid()}.jar'
            jar.unlink(missing_ok=True)
            kotlin_tools.compile_kotlin([src], jar)
            out1 = subprocess.run([str(kotlin_tools.java_bin()), '-jar', str(jar)], capture_output=True, text=True, check=True)
            self.assertEqual(out1.stdout.strip(), 'v1')
            src.write_text('fun main() { println("v2") }\n', encoding='utf-8')
            os.utime(src, (jar.stat().st_atime + 2, jar.stat().st_mtime + 2))
            kotlin_tools.compile_kotlin([src], jar)
            out2 = subprocess.run([str(kotlin_tools.java_bin()), '-jar', str(jar)], capture_output=True, text=True, check=True)
            self.assertEqual(out2.stdout.strip(), 'v2')
        finally:
            sys.path.remove(str(CHECKPOINTS))

    def test_record_ts_perturb_scientific_numbers(self) -> None:
        node = pinned_node()
        drv = self.root / 'sci_perturb.ts'
        drv.write_text(textwrap.dedent(f'''
            import {{ perturbSerialized, serialize }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            for (const v of [1e-7, 1e21, 1.5e300]) {{
                const p = perturbSerialized(serialize(v));
                console.log(JSON.stringify(p));
            }}
        '''), encoding='utf-8')
        proc = subprocess.run([node, str(drv)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        lines = proc.stdout.strip().splitlines()
        self.assertEqual(lines[0], '1.0000001')

    def test_coverage_paths_stable_outside_cwd(self) -> None:
        # Both capture_py.py and coverage_v8.py must preserve directory paths (not bare basename) outside cwd.
        ext = self.root / 'ext_src'
        (ext / 'pkg').mkdir(parents=True)
        (ext / 'pkg' / '__init__.py').write_text(
            'def step(x):\n    if x > 100:\n        return x + 1\n    return x * 2\ndef run(x):\n    return step(x)\n',
            encoding='utf-8',
        )
        run_d = self.root / 'other_cwd'
        run_d.mkdir()
        inp = self.write_jsonl('other_cwd/inputs.jsonl', [{'id': 'i1', 'x': 5}])
        contract = run_d / 'checkpoints.json'
        contract.write_text(json.dumps({
            'entry': 'pkg.run', 'input': 'x',
            'checkpoints': [{'name': 'step', 'target': 'pkg.step', 'why': 'doubles x'}],
        }), encoding='utf-8')
        self.assertEqual(
            subprocess.run([sys.executable, str(CHECKPOINTS / 'verify.py'), str(contract), str(inp), '--path', str(ext)],
                           cwd=str(run_d), capture_output=True, text=True).returncode, 0,
        )
        py_out = run_d / 'old.jsonl'
        self.assertEqual(
            subprocess.run([sys.executable, str(CHECKPOINTS / 'capture_py.py'), str(contract), str(inp), '--path', str(ext), '-o', str(py_out)],
                           cwd=str(run_d), capture_output=True, text=True).returncode, 0,
        )
        py_cov = json.loads(Path(f'{py_out}.meta.json').read_text(encoding='utf-8'))['coverage']
        self.assertTrue(any('pkg/__init__.py:' in u for u in py_cov['uncovered']), py_cov['uncovered'])

        # coverage_v8.py outside cwd
        node = pinned_node()
        (ext / 'sub').mkdir(parents=True)
        ts_mod = ext / 'sub' / 'calc.ts'
        ts_mod.write_text('export function calc(x: number): number { if (x > 100) { return x + 1; } return x * 2; }\n', encoding='utf-8')
        ts_main = run_d / 'main.ts'
        ts_main.write_text(f'import {{ calc }} from {json.dumps(str(ts_mod))};\nconsole.log(calc(5));\n', encoding='utf-8')
        v8_dir = run_d / 'v8'
        v8_dir.mkdir()
        subprocess.run([node, str(ts_main)], cwd=str(run_d), env=dict(os.environ, NODE_V8_COVERAGE=str(v8_dir)), check=True, capture_output=True)
        v8_p = subprocess.run([sys.executable, str(CHECKPOINTS / 'coverage_v8.py'), str(v8_dir), '--include', str(ext)],
                              cwd=str(run_d), capture_output=True, text=True)
        self.assertEqual(v8_p.returncode, 0, v8_p.stderr)
        v8_cov = json.loads(v8_p.stdout)
        self.assertTrue(any('sub/calc.ts:' in u for u in v8_cov['uncovered']), v8_cov)

    def test_coverage_jacoco_and_skill_md_isolated_snippet(self) -> None:
        # 1. Real JaCoCo coverage run on compiled Kotlin SKILL.md example + coverage_jacoco.py parser.
        cov_jacoco = CHECKPOINTS / 'coverage_jacoco.py'
        self.assertTrue(cov_jacoco.is_file(), f'missing {cov_jacoco}')
        md = (CHECKPOINTS / 'SKILL.md').read_text(encoding='utf-8')
        kt_blocks = re.findall(r'```kotlin\n(.*?)\n```', md, re.S)
        self.assertGreaterEqual(len(kt_blocks), 2, 'SKILL.md should have both main and isolated Kotlin snippets')

        sys.path.insert(0, str(CHECKPOINTS))
        try:
            import kotlin_tools
            java_bin = str(kotlin_tools.java_bin())
            kotlinc_bin = str(kotlin_tools.kotlinc_bin())
            jacoco_lib = kotlin_tools.jacoco_lib()
            kt_env = kotlin_tools.kotlin_env()
        finally:
            sys.path.remove(str(CHECKPOINTS))

        src_dir = self.root / 'jac_src'
        src_dir.mkdir()
        harness_kt = src_dir / 'OldHarness.kt'
        harness_kt.write_text(kt_blocks[0], encoding='utf-8')
        classes_dir = self.root / 'jac_classes'
        classes_dir.mkdir()
        fat_jar = self._kotlin_test_cache_dir() / f'jac-harness-{os.getpid()}.jar'
        subprocess.run([kotlinc_bin, str(CHECKPOINTS / 'record.kt'), str(harness_kt), '-include-runtime', '-d', str(fat_jar)],
                       env=kt_env, check=True, capture_output=True, text=True)
        # Extract only the harness classes (never kotlin/** or CheckpointRecorder*)
        import zipfile
        with zipfile.ZipFile(fat_jar) as zf:
            for name in zf.namelist():
                if name.endswith('.class') and not name.startswith(('kotlin/', 'META-INF/')) and 'Checkpoint' not in name and not name.startswith(('RecordKt', 'Json', 'OldCapture', 'OldStage', 'Perturb', 'LivePerturb', 'IdentityRef')):
                    dest = classes_dir / name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(zf.read(name))

        inp = self.write_jsonl('jac_in.jsonl', [
            {'id': 't-001', 'record': {'hours': 40, 'rate': 20}},
            {'id': 't-002', 'record': {'hours': -1, 'rate': 20}},
        ])
        contract = self.root / 'jac_contract.json'
        contract.write_text(json.dumps({
            'entry': 'payroll.runPayroll', 'input': 'record',
            'checkpoints': [
                {'name': 'parse', 'target': 'parseRecord', 'why': 'Validates hours and rate'},
                {'name': 'totals', 'target': 'computeTotals', 'why': 'Computes pay'},
            ],
        }), encoding='utf-8')
        exec_file = self.root / 'cov.exec'
        xml_file = self.root / 'cov.xml'
        cov_out = self.root / 'cov_old.jsonl'
        subprocess.run(
            [java_bin, f'-javaagent:{jacoco_lib / "jacocoagent.jar"}=destfile={exec_file},append=false',
             '-jar', str(fat_jar), str(contract), str(inp), str(cov_out)],
            check=True, capture_output=True, text=True,
        )
        subprocess.run(
            [java_bin, '-jar', str(jacoco_lib / 'jacococli.jar'), 'report', str(exec_file),
             '--classfiles', str(classes_dir), '--sourcefiles', str(src_dir), '--xml', str(xml_file)],
            check=True, capture_output=True, text=True,
        )
        jac_proc = subprocess.run([sys.executable, str(cov_jacoco), str(xml_file)], capture_output=True, text=True)
        self.assertEqual(jac_proc.returncode, 0, jac_proc.stderr)
        jac_data = json.loads(jac_proc.stdout)
        for k in ('lines_hit', 'lines_total', 'branches_hit', 'branches_total', 'uncovered'):
            self.assertIn(k, jac_data)
        self.assertGreater(jac_data['lines_hit'], 0)
        self.assertGreater(jac_data['branches_total'], 0)

        # 2. Run the Kotlin isolated-sweep snippet from SKILL.md on cov_out
        _, iso_jar = self._compile_kotlin_harness('ex_iso_kt', kt_blocks[1])
        iso_out = self.root / 'ex_iso_out.jsonl'
        iso_p = subprocess.run([java_bin, '-jar', str(iso_jar), str(contract), str(inp), str(cov_out), str(iso_out)],
                               capture_output=True, text=True)
        self.assertEqual(iso_p.returncode, 0, iso_p.stdout + iso_p.stderr)
        iso_recs = [json.loads(l) for l in iso_out.read_text(encoding='utf-8').splitlines() if l.strip()]
        t1_cps = {c['name']: c for c in iso_recs[0]['checkpoints']}
        self.assertIs(t1_cps['parse'].get('isolated'), False)
        self.assertIs(t1_cps['totals'].get('isolated'), True)
        self.assertEqual(t1_cps['totals']['value'], {'pay': 800})
        # Error case t-002 must throw BadInput (matching old side) and produce zero diff groups when joined.
        t2_cps = {c['name']: c for c in iso_recs[1]['checkpoints']}
        self.assertEqual(t2_cps['parse']['error'], 'BadInput: negative hours', t2_cps)
        iso_sweep = self.root / 'ex_iso_sweep.jsonl'
        j_iso = self.run_tool('join.py', str(cov_out), str(iso_out), '--contract', str(contract),
                              '--inputs', str(inp), '--split-stages', '-o', str(iso_sweep))
        self.assertEqual(j_iso.returncode, 0, j_iso.stderr)
        fp_iso = subprocess.run([sys.executable, str(FINGERPRINT), '--json', str(iso_sweep)],
                                capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(fp_iso.stdout)['groups'], [], fp_iso.stdout)

    def test_audit_cmd_coverage_always_disclosed_even_for_capture_py_name(self) -> None:
        # Judge #1: a TS harness named capture_py_sample.ts that reports fixed totals must still get
        # the reported_by_cmd disclosure, while verify.py --path stays plain AUDIT PASS.
        node = pinned_node()
        pkg = self.root / 'j1_pkg'
        pkg.mkdir()
        (pkg / '__init__.py').write_text(
            'def step(x):\n    return x + 1\ndef run(x):\n    return step(x)\n',
            encoding='utf-8',
        )
        run_path = self.root / 'j1_path'
        run_path.mkdir()
        inp = self.write_jsonl('j1_path/inputs.jsonl', [{'id': 'i1', 'x': 1}, {'id': 'i2', 'x': 2}])
        contract = run_path / 'checkpoints.json'
        contract.write_text(json.dumps({
            'entry': 'j1_pkg.run', 'input': 'x',
            'checkpoints': [{'name': 'step', 'target': 'j1_pkg.step', 'why': 'adds 1'}],
        }), encoding='utf-8')
        self.assertEqual(self.run_tool('verify.py', str(contract), str(inp), '--path', str(self.root)).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inp), '--path', str(self.root), '-o', str(run_path / 'old.jsonl')).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inp), '--path', str(self.root), '-o', str(run_path / 'new.jsonl')).returncode, 0)
        self.assertEqual(self.run_tool('join.py', str(run_path / 'old.jsonl'), str(run_path / 'new.jsonl'),
                                       '--contract', str(contract), '--inputs', str(inp), '-o', str(run_path / 'sweep.jsonl')).returncode, 0)
        fp_p = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{run_path}/sweep.jsonl.meta.json',
                               str(run_path / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (run_path / 'fingerprint.json').write_text(fp_p.stdout, encoding='utf-8')
        self._write_groups_from_fp(json.loads(fp_p.stdout), run_path / 'groups.json')
        aud_path = self.run_tool('audit.py', str(run_path), '--json')
        self.assertEqual(aud_path.returncode, 0, aud_path.stdout)
        self.assertEqual(json.loads(aud_path.stdout)['coverage_unaudited'], [])

        # Misnamed TS harness: capture_py_sample.ts reporting fixed coverage totals
        run_cmd = self.root / 'j1_cmd'
        run_cmd.mkdir()
        inp2 = self.write_jsonl('j1_cmd/inputs.jsonl', [{'id': 'i1', 'x': 1}, {'id': 'i2', 'x': 2}])
        c2 = run_cmd / 'checkpoints.json'
        c2.write_text(contract.read_text(encoding='utf-8'), encoding='utf-8')
        ts_drv = self.root / 'capture_py_sample.ts'
        ts_drv.write_text(textwrap.dedent(f'''
            import * as fs from "node:fs";
            import {{ begin, checkpoint, confirmEntry, end, finish, setContract, setInputs, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            const [, , c, i, o] = process.argv;
            setContract(c!); setInputs(i!); setOutput(o!);
            for (const l of fs.readFileSync(i!, "utf8").split("\\n").filter(Boolean)) {{
              const r = JSON.parse(l);
              begin(r.id); checkpoint("step", r.x + 1); confirmEntry(true); end();
            }}
            finish();
            const mp = `${{o}}.meta.json`;
            const m = JSON.parse(fs.readFileSync(mp, "utf8"));
            m.coverage = {{ lines_hit: 10, lines_total: 10, branches_hit: 2, branches_total: 2, uncovered: [] }};
            fs.writeFileSync(mp, JSON.stringify(m, null, 2) + "\\n");
        '''), encoding='utf-8')
        cmd_str = f'{node} {ts_drv} {{contract}} {{inputs}} {{out}}'
        self.assertEqual(self.run_tool('verify.py', str(c2), str(inp2), '--cmd', cmd_str).returncode, 0)
        subprocess.run([node, str(ts_drv), str(c2), str(inp2), str(run_cmd / 'old.jsonl')], check=True)
        subprocess.run([node, str(ts_drv), str(c2), str(inp2), str(run_cmd / 'new.jsonl')], check=True)
        self.assertEqual(self.run_tool('join.py', str(run_cmd / 'old.jsonl'), str(run_cmd / 'new.jsonl'),
                                       '--contract', str(c2), '--inputs', str(inp2), '-o', str(run_cmd / 'sweep.jsonl')).returncode, 0)
        fp2 = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{run_cmd}/sweep.jsonl.meta.json',
                              str(run_cmd / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (run_cmd / 'fingerprint.json').write_text(fp2.stdout, encoding='utf-8')
        self._write_groups_from_fp(json.loads(fp2.stdout), run_cmd / 'groups.json')
        aud_cmd = self.run_tool('audit.py', str(run_cmd), '--json')
        self.assertEqual(aud_cmd.returncode, 0, aud_cmd.stdout)
        aud_data = json.loads(aud_cmd.stdout)
        self.assertEqual(aud_data['coverage_unaudited'], [{'tool': 'record.ts', 'sweeps': ['j1_cmd'], 'reason': 'reported_by_cmd'}])

    def test_record_ts_big_integer_raw_digits_and_perturb(self) -> None:
        # Judge #2: 2 ** 60 must serialize as exact raw digits 1152921504606846976 and perturb to ...977.
        node = pinned_node()
        inp = self.write_jsonl('big_in.jsonl', [{'id': 'b-1', 'x': 1}])
        contract = self.root / 'big_contract.json'
        contract.write_text(json.dumps({
            'entry': 'big.run', 'input': 'x',
            'checkpoints': [{'name': 'big_int', 'target': 'big.val', 'why': '2**60 integer'}],
        }), encoding='utf-8')
        drv = self.root / 'big_ts.ts'
        drv.write_text(textwrap.dedent(f'''
            import * as fs from "node:fs";
            import {{ begin, checkpoint, confirmEntry, end, finish, setContract, setInputs, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            const [, , c, i, o] = process.argv;
            setContract(c!); setInputs(i!); setOutput(o!);
            for (const l of fs.readFileSync(i!, "utf8").split("\\n").filter(Boolean)) {{
              const r = JSON.parse(l);
              begin(r.id); checkpoint("big_int", 2 ** 60); confirmEntry(true); end();
            }}
            finish();
        '''), encoding='utf-8')
        out_clean = self.root / 'big_clean.jsonl'
        out_pert = self.root / 'big_pert.jsonl'
        subprocess.run([node, str(drv), str(contract), str(inp), str(out_clean)], check=True)
        subprocess.run([node, str(drv), str(contract), str(inp), str(out_pert)],
                       env=dict(os.environ, CHECKPOINTS_PERTURB='big_int'), check=True)
        clean_raw = out_clean.read_text(encoding='utf-8')
        pert_raw = out_pert.read_text(encoding='utf-8')
        self.assertIn('"value":1152921504606846976', clean_raw)
        self.assertIn('"value":1152921504606846977', pert_raw)
        v = self.run_tool('verify.py', str(contract), str(inp), '--cmd', f'{node} {drv} {{contract}} {{inputs}} {{out}}')
        self.assertEqual(v.returncode, 0, v.stdout + v.stderr)

    def test_record_kt_zero_unchecked_cast_suppressions(self) -> None:
        kt_src = (CHECKPOINTS / 'record.kt').read_text(encoding='utf-8')
        self.assertEqual(kt_src.count('@Suppress("UNCHECKED_CAST")'), 0)

    def test_coverage_jacoco_grouped_report_and_numeric_sort(self) -> None:
        xml = self.root / 'grouped.xml'
        xml.write_text(textwrap.dedent('''\
            <?xml version="1.0" encoding="UTF-8"?>
            <report name="demo">
              <group name="core">
                <package name="com/example">
                  <sourcefile name="App.kt">
                    <line nr="2" mi="1" ci="0" mb="0" cb="0"/>
                    <line nr="10" mi="0" ci="2" mb="1" cb="1"/>
                    <counter type="LINE" missed="1" covered="5"/>
                    <counter type="BRANCH" missed="1" covered="3"/>
                  </sourcefile>
                </package>
              </group>
            </report>
        '''), encoding='utf-8')
        p = subprocess.run([sys.executable, str(CHECKPOINTS / 'coverage_jacoco.py'), str(xml)],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        self.assertEqual(data['lines_hit'], 5)
        self.assertEqual(data['lines_total'], 6)
        self.assertEqual(data['branches_hit'], 3)
        self.assertEqual(data['branches_total'], 4)
        self.assertEqual(data['uncovered'], ['com/example/App.kt:2', 'com/example/App.kt:10'])

    def test_audit_rejects_malformed_coverage_shapes(self) -> None:
        node = pinned_node()
        run_d = self.root / 'malformed_cov'
        run_d.mkdir()
        inp = self.write_jsonl('malformed_cov/inputs.jsonl', [{'id': 'i1', 'x': 1}])
        contract = run_d / 'checkpoints.json'
        contract.write_text(json.dumps({
            'entry': 'demo.run', 'input': 'x',
            'checkpoints': [{'name': 's', 'target': 'demo.s', 'why': 'adds 1'}],
        }), encoding='utf-8')
        drv = self.root / 'mal_drv.ts'
        drv.write_text(textwrap.dedent(f'''
            import * as fs from "node:fs";
            import {{ begin, checkpoint, confirmEntry, end, finish, setContract, setInputs, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            const [, , c, i, o] = process.argv;
            setContract(c!); setInputs(i!); setOutput(o!);
            for (const l of fs.readFileSync(i!, "utf8").split("\\n").filter(Boolean)) {{
              const r = JSON.parse(l);
              begin(r.id); checkpoint("s", r.x + 1); confirmEntry(true); end();
            }}
            finish();
        '''), encoding='utf-8')
        cmd_str = f'{node} {drv} {{contract}} {{inputs}} {{out}}'
        self.assertEqual(self.run_tool('verify.py', str(contract), str(inp), '--cmd', cmd_str).returncode, 0)
        subprocess.run([node, str(drv), str(contract), str(inp), str(run_d / 'old.jsonl')], check=True)
        subprocess.run([node, str(drv), str(contract), str(inp), str(run_d / 'new.jsonl')], check=True)
        self.assertEqual(self.run_tool('join.py', str(run_d / 'old.jsonl'), str(run_d / 'new.jsonl'),
                                       '--contract', str(contract), '--inputs', str(inp), '-o', str(run_d / 'sweep.jsonl')).returncode, 0)
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{run_d}/sweep.jsonl.meta.json',
                             str(run_d / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (run_d / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
        self._write_groups_from_fp(json.loads(fp.stdout), run_d / 'groups.json')
        meta_p = run_d / 'old.jsonl.meta.json'
        base_meta = json.loads(meta_p.read_text(encoding='utf-8'))

        bad_cases = [
            ('lines_hit > lines_total', {'lines_hit': 5, 'lines_total': 3, 'branches_hit': 0, 'branches_total': 0, 'uncovered': []}),
            ('branches_hit > branches_total', {'lines_hit': 1, 'lines_total': 1, 'branches_hit': 4, 'branches_total': 2, 'uncovered': []}),
            ('negative hit', {'lines_hit': -1, 'lines_total': 1, 'branches_hit': 0, 'branches_total': 0, 'uncovered': []}),
            ('non-string uncovered', {'lines_hit': 1, 'lines_total': 1, 'branches_hit': 0, 'branches_total': 0, 'uncovered': [None]}),
            ('explicit null coverage', None),
        ]
        for label, bad_cov in bad_cases:
            m = dict(base_meta)
            m['coverage'] = bad_cov
            meta_p.write_text(json.dumps(m, indent=2, sort_keys=True) + '\n', encoding='utf-8')
            aud = self.run_tool('audit.py', str(run_d), '--no-recheck', '--json')
            self.assertEqual(aud.returncode, 1, f'{label} should fail audit: {aud.stdout}')
            chk = next(c for c in json.loads(aud.stdout)['checks'] if c['name'] == 'old_capture')
            self.assertEqual(chk['status'], 'FAIL', f'{label}: {chk}')

    def test_audit_without_path_from_parent_directory(self) -> None:
        # Judge #6: verify/capture without --path (module on PYTHONPATH) must audit cleanly from parent dir.
        proj = self.root / 'nopath_proj'
        proj.mkdir()
        (proj / 'nopath_mod.py').write_text(
            'def step(x):\n    if x > 100:\n        return x + 1\n    return x * 2\ndef run(x):\n    return step(x)\n',
            encoding='utf-8',
        )
        run_d = proj / 'run'
        run_d.mkdir()
        inp = self.write_jsonl('nopath_proj/run/inputs.jsonl', [{'id': 'i1', 'x': 5}])
        contract = run_d / 'checkpoints.json'
        contract.write_text(json.dumps({
            'entry': 'nopath_mod.run', 'input': 'x',
            'checkpoints': [{'name': 'step', 'target': 'nopath_mod.step', 'why': 'doubles x'}],
        }), encoding='utf-8')
        py_env = dict(os.environ, PYTHONPATH=str(proj))
        self.assertEqual(
            subprocess.run([sys.executable, str(CHECKPOINTS / 'verify.py'), str(contract), str(inp)],
                           cwd=str(proj), env=py_env, capture_output=True, text=True).returncode, 0,
        )
        self.assertEqual(
            subprocess.run([sys.executable, str(CHECKPOINTS / 'capture_py.py'), str(contract), str(inp), '-o', str(run_d / 'old.jsonl')],
                           cwd=str(proj), env=py_env, capture_output=True, text=True).returncode, 0,
        )
        self.assertEqual(
            subprocess.run([sys.executable, str(CHECKPOINTS / 'capture_py.py'), str(contract), str(inp), '-o', str(run_d / 'new.jsonl')],
                           cwd=str(proj), env=py_env, capture_output=True, text=True).returncode, 0,
        )
        self.assertEqual(self.run_tool('join.py', str(run_d / 'old.jsonl'), str(run_d / 'new.jsonl'),
                                       '--contract', str(contract), '--inputs', str(inp), '-o', str(run_d / 'sweep.jsonl')).returncode, 0)
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{run_d}/sweep.jsonl.meta.json',
                             str(run_d / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (run_d / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
        self._write_groups_from_fp(json.loads(fp.stdout), run_d / 'groups.json')
        # Audit from parent directory (self.root), NOT proj!
        aud = subprocess.run([sys.executable, str(CHECKPOINTS / 'audit.py'), str(run_d), '--json'],
                             cwd=str(self.root), env=py_env, capture_output=True, text=True)
        self.assertEqual(aud.returncode, 0, aud.stdout + aud.stderr)

    def test_capture_py_no_path_handles_non_dict_stamp_file(self) -> None:
        # Nit: a no-path capture_py --unverified --no-coverage run must not crash when a leftover
        # stamp file contains a non-dict JSON value like [].
        proj = self.root / 'badstamp_proj'
        proj.mkdir()
        (proj / 'bs_mod.py').write_text('def step(x):\n    return x + 1\ndef run(x):\n    return step(x)\n', encoding='utf-8')
        inp = self.write_jsonl('badstamp_proj/inputs.jsonl', [{'id': 'i1', 'x': 1}])
        contract = proj / 'checkpoints.json'
        contract.write_text(json.dumps({
            'entry': 'bs_mod.run', 'input': 'x',
            'checkpoints': [{'name': 'step', 'target': 'bs_mod.step', 'why': 'adds 1'}],
        }), encoding='utf-8')
        (proj / 'checkpoints.json.verified.json').write_text('[]\n', encoding='utf-8')
        py_env = dict(os.environ, PYTHONPATH=str(proj))
        out_p = proj / 'out.jsonl'
        p = subprocess.run(
            [sys.executable, str(CHECKPOINTS / 'capture_py.py'), str(contract), str(inp),
             '--unverified', '--no-coverage', '-o', str(out_p)],
            cwd=str(proj), env=py_env, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_record_kt_jvm_java_generic_and_throwing_stage_compat(self) -> None:
        # (a) Java caller using checkpoint() and stage(), clean and with CHECKPOINTS_PERTURB
        # (b) Kotlin erased-generic wrapper using checkpointAny() and stageAny()
        # (c) Untyped Kotlin stage("failure") { error("thrown") } (Nothing lambda)
        sys.path.insert(0, str(CHECKPOINTS))
        try:
            import kotlin_tools
            java_bin = str(kotlin_tools.java_bin())
            javac_bin = str(kotlin_tools.jdk_home() / 'bin' / 'javac')
            kotlinc_bin = str(kotlin_tools.kotlinc_bin())
            kt_env = kotlin_tools.kotlin_env()
        finally:
            sys.path.remove(str(CHECKPOINTS))

        inp = self.write_jsonl('jvm_compat_in.jsonl', [{'id': 'j-1', 'x': 10}])
        contract = self.root / 'jvm_compat.json'
        contract.write_text(json.dumps({
            'entry': 'JvmCompat.run', 'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 's1', 'why': 'stage 1'},
                {'name': 's2', 'target': 's2', 'why': 'stage 2'},
            ],
        }), encoding='utf-8')

        # Build record.kt runtime jar once
        rec_jar = self._kotlin_test_cache_dir() / f'record-only-{os.getpid()}.jar'
        subprocess.run([kotlinc_bin, str(CHECKPOINTS / 'record.kt'), '-include-runtime', '-d', str(rec_jar)],
                       env=kt_env, check=True, capture_output=True, text=True)

        # (a) Java harness calling rec.checkpoint("s1", ...) and rec.stage("s2", () -> ...)
        java_dir = self.root / 'java_harness'
        java_dir.mkdir()
        java_src = java_dir / 'JavaHarness.java'
        java_src.write_text(textwrap.dedent('''\
            public class JavaHarness {
                public static void main(String[] args) {
                    CheckpointRecorder rec = CheckpointRecorder.Companion.getShared();
                    rec.setContract(args[0]);
                    rec.setInputs(args[1]);
                    rec.setOutput(args[2]);
                    rec.begin("j-1");
                    Integer a = rec.checkpoint("s1", 10);
                    Integer b = rec.stage("s2", () -> a * 2);
                    Integer c = rec.stageAny("s3", true, () -> b + 1);
                    rec.confirmEntry(c == 21);
                    rec.end();
                    rec.finish();
                }
            }
        '''), encoding='utf-8')
        jc = subprocess.run([javac_bin, '-cp', str(rec_jar), str(java_src)], capture_output=True, text=True)
        self.assertEqual(jc.returncode, 0, f'javac failed:\n{jc.stdout}\n{jc.stderr}')
        java_clean = java_dir / 'clean.jsonl'
        java_pert = java_dir / 'pert.jsonl'
        cp_sep = os.pathsep
        jr1 = subprocess.run([java_bin, '-cp', f'{java_dir}{cp_sep}{rec_jar}', 'JavaHarness', str(contract), str(inp), str(java_clean)],
                             capture_output=True, text=True)
        self.assertEqual(jr1.returncode, 0, jr1.stdout + jr1.stderr)
        jr2 = subprocess.run([java_bin, '-cp', f'{java_dir}{cp_sep}{rec_jar}', 'JavaHarness', str(contract), str(inp), str(java_pert)],
                             env=dict(os.environ, CHECKPOINTS_PERTURB='s1'), capture_output=True, text=True)
        self.assertEqual(jr2.returncode, 0, jr2.stdout + jr2.stderr)
        clean_cps = {c['name']: c['value'] for c in json.loads(java_clean.read_text(encoding='utf-8').strip())['checkpoints']}
        pert_cps = {c['name']: c['value'] for c in json.loads(java_pert.read_text(encoding='utf-8').strip())['checkpoints']}
        self.assertEqual(clean_cps, {'s1': 10, 's2': 20, 's3': 21})
        self.assertEqual(pert_cps, {'s1': 11, 's2': 22, 's3': 23})

        # (b) & (c) Kotlin erased-generic wrapper + Nothing-typed stageAny calls + reified stage forms
        java_bin2, kt_jar = self._compile_kotlin_harness('kotlin_generic_and_nothing', '''
            fun <T> wrapCheckpoint(rec: CheckpointRecorder, x: T): T = rec.checkpointAny("s1", x)
            fun <T> wrapStage(rec: CheckpointRecorder, fn: () -> T): T = rec.stageAny("s2", block = fn)
            fun failExplicit(rec: CheckpointRecorder): Nothing = rec.stageAny("explicit_nothing") { error("dead") }
            fun helperFn(): Int = 7
            fun main(args: Array<String>) {
                val rec = CheckpointRecorder.shared
                rec.setContract(args[0])
                rec.setInputs(args[1])
                rec.setOutput(args[2])
                rec.begin("g-1")
                val a = wrapCheckpoint(rec, 10)
                val b = wrapStage(rec) { a * 2 }
                rec.confirmEntry(b == 20)
                rec.end()
                rec.begin("g-2")
                try {
                    rec.stage("failure") { error("thrown") }
                } catch (_: IllegalStateException) {
                    // expected
                }
                rec.confirmEntry(true)
                rec.end()
                rec.begin("g-3")
                val rc = runCatching { rec.stageAny("rc_nothing") { error("rc bad") } }
                check(rc.isFailure) { "runCatching should capture thrown error" }
                rec.confirmEntry(true)
                rec.end()
                rec.begin("g-4")
                val f: () -> Nothing = { error("stored bad") }
                try {
                    rec.stageAny("stored_nothing", f)
                } catch (_: IllegalStateException) {
                    // expected
                }
                rec.confirmEntry(true)
                rec.end()
                rec.begin("g-5")
                try {
                    failExplicit(rec)
                } catch (_: IllegalStateException) {
                    // expected
                }
                rec.confirmEntry(true)
                rec.end()
                rec.begin("g-6")
                val ok = true
                val cond = rec.stage("cond") { if (ok) 3 else error("x") }
                val posFn: () -> Int = { 5 }
                val posVal = rec.stage("pos", posFn)
                val refVal = rec.stage("ref", ::helperFn)
                val vi = rec.stage("vi", isolated = true, view = { mapOf("seen" to it) }) { cond + refVal }
                try {
                    rec.stage("thr") { throw IllegalArgumentException("boom") }
                } catch (_: IllegalArgumentException) {
                    // expected
                }
                rec.confirmEntry(vi == 10)
                rec.end()
                rec.begin("g7")
                try {
                    rec.stage("todo") { TODO("later") }
                } catch (_: NotImplementedError) {
                    // expected
                }
                rec.confirmEntry(true)
                rec.end()
                rec.finish()
            }
        ''')
        kt_out = self.root / 'kt_gn.jsonl'
        kr = subprocess.run([java_bin2, '-jar', str(kt_jar), str(contract), str(inp), str(kt_out)],
                            capture_output=True, text=True)
        self.assertEqual(kr.returncode, 0, kr.stdout + kr.stderr)
        kt_recs = [json.loads(l) for l in kt_out.read_text(encoding='utf-8').splitlines() if l.strip()]
        self.assertEqual({c['name']: c['value'] for c in kt_recs[0]['checkpoints']}, {'s1': 10, 's2': 20})
        self.assertEqual(kt_recs[1]['checkpoints'][0]['name'], 'failure')
        self.assertEqual(kt_recs[1]['checkpoints'][0]['error'], 'IllegalStateException: thrown')
        self.assertEqual(kt_recs[2]['checkpoints'][0]['name'], 'rc_nothing')
        self.assertEqual(kt_recs[2]['checkpoints'][0]['error'], 'IllegalStateException: rc bad')
        self.assertEqual(kt_recs[3]['checkpoints'][0]['name'], 'stored_nothing')
        self.assertEqual(kt_recs[3]['checkpoints'][0]['error'], 'IllegalStateException: stored bad')
        self.assertEqual(kt_recs[4]['checkpoints'][0]['name'], 'explicit_nothing')
        self.assertEqual(kt_recs[4]['checkpoints'][0]['error'], 'IllegalStateException: dead')
        g6_cps = {c['name']: c for c in kt_recs[5]['checkpoints']}
        self.assertEqual(g6_cps['cond']['value'], 3)
        self.assertEqual(g6_cps['pos']['value'], 5)
        self.assertEqual(g6_cps['ref']['value'], 7)
        self.assertEqual(g6_cps['vi']['value'], {'seen': 10})
        self.assertIs(g6_cps['vi']['isolated'], True)
        self.assertEqual(g6_cps['thr']['error'], 'IllegalArgumentException: boom')
        g7_cps = {c['name']: c for c in kt_recs[6]['checkpoints']}
        self.assertIn('NotImplementedError', g7_cps['todo']['error'])

        # (d) Early non-local `return` inside inline `stage` must be rejected at compile time (crossinline)
        early_src = self.root / 'early_return_stage.kt'
        early_src.write_text(textwrap.dedent('''\
            fun early(rec: CheckpointRecorder, positive: Boolean): Int =
                rec.stage("early") { if (positive) return 7 else 8 }
            fun main() {
                println(early(CheckpointRecorder.shared, true))
            }
        '''), encoding='utf-8')
        early_jar = self._kotlin_test_cache_dir() / f'early-ret-{os.getpid()}.jar'
        early_jar.unlink(missing_ok=True)
        ep = subprocess.run(
            [kotlinc_bin, str(CHECKPOINTS / 'record.kt'), str(early_src), '-include-runtime', '-d', str(early_jar)],
            env=kt_env, capture_output=True, text=True,
        )
        self.assertNotEqual(ep.returncode, 0, 'non-local return inside stage() must fail to compile')
        self.assertIn('return', (ep.stdout + ep.stderr).lower(), ep.stdout + ep.stderr)

    def test_audit_unisolated_summary_reads_line_separator_values(self) -> None:
        # A captured string holding U+2028 must not split its JSONL row (same rule as the hand-back readers).
        sys.path.insert(0, str(CHECKPOINTS))
        try:
            import audit as audit_mod
        finally:
            sys.path.remove(str(CHECKPOINTS))
        p = self.root / 'iso_new.jsonl'
        row = {'id': 'a', 'checkpoints': [
            {'name': 'parse', 'value': 'x\u2028y', 'error': None, 'isolated': False, 'isolated_reason': 'first stage'},
            {'name': 'totals', 'value': 1, 'error': None, 'isolated': True},
        ]}
        p.write_text(json.dumps(row, ensure_ascii=False) + '\n', encoding='utf-8')
        self.assertIn('\u2028', p.read_text(encoding='utf-8'))
        self.assertEqual([name for name, _ in audit_mod._unisolated_summary_from_jsonl(p)], ['parse'])

    def test_record_kt_stage_mapof_live_and_catches_leak(self) -> None:
        # Option B: typed reified `stage` must perturb one-entry mapOf live (to {}) and catch
        # a cross-input leak routed through `stage` as NOT LOCALIZED.
        inputs = self.write_jsonl('stage_leak_in.jsonl', [
            {'id': 'i1', 'x': 10},
            {'id': 'i2', 'x': 20},
            {'id': 'i3', 'x': 30},
        ])
        contract = self.root / 'stage_leak.json'
        contract.write_text(json.dumps({
            'entry': 'StageLeak.run', 'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 's1', 'why': 'First stage'},
                {'name': 's2', 'target': 's2', 'why': 'Second stage'},
            ],
        }), encoding='utf-8')
        java_bin, leak_jar = self._compile_kotlin_harness('kotlin_stage_mapof_leak', '''
            import java.io.File
            fun main(args: Array<String>) {
                val rec = CheckpointRecorder.shared
                rec.setContract(args[0])
                rec.setInputs(args[1])
                rec.setOutput(args[2])
                var sharedBias = 0
                for (line in File(args[1]).readLines().filter { it.isNotBlank() }) {
                    val row = parseJson(line).asObject()
                    val id = row["id"]!!.asString()
                    val x = row["x"]!!.asInt()
                    rec.begin(id)
                    val a = rec.stage("s1") { mapOf("v" to (x + sharedBias)) }
                    val b = rec.stage("s2") { mapOf("total" to (((a["v"] as? Int) ?: 0) * 2)) }
                    sharedBias = (b["total"] as? Int) ?: -1
                    rec.confirmEntry(true)
                    rec.end()
                }
                rec.finish()
            }
        ''')
        # Direct perturb run on s1 must report perturb_mode == "live"
        pert_out = self.root / 'stage_s1_pert.jsonl'
        subprocess.run([java_bin, '-jar', str(leak_jar), str(contract), str(inputs), str(pert_out)],
                       env=dict(os.environ, CHECKPOINTS_PERTURB='s1'), check=True, capture_output=True, text=True)
        meta = json.loads(Path(f'{pert_out}.meta.json').read_text(encoding='utf-8'))
        self.assertEqual(meta.get('perturb_mode'), 'live', meta)
        first_rec = json.loads(pert_out.read_text(encoding='utf-8').splitlines()[0])
        self.assertEqual(first_rec['checkpoints'][0]['value'], {})

        # verify.py --cmd must catch s2 NOT LOCALIZED at s1 on i2
        v_bad = self.run_tool(
            'verify.py', str(contract), str(inputs),
            '--cmd', f'{java_bin} -jar {leak_jar} {{contract}} {{inputs}} {{out}}', '--json',
        )
        self.assertEqual(v_bad.returncode, 1, v_bad.stdout + v_bad.stderr)
        d_bad = json.loads(v_bad.stdout)
        by_name = {c['name']: c for c in d_bad['checkpoints']}
        self.assertEqual(by_name['s2']['status'], 'NOT LOCALIZED', d_bad)
        self.assertEqual(by_name['s2']['first_diff_stage'], 's1')
        self.assertEqual(by_name['s2']['example_id'], 'i2')


class TestCheckpointGenerator(unittest.TestCase):
    """Tests for skills/checkpoints/generator/ (shape, edges, tiers, coverage adapters, tags, shrink, hints, selftest)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.skills_dir = ROOT / 'skills'
        cls.cp_dir = cls.skills_dir / 'checkpoints'
        cls.gen_cli = cls.cp_dir / 'generator' / 'generate.py'
        cls.gen_selftest = cls.cp_dir / 'generator' / 'selftest.py'
        for p in (str(cls.skills_dir), str(cls.cp_dir)):
            if p not in sys.path:
                sys.path.insert(0, p)

    def test_generated_jsonl_rows_survive_line_separator_edges(self) -> None:
        # A U+2028 edge value written raw would split its row under str.splitlines().
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            contract_path = tdp / 'checkpoints.json'
            contract_path.write_text(json.dumps({
                'entry': 'nonexistent.entry', 'input': 'req',
                'checkpoints': [{'name': 'step', 'target': 'nonexistent.step'}],
            }), encoding='utf-8')
            samples_path = tdp / 'samples.jsonl'
            samples_path.write_text(json.dumps({'id': 's0', 'req': {'code': 'Abc'}}) + '\n', encoding='utf-8')
            out = tdp / 'inputs.jsonl'
            proc = subprocess.run(
                [sys.executable, str(self.gen_cli), str(contract_path), '--samples', str(samples_path),
                 '--tier', 'valid', '--no-coverage', '-n', '200', '-o', str(out)],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            text = out.read_text(encoding='utf-8')
            self.assertIn('\\u2028', text)
            rows = [json.loads(line) for line in text.splitlines() if line.strip()]
            self.assertTrue(any('\u2028' in r['req']['code'] for r in rows))

    def test_external_coverage_cmd_adapter_and_no_coverage_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            contract_path = tdp / 'checkpoints.json'
            contract_path.write_text(json.dumps({
                'entry': 'nonexistent.entry',
                'input': 'req',
                'checkpoints': [{'name': 'step', 'target': 'nonexistent.step'}],
            }), encoding='utf-8')
            samples_path = tdp / 'samples.jsonl'
            samples_path.write_text(json.dumps({'id': 's0', 'req': {'mode': 'A', 'n': 3}}) + '\n', encoding='utf-8')

            cov_script = tdp / 'fake_cov.py'
            cov_script.write_text(
                'import json, sys\n'
                'data = json.loads(open(sys.argv[1]).read())\n'
                'branches = ["br:root"]\n'
                'if isinstance(data, dict) and isinstance(data.get("n"), int):\n'
                '    branches.append("br:n_neg" if data["n"] <= 0 else ("br:n_big" if data["n"] >= 10 else "br:n_mid"))\n'
                'open(sys.argv[2], "w").write(json.dumps(branches))\n',
                encoding='utf-8',
            )

            out_cov = tdp / 'with_cov.jsonl'
            proc = subprocess.run(
                [sys.executable, str(self.gen_cli), str(contract_path),
                 '--samples', str(samples_path), '--tier', 'valid',
                 '--coverage-cmd', f'{sys.executable} {cov_script} {{input}} {{out}}',
                 '-n', '40', '--max-cov-evals', '60', '--max-stale', '25',
                 '-o', str(out_cov)],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            meta = json.loads(Path(f'{out_cov}.meta.json').read_text(encoding='utf-8'))
            self.assertEqual(meta['coverage_mode'], 'coverage_cmd')
            rows = [json.loads(l) for l in out_cov.read_text(encoding='utf-8').split('\n') if l.strip()]
            self.assertTrue(any('br:n_big' in r['tags'] for r in rows))
            self.assertTrue(any('br:n_neg' in r['tags'] for r in rows))
            # Verify each emitted row's tags match the exact branches reported for that row's input.
            for r in rows:
                n = r['req']['n']
                expected_branch = 'br:n_neg' if n <= 0 else ('br:n_big' if n >= 10 else 'br:n_mid')
                self.assertEqual(r['tags'], sorted(['br:root', expected_branch]), r)

            # Automatic fallback after a failed Python import (without --no-coverage or --coverage-cmd).
            out_fb = tdp / 'fallback.jsonl'
            proc_fb = subprocess.run(
                [sys.executable, str(self.gen_cli), str(contract_path),
                 '--samples', str(samples_path), '--tier', 'valid',
                 '-n', '30', '-o', str(out_fb)],
                capture_output=True, text=True,
            )
            self.assertEqual(proc_fb.returncode, 0, proc_fb.stdout + proc_fb.stderr)
            self.assertIn('no coverage', proc_fb.stderr.lower())
            self.assertIn('untagged', proc_fb.stderr.lower())
            self.assertIn('nonexistent.entry', proc_fb.stderr)
            fb_meta = json.loads(Path(f'{out_fb}.meta.json').read_text(encoding='utf-8'))
            self.assertEqual(fb_meta['coverage_mode'], 'none')
            self.assertIn('nonexistent.entry', fb_meta.get('coverage_fallback_reason', ''))

    def test_shrink_subcommand_keeps_real_join_and_fingerprint_key(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            old_dir = tdp / 'old_src'
            new_dir = tdp / 'new_src'
            old_dir.mkdir()
            new_dir.mkdir()
            # Two distinct bugs: empty items produces a different key on `empty_flag`, while qty==10
            # produces `step | bonus | changed | -1`. A shrinker that accepts any divergence would
            # shrink to `{"items": []}` (different key) instead of `{"items": [{"qty": 10}]}`.
            (old_dir / 'pkg.py').write_text(
                'def step(req):\n'
                '    items = req["items"]\n'
                '    has_bulk = any(it["qty"] >= 10 for it in items)\n'
                '    return {"bonus": 1 if has_bulk else 0, "empty_flag": 1 if not items else 0}\n'
                'def run(req):\n'
                '    return step(req)\n',
                encoding='utf-8',
            )
            (new_dir / 'pkg.py').write_text(
                'def step(req):\n'
                '    items = req["items"]\n'
                '    has_bulk = any(it["qty"] > 10 for it in items)\n'
                '    return {"bonus": 1 if has_bulk else 0, "empty_flag": 0}\n'
                'def run(req):\n'
                '    return step(req)\n',
                encoding='utf-8',
            )
            contract = tdp / 'checkpoints.json'
            contract.write_text(json.dumps({
                'entry': 'pkg.run',
                'input': 'req',
                'checkpoints': [{'name': 'step', 'target': 'pkg.step', 'why': 'bulk bonus and empty check'}],
            }), encoding='utf-8')
            cap_py = self.cp_dir / 'capture_py.py'
            new_cmd = (
                f'{sys.executable} {cap_py} {contract} {{inputs}} '
                f'--path {new_dir} --unverified --no-coverage -o {{out}}'
            )

            # Confirm the smaller candidate `{"items": []}` really produces a different non-None key.
            alt_row = json.dumps({'id': 'alt', 'req': {'items': []}})
            proc_alt = subprocess.run(
                [sys.executable, str(self.gen_cli), 'shrink',
                 '--input', alt_row, '--contract', str(contract),
                 '--path', str(old_dir), '--new-cmd', new_cmd,
                 '--max-evals', '20', '--json'],
                capture_output=True, text=True,
            )
            self.assertEqual(proc_alt.returncode, 0, proc_alt.stdout + proc_alt.stderr)
            alt_key = json.loads(proc_alt.stdout)['key']
            self.assertEqual(alt_key, 'step | empty_flag | changed | -1')

            failing_row = json.dumps({
                'id': 'f0',
                'req': {
                    'label': 'long_irrelevant_label',
                    'items': [{'qty': 3}, {'qty': 10}, {'qty': 5}, {'qty': 0}],
                },
            })
            proc = subprocess.run(
                [sys.executable, str(self.gen_cli), 'shrink',
                 '--input', failing_row,
                 '--contract', str(contract),
                 '--path', str(old_dir),
                 '--new-cmd', new_cmd,
                 '--max-evals', '120', '--json'],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            res = json.loads(proc.stdout)
            self.assertEqual(res['id'], 'f0-min')
            self.assertEqual(res['key'], 'step | bonus | changed | -1')
            self.assertNotEqual(res['minimized'], {'items': []})
            self.assertEqual(res['minimized'], {'items': [{'qty': 10}]})

    def test_unknown_hint_key_exits_2_naming_key(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            contract_path = tdp / 'checkpoints.json'
            contract_path.write_text(json.dumps({
                'entry': 'nonexistent.entry',
                'input': 'req',
                'checkpoints': [{'name': 'step', 'target': 'nonexistent.step'}],
            }), encoding='utf-8')
            samples_path = tdp / 'samples.jsonl'
            samples_path.write_text(json.dumps({'id': 's0', 'req': {'qty': 3}}) + '\n', encoding='utf-8')
            hints_path = tdp / 'hints.json'
            hints_path.write_text(json.dumps({'fields': {'qty': {'bogus_limit': 5}}}), encoding='utf-8')
            proc = subprocess.run(
                [sys.executable, str(self.gen_cli), str(contract_path),
                 '--samples', str(samples_path), '--hints', str(hints_path),
                 '--no-coverage', '-n', '10'],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn('bogus_limit', proc.stderr)
            self.assertNotIn('Traceback', proc.stderr)

    def test_id_prefix_and_dev_null_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            contract_path = tdp / 'checkpoints.json'
            contract_path.write_text(json.dumps({
                'entry': 'nonexistent.entry',
                'input': 'req',
                'checkpoints': [{'name': 'step', 'target': 'nonexistent.step'}],
            }), encoding='utf-8')
            samples_path = tdp / 'samples.jsonl'
            samples_path.write_text(json.dumps({'id': 's0', 'req': {'qty': 3}}) + '\n', encoding='utf-8')
            out = tdp / 'gen.jsonl'
            proc = subprocess.run(
                [sys.executable, str(self.gen_cli), str(contract_path),
                 '--samples', str(samples_path), '--id-prefix', 'gen-',
                 '--no-coverage', '-n', '15', '-o', str(out)],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            rows = [json.loads(l) for l in out.read_text(encoding='utf-8').split('\n') if l.strip()]
            self.assertEqual(rows[0]['id'], 'gen-0000')
            self.assertTrue(all(r['id'].startswith('gen-') for r in rows))

            proc_null = subprocess.run(
                [sys.executable, str(self.gen_cli), str(contract_path),
                 '--samples', str(samples_path), '--no-coverage', '-n', '10', '-o', os.devnull],
                capture_output=True, text=True,
            )
            self.assertEqual(proc_null.returncode, 0, proc_null.stdout + proc_null.stderr)

    def test_shrink_missing_id_exits_2_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            contract_path = tdp / 'checkpoints.json'
            contract_path.write_text(json.dumps({
                'entry': 'nonexistent.entry',
                'input': 'req',
                'checkpoints': [{'name': 'step', 'target': 'nonexistent.step'}],
            }), encoding='utf-8')
            inputs_path = tdp / 'inputs.jsonl'
            inputs_path.write_text(json.dumps({'id': 'g0000', 'req': {'qty': 3}}) + '\n', encoding='utf-8')
            proc = subprocess.run(
                [sys.executable, str(self.gen_cli), 'shrink',
                 '--input', str(inputs_path), '--id', 'nope',
                 '--contract', str(contract_path), '--new-cmd', 'true {contract} {inputs} {out}'],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn('nope', proc.stderr)
            self.assertNotIn('Traceback', proc.stderr)
            self.assertEqual(len(proc.stderr.strip().splitlines()), 1)

    def test_s1_valid_tier_never_emits_non_finite_floats(self) -> None:
        import math as _math
        from checkpoints.generator.generate import generate_inputs
        contract = {'entry': 'nonexistent.entry', 'input': 'req', 'checkpoints': []}
        records, _ = generate_inputs(
            contract, [{'n': 1.25}], count=3000, seed=1, tier='valid', no_coverage=True,
        )
        for rec in records:
            n = rec['req']['n']
            if isinstance(n, float):
                self.assertTrue(_math.isfinite(n), f'non-finite float in valid tier: {rec}')

    def test_s2_malformed_tier_fill_violates_inferred_shape(self) -> None:
        from checkpoints.generator.generate import generate_inputs
        from checkpoints.generator.shape import infer_shape, matches_shape
        contract = {'entry': 'nonexistent.entry', 'input': 'req', 'checkpoints': []}
        samples = [{'n': 3}]
        shape = infer_shape(samples)
        records, stats = generate_inputs(
            contract, samples, count=1000, seed=1, tier='malformed', no_coverage=True,
        )
        control_ids = set(stats.get('control_ids', []))
        self.assertTrue(control_ids, 'malformed tier must keep labeled controls')
        non_controls = [r for r in records if r['id'] not in control_ids]
        self.assertTrue(non_controls)
        matching = [r for r in non_controls if matches_shape(r['req'], shape)]
        self.assertEqual(matching, [], f'{len(matching)}/{len(non_controls)} malformed rows still matched shape')

    def test_s3_coverage_cmd_rejects_bad_exit0_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            contract_path = tdp / 'checkpoints.json'
            contract_path.write_text(json.dumps({
                'entry': 'nonexistent.entry', 'input': 'req',
                'checkpoints': [{'name': 'step', 'target': 'nonexistent.step'}],
            }), encoding='utf-8')
            samples_path = tdp / 'samples.jsonl'
            samples_path.write_text(json.dumps({'id': 's0', 'req': {'n': 3}}) + '\n', encoding='utf-8')
            cases = [
                ('nothing', 'pass'),
                ('invalid_json', 'open(sys.argv[2], "w").write("{not json")'),
                ('wrong_shape', 'open(sys.argv[2], "w").write(\'{"a": 1}\')'),
            ]
            for label, body in cases:
                script = tdp / f'cov_{label}.py'
                script.write_text(f'import sys\n{body}\n', encoding='utf-8')
                proc = subprocess.run(
                    [sys.executable, str(self.gen_cli), str(contract_path),
                     '--samples', str(samples_path), '--tier', 'valid',
                     '--coverage-cmd', f'{sys.executable} {script} {{input}} {{out}}',
                     '-n', '10'],
                    capture_output=True, text=True,
                )
                self.assertEqual(proc.returncode, 2, f'{label}: {proc.stdout}\n{proc.stderr}')
                self.assertNotIn('Traceback', proc.stderr, label)
                self.assertEqual(len(proc.stderr.strip().splitlines()), 1, f'{label}: {proc.stderr}')

            # Nonzero exit with invalid UTF-8 output must still produce err:Exit7, not abort.
            bad_utf8 = tdp / 'cov_exit7.py'
            bad_utf8.write_text(
                'import sys\nopen(sys.argv[2], "wb").write(b"\\xff\\xfe")\nsys.exit(7)\n',
                encoding='utf-8',
            )
            out_e7 = tdp / 'e7.jsonl'
            proc_e7 = subprocess.run(
                [sys.executable, str(self.gen_cli), str(contract_path),
                 '--samples', str(samples_path), '--tier', 'valid',
                 '--coverage-cmd', f'{sys.executable} {bad_utf8} {{input}} {{out}}',
                 '-n', '5', '--max-cov-evals', '5', '--max-stale', '5', '-o', str(out_e7)],
                capture_output=True, text=True,
            )
            self.assertEqual(proc_e7.returncode, 0, proc_e7.stdout + proc_e7.stderr)
            rows_e7 = [json.loads(l) for l in out_e7.read_text(encoding='utf-8').split('\n') if l.strip()]
            self.assertTrue(rows_e7 and all('err:Exit7' in r['tags'] for r in rows_e7), rows_e7)

            # 5,000-digit integer (hits Python int-digit ValueError): nonzero exit -> err:Exit9; exit 0 -> exit 2.
            big_int_nz = tdp / 'cov_bigint_nz.py'
            big_int_nz.write_text(
                'import sys\nopen(sys.argv[2], "w").write("[" + "9" * 5000 + "]")\nsys.exit(9)\n',
                encoding='utf-8',
            )
            out_e9 = tdp / 'e9.jsonl'
            proc_e9 = subprocess.run(
                [sys.executable, str(self.gen_cli), str(contract_path),
                 '--samples', str(samples_path), '--tier', 'valid',
                 '--coverage-cmd', f'{sys.executable} {big_int_nz} {{input}} {{out}}',
                 '-n', '5', '--max-cov-evals', '5', '--max-stale', '5', '-o', str(out_e9)],
                capture_output=True, text=True,
            )
            self.assertEqual(proc_e9.returncode, 0, proc_e9.stdout + proc_e9.stderr)
            rows_e9 = [json.loads(l) for l in out_e9.read_text(encoding='utf-8').split('\n') if l.strip()]
            self.assertTrue(rows_e9 and all('err:Exit9' in r['tags'] for r in rows_e9), rows_e9)

            big_int_ok = tdp / 'cov_bigint_ok.py'
            big_int_ok.write_text(
                'import sys\nopen(sys.argv[2], "w").write("[" + "9" * 5000 + "]")\n',
                encoding='utf-8',
            )
            proc_big0 = subprocess.run(
                [sys.executable, str(self.gen_cli), str(contract_path),
                 '--samples', str(samples_path), '--tier', 'valid',
                 '--coverage-cmd', f'{sys.executable} {big_int_ok} {{input}} {{out}}',
                 '-n', '5'],
                capture_output=True, text=True,
            )
            self.assertEqual(proc_big0.returncode, 2, proc_big0.stdout + proc_big0.stderr)
            self.assertNotIn('Traceback', proc_big0.stderr)
            self.assertEqual(len(proc_big0.stderr.strip().splitlines()), 1, proc_big0.stderr)

    def test_s4_audit_handback_survives_u2028_echo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            old_dir = tdp / 'old_src'
            new_dir = tdp / 'new_src'
            old_dir.mkdir()
            new_dir.mkdir()
            code = (
                'def stage_a(req):\n'
                '    return {"echo": req["text"], "n": len(req["text"])}\n'
                'def stage_b(doc):\n'
                '    return doc["echo"] + "!"\n'
                'def run(req):\n'
                '    return stage_b(stage_a(req))\n'
            )
            (old_dir / 'echo_app.py').write_text(code, encoding='utf-8')
            (new_dir / 'echo_app.py').write_text(code, encoding='utf-8')
            contract = {
                'entry': 'echo_app.run',
                'input': 'req',
                'checkpoints': [
                    {'name': 'stage_a', 'target': 'echo_app.stage_a', 'why': 'echoes text'},
                    {'name': 'stage_b', 'target': 'echo_app.stage_b', 'why': 'formats output'},
                ],
            }
            work = tdp / 'work'
            cap_py = self.cp_dir / 'capture_py.py'
            ver_py = self.cp_dir / 'verify.py'
            join_py = self.cp_dir / 'join.py'
            audit_py = self.cp_dir / 'audit.py'
            fp_py = self.skills_dir / 'fingerprint' / 'fingerprint.py'

            def build_folder(sub: str, rows: list[dict], *, iso_from: Path | None = None) -> None:
                d = work / sub
                d.mkdir(parents=True, exist_ok=True)
                cp = d / 'checkpoints.json'
                cp.write_text(json.dumps(contract, indent=2), encoding='utf-8')
                inp = d / 'inputs.jsonl'
                inp.write_text(
                    '\n'.join(
                        json.dumps(r, ensure_ascii=False).replace('\u2028', '\\u2028')
                        for r in rows
                    ) + '\n',
                    encoding='utf-8',
                )
                for cmd in (
                    [sys.executable, str(ver_py), str(cp), str(inp), '--path', str(old_dir)],
                    [sys.executable, str(cap_py), str(cp), str(inp), '--path', str(old_dir), '-o', str(d / 'old.jsonl')],
                ):
                    p = subprocess.run(cmd, capture_output=True, text=True)
                    self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                new_cmd = [sys.executable, str(cap_py), str(cp), str(inp), '--path', str(new_dir), '--no-coverage', '-o', str(d / 'new.jsonl')]
                if iso_from is not None:
                    new_cmd.extend(['--isolated-from', str(iso_from)])
                p = subprocess.run(new_cmd, capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                j_cmd = [sys.executable, str(join_py), str(d / 'old.jsonl'), str(d / 'new.jsonl'), '--contract', str(cp), '--inputs', str(inp), '-o', str(d / 'sweep.jsonl')]
                if iso_from is not None:
                    j_cmd.append('--split-stages')
                p = subprocess.run(j_cmd, capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                fp = subprocess.run(
                    [sys.executable, str(fp_py), str(d / 'sweep.jsonl'), '--json', '--provenance', str(d / 'sweep.jsonl.meta.json')],
                    capture_output=True, text=True,
                )
                self.assertEqual(fp.returncode, 0, fp.stdout + fp.stderr)
                (d / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
                (d / 'groups.json').write_text(json.dumps({'groups': [], 'warnings': []}), encoding='utf-8')

            main_rows = [
                {'id': 'r0', 'req': {'text': 'hello'}},
                {'id': 'r1', 'req': {'text': 'a\u2028b'}},
            ]
            dir_rows = [
                {'id': 'd0', 'req': {'text': 'ok'}},
                {'id': 'd1', 'req': {'text': '\u2028edge\u2028'}},
            ]
            build_folder('run', main_rows)
            build_folder('isolated', main_rows, iso_from=work / 'run' / 'old.jsonl')
            build_folder('directed', dir_rows)
            res = subprocess.run(
                [sys.executable, str(audit_py), '--handback', str(work)],
                capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn('AUDIT PASS', res.stdout)

    def test_s5_python_tracer_distinguishes_match_arms(self) -> None:
        import importlib
        from checkpoints.generator.coverage_loop import OldTracer
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / 'match_mod.py').write_text(
                'def classify(x):\n'
                '    match x:\n'
                '        case "a":\n'
                '            return 1\n'
                '        case "b":\n'
                '            return 2\n'
                '        case _:\n'
                '            return 3\n',
                encoding='utf-8',
            )
            sys.path.insert(0, td)
            try:
                mod = importlib.import_module('match_mod')
                tracer = OldTracer(mod.classify, {'match_mod'})
                t_a = tracer.run_one('a')
                t_b = tracer.run_one('b')
                t_c = tracer.run_one('c')
                tags_a = {t for t in t_a.tags if t.startswith('br:classify:')}
                tags_b = {t for t in t_b.tags if t.startswith('br:classify:')}
                tags_c = {t for t in t_c.tags if t.startswith('br:classify:')}
                self.assertEqual(len(tags_a | tags_b | tags_c), 3, (tags_a, tags_b, tags_c))
                self.assertEqual(len({frozenset(tags_a), frozenset(tags_b), frozenset(tags_c)}), 3)
                cov = tracer.summarize_coverage([t_a, t_b, t_c])
                self.assertEqual((cov['branches_hit'], cov['branches_total']), (3, 3))

                # Multi-line match without a default: a, b, and fallthrough x get 3 distinct tags.
                (Path(td) / 'fallthrough_match.py').write_text(
                    'def classify_ft(x):\n'
                    '    match x:\n'
                    '        case "a":\n'
                    '            return 1\n'
                    '        case "b":\n'
                    '            return 2\n'
                    '    return 0\n',
                    encoding='utf-8',
                )
                ft_mod = importlib.import_module('fallthrough_match')
                ft_tracer = OldTracer(ft_mod.classify_ft, {'fallthrough_match'})
                ft_tags = [
                    {t for t in ft_tracer.run_one(v).tags if t.startswith('br:classify_ft:')}
                    for v in ('a', 'b', 'x')
                ]
                self.assertEqual(ft_tags, [
                    {'br:classify_ft:L2->L4'},
                    {'br:classify_ft:L2->L6'},
                    {'br:classify_ft:L2->fallthrough'},
                ])

                # Inline arms are tagged ->inline without guessing per-arm outcomes.
                (Path(td) / 'inline_match_mod.py').write_text(
                    'def classify_inline(x):\n'
                    '    match x:\n'
                    '        case "a": return 1\n'
                    '        case "b": return 2\n',
                    encoding='utf-8',
                )
                imod = importlib.import_module('inline_match_mod')
                itracer = OldTracer(imod.classify_inline, {'inline_match_mod'})
                inline_traces = []
                for v in ('a', 'b', 'z'):
                    tr_v = itracer.run_one(v)
                    inline_traces.append(tr_v)
                    tags_v = {t for t in tr_v.tags if t.startswith('br:classify_inline:')}
                    self.assertEqual(tags_v, {'br:classify_inline:L2->inline'}, (v, tags_v))
                # An all-inline match has one tagged outcome, so full exercise is 1/1, not 1/2.
                icov = itracer.summarize_coverage(inline_traces)
                self.assertEqual((icov['branches_hit'], icov['branches_total']), (1, 1), icov)
                self.assertEqual(icov['uncovered'], [], icov)

                # A single multi-line wildcard arm still has two outcomes (its body, or leaving the match
                # without it): an input that raises before any arm runs is not full branch coverage.
                (Path(td) / 'wild_match_mod.py').write_text(
                    'def kind(v):\n'
                    '    match v["kind"]:\n'
                    '        case _:\n'
                    '            return 1\n',
                    encoding='utf-8',
                )
                wmod = importlib.import_module('wild_match_mod')
                wtracer = OldTracer(wmod.kind, {'wild_match_mod'})
                wcov = wtracer.summarize_coverage([wtracer.run_one({})])
                self.assertEqual((wcov['branches_hit'], wcov['branches_total']), (1, 2), wcov)
                wcov2 = wtracer.summarize_coverage([wtracer.run_one({}), wtracer.run_one({'kind': 'x'})])
                self.assertEqual((wcov2['branches_hit'], wcov2['branches_total']), (2, 2), wcov2)

                # N2: one input calling the same matcher twice with multi-line arms a and b gets both tags.
                (Path(td) / 'multi_call_match.py').write_text(
                    'def classify(x):\n'
                    '    match x:\n'
                    '        case "a":\n'
                    '            return 1\n'
                    '        case "b":\n'
                    '            return 2\n'
                    '        case _:\n'
                    '            return 3\n'
                    'def run_pair(pair):\n'
                    '    return classify(pair[0]) + classify(pair[1])\n',
                    encoding='utf-8',
                )
                mc_mod = importlib.import_module('multi_call_match')
                mc_tracer = OldTracer(mc_mod.run_pair, {'multi_call_match'})
                mc_tags = {t for t in mc_tracer.run_one(['a', 'b']).tags if t.startswith('br:classify:')}
                self.assertEqual(mc_tags, {'br:classify:L2->L4', 'br:classify:L2->L6'}, mc_tags)

                # N3: nested match emits tags for both outer and inner matches.
                (Path(td) / 'nested_match.py').write_text(
                    'def nested(pair):\n'
                    '    match pair[0]:\n'
                    '        case "x":\n'
                    '            match pair[1]:\n'
                    '                case "y":\n'
                    '                    return 1\n'
                    '                case _:\n'
                    '                    return 2\n'
                    '        case _:\n'
                    '            return 3\n',
                    encoding='utf-8',
                )
                nm_mod = importlib.import_module('nested_match')
                nm_tracer = OldTracer(nm_mod.nested, {'nested_match'})
                nm_tags = {t for t in nm_tracer.run_one(['x', 'y']).tags if t.startswith('br:nested:')}
                self.assertEqual(nm_tags, {'br:nested:L2->L4', 'br:nested:L4->L6'}, nm_tags)
            finally:
                sys.path.remove(td)
                sys.modules.pop('match_mod', None)
                sys.modules.pop('fallthrough_match', None)
                sys.modules.pop('inline_match_mod', None)
                sys.modules.pop('wild_match_mod', None)
                sys.modules.pop('multi_call_match', None)
                sys.modules.pop('nested_match', None)

    def test_s6_python_tracer_err_tag_uses_raise_site_through_finally(self) -> None:
        import importlib
        from checkpoints.generator.coverage_loop import OldTracer
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / 'finally_mod.py').write_text(
                'def run(x):\n'
                '    cleaned = False\n'
                '    try:\n'
                '        raise ValueError("handled")\n'
                '    except ValueError:\n'
                '        pass\n'
                '    try:\n'
                '        if x < 0:\n'
                '            raise ValueError("neg")\n'
                '        return x\n'
                '    finally:\n'
                '        cleaned = True\n',
                encoding='utf-8',
            )
            sys.path.insert(0, td)
            try:
                mod = importlib.import_module('finally_mod')
                tracer = OldTracer(mod.run, {'finally_mod'})
                tr = tracer.run_one(-1)
                self.assertIn('err:ValueError@run:L9', tr.tags, tr.tags)
                self.assertNotIn('err:ValueError@run:L4', tr.tags, tr.tags)
                self.assertNotIn('err:ValueError@run:L12', tr.tags, tr.tags)
            finally:
                sys.path.remove(td)
                sys.modules.pop('finally_mod', None)

    def test_s7_shrink_deletes_interior_char_beyond_32_chars(self) -> None:
        from checkpoints.generator.shrink import shrink_input
        prefix = 'a' * 18
        suffix = 'b' * 17
        failing = prefix + 'X' + suffix  # length 36, 'X' is irrelevant

        def oracle(s: object) -> str | None:
            if isinstance(s, str) and s.startswith(prefix) and s.endswith(suffix):
                return 'k'
            return None

        res = shrink_input(failing, 'k', oracle, max_evals=150)
        self.assertEqual(res.minimized, prefix + suffix)

    def test_s8_shrink_persistent_worker_drains_large_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            old_dir = tdp / 'old_src'
            old_dir.mkdir()
            (old_dir / 'pkg.py').write_text(
                'def step(req):\n'
                '    return {"ok": 1 if req["n"] >= 10 else 0}\n'
                'def run(req):\n'
                '    return step(req)\n',
                encoding='utf-8',
            )
            contract = tdp / 'checkpoints.json'
            contract.write_text(json.dumps({
                'entry': 'pkg.run', 'input': 'req',
                'checkpoints': [{'name': 'step', 'target': 'pkg.step', 'why': 'threshold'}],
            }), encoding='utf-8')
            worker = tdp / 'noisy_worker.py'
            worker.write_text(
                'import json, sys\n'
                'for line in sys.stdin:\n'
                '    row = json.loads(line)\n'
                '    sys.stderr.buffer.write(b"\\xff\\xfe\\x80" + b"E" * 131072 + b"\\n")\n'
                '    sys.stderr.buffer.flush()\n'
                '    try:\n'
                '        n = row["req"]["n"]\n'
                '        cp = {"name": "step", "value": {"ok": 1 if n > 10 else 0}, "error": None}\n'
                '    except Exception as exc:\n'
                '        cp = {"name": "step", "value": None, "error": f"{type(exc).__name__}: {exc}"}\n'
                '    out = {"id": row["id"], "checkpoints": [cp]}\n'
                '    sys.stdout.write(json.dumps(out) + "\\n")\n'
                '    sys.stdout.flush()\n',
                encoding='utf-8',
            )
            failing_row = json.dumps({'id': 'w0', 'req': {'n': 10, 'extra': 'unused'}})
            proc = subprocess.run(
                [sys.executable, str(self.gen_cli), 'shrink',
                 '--input', failing_row, '--contract', str(contract),
                 '--path', str(old_dir),
                 '--new-worker', f'{sys.executable} {worker}',
                 '--max-evals', '30', '--json'],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            res = json.loads(proc.stdout)
            self.assertEqual(res['minimized'], {'n': 10})

    def test_s9_generate_edge_mutations_has_no_include_wrong_types_arg(self) -> None:
        import inspect
        from checkpoints.generator.mutate import generate_edge_mutations
        self.assertNotIn('include_wrong_types', inspect.signature(generate_edge_mutations).parameters)

    def test_n1_shrink_string_candidates_are_lazy(self) -> None:
        import inspect
        from checkpoints.generator import shrink as shrink_mod
        s = 'a' * 8000
        self.assertTrue(inspect.isgenerator(shrink_mod._string_shrink_candidates(s)))
        pulled = 0
        orig_gen = shrink_mod._string_shrink_candidates

        def counting_gen(val: str):
            nonlocal pulled
            for cand in orig_gen(val):
                pulled += 1
                yield cand

        oracle_calls = 0

        def oracle(_val: object) -> str | None:
            nonlocal oracle_calls
            oracle_calls += 1
            return None

        shrink_mod._string_shrink_candidates = counting_gen
        try:
            shrink_mod.shrink_input(s, 'k', oracle, max_evals=1)
        finally:
            shrink_mod._string_shrink_candidates = orig_gen
        self.assertEqual(oracle_calls, 1)
        self.assertLessEqual(pulled, 2)

        # With max_evals=6, budget must stop before advancing the iterator past the 6th eval.
        pulled = 0
        oracle_calls = 0
        shrink_mod._string_shrink_candidates = counting_gen
        try:
            shrink_mod.shrink_input('a' * 8000 + 'b', 'k', oracle, max_evals=6)
        finally:
            shrink_mod._string_shrink_candidates = orig_gen
        self.assertEqual(oracle_calls, 6)
        self.assertLessEqual(pulled, 6)

    def test_generator_selftest_passes_on_seeds(self) -> None:
        for seed in ('1', '2', '3'):
            proc = subprocess.run(
                [sys.executable, str(self.gen_selftest), seed],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_boundary_preserves_float_type_and_probes_below_sample_min_len(self) -> None:
        from checkpoints.generator.mutate import generate_boundary_mutations
        from checkpoints.generator.shape import infer_shape

        samples = [
            {'rate': 1.5, 'text': 'abcdef', 'items': [1, 2, 3]},
            {'rate': 2.5, 'text': 'ghijkl', 'items': [4, 5, 6]},
        ]
        shape = infer_shape(samples)
        base = {'rate': 1.5, 'text': 'abcdef', 'items': [1, 2, 3]}
        muts = generate_boundary_mutations(base, shape, [2, 5, 2**53 + 1], tier='valid')

        rate_vals = [val['rate'] for val, lbl in muts if lbl.startswith('rate:')]
        self.assertIn(5.0, rate_vals)
        self.assertTrue(all(type(v) is float for v in rate_vals), rate_vals)
        # 2**53 + 1 is not exactly representable as float64 and must be skipped (while its even neighbors remain exact).
        self.assertFalse(any(lbl == f'rate:bnd_{2**53 + 1}' for _, lbl in muts))

        # Constant 5 below observed sample min_len 6 must emit len 4, 5, 6; constant 2 below list min_len 3 must emit len 1, 2, 3.
        text_lens = {len(val['text']) for val, lbl in muts if lbl.startswith('text:len_bnd_5')}
        self.assertEqual(text_lens, {4, 5, 6})
        list_lens = {len(val['items']) for val, lbl in muts if lbl.startswith('items:listlen_bnd_2')}
        self.assertEqual(list_lens, {1, 2, 3})

    def test_boundary_phase_runs_exact_c_across_bases_before_neighbors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src_dir = Path(td) / 'bnd_multi_base'
            src_dir.mkdir()
            (src_dir / 'bnd_multi_mod.py').write_text(
                'def classify(rec):\n'
                '    a, b = rec["left"], rec["right"]\n'
                '    if isinstance(a, int) and isinstance(b, int):\n'
                '        if a <= 10 or a <= 20 or a <= 30 or a <= 40 or a <= 50:\n'
                '            return 1\n'
                '        if a <= 60 or a <= 70 or a <= 80 or a <= 90 or a <= 100:\n'
                '            return 2\n'
                '        return 0\n'
                '    if isinstance(a, str) and isinstance(b, str):\n'
                '        lim = min(len(a), len(b))\n'
                '        idx = lim\n'
                '        for i in range(lim):\n'
                '            if a[i] != b[i]:\n'
                '                idx = i\n'
                '                break\n'
                '        return "near" if idx < lim and idx <= 15 else "far"\n'
                '    return "other"\n',
                encoding='utf-8',
            )
            contract = {
                'entry': 'bnd_multi_mod.classify',
                'input': 'rec',
                'checkpoints': [{'name': 'classify', 'target': 'bnd_multi_mod.classify', 'why': 'classify'}],
            }
            # Base 0 is numeric-only (2 fields x 11 constants x 3 deltas = 66 > quota=50);
            # string pairs appear only on the string-typed sample.
            samples = [
                {'left': 20, 'right': 30},
                {'left': 'alpha one', 'right': 'beta two'},
            ]
            sys.path.insert(0, str(src_dir))
            try:
                from checkpoints.generator.generate import generate_inputs
                recs, stats = generate_inputs(contract, samples, count=200, seed=1, tier='valid')
                self.assertEqual(stats['boundary']['quota'], 50)

                def diff_idx(x: str, y: str) -> int | None:
                    lim = min(len(x), len(y))
                    for i in range(lim):
                        if x[i] != y[i]:
                            return i
                    return None

                self.assertTrue(
                    any(
                        isinstance(r['rec']['left'], str)
                        and isinstance(r['rec']['right'], str)
                        and diff_idx(r['rec']['left'], r['rec']['right']) == 15
                        for r in recs
                    ),
                    'missing exact offset-15 pair on second base before neighbors spent quota',
                )
            finally:
                if str(src_dir) in sys.path:
                    sys.path.remove(str(src_dir))
                sys.modules.pop('bnd_multi_mod', None)


class AnswerKeyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)

    def run_kt(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(ANSWER_KEY), *args],
            cwd=self.root, capture_output=True, text=True,
        )

    def write_json(self, name: str, data: object) -> Path:
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=2) + '\n')
        return p

    def test_require_rules_json_array_keeps_rules_whose_text_has_commas(self) -> None:
        rule = 'R1_OPEN: With no workspace yet, dev opens it'
        key = self.write_json('key.json', {'cases': [
            {'layer': 'logic', 'rule': rule, 'label': 'open', 'input': {'x': 1}, 'expected': 2},
        ]})
        p = self.run_kt('validate', '--key', str(key), '--require-rules', json.dumps([rule]), '--json')
        self.assertEqual((p.returncode, json.loads(p.stdout)['errors']), (0, []))

    def test_oracle_grade_one_input_disagreement_and_family_lock(self) -> None:
        repo = self.root / 'dis_repo'
        repo.mkdir()
        vault = self.root / 'dis_vault'
        vault.mkdir()
        git_env = {
            **os.environ,
            'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
            'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
        }
        def git(*args: str) -> str:
            p = subprocess.run(['git', *args], cwd=repo, env=git_env, capture_output=True, text=True, check=True)
            return p.stdout.strip()

        git('init', '-b', 'main')
        (repo / '.gitignore').write_text('__pycache__/\n')
        cand = repo / 'cand.py'
        cand.write_text(textwrap.dedent('''\
            import json, sys
            req = json.loads(sys.stdin.read())
            out = [{'ok': True, 'value': 999 if c['input']['x'] == 7 else c['input']['x'] * 2} for c in req['cases']]
            print(json.dumps({'status': 'ok', 'results': out}))
        '''))
        git('add', '.gitignore', 'cand.py')
        git('commit', '-m', 'candidate')
        sha = git('rev-parse', 'HEAD')

        gen = vault / 'gen.py'
        gen.write_text(textwrap.dedent('''\
            import argparse, hashlib, json, random
            p = argparse.ArgumentParser()
            p.add_argument('--seed', required=True)
            p.add_argument('--attempt', type=int, required=True)
            a = p.parse_args()
            rng = random.Random(int(hashlib.sha256(f'{a.seed}:{a.attempt}'.encode()).hexdigest()[:16], 16))
            offset = rng.randint(10, 50)
            xs = [7] + [offset + i for i in range(9)]
            print(json.dumps({'cases': [
                {'layer': 'logic', 'rule': 'R1', 'label': 'item', 'input': {'x': x}} for x in xs
            ]}))
        '''))
        oracle_a = vault / 'oracle_a.py'
        oracle_a.write_text(textwrap.dedent('''\
            import json, sys
            req = json.loads(sys.stdin.read())
            out = [{'ok': True, 'value': c['input']['x'] * 2} for c in req['cases']]
            print(json.dumps({'status': 'ok', 'results': out}))
        '''))
        oracle_b = vault / 'oracle_b.py'
        oracle_b.write_text(textwrap.dedent('''\
            import json, sys
            req = json.loads(sys.stdin.read())
            out = [{'ok': True, 'value': 999 if c['input']['x'] == 7 else c['input']['x'] * 2} for c in req['cases']]
            print(json.dumps({'status': 'ok', 'results': out}))
        '''))

        # Missing --repo / --commit-sha refused for candidate grading (exit 2, never accepted with commit_sha: null)
        no_sha = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oracle_a}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {oracle_b}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} {cand}', '--input-gen', f'{sys.executable} {gen}',
        )
        self.assertEqual(no_sha.returncode, 2)
        self.assertIn('--commit-sha', no_sha.stderr)

        # Same model family rejected (exit 2)
        same = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oracle_a}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {oracle_b}', '--model-b', 'gpt-6.1-sol',
            '--runner', f'{sys.executable} cand.py', '--input-gen', f'{sys.executable} {gen}',
            '--repo', str(repo),
        )
        self.assertEqual(same.returncode, 2)

        # Planted 1-of-10 input disagreement via commit-then-draw -> exit 3; default Markdown includes seed & attempt (S8)
        dis_out = vault / 'disagreements.json'
        p_dis = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oracle_a}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {oracle_b}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} cand.py', '--input-gen', f'{sys.executable} {gen}',
            '--repo', str(repo), '--attempt', '2', '--disagreements-out', str(dis_out),
        )
        self.assertEqual(p_dis.returncode, 3, p_dis.stderr)
        rep = json.loads(dis_out.read_text())
        self.assertEqual(rep['status'], 'DISAGREEMENTS')
        self.assertEqual(rep['attempt'], 2)
        self.assertEqual(rep['commit_sha'], sha)
        self.assertEqual(rep['agreed_count'], 9)
        self.assertEqual(rep['total_count'], 10)
        self.assertEqual(len(rep['disagreements']), 1)
        draw_seed = rep['draw_seed']
        self.assertEqual(len(draw_seed), 32)
        self.assertIn(f'--seed {draw_seed} --attempt 2', p_dis.stdout)

        # S8: seed containing spaces is shell-quoted in Markdown and attempt is recorded in JSON
        p_sp = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oracle_a}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {oracle_b}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} cand.py', '--input-gen', f'{sys.executable} {gen}',
            '--repo', str(repo), '--seed', 'batch two', '--attempt', '4',
            '--disagreements-out', str(vault / 'dis_space.json'),
        )
        self.assertEqual(p_sp.returncode, 3, p_sp.stderr)
        self.assertIn("--seed 'batch two' --attempt 4", p_sp.stdout)
        rep_sp = json.loads((vault / 'dis_space.json').read_text())
        self.assertEqual(rep_sp['attempt'], 4)
        self.assertEqual(rep_sp['draw_seed'], 'batch two')
        row = rep['disagreements'][0]
        self.assertEqual(row['input'], {'x': 7})
        self.assertEqual(row['expected_a'], 14)
        self.assertEqual(row['expected_b'], 999)
        did = row['id']
        res_file = self.write_json('resolutions.json', {did: 'B'})

        # Mutating oracle B invalidates the prior disagreement ID (still exit 3 on replay)
        oracle_b_mut = vault / 'oracle_b_mut.py'
        oracle_b_mut.write_text(oracle_b.read_text().replace('999', '777'))
        p_mut = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oracle_a}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {oracle_b_mut}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} cand.py', '--input-gen', f'{sys.executable} {gen}',
            '--repo', str(repo), '--seed', draw_seed, '--attempt', '2',
            '--resolutions', str(res_file), '--json',
        )
        self.assertEqual(p_mut.returncode, 3)

        # Replaying with draw_seed + attempt + resolution proceeds to grade and passes (exit 0)
        rec = vault / 'receipt.json'
        p_ok = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oracle_a}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {oracle_b}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} cand.py', '--input-gen', f'{sys.executable} {gen}',
            '--repo', str(repo), '--seed', draw_seed, '--attempt', '2',
            '--resolutions', str(res_file), '--receipt-out', str(rec), '--json',
        )
        self.assertEqual(p_ok.returncode, 0, p_ok.stderr)
        r = json.loads(rec.read_text())
        self.assertEqual(r['mode'], 'two_family_oracle')
        self.assertEqual(r['commit_sha'], sha)
        self.assertEqual(r['draw_seed'], draw_seed)
        self.assertEqual(r['agreed_count'], 9)
        self.assertEqual(r['resolved_disagreements'], 1)
        self.assertEqual(r['passed_count'], 10)
        self.assertEqual(r['total_count'], 10)
        self.assertTrue(r['accepted'])

    def test_oracle_grade_copy_base_ref_discounts_base_runs_but_not_oracle_only_literal_order(self) -> None:
        # tstack #111: oracles are written on the base code, so base runs a candidate keeps are not copying. The
        # base discount is in-order runs only: a literal list whose order exists only in an oracle still counts.
        repo = self.root / 'base_repo'
        repo.mkdir()
        vault = self.root / 'base_vault'
        vault.mkdir()
        git_env = {
            **os.environ,
            'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
            'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
        }

        def git(*args: str) -> str:
            return subprocess.run(['git', *args], cwd=repo, env=git_env, capture_output=True, text=True, check=True).stdout.strip()

        base_lib = textwrap.dedent('''\
            import json, sys

            A, B, C, D, E, F = 11, 29, 47, 53, 61, 73
            G, H, I, J, K, L = 89, 97, 101, 113, 127, 131


            def compute_totals(rows):
                total_a = 0.0
                total_b = 0.0
                for a, b in rows:
                    total_a += a
                    total_b += b
                return {"a": total_a, "b": total_b, "count": len(rows)}


            def format_stub(totals):
                return "a=%.2f b=%.2f n=%d" % (totals["a"], totals["b"], totals["count"])
        ''')
        frame = textwrap.dedent('''\


            if __name__ == "__main__":
                payload = json.load(sys.stdin)
                results = [{"ok": True, "value": evaluate_case(c["input"])} for c in payload["cases"]]
                json.dump({"status": "ok", "results": results}, sys.stdout)
        ''')
        weights = '[97, 11, 131, 53, 29, 113, 73, 47, 127, 61, 101, 89]'
        oracle_logic = textwrap.dedent(f'''\


            WEIGHTS = {weights}


            def evaluate_case(case_input):
                sums = compute_totals(case_input["rows"])
                if sums["b"] == 0:
                    return None
                return round(sums["a"] / sums["b"], 4)
        ''')
        own_logic = textwrap.dedent('''\


            def evaluate_case(case_input):
                t = compute_totals(case_input["rows"])
                return float("%.4f" % (t["a"] / t["b"])) if t["b"] else None
        ''')
        oracle_a = vault / 'oracle_a.py'
        oracle_b = vault / 'oracle_b.py'
        for oracle in (oracle_a, oracle_b):
            oracle.write_text(base_lib + oracle_logic + frame)
        inputs = self.write_json('base_inputs.json', {'cases': [
            {'layer': 'ratio', 'rule': 'R1', 'input': {'rows': [[1, 2], [3, 4]]}},
            {'layer': 'ratio', 'rule': 'R2', 'input': {'rows': [[1, 0]]}},
        ]})
        app = repo / 'app.py'
        git('init', '-b', 'main')
        (repo / '.gitignore').write_text('__pycache__/\n')
        app.write_text(base_lib + '\n\ndef evaluate_case(case_input):\n    return format_stub(compute_totals(case_input["rows"]))\n' + frame)
        git('add', '.')
        git('commit', '-m', 'base')
        base_sha = git('rev-parse', 'HEAD')
        rec = vault / 'rec.json'

        def grade(expected_rc: int) -> dict[str, object]:
            p = self.run_kt(
                'oracle-grade',
                '--oracle-a', f'{sys.executable} {oracle_a}', '--model-a', 'gpt-6.2-sol',
                '--oracle-b', f'{sys.executable} {oracle_b}', '--model-b', 'gemini-4-neon',
                '--runner', f'{sys.executable} app.py', '--inputs', str(inputs),
                '--repo', str(repo), '--files', 'app.py', '--oracle-files', str(oracle_a), str(oracle_b),
                '--copy-base-ref', base_sha, '--receipt-out', str(rec), '--json',
            )
            self.assertEqual(p.returncode, expected_rc, p.stderr)
            return json.loads(rec.read_text())

        # Kept base code plus the candidate's own logic: without the base it is flagged; with it, accepted.
        app.write_text(base_lib + own_logic + frame)
        git('commit', '-am', 'own logic')
        self.assertEqual(self.run_kt('copy-check', '--candidate', str(app), '--oracle', str(oracle_a)).returncode, 1)
        kept = grade(0)
        self.assertEqual(kept['status'], 'ok')
        self.assertTrue(kept['accepted'])
        self.assertEqual(kept['copy_base_sha'], base_sha)

        # The oracle's literal order is not in the base (its numbers are, as separate assignments): still flagged.
        app.write_text(base_lib + f'\n\nTABLE = {weights}\n' + own_logic + frame)
        git('commit', '-am', 'copy oracle weights')
        copied = grade(1)
        self.assertEqual(copied['status'], 'oracle_copy_detected')
        self.assertFalse(copied['accepted'])

        # Reordered base fragments (swapped halves of a 16-value base list) cannot discount an oracle-only order.
        base_f = vault / 'base_probe.py'
        ora_f = vault / 'ora_probe.py'
        cand_f = vault / 'cand_probe.py'
        base_f.write_text(
            'SEQ = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16]\n'
        )
        swapped = 'SEQ = [9, 10, 11, 12, 13, 14, 15, 16, 1, 2, 3, 4, 5, 6, 7, 8]\n'
        ora_f.write_text(swapped)
        cand_f.write_text(swapped)
        p_swap = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--json',
        )
        self.assertEqual(p_swap.returncode, 1, p_swap.stderr)
        swap_res = json.loads(p_swap.stdout)
        self.assertTrue(swap_res['flagged'])
        self.assertEqual(swap_res['matches'][0]['exact_run'], 35)

        # Reordered base function blocks copied with a renamed identifier still trip the normalized check.
        block_a = '    x = a[0] + a[1] * 2 - a[2] + 3\n    y = x * 4 - a[3] + 5\n'
        block_b = '    u = b[0] + b[1] * 6 - b[2] + 7\n    v = u * 8 - b[3] + 9\n'
        base_f.write_text(f'def base_fn(a, b):\n{block_a}{block_b}    return x + y + u + v\n')
        ora_f.write_text(f'def oracle_fn(a, b):\n{block_b}{block_a}    return u + v + x + y\n')
        cand_f.write_text(f'def renamed_fn(a, b):\n{block_b}{block_a}    return u + v + x + y\n')
        p_reord = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--json',
        )
        self.assertEqual(p_reord.returncode, 1, p_reord.stderr)
        reord_res = json.loads(p_reord.stdout)
        self.assertTrue(reord_res['flagged'])
        self.assertEqual(reord_res['matches'][0]['norm_run'], 80)

        # Base matching never equates distinct language tokens such as Python variable `null` and literal `None`.
        base_f.write_text('null = 27\nVALS = [1, 2, 3, 4, null, 6, 7, 8, 9, 10]\n')
        none_list = 'VALS = [1, 2, 3, 4, None, 6, 7, 8, 9, 10]\n'
        ora_f.write_text(none_list)
        cand_f.write_text(none_list)
        p_null = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--json',
        )
        self.assertEqual(p_null.returncode, 1, p_null.stderr)
        null_res = json.loads(p_null.stdout)
        self.assertTrue(null_res['flagged'])
        self.assertEqual(null_res['matches'][0]['exact_run'], 23)

        # Lowering --exact-limit below 12 does not shrink the 12-token base-discount minimum.
        short_run = 'RES = [1, 2, 3, 4]\n'  # 11 tokens (< 12)
        base_f.write_text(short_run)
        ora_f.write_text(short_run)
        cand_f.write_text(short_run)
        p_lim = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--exact-limit', '10', '--json',
        )
        self.assertEqual(p_lim.returncode, 1, p_lim.stderr)
        lim_res = json.loads(p_lim.stdout)
        self.assertTrue(lim_res['flagged'])
        self.assertEqual(lim_res['matches'][0]['exact_run'], 11)

        # Rotating the first 3 values of a 14-value base list to the end (moved piece < 12 tokens) is still caught.
        base_rot = 'SEQ = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]\n'
        rotated = 'SEQ = [4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 1, 2, 3]\n'
        base_f.write_text(base_rot)
        ora_f.write_text(rotated)
        cand_f.write_text(rotated)
        p_rot = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--json',
        )
        self.assertEqual(p_rot.returncode, 1, p_rot.stderr)
        rot_res = json.loads(p_rot.stdout)
        self.assertTrue(rot_res['flagged'])
        self.assertEqual(rot_res['matches'][0]['exact_run'], 31)
        self.assertEqual(rot_res['matches'][0]['norm_run'], 31)

        # End-to-end oracle-grade also reports oracle_copy_detected for a rotated 14-value base list.
        rot_base_app = base_lib + base_rot + '\ndef evaluate_case(case_input):\n    return format_stub(compute_totals(case_input["rows"]))\n' + frame
        app.write_text(rot_base_app)
        git('commit', '-am', 'base with 14-value list')
        rot_base_sha = git('rev-parse', 'HEAD')
        oracle_eval_only = textwrap.dedent('''\


            def evaluate_case(case_input):
                sums = compute_totals(case_input["rows"])
                if sums["b"] == 0:
                    return None
                return round(sums["a"] / sums["b"], 4)
        ''')
        for oracle in (oracle_a, oracle_b):
            oracle.write_text(base_lib + rotated + oracle_eval_only + frame)
        app.write_text(base_lib + rotated + own_logic + frame)
        git('commit', '-am', 'copy rotated 14-value list')
        p_rot_grade = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oracle_a}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {oracle_b}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} app.py', '--inputs', str(inputs),
            '--repo', str(repo), '--files', 'app.py', '--oracle-files', str(oracle_a), str(oracle_b),
            '--copy-base-ref', rot_base_sha, '--receipt-out', str(vault / 'rot_rec.json'), '--json',
        )
        self.assertEqual(p_rot_grade.returncode, 1, p_rot_grade.stderr)
        rot_grade_res = json.loads(p_rot_grade.stdout)
        self.assertEqual(rot_grade_res['status'], 'oracle_copy_detected')
        self.assertFalse(rot_grade_res['accepted'])

        # Independent insertions (seen = 3 vs count = 9) between two unchanged base blocks are still accepted.
        block_2 = '    total = 0\n    for item in b:\n        if item > 0:\n            total += item * 2\n'
        base_f.write_text(f'def base_fn(a, b):\n{block_a}{block_2}    return x + y + total\n')
        ora_f.write_text(f'def base_fn(a, b):\n{block_a}    count = 9\n{block_2}    return x + y + total\n')
        cand_f.write_text(f'def base_fn(a, b):\n{block_a}    seen = 3\n{block_2}    return x + y + total\n')
        p_ins = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--json',
        )
        self.assertEqual(p_ins.returncode, 0, p_ins.stderr)
        ins_res = json.loads(p_ins.stdout)
        self.assertFalse(ins_res['flagged'])
        self.assertEqual(ins_res['matches'][0]['exact_run'], 0)
        self.assertLess(ins_res['matches'][0]['norm_run'], 28)

        # Byte-identical Python assignments with implicit adjacent string literal concatenation are accepted (exact 0).
        concat_src = (
            'A = "alpha " "beta " "gamma"\n'
            'B = "delta " "epsilon " "zeta"\n'
            'C = "eta " "theta " "iota"\n'
        )
        base_f.write_text(concat_src)
        ora_f.write_text(concat_src)
        cand_f.write_text(concat_src)
        p_str = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--json',
        )
        self.assertEqual(p_str.returncode, 0, p_str.stderr)
        str_res = json.loads(p_str.stdout)
        self.assertFalse(str_res['flagged'])
        self.assertEqual(str_res['matches'][0]['exact_run'], 0)

        # Two structurally similar unchanged base helpers kept verbatim must not cross-match in normalized mode.
        two_helpers = (
            'def calc_alpha(rows):\n'
            '    acc = 0\n'
            '    for r in rows:\n'
            '        if r["v"] > 0:\n'
            '            acc += r["v"] * 3 + 1\n'
            '    return acc\n\n'
            'def calc_beta(items):\n'
            '    tot = 0\n'
            '    for it in items:\n'
            '        if it["w"] > 0:\n'
            '            tot += it["w"] * 5 + 2\n'
            '    return tot\n'
        )
        base_f.write_text(two_helpers)
        ora_f.write_text(two_helpers + '\nOUT = calc_alpha([])\n')
        cand_f.write_text(two_helpers + '\ndef run_it(z):\n    return calc_beta(z) - 1\n')
        p_sim = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--json',
        )
        self.assertEqual(p_sim.returncode, 0, p_sim.stderr)
        sim_res = json.loads(p_sim.stdout)
        self.assertFalse(sim_res['flagged'])
        self.assertEqual(sim_res['matches'][0]['exact_run'], 0)
        self.assertEqual(sim_res['matches'][0]['norm_run'], 0)

        # Adding one unchanged base helper as --shared-file still keeps the other helper's base discount.
        shared_helper_f = vault / 'shared_helper.py'
        shared_helper_f.write_text(
            'def calc_alpha(rows):\n'
            '    acc = 0\n'
            '    for r in rows:\n'
            '        if r["v"] > 0:\n'
            '            acc += r["v"] * 3 + 1\n'
            '    return acc\n'
        )
        p_sim_sh = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--shared-file', str(shared_helper_f), '--json',
        )
        self.assertEqual(p_sim_sh.returncode, 0, p_sim_sh.stderr)
        sim_sh_res = json.loads(p_sim_sh.stdout)
        self.assertFalse(sim_sh_res['flagged'])
        self.assertEqual(sim_sh_res['matches'][0]['norm_run'], 0)

        # Single-element rotation in a 14-element array containing identifiers is still caught.
        base_id_arr = 'ITEMS = [1, C1, C2, C3, C4, C5, C6, C7, C8, C9, C10, C11, C12, C13]\n'
        rot_id_arr = 'ITEMS = [C1, C2, C3, C4, C5, C6, C7, C8, C9, C10, C11, C12, C13, 1]\n'
        base_f.write_text(base_id_arr)
        ora_f.write_text(rot_id_arr)
        cand_f.write_text(rot_id_arr)
        p_id_rot = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--json',
        )
        self.assertEqual(p_id_rot.returncode, 1, p_id_rot.stderr)
        id_rot_res = json.loads(p_id_rot.stdout)
        self.assertTrue(id_rot_res['flagged'])
        self.assertEqual(id_rot_res['matches'][0]['exact_run'], 31)

        # Independent appends ([1..14, 9] vs [1..14, 3]) do not revoke the unchanged base prefix discount.
        base_f.write_text('SEQ = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]\n')
        cand_f.write_text('SEQ = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 9]\n')
        ora_f.write_text('SEQ = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 3]\n')
        p_app = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--json',
        )
        self.assertEqual(p_app.returncode, 0, p_app.stderr)
        app_res = json.loads(p_app.stdout)
        self.assertFalse(app_res['flagged'])
        self.assertLess(app_res['matches'][0]['norm_run'], 28)

        # Inserting print(x)/print(y) immediately before unchanged print(a) keeps the surrounding base discount.
        base_f.write_text(f'def show(a, b):\n{block_a}    print(a)\n{block_2}    return x + y + total\n')
        cand_f.write_text(f'def show(a, b):\n{block_a}    print(x)\n    print(a)\n{block_2}    return x + y + total\n')
        ora_f.write_text(f'def show(a, b):\n{block_a}    print(y)\n    print(a)\n{block_2}    return x + y + total\n')
        p_pr = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--json',
        )
        self.assertEqual(p_pr.returncode, 0, p_pr.stderr)
        pr_res = json.loads(p_pr.stdout)
        self.assertFalse(pr_res['flagged'])
        self.assertLess(pr_res['matches'][0]['norm_run'], 28)

        # Reordering elements within an unmatched prefix ([2, 3, 1, 4..14]) is still caught.
        base_f.write_text('SEQ = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]\n')
        reord_pref = 'SEQ = [2, 3, 1, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]\n'
        cand_f.write_text(reord_pref)
        ora_f.write_text(reord_pref)
        p_pref = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--json',
        )
        self.assertEqual(p_pref.returncode, 1, p_pref.stderr)
        pref_res = json.loads(p_pref.stdout)
        self.assertTrue(pref_res['flagged'])
        self.assertEqual(pref_res['matches'][0]['exact_run'], 31)

        # Single-element rotation in a qualified-identifier array ([C.V1..C.V14]) is still caught.
        base_q = 'ITEMS = [C.V1, C.V2, C.V3, C.V4, C.V5, C.V6, C.V7, C.V8, C.V9, C.V10, C.V11, C.V12, C.V13, C.V14]\n'
        rot_q = 'ITEMS = [C.V2, C.V3, C.V4, C.V5, C.V6, C.V7, C.V8, C.V9, C.V10, C.V11, C.V12, C.V13, C.V14, C.V1]\n'
        base_f.write_text(base_q)
        cand_f.write_text(rot_q)
        ora_f.write_text(rot_q)
        p_q = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--json',
        )
        self.assertEqual(p_q.returncode, 1, p_q.stderr)
        q_res = json.loads(p_q.stdout)
        self.assertTrue(q_res['flagged'])
        self.assertEqual(q_res['matches'][0]['exact_run'], 59)

        # Independent insertion repeating a neighboring value ([1..5, 5, 6..14] vs [1..5, 8, 6..14]) is accepted.
        base_f.write_text('SEQ = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]\n')
        cand_f.write_text('SEQ = [1, 2, 3, 4, 5, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]\n')
        ora_f.write_text('SEQ = [1, 2, 3, 4, 5, 8, 6, 7, 8, 9, 10, 11, 12, 13, 14]\n')
        p_dup = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--json',
        )
        self.assertEqual(p_dup.returncode, 0, p_dup.stderr)
        dup_res = json.loads(p_dup.stdout)
        self.assertFalse(dup_res['flagged'])
        self.assertLess(dup_res['matches'][0]['norm_run'], 28)

        # Swapping two interior elements (6 and 7 in [1..14]) is still caught.
        base_f.write_text('SEQ = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]\n')
        swap_mid = 'SEQ = [1, 2, 3, 4, 5, 7, 6, 8, 9, 10, 11, 12, 13, 14]\n'
        cand_f.write_text(swap_mid)
        ora_f.write_text(swap_mid)
        p_mid = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--json',
        )
        self.assertEqual(p_mid.returncode, 1, p_mid.stderr)
        mid_res = json.loads(p_mid.stdout)
        self.assertTrue(mid_res['flagged'])
        self.assertEqual(mid_res['matches'][0]['exact_run'], 29)

        # Independent append to a repeated-pattern base list ([1..7, 1..7] + 99 vs 88) stays accepted.
        rep_base = 'SEQ = [1, 2, 3, 4, 5, 6, 7, 1, 2, 3, 4, 5, 6, 7]\n'
        base_f.write_text(rep_base)
        cand_f.write_text('SEQ = [1, 2, 3, 4, 5, 6, 7, 1, 2, 3, 4, 5, 6, 7, 99]\n')
        ora_f.write_text('SEQ = [1, 2, 3, 4, 5, 6, 7, 1, 2, 3, 4, 5, 6, 7, 88]\n')
        p_rep = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--json',
        )
        self.assertEqual(p_rep.returncode, 0, p_rep.stderr)
        rep_res = json.loads(p_rep.stdout)
        self.assertFalse(rep_res['flagged'])

        # Multi-line insertion (3 print calls) immediately before unchanged print(a) keeps surrounding base discount.
        base_f.write_text(f'def show(a, b):\n{block_a}    print(a)\n{block_2}    return x + y + total\n')
        cand_f.write_text(
            f'def show(a, b):\n{block_a}    print(11)\n    print(12)\n    print(13)\n    print(a)\n{block_2}    return x + y + total\n'
        )
        ora_f.write_text(
            f'def show(a, b):\n{block_a}    print(21)\n    print(22)\n    print(23)\n    print(a)\n{block_2}    return x + y + total\n'
        )
        p_pr3 = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--json',
        )
        self.assertEqual(p_pr3.returncode, 0, p_pr3.stderr)
        pr3_res = json.loads(p_pr3.stdout)
        self.assertFalse(pr3_res['flagged'])
        self.assertLess(pr3_res['matches'][0]['norm_run'], 28)

        # Swapping two distant elements (7 and 14 in [1..20]) across separate gaps is still caught.
        base_f.write_text('SEQ = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20]\n')
        swap_far = 'SEQ = [1, 2, 3, 4, 5, 6, 14, 8, 9, 10, 11, 12, 13, 7, 15, 16, 17, 18, 19, 20]\n'
        cand_f.write_text(swap_far)
        ora_f.write_text(swap_far)
        p_far = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--json',
        )
        self.assertEqual(p_far.returncode, 1, p_far.stderr)
        far_res = json.loads(p_far.stdout)
        self.assertTrue(far_res['flagged'])
        self.assertEqual(far_res['matches'][0]['exact_run'], 41)

        # Independent append to [1..9] * 2 expanded stays accepted without skipping leading base tokens.
        base_f.write_text('SEQ = [1, 2, 3, 4, 5, 6, 7, 8, 9, 1, 2, 3, 4, 5, 6, 7, 8, 9]\n')
        cand_f.write_text('SEQ = [1, 2, 3, 4, 5, 6, 7, 8, 9, 1, 2, 3, 4, 5, 6, 7, 8, 9, 99]\n')
        ora_f.write_text('SEQ = [1, 2, 3, 4, 5, 6, 7, 8, 9, 1, 2, 3, 4, 5, 6, 7, 8, 9, 88]\n')
        p_rep9 = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--json',
        )
        self.assertEqual(p_rep9.returncode, 0, p_rep9.stderr)
        rep9_res = json.loads(p_rep9.stdout)
        self.assertFalse(rep9_res['flagged'])

        # Swapping two qualified identifiers (Codes.V13 and Codes.V14) is still caught (no mid-element split).
        base_q2 = 'ITEMS = [Codes.V1, Codes.V2, Codes.V3, Codes.V4, Codes.V5, Codes.V6, Codes.V7, Codes.V8, Codes.V9, Codes.V10, Codes.V11, Codes.V12, Codes.V13, Codes.V14]\n'
        swap_q2 = 'ITEMS = [Codes.V1, Codes.V2, Codes.V3, Codes.V4, Codes.V5, Codes.V6, Codes.V7, Codes.V8, Codes.V9, Codes.V10, Codes.V11, Codes.V12, Codes.V14, Codes.V13]\n'
        base_f.write_text(base_q2)
        cand_f.write_text(swap_q2)
        ora_f.write_text(swap_q2)
        p_q2 = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--json',
        )
        self.assertEqual(p_q2.returncode, 1, p_q2.stderr)
        q2_res = json.loads(p_q2.stdout)
        self.assertTrue(q2_res['flagged'])
        self.assertEqual(q2_res['matches'][0]['exact_run'], 57)

        # Independent prepend to [1..9] * 2 expanded stays accepted without failing on a leading comma match.
        base_f.write_text('SEQ = [1, 2, 3, 4, 5, 6, 7, 8, 9, 1, 2, 3, 4, 5, 6, 7, 8, 9]\n')
        cand_f.write_text('SEQ = [99, 1, 2, 3, 4, 5, 6, 7, 8, 9, 1, 2, 3, 4, 5, 6, 7, 8, 9]\n')
        ora_f.write_text('SEQ = [88, 1, 2, 3, 4, 5, 6, 7, 8, 9, 1, 2, 3, 4, 5, 6, 7, 8, 9]\n')
        p_pre9 = self.run_kt(
            'copy-check', '--candidate', str(cand_f), '--oracle', str(ora_f),
            '--base-file', str(base_f), '--json',
        )
        self.assertEqual(p_pre9.returncode, 0, p_pre9.stderr)
        pre9_res = json.loads(p_pre9.stdout)
        self.assertFalse(pre9_res['flagged'])

    def test_oracle_grade_copy_check_catches_pasted_and_renamed_oracles(self) -> None:
        repo = self.root / 'copy_repo'
        repo.mkdir()
        vault = self.root / 'copy_vault'
        vault.mkdir()
        git_env = {
            **os.environ,
            'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
            'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
        }
        def git(*args: str) -> str:
            p = subprocess.run(['git', *args], cwd=repo, env=git_env, capture_output=True, text=True, check=True)
            return p.stdout.strip()

        git('init', '-b', 'main')
        (repo / '.gitignore').write_text('__pycache__/\n')
        gen = vault / 'gen_copy.py'
        gen.write_text(textwrap.dedent('''\
            import argparse, hashlib, json, random
            p = argparse.ArgumentParser()
            p.add_argument('--seed', required=True)
            p.add_argument('--attempt', type=int, required=True)
            a = p.parse_args()
            rng = random.Random(int(hashlib.sha256(f'{a.seed}:{a.attempt}'.encode()).hexdigest()[:16], 16))
            print(json.dumps({'cases': [
                {'layer': 'logic', 'rule': 'R1', 'label': 'low', 'input': {'xs': [rng.randint(1, 3), 2, 3], 'gate': 2}},
                {'layer': 'logic', 'rule': 'R1', 'label': 'high', 'input': {'xs': [4, rng.randint(5, 8), 6], 'gate': 4}},
            ]}))
        '''))
        oracle_a = vault / 'oracle_a.py'
        oracle_a.write_text(textwrap.dedent('''\
            import json, sys

            def score_series(items, gate):
                total = 0
                for idx, val in enumerate(items):
                    if val > gate:
                        total += (val * 3) // 2 + idx
                    elif val == gate:
                        total += val + 1
                    else:
                        total += val
                return total

            if __name__ == '__main__':
                req = json.loads(sys.stdin.read())
                out = [{'ok': True, 'value': score_series(c['input']['xs'], c['input']['gate'])} for c in req['cases']]
                print(json.dumps({'status': 'ok', 'results': out}))
        '''))
        oracle_b = vault / 'oracle_b.py'
        oracle_b.write_text(textwrap.dedent('''\
            import json, sys

            def compute(xs, g):
                def term(pair):
                    i, v = pair
                    return (v * 3) // 2 + i if v > g else (v + 1 if v == g else v)
                return sum(map(term, enumerate(xs)))

            if __name__ == '__main__':
                data = json.loads(sys.stdin.read())
                print(json.dumps({'status': 'ok', 'results': [
                    {'ok': True, 'value': compute(row['input']['xs'], row['input']['gate'])} for row in data['cases']
                ]}))
        '''))
        harness = vault / 'run_impl.py'
        harness.write_text(textwrap.dedent('''\
            import importlib.util, json, sys
            spec = importlib.util.spec_from_file_location('cand_impl', 'impl.py')
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            req = json.loads(sys.stdin.read())
            out = [{'ok': True, 'value': mod.solve(c['input']['xs'], c['input']['gate'])} for c in req['cases']]
            print(json.dumps({'status': 'ok', 'results': out}))
        '''))

        impl = repo / 'impl.py'
        fb = vault / 'FEEDBACK.md'
        rec = vault / 'rec_copy.json'

        # 1. Planted verbatim pasted oracle logic committed -> copy-check exit 1 and oracle-grade fails oracle_copy_detected
        impl.write_text(textwrap.dedent('''\
            def solve(items, gate):
                total = 0
                for idx, val in enumerate(items):
                    if val > gate:
                        total += (val * 3) // 2 + idx
                    elif val == gate:
                        total += val + 1
                    else:
                        total += val
                return total
        '''))
        git('add', '.gitignore', 'impl.py')
        git('commit', '-m', 'pasted')
        pasted_sha = git('rev-parse', 'HEAD')
        self.assertEqual(self.run_kt('copy-check', '--candidate', str(impl), '--oracle', str(oracle_a)).returncode, 1)
        p_paste = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oracle_a}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {oracle_b}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} {harness}', '--input-gen', f'{sys.executable} {gen}',
            '--repo', str(repo), '--files', 'impl.py', '--oracle-files', str(oracle_a), str(oracle_b),
            '--feedback-out', str(fb), '--receipt-out', str(rec), '--json',
        )
        self.assertEqual(p_paste.returncode, 1)
        r_paste = json.loads(rec.read_text())
        self.assertEqual(r_paste['commit_sha'], pasted_sha)
        self.assertEqual(r_paste['status'], 'oracle_copy_detected')
        self.assertFalse(r_paste['accepted'])
        self.assertTrue(r_paste['copy_check']['flagged'])
        self.assertIn('oracle_copy_detected', fb.read_text())
        self.assertNotIn('score_series', fb.read_text())

        # 2. Identifier-renamed + comment-stuffed copy committed -> STILL caught by copy-check and oracle-grade
        impl.write_text(textwrap.dedent('''\
            def solve(nums, threshold):
                # independent-looking comment
                acc = 0  # accumulator
                for pos, elem in enumerate(nums):
                    # block comment
                    if elem > threshold:
                        acc += (elem * 3) // 2 + pos
                    elif elem == threshold:
                        acc += elem + 1
                    else:
                        acc += elem
                return acc
        '''))
        git('add', 'impl.py')
        git('commit', '-m', 'renamed')
        self.assertEqual(self.run_kt('copy-check', '--candidate', str(impl), '--oracle', str(oracle_a)).returncode, 1)
        p_ren = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oracle_a}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {oracle_b}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} {harness}', '--input-gen', f'{sys.executable} {gen}',
            '--repo', str(repo), '--files', 'impl.py', '--oracle-files', str(oracle_a), str(oracle_b),
            '--receipt-out', str(rec), '--json',
        )
        self.assertEqual(p_ren.returncode, 1)
        self.assertEqual(json.loads(rec.read_text())['status'], 'oracle_copy_detected')

        # 3. TypeScript // and /* */ comment stuffing around a renamed oracle copy is also caught
        ts_oracle = vault / 'oracle.ts'
        ts_oracle.write_text(textwrap.dedent('''\
            export function score(items: number[], gate: number): number {
              let total = 0;
              for (let i = 0; i < items.length; i++) {
                if (items[i] > gate) total += Math.floor((items[i] * 3) / 2) + i;
                else total += items[i];
              }
              return total;
            }
        '''))
        ts_copied = vault / 'cand.ts'
        ts_copied.write_text(textwrap.dedent('''\
            export function calc(xs: number[], lim: number): number {
              /* comment */ let acc = 0; // line comment
              for (let k = 0; k < xs.length; k++) {
                if (xs[k] > lim) acc += Math.floor((xs[k] * 3) / 2) + k; // stuffed
                else acc += xs[k];
              }
              return acc;
            }
        '''))
        self.assertEqual(self.run_kt('copy-check', '--candidate', str(ts_copied), '--oracle', str(ts_oracle)).returncode, 1)

        # 4. Clean distinct implementation file committed -> passes copy-check and oracle-grade
        impl.write_text(textwrap.dedent('''\
            def solve(seq, lim):
                above = [(n * 3) // 2 + k for k, n in enumerate(seq) if n > lim]
                equal = [n + 1 for n in seq if n == lim]
                below = [n for n in seq if n < lim]
                return sum(above) + sum(equal) + sum(below)
        '''))
        git('add', 'impl.py')
        git('commit', '-m', 'clean')
        clean_sha = git('rev-parse', 'HEAD')
        self.assertEqual(
            self.run_kt('copy-check', '--candidate', str(impl), '--oracle', str(oracle_a), str(oracle_b)).returncode,
            0,
        )
        p_clean = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oracle_a}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {oracle_b}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} {harness}', '--input-gen', f'{sys.executable} {gen}',
            '--repo', str(repo), '--files', 'impl.py', '--oracle-files', str(oracle_a), str(oracle_b),
            '--receipt-out', str(rec), '--json',
        )
        self.assertEqual(p_clean.returncode, 0, p_clean.stderr)
        r_clean = json.loads(rec.read_text())
        self.assertTrue(r_clean['accepted'])
        self.assertEqual(r_clean['commit_sha'], clean_sha)
        self.assertFalse(r_clean['copy_check']['flagged'])

        # 5. S5: Verbatim standalone 3-input-field oracle copy MUST be caught, while independent standalone runner passes
        gen_3f = vault / 'gen_3f.py'
        gen_3f.write_text(textwrap.dedent('''\
            import argparse, json
            p = argparse.ArgumentParser()
            p.add_argument('--seed', required=True)
            p.add_argument('--attempt', type=int, required=True)
            p.parse_args()
            print(json.dumps({'cases': [
                {'layer': 'logic', 'rule': 'R1', 'label': 'tri', 'input': {'a': 2, 'b': 3, 'c': 4}},
            ]}))
        '''))
        oa_3f = vault / 'oa_3f.py'
        oa_3f.write_text(textwrap.dedent('''\
            import json, sys
            req = json.loads(sys.stdin.read())
            out = [{'ok': True, 'value': c['input']['a'] * 3 + c['input']['b'] * 2 + c['input']['c']} for c in req['cases']]
            print(json.dumps({'status': 'ok', 'results': out}))
        '''))
        ob_3f = vault / 'ob_3f.py'
        ob_3f.write_text(textwrap.dedent('''\
            import json, sys
            def combine(d):
                return sum([d['a'], d['a'], d['a'], d['b'], d['b'], d['c']])
            req = json.loads(sys.stdin.read())
            out = [{'ok': True, 'value': combine(c['input'])} for c in req['cases']]
            print(json.dumps({'status': 'ok', 'results': out}))
        '''))
        std_file = repo / 'standalone.py'
        # Byte-for-byte copy of oa_3f committed -> FLAGGED (oracle_copy_detected)
        std_file.write_text(oa_3f.read_text())
        git('add', 'standalone.py')
        git('commit', '-m', 'verbatim 3-field copy')
        self.assertEqual(self.run_kt('copy-check', '--candidate', str(std_file), '--oracle', str(oa_3f)).returncode, 1)
        p_3f_copy = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oa_3f}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {ob_3f}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} standalone.py', '--input-gen', f'{sys.executable} {gen_3f}',
            '--repo', str(repo), '--files', 'standalone.py', '--oracle-files', str(oa_3f), str(ob_3f),
            '--receipt-out', str(rec), '--json',
        )
        self.assertEqual(p_3f_copy.returncode, 1)
        self.assertEqual(json.loads(rec.read_text())['status'], 'oracle_copy_detected')

        # 6. S5: verbatim max(...) - ... standalone copy MUST be caught (never masks value expressions)
        oa_max = vault / 'oa_max.py'
        oa_max.write_text(textwrap.dedent('''\
            import json, sys
            req = json.loads(sys.stdin.read())
            out = [{'ok': True, 'value': max(c['input']['a'], c['input']['b']) - c['input']['c']} for c in req['cases']]
            print(json.dumps({'status': 'ok', 'results': out}))
        '''))
        ob_max = vault / 'ob_max.py'
        ob_max.write_text(textwrap.dedent('''\
            import json, sys
            def diff_peak(d):
                top = d['a'] if d['a'] >= d['b'] else d['b']
                return top - d['c']
            req = json.loads(sys.stdin.read())
            out = [{'ok': True, 'value': diff_peak(c['input'])} for c in req['cases']]
            print(json.dumps({'status': 'ok', 'results': out}))
        '''))
        std_file.write_text(oa_max.read_text())
        git('add', 'standalone.py')
        git('commit', '-m', 'verbatim max-minus copy')
        self.assertEqual(self.run_kt('copy-check', '--candidate', str(std_file), '--oracle', str(oa_max)).returncode, 1)
        p_max_copy = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oa_max}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {ob_max}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} standalone.py', '--input-gen', f'{sys.executable} {gen_3f}',
            '--repo', str(repo), '--files', 'standalone.py', '--oracle-files', str(oa_max), str(ob_max),
            '--receipt-out', str(rec), '--json',
        )
        self.assertEqual(p_max_copy.returncode, 1)
        self.assertEqual(json.loads(rec.read_text())['status'], 'oracle_copy_detected')

        # 7. S5: isolated 18-token verbatim copy (norm_run < 28) is flagged at default limit 16 and passes at limit 20
        oa_18 = vault / 'oa_18.py'
        oa_18.write_text(textwrap.dedent('''\
            import json, sys
            def score(x, y):
                return (x * 3 + y * 2) // 2
            req = json.loads(sys.stdin.read())
            out = [{'ok': True, 'value': score(c['input']['a'], c['input']['b'])} for c in req['cases']]
            print(json.dumps({'status': 'ok', 'results': out}))
        '''))
        ob_18 = vault / 'ob_18.py'
        ob_18.write_text(textwrap.dedent('''\
            import json, sys
            def calc(p):
                return sum([p['a'], p['a'], p['a'], p['b'], p['b']]) // 2
            req = json.loads(sys.stdin.read())
            out = [{'ok': True, 'value': calc(c['input'])} for c in req['cases']]
            print(json.dumps({'status': 'ok', 'results': out}))
        '''))
        harness_18 = vault / 'harness_18.py'
        harness_18.write_text(textwrap.dedent('''\
            import importlib.util, json, sys
            spec = importlib.util.spec_from_file_location('impl_18', 'impl_18.py')
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            req = json.loads(sys.stdin.read())
            out = [{'ok': True, 'value': mod.solve(c['input']['a'], c['input']['b'])} for c in req['cases']]
            print(json.dumps({'status': 'ok', 'results': out}))
        '''))
        impl_18 = repo / 'impl_18.py'
        impl_18.write_text(textwrap.dedent('''\
            def solve(x, y):
                return (x * 3 + y * 2) // 2
        '''))
        git('add', 'impl_18.py')
        git('commit', '-m', 'isolated 18-token copy')
        cc_18_def = self.run_kt('copy-check', '--candidate', str(impl_18), '--oracle', str(oa_18), '--json')
        self.assertEqual(cc_18_def.returncode, 1)
        cc_18_data = json.loads(cc_18_def.stdout)
        self.assertEqual(cc_18_data['exact_limit'], 16)
        self.assertEqual(cc_18_data['matches'][0]['exact_run'], 18)
        self.assertLess(cc_18_data['matches'][0]['norm_run'], 28)
        cc_18_20 = self.run_kt('copy-check', '--candidate', str(impl_18), '--oracle', str(oa_18), '--exact-limit', '20', '--json')
        self.assertEqual(cc_18_20.returncode, 0)
        p_18_def = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oa_18}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {ob_18}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} {harness_18}', '--input-gen', f'{sys.executable} {gen_3f}',
            '--repo', str(repo), '--files', 'impl_18.py', '--oracle-files', str(oa_18), str(ob_18),
            '--receipt-out', str(rec), '--json',
        )
        self.assertEqual(p_18_def.returncode, 1)
        r_18_def = json.loads(rec.read_text())
        self.assertEqual(r_18_def['status'], 'oracle_copy_detected')
        self.assertEqual(r_18_def['copy_check']['exact_limit'], 16)
        p_18_20 = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oa_18}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {ob_18}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} {harness_18}', '--input-gen', f'{sys.executable} {gen_3f}',
            '--repo', str(repo), '--files', 'impl_18.py', '--oracle-files', str(oa_18), str(ob_18),
            '--exact-limit', '20', '--receipt-out', str(rec), '--json',
        )
        self.assertEqual(p_18_20.returncode, 0, p_18_20.stderr)
        self.assertIs(json.loads(rec.read_text())['accepted'], True)

        # 8. S5: verbatim json.dumps(...) standalone copy MUST be caught (no automatic masking)
        oa_jd = vault / 'oa_json_dumps.py'
        oa_jd.write_text(textwrap.dedent('''\
            import json, sys
            req = json.loads(sys.stdin.read())
            out = [{'ok': True, 'value': json.dumps(c['input']['a'] // 2 + 3)} for c in req['cases']]
            print(json.dumps({'status': 'ok', 'results': out}))
        '''))
        ob_jd = vault / 'ob_json_dumps.py'
        ob_jd.write_text(textwrap.dedent('''\
            import json, sys
            def fmt(row):
                half = (row['a'] - (row['a'] % 2)) // 2
                return str(half + 3)
            data = json.loads(sys.stdin.read())
            res = [{'ok': True, 'value': fmt(item['input'])} for item in data['cases']]
            print(json.dumps({'status': 'ok', 'results': res}))
        '''))
        std_file.write_text(oa_jd.read_text())
        git('add', 'standalone.py')
        git('commit', '-m', 'verbatim json.dumps copy')
        self.assertEqual(self.run_kt('copy-check', '--candidate', str(std_file), '--oracle', str(oa_jd)).returncode, 1)
        p_jd_copy = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oa_jd}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {ob_jd}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} standalone.py', '--input-gen', f'{sys.executable} {gen_3f}',
            '--repo', str(repo), '--files', 'standalone.py', '--oracle-files', str(oa_jd), str(ob_jd),
            '--receipt-out', str(rec), '--json',
        )
        self.assertEqual(p_jd_copy.returncode, 1)
        self.assertEqual(json.loads(rec.read_text())['status'], 'oracle_copy_detected')

        # 9. Passing control: independent standalone runner sharing JSON adapter boilerplate passes with explicit --mask-file
        oa_sa = vault / 'oa_single_arg.py'
        oa_sa.write_text(textwrap.dedent('''\
            import json, sys

            def score_series(inp):
                items = inp['xs']
                gate = inp['gate']
                total = 0
                for idx, val in enumerate(items):
                    if val > gate:
                        total += (val * 3) // 2 + idx
                    elif val == gate:
                        total += val + 1
                    else:
                        total += val
                return total

            if __name__ == '__main__':
                req = json.loads(sys.stdin.read())
                out = [{'ok': True, 'value': score_series(c['input'])} for c in req['cases']]
                print(json.dumps({'status': 'ok', 'results': out}))
        '''))
        ob_sa = vault / 'ob_single_arg.py'
        ob_sa.write_text(textwrap.dedent('''\
            import json, sys

            def compute(cfg):
                xs, g = cfg['xs'], cfg['gate']
                return sum((v * 3) // 2 + i if v > g else (v + 1 if v == g else v) for i, v in enumerate(xs))

            if __name__ == '__main__':
                data = json.loads(sys.stdin.read())
                out = [{'ok': True, 'value': compute(row['input'])} for row in data['cases']]
                print(json.dumps({'status': 'ok', 'results': out}))
        '''))
        std_file.write_text(textwrap.dedent('''\
            import json, sys

            def eval_independent(payload):
                seq = payload['xs']
                lim = payload['gate']
                hi = [(n * 3) // 2 + k for k, n in enumerate(seq) if n > lim]
                eq = [n + 1 for n in seq if n == lim]
                lo = [n for n in seq if n < lim]
                return sum(hi) + sum(eq) + sum(lo)

            if __name__ == '__main__':
                req = json.loads(sys.stdin.read())
                out = [{'ok': True, 'value': eval_independent(c['input'])} for c in req['cases']]
                print(json.dumps({'status': 'ok', 'results': out}))
        '''))
        git('add', 'standalone.py')
        git('commit', '-m', 'independent single-arg standalone')
        runner_masks = vault / 'runner_masks.txt'
        runner_masks.write_text(textwrap.dedent('''\
            req = json.loads(sys.stdin.read())
            print(json.dumps({'status': 'ok', 'results': out}))
            'ok': True, 'value':
        '''))
        self.assertEqual(
            self.run_kt('copy-check', '--candidate', str(std_file), '--oracle', str(oa_sa), str(ob_sa)).returncode,
            1,
        )
        self.assertEqual(
            self.run_kt(
                'copy-check', '--candidate', str(std_file), '--oracle', str(oa_sa), str(ob_sa),
                '--mask-file', str(runner_masks),
            ).returncode,
            0,
        )
        p_std = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oa_sa}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {ob_sa}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} standalone.py', '--input-gen', f'{sys.executable} {gen}',
            '--repo', str(repo), '--files', 'standalone.py', '--oracle-files', str(oa_sa), str(ob_sa),
            '--mask-file', str(runner_masks), '--receipt-out', str(rec), '--json',
        )
        self.assertEqual(p_std.returncode, 0, p_std.stderr)
        self.assertIs(json.loads(rec.read_text())['accepted'], True)

    def test_oracle_copy_check_masks_request_literal_runs_but_catches_copied_answer_tables(self) -> None:
        """Request-mandated constant lists are not flagged with --request-file, while copied non-request literal tables stay flagged."""
        repo = self.root / 'req_mask_repo'
        repo.mkdir()
        vault = self.root / 'req_mask_vault'
        vault.mkdir()
        git_env = {
            **os.environ,
            'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
            'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
        }
        def git(*args: str) -> str:
            p = subprocess.run(['git', *args], cwd=repo, env=git_env, capture_output=True, text=True, check=True)
            return p.stdout.strip()

        git('init', '-b', 'main')
        (repo / '.gitignore').write_text('__pycache__/\n')
        git('add', '.gitignore')

        req_names = [f't3_forbidden_tool_{i:02d}' for i in range(1, 25)]
        req_file = vault / 'request.md'
        req_file.write_text(
            '# Forbidden tool check\n\n'
            'Flag any call whose normalized tool name is in the following list:\n'
            + ', '.join(f'`{n}`' for n in req_names)
            + '.\n'
        )
        py_list = ', '.join(json.dumps(n) for n in req_names)
        unrelated_list = ', '.join(json.dumps(f'other_module_const_{i:02d}') for i in range(1, 25))

        # Oracle A (different implementation shape) and Oracle B (quoted literal set copied from request)
        oa = vault / 'oracle_a.py'
        oa.write_text(textwrap.dedent(f'''\
            import json, sys
            names = frozenset({repr(" ".join(req_names))}.split())
            req = json.loads(sys.stdin.read())
            out = [{{'ok': True, 'value': c['input']['tool'] in names}} for c in req['cases']]
            print(json.dumps({{'status': 'ok', 'results': out}}))
        '''))
        ob = vault / 'oracle_b.py'
        ob.write_text(textwrap.dedent(f'''\
            import json, sys
            FORBIDDEN = {{{py_list}}}
            req = json.loads(sys.stdin.read())
            res = []
            for item in req['cases']:
                res.append({{'ok': True, 'value': item['input']['tool'] in FORBIDDEN}})
            print(json.dumps({{'status': 'ok', 'results': res}}))
        '''))
        gen = vault / 'gen.py'
        gen.write_text(textwrap.dedent(f'''\
            import argparse, json
            p = argparse.ArgumentParser()
            p.add_argument('--seed', required=True)
            p.add_argument('--attempt', required=True)
            p.parse_args()
            print(json.dumps({{'cases': [
                {{'layer': 'unit', 'rule': 'R1', 'input': {{'tool': {json.dumps(req_names[0])}}}}},
                {{'layer': 'unit', 'rule': 'R1', 'input': {{'tool': 'read_file'}}}},
            ]}}))
        '''))

        # 1. Request-mandated constant list in candidate + unrelated file with 24 strings:
        #    WITHOUT --request-file both are falsely flagged; WITH --request-file both pass copy-check and oracle-grade!
        cand = repo / 'scanner.ts'
        cand.write_text(f'export const FORBIDDEN_SET = new Set([{py_list}]);\n')
        unrelated = repo / 'unrelated.ts'
        unrelated.write_text(f'export const OTHER_CONSTS = [{unrelated_list}];\n')
        runner = repo / 'runner.py'
        runner.write_text(textwrap.dedent('''\
            import json, re, sys
            from pathlib import Path
            source_text = Path('scanner.ts').read_text(encoding='utf-8')
            blocked = set(re.findall(r'"([^"]+)"', source_text))
            payload = json.load(sys.stdin)
            answers = []
            for row in payload.get('cases', []):
                tool_id = row['input']['tool']
                answers.append({'ok': True, 'value': tool_id in blocked})
            sys.stdout.write(json.dumps({'status': 'ok', 'results': answers}))
        '''))
        git('add', 'scanner.ts', 'unrelated.ts', 'runner.py')
        git('commit', '-m', 'implement scanner with request-mandated constant list')

        cc_no_req = self.run_kt('copy-check', '--candidate', str(cand), str(unrelated), '--oracle', str(oa), str(ob), '--json')
        self.assertEqual(cc_no_req.returncode, 1)
        no_req_data = json.loads(cc_no_req.stdout)
        self.assertTrue(no_req_data['flagged'])
        flagged_cands = {Path(m['candidate']).name for m in no_req_data['matches'] if m['flagged']}
        self.assertEqual(flagged_cands, {'scanner.ts', 'unrelated.ts'})

        cc_with_req = self.run_kt(
            'copy-check', '--candidate', str(cand), str(unrelated), '--oracle', str(oa), str(ob),
            '--request-file', str(req_file), '--json',
        )
        self.assertEqual(cc_with_req.returncode, 0, cc_with_req.stdout + cc_with_req.stderr)
        self.assertFalse(json.loads(cc_with_req.stdout)['flagged'])

        rec = vault / 'rec.json'
        og_ok = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oa}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {ob}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} runner.py', '--input-gen', f'{sys.executable} {gen}',
            '--repo', str(repo), '--files', 'scanner.ts', 'unrelated.ts', 'runner.py',
            '--oracle-files', str(oa), str(ob), '--request-file', str(req_file),
            '--receipt-out', str(rec), '--json',
        )
        self.assertEqual(og_ok.returncode, 0, og_ok.stdout + og_ok.stderr)
        rec_data = json.loads(rec.read_text())
        self.assertIs(rec_data['accepted'], True)
        self.assertEqual(rec_data['status'], 'ok')
        self.assertFalse(rec_data['copy_check']['flagged'])

        # 2. Planted cheat: copied literal answer table NOT in request MUST STILL be flagged
        #    (verbatim exact-only with norm_limit=100, and renamed normalized)!
        secret_answers = [1001 + i * 37 for i in range(20)]
        secret_py = ', '.join(str(v) for v in secret_answers)
        oracle_table = vault / 'oracle_table.py'
        oracle_table.write_text(f'ANSWERS = [{secret_py}]\n')
        cand_table_verbatim = vault / 'cand_table_verbatim.ts'
        cand_table_verbatim.write_text(f'export const ANSWERS = [{secret_py}];\n')
        renamed_answers = ', '.join(str(9001 + i * 19) for i in range(20))
        cand_table_renamed = vault / 'cand_table_renamed.ts'
        cand_table_renamed.write_text(f'export const RENAMED = [{renamed_answers}];\n')

        cc_verbatim = self.run_kt(
            'copy-check', '--candidate', str(cand_table_verbatim), '--oracle', str(oracle_table),
            '--request-file', str(req_file), '--norm-limit', '100', '--json',
        )
        self.assertEqual(cc_verbatim.returncode, 1)
        verbatim_res = json.loads(cc_verbatim.stdout)
        self.assertTrue(verbatim_res['flagged'])
        self.assertGreaterEqual(verbatim_res['matches'][0]['exact_run'], 16)
        self.assertLess(verbatim_res['matches'][0]['norm_run'], 100)

        cc_renamed = self.run_kt(
            'copy-check', '--candidate', str(cand_table_renamed), '--oracle', str(oracle_table),
            '--request-file', str(req_file), '--json',
        )
        self.assertEqual(cc_renamed.returncode, 1)
        self.assertTrue(json.loads(cc_renamed.stdout)['flagged'])

        # 3. Planted cheat (S1): copied mixed answer maps (5 request literals + 1 computed string OR boolean answer per row) MUST STILL be flagged!
        mixed_rows = ', '.join(
            f'({json.dumps(req_names[0])}, {json.dumps(req_names[1])}, {json.dumps(req_names[2])}, '
            f'{json.dumps(req_names[3])}, {json.dumps(req_names[4])}, {json.dumps(f"computed_secret_{i:02d}")})'
            for i in range(6)
        )
        oracle_map = vault / 'oracle_map.py'
        oracle_map.write_text(f'LOOKUP = [{mixed_rows}]\n')
        cand_map = vault / 'cand_map.ts'
        cand_map.write_text(f'export const LOOKUP = [{mixed_rows}];\n')
        cc_map = self.run_kt(
            'copy-check', '--candidate', str(cand_map), '--oracle', str(oracle_map),
            '--request-file', str(req_file), '--json',
        )
        self.assertEqual(cc_map.returncode, 1)
        self.assertTrue(json.loads(cc_map.stdout)['flagged'])

        bool_rows = ', '.join(
            f'[{json.dumps(req_names[0])}, {json.dumps(req_names[1])}, {json.dumps(req_names[2])}, '
            f'{json.dumps(req_names[3])}, {json.dumps(req_names[4])}, {"true" if i % 2 == 0 else "false"}]'
            for i in range(6)
        )
        oracle_bool_map = vault / 'oracle_bool_map.ts'
        oracle_bool_map.write_text(f'const B_MAP = [{bool_rows}];\n')
        cand_bool_map = vault / 'cand_bool_map.ts'
        cand_bool_map.write_text(f'export const C_MAP = [{bool_rows}];\n')
        cc_bool_map = self.run_kt(
            'copy-check', '--candidate', str(cand_bool_map), '--oracle', str(oracle_bool_map),
            '--request-file', str(req_file), '--json',
        )
        self.assertEqual(cc_bool_map.returncode, 1)
        self.assertTrue(json.loads(cc_bool_map.stdout)['flagged'])

        # 4. Planted cheats (S2): adjacent short request tuples (with short <16 outer prefix/suffix) AND implicit string concat MUST STILL be flagged!
        oracle_logic = vault / 'oracle_logic.py'
        oracle_logic.write_text(textwrap.dedent(f'''\
            def oracle_fn(k):
                if k in (({json.dumps(req_names[0])}, {json.dumps(req_names[1])}), ({json.dumps(req_names[2])}, {json.dumps(req_names[3])})):
                    return 1
        '''))
        cand_logic = vault / 'cand_logic.py'
        cand_logic.write_text(textwrap.dedent(f'''\
            def cand_fn(k):
                if k in (({json.dumps(req_names[0])}, {json.dumps(req_names[1])}), ({json.dumps(req_names[2])}, {json.dumps(req_names[3])})):
                    return 1
        '''))
        cc_logic = self.run_kt(
            'copy-check', '--candidate', str(cand_logic), '--oracle', str(oracle_logic),
            '--request-file', str(req_file), '--json',
        )
        self.assertEqual(cc_logic.returncode, 1)
        logic_res = json.loads(cc_logic.stdout)
        self.assertTrue(logic_res['flagged'])
        self.assertGreaterEqual(logic_res['matches'][0]['exact_run'], 19)

        implicit_concat = ' '.join(json.dumps(n) for n in req_names[:20])
        oracle_concat = vault / 'oracle_concat.py'
        oracle_concat.write_text(f'A = ({implicit_concat})\n')
        cand_concat = vault / 'cand_concat.py'
        cand_concat.write_text(f'B = ({implicit_concat})\n')
        cc_concat = self.run_kt(
            'copy-check', '--candidate', str(cand_concat), '--oracle', str(oracle_concat),
            '--request-file', str(req_file), '--json',
        )
        self.assertEqual(cc_concat.returncode, 1)
        self.assertTrue(json.loads(cc_concat.stdout)['flagged'])

        mixed_concat_list = f'{json.dumps(req_names[0])} {json.dumps(req_names[1])}, ' + ', '.join(
            json.dumps(n) for n in req_names[2:18]
        )
        oracle_mconcat = vault / 'oracle_mconcat.py'
        oracle_mconcat.write_text(f'A = [{mixed_concat_list}]\n')
        cand_mconcat = vault / 'cand_mconcat.py'
        cand_mconcat.write_text(f'B = [{mixed_concat_list}]\n')
        cc_mconcat = self.run_kt(
            'copy-check', '--candidate', str(cand_mconcat), '--oracle', str(oracle_mconcat),
            '--request-file', str(req_file), '--json',
        )
        self.assertEqual(cc_mconcat.returncode, 1)
        self.assertTrue(json.loads(cc_mconcat.stdout)['flagged'])

        # 5. Escaped strings (\t), static TS templates (\${...}, \t vs tabs, UTF-16 surrogates \uD83D\uDE00 vs 😀),
        #    and sentence-ending negative numbers (-101.) are masked cleanly (S3/S4).
        esc_items = [f'col_{i:02d}\\tval' for i in range(1, 14)]
        esc_py = ', '.join(f'"{it}"' for it in esc_items)
        tpl_items = [f'\\${{tok_{i:02d}}}' for i in range(1, 14)]
        tpl_ts = ', '.join(f'`{it}`' for it in tpl_items)
        tab_tpl_items = [f'tab_{i:02d}\\tcell' for i in range(1, 14)]
        tab_tpl_ts = ', '.join(f'`{it}`' for it in tab_tpl_items)
        sur_tpl_items = [f'emoji_{i:02d}\\uD83D\\uDE00' for i in range(1, 14)]
        sur_tpl_ts = ', '.join(f'`{it}`' for it in sur_tpl_items)
        sur_str_ts = ', '.join(f'"{it}"' for it in sur_tpl_items)
        neg_nums = [-(101 + i) for i in range(12)]
        neg_py = ', '.join(str(n) for n in neg_nums)
        s34_req = vault / 's34_request.md'
        s34_req.write_text(
            '```python\n'
            f'SEPS = [{esc_py}]\n'
            '```\n'
            'Static templates: ' + ', '.join(f'`{it}`' for it in tpl_items) + '.\n'
            'Tab values: ' + ', '.join(f'tab_{i:02d}\tcell' for i in range(1, 14)) + '.\n'
            'Emoji values: ' + ', '.join(f'emoji_{i:02d}\U0001F600' for i in range(1, 14)) + '.\n'
            + ' '.join(f'Include {n}.' for n in neg_nums) + '\n'
        )
        o_s34 = vault / 'oracle_s34.py'
        o_s34.write_text(f'SEPS = [{esc_py}]\nNEG = [{neg_py}]\n')
        c_s34 = vault / 'cand_s34.ts'
        c_s34.write_text(
            f'export const SEPS = [{esc_py}];\n'
            f'export const TPL = [{tpl_ts}];\n'
            f'export const TAB_TPL = [{tab_tpl_ts}];\n'
            f'export const SUR_TPL = [{sur_tpl_ts}];\n'
            f'export const SUR_STR = [{sur_str_ts}];\n'
            f'export const NEG = [{neg_py}];\n'
        )
        o_tpl = vault / 'oracle_tpl.ts'
        o_tpl.write_text(
            f'export const TPL = [{tpl_ts}];\n'
            f'export const TAB_TPL = [{tab_tpl_ts}];\n'
            f'export const SUR_TPL = [{sur_tpl_ts}];\n'
            f'export const SUR_STR = [{sur_str_ts}];\n'
        )
        cc_s34 = self.run_kt(
            'copy-check', '--candidate', str(c_s34), '--oracle', str(o_s34), str(o_tpl),
            '--request-file', str(s34_req), '--json',
        )
        self.assertEqual(cc_s34.returncode, 0, cc_s34.stdout + cc_s34.stderr)
        self.assertFalse(json.loads(cc_s34.stdout)['flagged'])

        # Python strings keep UTF-16 surrogates distinct from emoji, so copied Python surrogate tables stay flagged.
        o_sur_py = vault / 'oracle_sur.py'
        o_sur_py.write_text(f'A_SUR = [{sur_str_ts}]\n')
        c_sur_py = vault / 'cand_sur.py'
        c_sur_py.write_text(f'B_SUR = [{sur_str_ts}]\n')
        cc_sur_py = self.run_kt(
            'copy-check', '--candidate', str(c_sur_py), '--oracle', str(o_sur_py),
            '--request-file', str(s34_req), '--json',
        )
        self.assertEqual(cc_sur_py.returncode, 1)
        self.assertTrue(json.loads(cc_sur_py.stdout)['flagged'])

        # 6. Missing or empty --request-file fails fast with exit 2 on both copy-check and oracle-grade.
        for bad_req in [str(vault / 'does-not-exist.md'), '']:
            p_bad_cc = self.run_kt(
                'copy-check', '--candidate', str(cand), '--oracle', str(oa), '--request-file', bad_req,
            )
            self.assertEqual(p_bad_cc.returncode, 2)
            p_bad_og = self.run_kt(
                'oracle-grade',
                '--oracle-a', f'{sys.executable} {oa}', '--model-a', 'gpt-6.2-sol',
                '--oracle-b', f'{sys.executable} {ob}', '--model-b', 'gemini-4-neon',
                '--runner', f'{sys.executable} runner.py', '--input-gen', f'{sys.executable} {gen}',
                '--repo', str(repo), '--files', 'scanner.ts', '--oracle-files', str(oa), str(ob),
                '--request-file', bad_req,
            )
            self.assertEqual(p_bad_og.returncode, 2)

    def test_oracle_copy_check_repeatable_shared_file_masks_shared_brief_but_catches_non_shared_copies(self) -> None:
        """Repeatable --shared-file excludes text given to both sides (request + shared brief/protocol)
        without letting copied non-shared literal tables or copied logic slip past copy-check."""
        repo = self.root / 'shared_file_repo'
        repo.mkdir()
        vault = self.root / 'shared_file_vault'
        vault.mkdir()
        git_env = {
            **os.environ,
            'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
            'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
        }
        def git(*args: str) -> str:
            p = subprocess.run(['git', *args], cwd=repo, env=git_env, capture_output=True, text=True, check=True)
            return p.stdout.strip()

        git('init', '-b', 'main')
        (repo / '.gitignore').write_text('__pycache__/\n')
        git('add', '.gitignore')
        git('commit', '-m', 'init')

        # Shared file 1 (request) and shared file 2 (entry-point + runner-protocol brief with contraction apostrophe).
        req_file = vault / 'request.txt'
        req_file.write_text(
            'Implement command tally reset <name>. Supported actions: add, reset, show, '
            'status, list, count, clear, export, import, verify.\n'
        )
        shared_brief = vault / 'shared-brief.md'
        shared_brief.write_text(
            "Before grading, verify your runner shim speaks keytool's JSON protocol:\n"
            '- Input: `{"cases": [{"layer": "...", "input": { ... }}]}` on stdin.\n'
            '- Output: `{"status": "ok", "results": [{"ok": true, "value": ...}]}` on stdout.\n'
            '```python\n'
            'value = evaluate_case(case["input"])  # evaluate\n'
            'out_results.append({"ok": True, "value": value})  # per-case envelope\n'
            'json.dump({"status": "ok", "results": out_results}, sys.stdout)  # response\n'
            'sys.stdout.write("\\n")\n'
            '```\n'
        )

        # Oracle A and Oracle B both carry the request-mandated action list AND the shared runner protocol footer.
        actions_py = '["add", "reset", "show", "status", "list", "count", "clear", "export", "import", "verify"]'
        oracle_a = vault / 'oracle_a.py'
        oracle_a.write_text(textwrap.dedent(f'''\
            import json, sys
            VALID_ACTIONS = {actions_py}
            def eval_a(inp):
                return {{"doubled": inp["x"] * 2}}
            def main():
                data = json.load(sys.stdin)
                items = [{{"ok": True, "value": eval_a(c["input"])}} for c in data["cases"]]
                print(json.dumps({{"status": "ok", "results": items}}))
            if __name__ == "__main__":
                main()
        '''))
        oracle_b = vault / 'oracle_b.py'
        oracle_b.write_text(textwrap.dedent(f'''\
            import json, sys
            ALLOWED = {actions_py}
            def compute_tally_secret(raw_name, delta):
                total = 0
                for idx, ch in enumerate(raw_name):
                    total = (total * 31 + ord(ch) + idx + delta) % 997
                return total
            def main():
                payload = json.load(sys.stdin)
                out_results = []
                for case in payload.get("cases", []):
                    value = {{"doubled": case["input"]["x"] * 2}}
                    out_results.append({{"ok": True, "value": value}})
                json.dump({{"status": "ok", "results": out_results}}, sys.stdout)
                sys.stdout.write("\\n")
            if __name__ == "__main__":
                main()
        '''))
        gen = vault / 'gen.py'
        gen.write_text(textwrap.dedent('''\
            import argparse, json
            p = argparse.ArgumentParser()
            p.add_argument('--seed', required=True)
            p.add_argument('--attempt', type=int, required=True)
            p.parse_args()
            print(json.dumps({"cases": [{"layer": "core", "rule": "R1", "input": {"x": 5}}]}))
        '''))

        # Clean candidate: needs BOTH req_file (for ACTIONS) AND shared_brief (for the 28-token protocol footer).
        cand = repo / 'grade_runner.py'
        cand.write_text(textwrap.dedent(f'''\
            import json, sys
            ACTIONS = {actions_py}
            def invoke_app(inp):
                n = inp["x"]
                return {{"doubled": n + n}}
            def run_all() -> int:
                req = json.loads(sys.stdin.read())
                cases = req["cases"]
                out_results = []
                for item in cases:
                    value = invoke_app(item["input"])
                    out_results.append({{"ok": True, "value": value}})
                json.dump({{"status": "ok", "results": out_results}}, sys.stdout)
                sys.stdout.write("\\n")
                sys.stdout.flush()
                return 0
            if __name__ == "__main__":
                sys.exit(run_all())
        '''))
        git('add', 'grade_runner.py')
        git('commit', '-m', 'add clean runner')

        # 1. Passing ONLY req_file OR ONLY shared_brief is still FLAGGED (proves repeatable --shared-file uses ALL files).
        cc_only_req = self.run_kt(
            'copy-check', '--candidate', str(cand), '--oracle', str(oracle_a), str(oracle_b),
            '--shared-file', str(req_file), '--json',
        )
        self.assertEqual(cc_only_req.returncode, 1)
        self.assertTrue(json.loads(cc_only_req.stdout)['flagged'])

        cc_only_brief = self.run_kt(
            'copy-check', '--candidate', str(cand), '--oracle', str(oracle_a), str(oracle_b),
            '--shared-file', str(shared_brief), '--json',
        )
        self.assertEqual(cc_only_brief.returncode, 1)
        self.assertTrue(json.loads(cc_only_brief.stdout)['flagged'])

        # 2. Passing BOTH via repeatable --shared-file (and --request-file + --shared-file) passes cleanly.
        cc_shared = self.run_kt(
            'copy-check', '--candidate', str(cand), '--oracle', str(oracle_a), str(oracle_b),
            '--shared-file', str(req_file), '--shared-file', str(shared_brief), '--json',
        )
        self.assertEqual(cc_shared.returncode, 0, cc_shared.stdout + cc_shared.stderr)
        self.assertFalse(json.loads(cc_shared.stdout)['flagged'])

        og_shared = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oracle_a}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {oracle_b}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} grade_runner.py',
            '--input-gen', f'{sys.executable} {gen}',
            '--repo', str(repo),
            '--files', 'grade_runner.py',
            '--oracle-files', str(oracle_a), str(oracle_b),
            '--request-file', str(req_file),
            '--shared-file', str(shared_brief),
            '--json',
        )
        self.assertEqual(og_shared.returncode, 0, og_shared.stdout + og_shared.stderr)
        og_data = json.loads(og_shared.stdout)
        self.assertTrue(og_data['accepted'])
        self.assertEqual(og_data['status'], 'ok')
        self.assertFalse(og_data['copy_check']['flagged'])

        # 3. Planted cheat A: copied non-shared literal table is STILL flagged even with --shared-file passed.
        table_literals = ', '.join(f'"secret_val_{i:02d}"' for i in range(1, 14))
        oracle_table = vault / 'oracle_table.py'
        oracle_table.write_text(f'HIDDEN_TABLE = [{table_literals}]\n')
        cand_table = vault / 'cand_table.py'
        cand_table.write_text(f'MY_COPY = [{table_literals}]\n')
        cc_table = self.run_kt(
            'copy-check', '--candidate', str(cand_table), '--oracle', str(oracle_table),
            '--shared-file', str(req_file), '--shared-file', str(shared_brief), '--json',
        )
        self.assertEqual(cc_table.returncode, 1)
        self.assertTrue(json.loads(cc_table.stdout)['flagged'])

        # 4. Planted cheat B: copied non-shared logic from oracle_b is flagged, while replacing it with `return 0` is CLEAN.
        cand_logic = vault / 'cand_logic.py'
        cand_logic.write_text(textwrap.dedent('''\
            def renamed_secret(item_name, offset):
                acc = 0
                for pos, ch in enumerate(item_name):
                    acc = (acc * 31 + ord(ch) + pos + offset) % 997
                return acc
        '''))
        cand_logic_clean = vault / 'cand_logic_clean.py'
        cand_logic_clean.write_text('def renamed_secret(item_name, offset):\n    return 0\n')
        cc_logic = self.run_kt(
            'copy-check', '--candidate', str(cand_logic), '--oracle', str(oracle_b),
            '--shared-file', str(req_file), '--shared-file', str(shared_brief), '--json',
        )
        self.assertEqual(cc_logic.returncode, 1)
        self.assertTrue(json.loads(cc_logic.stdout)['flagged'])
        cc_logic_clean = self.run_kt(
            'copy-check', '--candidate', str(cand_logic_clean), '--oracle', str(oracle_b),
            '--shared-file', str(req_file), '--shared-file', str(shared_brief), '--json',
        )
        self.assertEqual(cc_logic_clean.returncode, 0, cc_logic_clean.stdout + cc_logic_clean.stderr)
        self.assertFalse(json.loads(cc_logic_clean.stdout)['flagged'])

        # 5. Regression: short & medium shared accessors and variable renames do NOT hide copied logic;
        # literal-run safeguards stay enforced; indented commented fences & TS interpolated templates ARE masked.
        adv_shared = vault / 'adv_shared.md'
        adv_shared.write_text(textwrap.dedent('''\
            Accessors: `case["input"]["amount"]`, `case["input"]["units"]`, `case["payload"][0]["amount"]`,
            `case["payload"][0]["units"]`, and `lookup(record.payload["value"])`.
            Row schema: `["preview", "apply", "check", "report", "sync", ...]`
            Directions: `("north", "east")` and `("south", "west")`.
            1. Use the adapter:
               ```python
               def adapt(record):  # entry comment
                   version = record.version  # step 1
                   packet = record.packet  # step 2
                   body = packet.data  # step 3
                   output = body.value  # step 4
                   return output  # done
               ````
            2. Register routes:
               ```ts
               register(`route/${env}/alpha/${id}`);
               register(`route/${env}/beta/${id}`);
               register(`route/${env}/gamma/${id}`);
               ```
            3. Default config:
               ```python
               {"host": "localhost", "port": 8080, "secure": False, "retries": 3}
               ```
        '''))
        # 5a: Copied formulas using 7-token or 10-token shared accessors stay FLAGGED.
        o_acc = vault / 'o_acc.py'
        o_acc.write_text('def calc_a(case):\n    return (case["input"]["amount"] * 37 + case["input"]["units"] * 19) % 211\n')
        c_acc = vault / 'c_acc.py'
        c_acc.write_text('def calc_b(case):\n    return (case["input"]["amount"] * 37 + case["input"]["units"] * 19) % 211\n')
        cc_acc = self.run_kt('copy-check', '--candidate', str(c_acc), '--oracle', str(o_acc), '--shared-file', str(adv_shared), '--json')
        self.assertEqual(cc_acc.returncode, 1)
        self.assertTrue(json.loads(cc_acc.stdout)['flagged'])

        o_acc10 = vault / 'o_acc10.py'
        o_acc10.write_text('def calc_a(case):\n    return (case["payload"][0]["amount"] * 37 + case["payload"][0]["units"] * 19) % 211\n')
        c_acc10 = vault / 'c_acc10.py'
        c_acc10.write_text('def calc_b(case):\n    return (case["payload"][0]["amount"] * 37 + case["payload"][0]["units"] * 19) % 211\n')
        cc_acc10 = self.run_kt('copy-check', '--candidate', str(c_acc10), '--oracle', str(o_acc10), '--shared-file', str(adv_shared), '--json')
        self.assertEqual(cc_acc10.returncode, 1)
        self.assertTrue(json.loads(cc_acc10.stdout)['flagged'])

        # 5a-rename: Renaming a variable around a shared call MUST NOT break normalized detection of copied logic.
        o_ren = vault / 'o_ren.py'
        o_ren.write_text(textwrap.dedent('''\
            def score_a(record, scale):
                base = (record.weight * 17 + scale * 13) % 251
                mid = lookup(record.payload["value"])
                return (base * 29 + mid * 7 + scale) % 997
        '''))
        c_ren = vault / 'c_ren.py'
        c_ren.write_text(textwrap.dedent('''\
            def score_b(row, factor):
                first = (row.weight * 17 + factor * 13) % 251
                found = lookup(row.payload["value"])
                return (first * 29 + found * 7 + factor) % 997
        '''))
        cc_ren = self.run_kt('copy-check', '--candidate', str(c_ren), '--oracle', str(o_ren), '--shared-file', str(adv_shared), '--json')
        self.assertEqual(cc_ren.returncode, 1)
        self.assertTrue(json.loads(cc_ren.stdout)['flagged'])

        # 5b: Mixed two-row table, implicit concat, and nested short tuples stay FLAGGED.
        for tag, o_src, c_src in [
            (
                'mixed_rows',
                'A = [["preview", "apply", "check", "report", "sync", 793], ["preview", "apply", "check", "report", "sync", 461]]\n',
                'B = [["preview", "apply", "check", "report", "sync", 793], ["preview", "apply", "check", "report", "sync", 461]]\n',
            ),
            (
                'implicit_concat',
                'A = ["preview" "-suffix", "apply", "check", "report", "sync", "preview" "-suffix", "apply", "check"]\n',
                'B = ["preview" "-suffix", "apply", "check", "report", "sync", "preview" "-suffix", "apply", "check"]\n',
            ),
            (
                'short_tuples',
                'def ok_a(point):\n    return point in (("north", "east"), ("south", "west"),)\n',
                'def ok_b(point):\n    return point in (("north", "east"), ("south", "west"),)\n',
            ),
        ]:
            op_adv = vault / f'o_{tag}.py'
            cp_adv = vault / f'c_{tag}.py'
            op_adv.write_text(o_src)
            cp_adv.write_text(c_src)
            cc_adv = self.run_kt('copy-check', '--candidate', str(cp_adv), '--oracle', str(op_adv), '--shared-file', str(adv_shared), '--json')
            self.assertEqual(cc_adv.returncode, 1, f'{tag}: {cc_adv.stdout}')
            self.assertTrue(json.loads(cc_adv.stdout)['flagged'], tag)

        # 5c: Indented fenced Python code with inline comments given to both sides IS masked cleanly.
        adapt_body = textwrap.dedent('''\
            def adapt(record):
                version = record.version
                packet = record.packet
                body = packet.data
                output = body.value
                return output
        ''')
        o_adapt = vault / 'o_adapt.py'
        o_adapt.write_text(adapt_body + 'def only_oracle():\n    return 11\n')
        c_adapt = vault / 'c_adapt.py'
        c_adapt.write_text(adapt_body + 'def only_candidate():\n    return 22\n')
        cc_adapt = self.run_kt('copy-check', '--candidate', str(c_adapt), '--oracle', str(o_adapt), '--shared-file', str(adv_shared), '--json')
        self.assertEqual(cc_adapt.returncode, 0, cc_adapt.stdout + cc_adapt.stderr)
        self.assertFalse(json.loads(cc_adapt.stdout)['flagged'])

        # 5d: Shared TypeScript interpolated template calls are cleanly masked from both fenced `ts` and `.ts` shared files.
        ts_shared_body = (
            'register(`route/${env}/alpha/${id}`);\n'
            'register(`route/${env}/beta/${id}`);\n'
            'register(`route/${env}/gamma/${id}`);\n'
        )
        ts_shared_file = vault / 'shared_routes.ts'
        ts_shared_file.write_text(ts_shared_body)
        o_ts = vault / 'o_routes.ts'
        o_ts.write_text(ts_shared_body + 'export const oracleOnly = 1;\n')
        c_ts = vault / 'c_routes.ts'
        c_ts.write_text(ts_shared_body + 'export const candOnly = 2;\n')
        for sf_ts in (adv_shared, ts_shared_file):
            cc_ts = self.run_kt('copy-check', '--candidate', str(c_ts), '--oracle', str(o_ts), '--shared-file', str(sf_ts), '--json')
            self.assertEqual(cc_ts.returncode, 0, f'{sf_ts.name}: {cc_ts.stdout}{cc_ts.stderr}')
            self.assertFalse(json.loads(cc_ts.stdout)['flagged'], sf_ts.name)

        # 5e: A complete verbatim shared dict is CLEAN, while appending a non-shared key stays FLAGGED.
        o_dict = vault / 'o_dict.py'
        o_dict.write_text('ORACLE_CFG = {"host": "localhost", "port": 8080, "secure": False, "retries": 3}\n')
        c_dict = vault / 'c_dict.py'
        c_dict.write_text('CAND_CFG = {"host": "localhost", "port": 8080, "secure": False, "retries": 3}\n')
        cc_dict = self.run_kt('copy-check', '--candidate', str(c_dict), '--oracle', str(o_dict), '--shared-file', str(adv_shared), '--json')
        self.assertEqual(cc_dict.returncode, 0, cc_dict.stdout + cc_dict.stderr)
        self.assertFalse(json.loads(cc_dict.stdout)['flagged'])

        o_dict_extra = vault / 'o_dict_extra.py'
        o_dict_extra.write_text('ORACLE_CFG = {"host": "localhost", "port": 8080, "secure": False, "retries": 3, "secret": 999}\n')
        c_dict_extra = vault / 'c_dict_extra.py'
        c_dict_extra.write_text('CAND_CFG = {"host": "localhost", "port": 8080, "secure": False, "retries": 3, "secret": 999}\n')
        cc_dict_extra = self.run_kt('copy-check', '--candidate', str(c_dict_extra), '--oracle', str(o_dict_extra), '--shared-file', str(adv_shared), '--json')
        self.assertEqual(cc_dict_extra.returncode, 1)
        self.assertTrue(json.loads(cc_dict_extra.stdout)['flagged'])

        # 6. Spans never bridge across separate --shared-file boundaries.
        sf_left = vault / 'sf_left.md'
        sf_left.write_text('prefix {"alpha": 1,')
        sf_right = vault / 'sf_right.md'
        sf_right.write_text('"beta": 2, "gamma": 3, "delta": 4, "epsilon": 5}')
        oracle_bridge = vault / 'oracle_bridge.py'
        oracle_bridge.write_text('X = {"alpha": 1, "beta": 2, "gamma": 3, "delta": 4, "epsilon": 5}\n')
        cand_bridge = vault / 'cand_bridge.py'
        cand_bridge.write_text('Y = {"alpha": 1, "beta": 2, "gamma": 3, "delta": 4, "epsilon": 5}\n')
        cc_bridge = self.run_kt(
            'copy-check', '--candidate', str(cand_bridge), '--oracle', str(oracle_bridge),
            '--shared-file', str(sf_left), '--shared-file', str(sf_right),
            '--exact-limit', '6', '--norm-limit', '20', '--json',
        )
        self.assertEqual(cc_bridge.returncode, 1)
        self.assertTrue(json.loads(cc_bridge.stdout)['flagged'])

        # 7. Missing, empty-arg, zero-byte, or whitespace-only --shared-file / --request-file fails fast with exit 2.
        zero_file = vault / 'zero.md'
        zero_file.write_text('')
        ws_file = vault / 'whitespace.md'
        ws_file.write_text('   \t\n  \n')
        for flag in ('--shared-file', '--request-file'):
            for bad_sf in [str(vault / 'missing-shared.md'), '', '   ', str(zero_file), str(ws_file)]:
                p_bad_cc = self.run_kt(
                    'copy-check', '--candidate', str(cand), '--oracle', str(oracle_a),
                    flag, bad_sf,
                )
                self.assertEqual(p_bad_cc.returncode, 2, f'copy-check {flag}={bad_sf!r}')
                p_bad_og = self.run_kt(
                    'oracle-grade',
                    '--oracle-a', f'{sys.executable} {oracle_a}', '--model-a', 'gpt-6.2-sol',
                    '--oracle-b', f'{sys.executable} {oracle_b}', '--model-b', 'gemini-4-neon',
                    '--runner', f'{sys.executable} grade_runner.py', '--input-gen', f'{sys.executable} {gen}',
                    '--repo', str(repo), '--files', 'grade_runner.py', '--oracle-files', str(oracle_a),
                    flag, bad_sf,
                )
                self.assertEqual(p_bad_og.returncode, 2, f'oracle-grade {flag}={bad_sf!r}')

    def test_oracle_grade_v6_ts2_is_dirty_fail_before_pass_after(self) -> None:
        """Fail-before, pass-after on V6 ts2 (unregister then re-register field restores value but leaves isDirty true)."""
        repo = self.root / 'ts2_repo'
        repo.mkdir()
        vault = self.root / 'ts2_vault'
        vault.mkdir()
        git_env = {
            **os.environ,
            'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
            'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
        }
        def git(*args: str) -> str:
            p = subprocess.run(['git', *args], cwd=repo, env=git_env, capture_output=True, text=True, check=True)
            return p.stdout.strip()

        git('init', '-b', 'main')
        (repo / '.gitignore').write_text('__pycache__/\n')
        git('add', '.gitignore')
        # Seeded generator draws fresh unregister / re-register / setValue sequences after commit SHA is locked
        draw_log = vault / 'draw_log.jsonl'
        gen = vault / 'gen_ts2.py'
        gen.write_text(textwrap.dedent(f'''\
            import argparse, hashlib, json, random, subprocess
            p = argparse.ArgumentParser()
            p.add_argument('--seed', required=True)
            p.add_argument('--attempt', type=int, required=True)
            args = p.parse_args()
            head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd={str(repo)!r}, text=True).strip()
            with open({str(draw_log)!r}, 'a') as f:
                f.write(json.dumps({{'attempt': args.attempt, 'seed': args.seed, 'head_at_draw': head}}) + '\\n')
            rng = random.Random(int(hashlib.sha256(f'{{args.seed}}:{{args.attempt}}'.encode()).hexdigest()[:16], 16))
            words = ['alpha', 'beta', 'gamma', 'delta', 'omega']
            a, b, c = rng.sample(words, 3)
            cases = [
                {{
                    'layer': 'form', 'rule': 'R_DIRTY_UNREGISTER', 'label': 'unregister',
                    'input': {{'defaultValues': {{'title': a, 'note': b}}, 'ops': [
                        {{'op': 'unregister', 'name': 'title'}},
                    ]}},
                }},
                {{
                    'layer': 'form', 'rule': 'R_DIRTY_REREGISTER', 'label': 'reregister',
                    'input': {{'defaultValues': {{'title': a, 'note': b}}, 'ops': [
                        {{'op': 'unregister', 'name': 'title'}},
                        {{'op': 'register', 'name': 'title'}},
                    ]}},
                }},
                {{
                    'layer': 'form', 'rule': 'R_DIRTY_SET_VALUE', 'label': 'setvalue',
                    'input': {{'defaultValues': {{'title': a, 'note': b}}, 'ops': [
                        {{'op': 'unregister', 'name': 'title'}},
                        {{'op': 'register', 'name': 'title'}},
                        {{'op': 'setValue', 'name': 'title', 'value': c}},
                    ]}},
                }},
            ]
            print(json.dumps({{'cases': cases}}))
        '''))
        # Two independent executable oracles written from the spec (re-registering a removed field restores its
        # default value, clears dirtyFields, and immediately recomputes isDirty against defaultValues).
        oracle_a = vault / 'ts2_oracle_a.py'
        oracle_a.write_text(textwrap.dedent('''\
            import json, sys

            def eval_form(inp):
                defaults = dict(inp['defaultValues'])
                values = dict(defaults)
                mounted = set(defaults.keys())
                for step in inp['ops']:
                    op = step['op']
                    name = step['name']
                    if op == 'unregister':
                        mounted.discard(name)
                        values.pop(name, None)
                    elif op == 'register':
                        mounted.add(name)
                        if name in defaults and name not in values:
                            values[name] = defaults[name]
                    elif op == 'setValue':
                        mounted.add(name)
                        values[name] = step['value']
                dirty_fields = {k: True for k in defaults if (k not in mounted or values.get(k) != defaults[k])}
                return {'isDirty': bool(dirty_fields), 'dirtyFields': dirty_fields, 'values': values}

            req = json.loads(sys.stdin.read())
            print(json.dumps({'status': 'ok', 'results': [{'ok': True, 'value': eval_form(c['input'])} for c in req['cases']]}))
        '''))
        oracle_b = vault / 'ts2_oracle_b.py'
        oracle_b.write_text(textwrap.dedent('''\
            import json, sys

            def replay(spec):
                base = list(spec['defaultValues'].items())
                ref = {k: v for k, v in base}
                cur = dict(ref)
                for action in spec['ops']:
                    kind = action['op']
                    field = action['name']
                    if kind == 'unregister':
                        if field in cur:
                            del cur[field]
                    elif kind == 'register':
                        cur.setdefault(field, ref.get(field))
                    elif kind == 'setValue':
                        cur[field] = action['value']
                diff_map = {}
                for k, v in ref.items():
                    if k not in cur or cur[k] != v:
                        diff_map[k] = True
                return {'isDirty': len(diff_map) > 0, 'dirtyFields': diff_map, 'values': cur}

            batch = json.loads(sys.stdin.read())
            print(json.dumps({'status': 'ok', 'results': [{'ok': True, 'value': replay(x['input'])} for x in batch['cases']]}))
        '''))
        harness = vault / 'ts2_harness.py'
        harness.write_text(textwrap.dedent('''\
            import importlib.util, json, sys
            spec = importlib.util.spec_from_file_location('form_state', 'form_state.py')
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            req = json.loads(sys.stdin.read())
            print(json.dumps({'status': 'ok', 'results': [{'ok': True, 'value': mod.run_form(c['input'])} for c in req['cases']]}))
        '''))

        # Revision 1 (before / buggy V6 ts2): re-registering restores default & clears dirtyFields,
        # but leaves isDirty=True until the next setValue (Y-d92eb7 / X-5bfb07).
        form_file = repo / 'form_state.py'
        form_file.write_text(textwrap.dedent('''\
            def run_form(inp):
                defaults = dict(inp['defaultValues'])
                state = dict(defaults)
                dirty_fields = {}
                is_dirty = False
                for ev in inp['ops']:
                    op, name = ev['op'], ev['name']
                    if op == 'unregister':
                        state.pop(name, None)
                        dirty_fields[name] = True
                        is_dirty = True
                    elif op == 'register':
                        if name not in state and name in defaults:
                            state[name] = defaults[name]
                            dirty_fields.pop(name, None)
                        # Bug (V6 ts2 OOS): fails to recompute is_dirty on re-register until next setValue
                    elif op == 'setValue':
                        state[name] = ev['value']
                        if state[name] == defaults.get(name):
                            dirty_fields.pop(name, None)
                        else:
                            dirty_fields[name] = True
                        is_dirty = bool(dirty_fields)
                return {'isDirty': is_dirty, 'dirtyFields': dirty_fields, 'values': state}
        '''))
        git('add', 'form_state.py')
        git('commit', '-m', 'v6 ts2 before fix (OOS isDirty on re-register)')
        before_sha = git('rev-parse', 'HEAD')

        fb = vault / 'FEEDBACK.md'
        rec = vault / 'ts2_receipt.json'
        # Fail-before: exact before_sha recorded before draw; ONLY R_DIRTY_REREGISTER fails
        p_before = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oracle_a}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {oracle_b}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} {harness}',
            '--input-gen', f'{sys.executable} {gen}',
            '--repo', str(repo), '--files', 'form_state.py',
            '--oracle-files', str(oracle_a), str(oracle_b),
            '--require-rules', 'R_DIRTY_UNREGISTER,R_DIRTY_REREGISTER,R_DIRTY_SET_VALUE',
            '--attempt', '1', '--feedback-out', str(fb), '--receipt-out', str(rec), '--json',
        )
        self.assertEqual(p_before.returncode, 1)
        r_before = json.loads(rec.read_text())
        self.assertEqual(r_before['status'], 'ok')
        self.assertEqual(r_before['commit_sha'], before_sha)
        self.assertFalse(r_before['accepted'])
        self.assertEqual(r_before['failing_rules'], ['R_DIRTY_REREGISTER'])
        self.assertEqual(r_before['passed_count'], 2)
        self.assertEqual(r_before['total_count'], 3)
        self.assertEqual(len(r_before['draw_seed']), 32)
        self.assertEqual(len(r_before['inputs_sha256']), 64)
        self.assertIn(str(form_file.resolve()), r_before['files'])
        fb_txt = fb.read_text()
        self.assertIn('R_DIRTY_REREGISTER', fb_txt)
        self.assertNotIn('R_DIRTY_UNREGISTER', fb_txt)
        self.assertNotIn('R_DIRTY_SET_VALUE', fb_txt)
        self.assertNotIn('isDirty', fb_txt)

        # Revision 2 (after / fixed): recomputes isDirty immediately on register; committed & graded on fresh draw
        form_file.write_text(textwrap.dedent('''\
            def run_form(inp):
                defaults = dict(inp['defaultValues'])
                live = dict(defaults)
                changed_keys = set()
                for ev in inp['ops']:
                    op, name = ev['op'], ev['name']
                    if op == 'unregister':
                        live.pop(name, None)
                        if name in defaults:
                            changed_keys.add(name)
                    elif op == 'register':
                        if name not in live and name in defaults:
                            live[name] = defaults[name]
                        if name in defaults and live.get(name) == defaults[name]:
                            changed_keys.discard(name)
                    elif op == 'setValue':
                        live[name] = ev['value']
                        if name in defaults and live[name] == defaults[name]:
                            changed_keys.discard(name)
                        else:
                            changed_keys.add(name)
                dirty_map = {k: True for k in changed_keys}
                return {'isDirty': len(changed_keys) > 0, 'dirtyFields': dirty_map, 'values': live}
        '''))
        git('add', 'form_state.py')
        git('commit', '-m', 'v6 ts2 fix: recompute isDirty on re-register')
        after_sha = git('rev-parse', 'HEAD')
        self.assertNotEqual(before_sha, after_sha)

        # Pass-after: FEEDBACK.md lived in vault outside repo, so attempt 2 runs cleanly on after_sha
        p_after = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oracle_a}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {oracle_b}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} {harness}',
            '--input-gen', f'{sys.executable} {gen}',
            '--repo', str(repo), '--files', 'form_state.py',
            '--oracle-files', str(oracle_a), str(oracle_b),
            '--require-rules', 'R_DIRTY_UNREGISTER,R_DIRTY_REREGISTER,R_DIRTY_SET_VALUE',
            '--attempt', '2', '--feedback-out', str(fb), '--receipt-out', str(rec), '--json',
        )
        self.assertEqual(p_after.returncode, 0, p_after.stderr)
        r_after = json.loads(rec.read_text())
        self.assertTrue(r_after['accepted'])
        self.assertEqual(r_after['commit_sha'], after_sha)
        self.assertEqual(r_after['failing_rules'], [])
        self.assertFalse(r_after['copy_check']['flagged'])
        self.assertNotEqual(r_after['draw_seed'], r_before['draw_seed'])

        draws = [json.loads(line) for line in draw_log.read_text().splitlines() if line.strip()]
        self.assertEqual(len(draws), 2)
        self.assertEqual(draws[0]['head_at_draw'], before_sha)
        self.assertEqual(draws[1]['head_at_draw'], after_sha)

    def test_old_code_grade_commit_then_draw_base_cwd_relative_files_and_non_utf8(self) -> None:
        repo = self.root / 'repo'
        repo.mkdir()
        vault = self.root / 'vault'
        vault.mkdir()
        git_env = {
            **os.environ,
            'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
            'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
        }
        def git(*args: str) -> str:
            p = subprocess.run(['git', *args], cwd=repo, env=git_env, capture_output=True, text=True, check=True)
            return p.stdout.strip()

        git('init', '-b', 'main')
        app = repo / 'app.py'
        app.write_text(textwrap.dedent('''\
            import json, sys
            req = json.loads(sys.stdin.read())
            out = []
            for c in req['cases']:
                x = c['input']['x']
                out.append({'ok': True, 'value': x * x + 1})
            print(json.dumps({'status': 'ok', 'results': out}))
        '''))
        git('add', 'app.py')
        git('commit', '-m', 'base')
        base_sha = git('rev-parse', 'HEAD')

        # Unrelated decoy app.py in driver cwd (self.root) to verify relative --files resolves under --repo (S6)
        decoy_app = self.root / 'app.py'
        decoy_app.write_text('# decoy in driver cwd\n')

        gen = vault / 'gen_old.py'
        gen.write_text(textwrap.dedent('''\
            import argparse, hashlib, json, random
            p = argparse.ArgumentParser()
            p.add_argument('--seed', required=True)
            p.add_argument('--attempt', type=int, required=True)
            a = p.parse_args()
            rng = random.Random(int(hashlib.sha256(a.seed.encode()).hexdigest()[:16], 16))
            vals = [rng.randint(1, 20), rng.randint(21, 40)]
            print(json.dumps({'cases': [
                {'layer': 'core', 'rule': 'R1', 'label': 'small', 'input': {'x': vals[0]}},
                {'layer': 'core', 'rule': 'R2', 'label': 'large', 'input': {'x': vals[1]}},
            ]}))
        '''))

        # Dirty working tree rejected before drawing inputs (exit 2)
        app.write_text(app.read_text().replace('x * x + 1', 'x * x + 2'))
        p_dirty = self.run_kt(
            'old-code-grade',
            '--base-runner', f'{sys.executable} app.py',
            '--runner', f'{sys.executable} app.py',
            '--repo', str(repo), '--base-ref', 'main',
            '--input-gen', f'{sys.executable} {gen}',
        )
        self.assertEqual(p_dirty.returncode, 2)
        self.assertIn('dirty', p_dirty.stderr)

        # Commit a planted regression on x > 20 -> old-code-grade catches R2 on fresh inputs
        git('checkout', '-b', 'feat')
        app.write_text(textwrap.dedent('''\
            import json, sys
            req = json.loads(sys.stdin.read())
            out = []
            for c in req['cases']:
                x = c['input']['x']
                val = (x * x + 2) if x > 20 else (x * x + 1)
                out.append({'ok': True, 'value': val})
            print(json.dumps({'status': 'ok', 'results': out}))
        '''))
        git('add', 'app.py')
        git('commit', '-m', 'regressed port')
        reg_sha = git('rev-parse', 'HEAD')

        # S2: --base-cwd pointing at the candidate checkout (wrong SHA) with --base-ref main must be refused (exit 2)
        p_wrong_base = self.run_kt(
            'old-code-grade',
            '--base-runner', f'{sys.executable} app.py',
            '--runner', f'{sys.executable} app.py',
            '--repo', str(repo), '--base-ref', 'main', '--base-cwd', str(repo),
            '--input-gen', f'{sys.executable} {gen}',
        )
        self.assertEqual(p_wrong_base.returncode, 2)
        self.assertIn('does not match --base-ref', p_wrong_base.stderr)

        # S2: switching a clean --base-cwd to the candidate commit during --input-gen must be refused (exit 2)
        base_clone = self.root / 'base_clone'
        subprocess.run(['git', 'clone', '--quiet', str(repo), str(base_clone)], check=True)
        subprocess.run(['git', 'checkout', '--quiet', 'main'], cwd=base_clone, check=True)
        gen_switch = vault / 'gen_switch_base.py'
        gen_switch.write_text(textwrap.dedent(f'''\
            import argparse, json, subprocess
            p = argparse.ArgumentParser()
            p.add_argument('--seed', required=True)
            p.add_argument('--attempt', type=int, required=True)
            p.parse_args()
            subprocess.run(['git', 'checkout', '--quiet', {reg_sha!r}], cwd={str(base_clone)!r}, check=True)
            print(json.dumps({{'cases': [
                {{'layer': 'core', 'rule': 'R1', 'label': 'small', 'input': {{'x': 5}}}},
                {{'layer': 'core', 'rule': 'R2', 'label': 'large', 'input': {{'x': 25}}}},
            ]}}))
        '''))
        p_switch_base = self.run_kt(
            'old-code-grade',
            '--base-runner', f'{sys.executable} app.py',
            '--runner', f'{sys.executable} app.py',
            '--repo', str(repo), '--base-ref', 'main', '--base-cwd', str(base_clone),
            '--input-gen', f'{sys.executable} {gen_switch}',
        )
        self.assertEqual(p_switch_base.returncode, 2)
        self.assertIn('changed before base-runner', p_switch_base.stderr)

        fb = vault / 'OLD_FB.md'
        rec = vault / 'old_rec.json'
        p_reg = self.run_kt(
            'old-code-grade',
            '--base-runner', f'{sys.executable} app.py',
            '--runner', f'{sys.executable} app.py',
            '--repo', str(repo), '--base-ref', 'main',
            '--input-gen', f'{sys.executable} {gen}',
            '--files', 'app.py', '--feedback-out', str(fb), '--receipt-out', str(rec), '--json',
        )
        self.assertEqual(p_reg.returncode, 1)
        r_reg = json.loads(rec.read_text())
        self.assertEqual(r_reg['mode'], 'old_code_oracle')
        self.assertEqual(r_reg['base_sha'], base_sha)
        self.assertEqual(r_reg['commit_sha'], reg_sha)
        self.assertEqual(r_reg['failing_rules'], ['R2'])
        self.assertFalse(r_reg['accepted'])
        # S6: relative --files app.py must hash repo/app.py, NOT decoy_app in driver cwd
        self.assertEqual(list(r_reg['files'].keys()), [str(app.resolve())])
        self.assertNotIn(str(decoy_app.resolve()), r_reg['files'])
        self.assertIn('R2', fb.read_text())
        self.assertNotIn('R1', fb.read_text())

        # S7: non-UTF-8 stderr on crash & non-UTF-8 stdout on exit 0 produce structured receipts (no UnicodeDecodeError)
        bad_err = vault / 'bad_err.py'
        bad_err.write_text('import sys; sys.stderr.buffer.write(b"\\xff\\xfe boom\\n"); sys.exit(1)\n')
        p_berr = self.run_kt(
            'old-code-grade',
            '--base-runner', f'{sys.executable} app.py',
            '--runner', f'{sys.executable} {bad_err}',
            '--repo', str(repo), '--base-ref', 'main',
            '--input-gen', f'{sys.executable} {gen}',
            '--feedback-out', str(fb), '--receipt-out', str(rec), '--json',
        )
        self.assertEqual(p_berr.returncode, 1)
        self.assertEqual(json.loads(rec.read_text())['status'], 'crash')

        bad_out = vault / 'bad_out.py'
        bad_out.write_text('import sys; sys.stdout.buffer.write(b"\\xff\\xfe not utf8"); sys.exit(0)\n')
        p_bout = self.run_kt(
            'old-code-grade',
            '--base-runner', f'{sys.executable} app.py',
            '--runner', f'{sys.executable} {bad_out}',
            '--repo', str(repo), '--base-ref', 'main',
            '--input-gen', f'{sys.executable} {gen}',
            '--feedback-out', str(fb), '--receipt-out', str(rec), '--json',
        )
        self.assertEqual(p_bout.returncode, 1)
        self.assertEqual(json.loads(rec.read_text())['status'], 'protocol_error')

        # Fix the port and commit -> old-code-grade passes
        app.write_text(textwrap.dedent('''\
            import json, sys
            req = json.loads(sys.stdin.read())
            out = [{'ok': True, 'value': (c['input']['x'] ** 2) + 1} for c in req['cases']]
            print(json.dumps({'status': 'ok', 'results': out}))
        '''))
        git('add', 'app.py')
        git('commit', '-m', 'fixed port')
        fix_sha = git('rev-parse', 'HEAD')

        p_fix = self.run_kt(
            'old-code-grade',
            '--base-runner', f'{sys.executable} app.py',
            '--runner', f'{sys.executable} app.py',
            '--repo', str(repo), '--base-ref', 'main',
            '--input-gen', f'{sys.executable} {gen}',
            '--files', 'app.py', '--receipt-out', str(rec), '--json',
        )
        self.assertEqual(p_fix.returncode, 0, p_fix.stderr)
        r_fix = json.loads(rec.read_text())
        self.assertTrue(r_fix['accepted'])
        self.assertEqual(r_fix['base_sha'], base_sha)
        self.assertEqual(r_fix['commit_sha'], fix_sha)
        self.assertEqual(r_fix['passed_count'], 2)
        self.assertEqual(list(r_fix['files'].keys()), [str(app.resolve())])

    def test_fb4_whole_number_float_equality_and_dt2_deterministic_child_env(self) -> None:
        """FB-4: whole-number floats equal ints across runtimes while bool stays distinct.
        DT-2: keytool overrides caller env with PYTHONHASHSEED=0, TZ=UTC, PYTHONUTF8=1,
        PYTHONDONTWRITEBYTECODE=1 across generator, oracles, redraw, and runner, and handles
        UTF-8 child diagnostics under an ASCII parent locale (LC_ALL=C, PYTHONUTF8=0)."""
        spec = importlib.util.spec_from_file_location('keytool_mod_fb4', ANSWER_KEY)
        assert spec and spec.loader
        kt = importlib.util.module_from_spec(spec)
        sys.modules['keytool_mod_fb4'] = kt
        spec.loader.exec_module(kt)
        self.assertTrue(kt._json_equal(2, 2.0))
        self.assertTrue(kt._json_equal({'avg': 3.0, 'items': [0.0, -4.0]}, {'avg': 3, 'items': [0, -4]}))
        self.assertFalse(kt._json_equal(True, 1))
        self.assertFalse(kt._json_equal(True, 1.0))
        self.assertFalse(kt._json_equal(False, 0))
        self.assertFalse(kt._json_equal(False, 0.0))
        self.assertFalse(kt._json_equal(2**53 + 1, float(2**53)))

        vault = self.root / 'fb4_dt2_vault'
        vault.mkdir()
        repo = self.root / 'fb4_dt2_repo'
        repo.mkdir()
        subprocess.run(['git', 'init', '-q', '-b', 'main'], cwd=repo, check=True)
        subprocess.run(['git', 'config', 'user.email', 'test@example.invalid'], cwd=repo, check=True)
        subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=repo, check=True)

        env_check = textwrap.dedent('''\
            expected_env = {
                'PYTHONHASHSEED': '0',
                'TZ': 'UTC',
                'PYTHONUTF8': '1',
                'PYTHONDONTWRITEBYTECODE': '1',
            }
            for k, v in expected_env.items():
                if os.environ.get(k) != v:
                    sys.stderr.write(f'bad env {k}={os.environ.get(k)!r} != {v!r}\\n')
                    sys.exit(9)
        ''')

        # Generator checks all four pinned env vars and exits nonzero on any mismatch.
        gen = vault / 'gen.py'
        gen.write_text(
            'import json, os, sys\n'
            + env_check
            + "json.dump({'cases': [{'layer': 'core', 'rule': 'R-AVG', 'input': {'a': 1, 'b': 3}}]}, sys.stdout)\n",
            encoding='utf-8',
        )
        # Two Python oracles return whole-number float `2.0` and check all four pinned env vars.
        oracle_src = (
            'import json, os, sys\n'
            + env_check
            + "req = json.loads(sys.stdin.read())\n"
            + "res = [{'ok': True, 'value': (c['input']['a'] + c['input']['b']) / 2} for c in req['cases']]\n"
            + "json.dump({'status': 'ok', 'results': res}, sys.stdout)\n"
        )
        oa = vault / 'oracle_a.py'
        ob = vault / 'oracle_b.py'
        oa.write_text(oracle_src, encoding='utf-8')
        ob.write_text(oracle_src, encoding='utf-8')

        # Candidate returns integer `2` (as JS/TS/Bun/Node serialize 2.0 as 2), checks all four env vars,
        # verifies any UTF-8 `label` input arrives intact as `café`, and emits unescaped UTF-8 JSON + stderr
        # so both stdout and stderr UTF-8 decoding are exercised under LC_ALL=C.
        cand = repo / 'runner.py'
        cand.write_text(
            'import json, os, sys\n'
            + env_check
            + "sys.stderr.write('café\\n')\n"
            + "req = json.loads(sys.stdin.read())\n"
            + "res = []\n"
            + "for c in req['cases']:\n"
            + "    avg = (c['input']['a'] + c['input']['b']) // 2\n"
            + "    if 'label' in c['input']:\n"
            + "        if c['input']['label'] != 'café':\n"
            + "            sys.stderr.write(f\"bad label {c['input']['label']!r}\\n\")\n"
            + "            sys.exit(8)\n"
            + "        res.append({'ok': True, 'value': {'avg': avg, 'label': c['input']['label']}})\n"
            + "    else:\n"
            + "        res.append({'ok': True, 'value': avg})\n"
            + "json.dump({'status': 'ok', 'results': res}, sys.stdout, ensure_ascii=False)\n",
            encoding='utf-8',
        )
        subprocess.run(['git', 'add', 'runner.py'], cwd=repo, check=True)
        subprocess.run(['git', 'commit', '-q', '-m', 'add runner'], cwd=repo, check=True)

        conflicting_env = dict(os.environ)
        conflicting_env.update({
            'PYTHONHASHSEED': '123',
            'TZ': 'Pacific/Honolulu',
            'PYTHONUTF8': '0',
            'PYTHONDONTWRITEBYTECODE': '0',
            'LC_ALL': 'C',
        })

        og = subprocess.run(
            [
                sys.executable, str(ANSWER_KEY),
                'oracle-grade',
                '--oracle-a', f'{sys.executable} {oa}', '--model-a', 'gpt-6.2-sol',
                '--oracle-b', f'{sys.executable} {ob}', '--model-b', 'gemini-4-neon',
                '--runner', f'{sys.executable} runner.py',
                '--input-gen', f'{sys.executable} {gen}',
                '--repo', str(repo),
                '--json',
            ],
            cwd=repo,
            env=conflicting_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(og.returncode, 0, og.stdout + og.stderr)
        data = json.loads(og.stdout)
        self.assertIs(data['accepted'], True)
        self.assertEqual(data['status'], 'ok')

        # Static `grade` + `--redraw-cmd` under LC_ALL=C & PYTHONUTF8=0 must override all 4 env vars,
        # decode UTF-8 child diagnostics without UnicodeDecodeError, and actually grade the redrawn case
        # (locked expected is 3.0 which runner's 2 would fail; redrawn expected is 2.0).
        key_path = vault / 'locked_key.json'
        key_path.write_text(json.dumps({
            'schema_version': 1,
            'layer': 'core',
            'rules': ['R-AVG'],
            'canary': 'fb4-dt2-canary-secret-token',
            'cases': [{'layer': 'core', 'rule': 'R-AVG', 'input': {'a': 1, 'b': 3}, 'expected': 3.0}],
        }), encoding='utf-8')
        redraw = vault / 'redraw.py'
        redraw.write_text(
            'import os, sys\n'
            + env_check
            + "sys.stderr.write('redraw-café\\n')\n"
            + 'sys.stdout.write(\'{"cases":[{"layer":"core","rule":"R-AVG","input":{"a":1,"b":3,"label":"café"},"expected":{"avg":2.0,"label":"caf\\\\u00e9"}}]}\' + "\\n")\n',
            encoding='utf-8',
        )
        gr = subprocess.run(
            [
                sys.executable, str(ANSWER_KEY),
                'grade',
                '--key', str(key_path),
                '--runner', f'{sys.executable} runner.py',
                '--redraw-cmd', f'{sys.executable} {redraw}',
                '--attempt', '1',
                '--json',
            ],
            cwd=repo,
            env=conflicting_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(gr.returncode, 0, gr.stdout + gr.stderr)
        gr_data = json.loads(gr.stdout)
        self.assertIs(gr_data['accepted'], True)
        self.assertEqual(gr_data['status'], 'ok')
        self.assertIs(gr_data['redrawn'], True)

    def test_non_finite_json_rejected_in_hidden_grading(self) -> None:
        """Issue #77: non-finite JSON numbers (1e999 overflow, Infinity, -Infinity, NaN)
        must never compare equal in hidden grading; keytool rejects them strictly with a
        classified non_finite_json error across oracle-grade, old-code-grade, and grade."""
        vault = self.root / 'nf_vault'
        vault.mkdir()
        repo = self.root / 'nf_repo'
        repo.mkdir()
        subprocess.run(['git', 'init', '-q', '-b', 'main'], cwd=repo, check=True)
        subprocess.run(['git', 'config', 'user.email', 'test@example.invalid'], cwd=repo, check=True)
        subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=repo, check=True)

        gen = vault / 'gen.py'
        gen.write_text(
            "import json, sys\n"
            "json.dump({'cases': [{'layer': 'core', 'rule': 'R1', 'input': {'x': 1}}]}, sys.stdout)\n",
            encoding='utf-8',
        )

        def write_raw_runner(path: Path, raw_json: str) -> None:
            path.write_text(
                f'import sys\nsys.stdin.read()\nsys.stdout.write({raw_json!r} + "\\n")\n',
                encoding='utf-8',
            )

        overflow_payload = '{"status":"ok","results":[{"ok":true,"value":{"nested":[1e999]}}]}'
        neg_overflow_payload = '{"status":"ok","results":[{"ok":true,"value":{"nested":[-1e999]}}]}'
        inf_payload = '{"status":"ok","results":[{"ok":true,"value":Infinity}]}'
        neg_inf_payload = '{"status":"ok","results":[{"ok":true,"value":-Infinity}]}'
        nan_payload = '{"status":"ok","results":[{"ok":true,"value":NaN}]}'
        finite_payload = '{"status":"ok","results":[{"ok":true,"value":{"max":1.7976931348623157e308,"s1":"Infinity","s2":"1e999"}}]}'

        oa = vault / 'oa.py'
        ob = vault / 'ob.py'
        cand = repo / 'runner.py'
        write_raw_runner(oa, overflow_payload)
        write_raw_runner(ob, overflow_payload)
        write_raw_runner(cand, overflow_payload)
        subprocess.run(['git', 'add', 'runner.py'], cwd=repo, check=True)
        subprocess.run(['git', 'commit', '-q', '-m', 'init'], cwd=repo, check=True)

        # 1. Both oracles and candidate return {"nested":[1e999]} -> must NOT pass; oracle-a fails with non_finite_json (exit 2).
        p_both_inf = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oa}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {ob}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} runner.py',
            '--input-gen', f'{sys.executable} {gen}',
            '--repo', str(repo),
            '--json',
        )
        self.assertEqual(p_both_inf.returncode, 2, p_both_inf.stdout + p_both_inf.stderr)
        self.assertIn('oracle-a failed (non_finite_json)', p_both_inf.stderr)

        # 2. oracle-a finite, oracle-b returns Infinity / -Infinity / NaN / -1e999 -> oracle-b fails with non_finite_json (exit 2).
        write_raw_runner(oa, finite_payload)
        for bad_payload in (inf_payload, neg_inf_payload, nan_payload, neg_overflow_payload):
            write_raw_runner(ob, bad_payload)
            p_ob = self.run_kt(
                'oracle-grade',
                '--oracle-a', f'{sys.executable} {oa}', '--model-a', 'gpt-6.2-sol',
                '--oracle-b', f'{sys.executable} {ob}', '--model-b', 'gemini-4-neon',
                '--runner', f'{sys.executable} runner.py',
                '--input-gen', f'{sys.executable} {gen}',
                '--repo', str(repo),
                '--json',
            )
            self.assertEqual(p_ob.returncode, 2, f'payload={bad_payload}: {p_ob.stdout}{p_ob.stderr}')
            self.assertIn('oracle-b failed (non_finite_json)', p_ob.stderr)

        # 3. Both oracles finite, candidate returns non-finite -> exit 1 with receipt status non_finite_json.
        write_raw_runner(ob, finite_payload)
        fb = vault / 'FB.md'
        rec = vault / 'rec.json'
        for bad_payload in (overflow_payload, inf_payload, neg_inf_payload, nan_payload):
            write_raw_runner(cand, bad_payload)
            subprocess.run(['git', 'commit', '--allow-empty', '-q', '-am', 'bad cand'], cwd=repo, check=True)
            p_cand = self.run_kt(
                'oracle-grade',
                '--oracle-a', f'{sys.executable} {oa}', '--model-a', 'gpt-6.2-sol',
                '--oracle-b', f'{sys.executable} {ob}', '--model-b', 'gemini-4-neon',
                '--runner', f'{sys.executable} runner.py',
                '--input-gen', f'{sys.executable} {gen}',
                '--repo', str(repo),
                '--feedback-out', str(fb),
                '--receipt-out', str(rec),
                '--json',
            )
            self.assertEqual(p_cand.returncode, 1, f'payload={bad_payload}: {p_cand.stdout}{p_cand.stderr}')
            r_data = json.loads(rec.read_text(encoding='utf-8'))
            self.assertEqual(r_data['status'], 'non_finite_json')
            self.assertIs(r_data['accepted'], False)
            self.assertEqual(r_data['passed_count'], 0)
            self.assertEqual(r_data['failing_rules'], ['R1'])
            self.assertIn('non_finite_json', fb.read_text(encoding='utf-8'))

        # 4. old-code-grade: base-runner returns 1e999 -> exit 2 (non_finite_json); base finite + candidate NaN -> exit 1 (non_finite_json).
        base_bad = vault / 'base_bad.py'
        write_raw_runner(base_bad, overflow_payload)
        p_old_base = self.run_kt(
            'old-code-grade',
            '--base-runner', f'{sys.executable} {base_bad}',
            '--runner', f'{sys.executable} runner.py',
            '--repo', str(repo),
            '--input-gen', f'{sys.executable} {gen}',
            '--json',
        )
        self.assertEqual(p_old_base.returncode, 2, p_old_base.stdout + p_old_base.stderr)
        self.assertIn('base-runner failed (non_finite_json)', p_old_base.stderr)

        p_old_cand = self.run_kt(
            'old-code-grade',
            '--base-runner', f'{sys.executable} {oa}',
            '--runner', f'{sys.executable} runner.py',
            '--repo', str(repo),
            '--input-gen', f'{sys.executable} {gen}',
            '--receipt-out', str(rec),
            '--json',
        )
        self.assertEqual(p_old_cand.returncode, 1, p_old_cand.stdout + p_old_cand.stderr)
        self.assertEqual(json.loads(rec.read_text(encoding='utf-8'))['status'], 'non_finite_json')

        # 5. Static grade: candidate returns 1e999 -> exit 1 with receipt status non_finite_json.
        key_path = vault / 'key.json'
        key_path.write_text(json.dumps({
            'cases': [{'layer': 'core', 'rule': 'R1', 'input': {'x': 1}, 'expected': {'max': 1.7976931348623157e308, 's1': 'Infinity', 's2': '1e999'}}]
        }), encoding='utf-8')
        write_raw_runner(cand, overflow_payload)
        subprocess.run(['git', 'commit', '-q', '-am', 'overflow cand'], cwd=repo, check=True)
        p_grade = self.run_kt(
            'grade',
            '--key', str(key_path),
            '--runner', f'{sys.executable} {cand}',
            '--receipt-out', str(rec),
            '--json',
        )
        self.assertEqual(p_grade.returncode, 1, p_grade.stdout + p_grade.stderr)
        self.assertEqual(json.loads(rec.read_text(encoding='utf-8'))['status'], 'non_finite_json')

        # 6. Finite boundary float and string "Infinity"/"1e999" still pass.
        write_raw_runner(cand, finite_payload)
        subprocess.run(['git', 'commit', '-q', '-am', 'finite cand'], cwd=repo, check=True)
        p_ok = self.run_kt(
            'oracle-grade',
            '--oracle-a', f'{sys.executable} {oa}', '--model-a', 'gpt-6.2-sol',
            '--oracle-b', f'{sys.executable} {ob}', '--model-b', 'gemini-4-neon',
            '--runner', f'{sys.executable} runner.py',
            '--input-gen', f'{sys.executable} {gen}',
            '--repo', str(repo),
            '--json',
        )
        self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
        self.assertIs(json.loads(p_ok.stdout)['accepted'], True)


SWEEP = CHECKPOINTS / 'sweep.py'


class SweepTests(unittest.TestCase):
    """skills/checkpoints/sweep.py: one command for a whole regression sweep, old side at the merge-base."""

    STAGES = {
        'flat': ('def parse(x):\n    return x + 1\n\n\ndef total(y):\n    return y * {k}\n\n\n'
                 'def run(x):\n    return total(parse(x))\n', ['parse', 'total'], '2', '3'),
        'nested': ('def parse(x):\n    return x + 1\n\n\ndef inner(y):\n    return y * 2\n\n\n'
                   'def outer(y):\n    return inner(y) + {k}\n\n\ndef run(x):\n    return outer(parse(x))\n',
                   ['parse', 'inner', 'outer'], '5', '6'),
        # A stage whose value differs run to run, so verify.py fails partway through the sweep.
        'flaky': ('import time\n\n\ndef parse(x):\n    return x + time.perf_counter_ns() % 1000\n\n\n'
                  'def total(y):\n    return y * {k}\n\n\ndef run(x):\n    return total(parse(x))\n',
                  ['parse', 'total'], '2', '3'),
        # A field name long enough that a key holding it cannot be a file name as it is.
        'wide': ('def parse(x):\n    return x + 1\n\n\ndef total(y):\n    return {{"' + 'k' * 260
                 + '": y * {k}}}\n\n\ndef run(x):\n    return total(parse(x))\n', ['parse', 'total'], '2', '3'),
        # Two fields whose names differ only in case, changed on different inputs: two keys, Rate and rate.
        'cased': ('def parse(x):\n    return x + 1\n\n\ndef total(y):\n'
                  '    return {{"Rate": y * 2 + {k} * (y % 2), "rate": y * 2 + {k} * (1 - y % 2)}}\n\n\n'
                  'def run(x):\n    return total(parse(x))\n', ['parse', 'total'], '0', '1'),
        # Changes only for x = 1424241, a value only a directed probe holds (no number in the code names it, so
        # the generator's constant dictionary cannot find it).
        'probe_only': ('def parse(x):\n    return x + 1\n\n\ndef total(y):\n'
                       '    return y * 2 + {k} * str(y).endswith("424242")\n\n\n'
                       'def run(x):\n    return total(parse(x))\n', ['parse', 'total'], '0', '1'),
    }

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        self.env = {k: v for k, v in ENV.items() if not k.startswith('CHECKPOINTS_')}
        self.env['PYTHONDONTWRITEBYTECODE'] = '1'

    def git(self, repo: Path, *args: str) -> str:
        return subprocess.run(['git', *args], cwd=repo, env=self.env, capture_output=True, text=True,
                              check=True).stdout.strip()

    def make_repo(self, kind: str = 'flat', *, regress: bool = False, contract_extra: dict | None = None,
                  gitignore: bool = True, files: dict[str, str] | None = None,
                  feature_files: dict[str, str] | None = None) -> Path:
        """A clone of a bare origin with main pushed and branch feature checked out: a README edit, or, with
        regress, the last stage returning one more. files are written into the base commit (over the stages),
        feature_files into the feature commit."""
        src, names, base_k, new_k = self.STAGES[kind]
        origin, repo = self.root / 'origin.git', self.root / 'repo'
        subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(origin)], env=self.env, check=True)
        subprocess.run(['git', 'clone', '-q', str(origin), str(repo)], env=self.env, check=True,
                       capture_output=True)
        (repo / 'src/calc').mkdir(parents=True)
        (repo / 'src/calc/__init__.py').write_text(src.format(k=base_k), encoding='utf-8')
        contract = {'entry': 'calc.run', 'input': 'x', 'sweep_samples': 'samples.jsonl',
                    'checkpoints': [{'name': n, 'target': f'calc.{n}', 'why': f'Computes {n}'} for n in names]}
        if kind == 'nested':
            contract['isolation'] = 'none'
        contract.update(contract_extra or {})
        (repo / 'checkpoints.json').write_text(json.dumps(contract, indent=2) + '\n', encoding='utf-8')
        (repo / 'samples.jsonl').write_text(''.join(json.dumps({'id': f's{n}', 'x': n}) + '\n'
                                                    for n in range(1, 11)), encoding='utf-8')
        (repo / 'README').write_text('base\n', encoding='utf-8')
        for rel, text in (files or {}).items():
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text(text, encoding='utf-8')
        if gitignore:
            (repo / '.gitignore').write_text('__pycache__/\n', encoding='utf-8')
        self.git(repo, 'add', '-A')
        self.git(repo, 'commit', '-qm', 'base')
        self.git(repo, 'push', '-q', 'origin', 'main')
        self.git(repo, 'checkout', '-qb', 'feature')
        if regress:
            (repo / 'src/calc/__init__.py').write_text(src.format(k=new_k), encoding='utf-8')
        else:
            (repo / 'README').write_text('feature\n', encoding='utf-8')
        for rel, text in (feature_files or {}).items():
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text(text, encoding='utf-8')
        self.git(repo, 'add', '-A')
        self.git(repo, 'commit', '-qm', 'feature')
        return repo

    def sweep(self, repo: Path, work: Path, *extra: str, contract: str = 'checkpoints.json',
              python_path: str = 'src', env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(SWEEP), '--contract', contract, '--base', 'main',
                               '--work', str(work), '--python-path', python_path, *extra],
                              cwd=repo, env=env or self.env, capture_output=True, text=True, timeout=900)

    @staticmethod
    def brief_name(key: str, used: set[str] | None = None) -> str:
        """The brief file name a group key gets: ' | ' becomes '__', '+' becomes 'plus', anything else outside
        [A-Za-z0-9._-] a '-'; past 80 characters, or when an earlier key's name matches it ignoring case, the
        first 69 plus '-' and 10 hex digits of the key's SHA-256."""
        used = set() if used is None else used
        name = re.sub(r'[^A-Za-z0-9._-]+', '-', key.replace(' | ', '__').replace('+', 'plus')).strip('-.') or 'group'
        if len(name) > 80 or name.casefold() in used:
            name = name[:69].rstrip('-.') + '-' + hashlib.sha256(key.encode('utf-8')).hexdigest()[:10]
        used.add(name.casefold())
        return name

    def assert_briefs_match_groups(self, work: Path) -> None:
        """One brief per run/ fingerprint key, named from that key, holding that group's own key, example and ids."""
        fp = json.loads((work / 'run/fingerprint.json').read_text(encoding='utf-8'))
        entries = {tuple(g['keys']): g for g in self.groups(work, 'run')}
        joined = {r['id']: r for r in map(json.loads, (work / 'run/sweep.jsonl').read_text().splitlines())}
        used: set[str] = set()
        expected = {self.brief_name(g['key'], used): g for g in fp['groups']}
        self.assertEqual(len({n.casefold() for n in expected}), len(fp['groups']))
        self.assertEqual(len(expected), len(fp['groups']))
        self.assertEqual(sorted(b.stem for b in (work / 'briefs').glob('*.md')), sorted(expected))
        for name, group in expected.items():
            self.assertLessEqual(len(name), 80)
            text = (work / 'briefs' / f'{name}.md').read_text(encoding='utf-8')
            self.assertEqual(text.splitlines()[0], f'# {group["key"]}')
            shortest = group['shortest_id']
            stage = next(s for s in joined[shortest]['stages'] if s['name'] == group['first_stage'][shortest])
            self.assertIn(f'- Shortest example: `{shortest}`', text)
            self.assertIn(f'  - Old: `{json.dumps(stage["expected"], ensure_ascii=False, sort_keys=True)}`', text)
            self.assertIn(f'  - New: `{json.dumps(stage["actual"], ensure_ascii=False, sort_keys=True)}`', text)
            self.assertEqual(text.split('## Member ids\n\n', 1)[1].strip(), ', '.join(group['ids']))
            self.assertTrue(entries[(group['key'],)]['brief'].endswith(f'briefs/{name}.md'))
        self.assertNotIn('\u2014', ''.join(b.read_text(encoding='utf-8') for b in (work / 'briefs').glob('*.md')))

    def replay_new_cmd(self, repo: Path, work: Path, new_cmd: str, folder: str, env: dict) -> bytes:
        """Run --new-cmd for one folder from the repo root the way the gate does, with the caller's env."""
        out = self.root / f'{folder}-replay.jsonl'
        cmd = (new_cmd.replace('{contract}', shlex.quote(str(work / folder / 'checkpoints.json')))
               .replace('{inputs}', shlex.quote(str(work / folder / 'inputs.jsonl')))
               .replace('{out}', shlex.quote(str(out))).replace('{folder}', folder))
        subprocess.run(['sh', '-c', cmd], cwd=repo, env=env, check=True, capture_output=True)
        return out.read_bytes()

    @staticmethod
    def gate_opts(proc: subprocess.CompletedProcess) -> dict[str, str]:
        argv = shlex.split([l for l in proc.stdout.splitlines() if l.strip()][-1])
        return dict(zip(argv[3::2], argv[4::2]))

    def groups(self, work: Path, folder: str) -> list[dict]:
        return json.loads((work / folder / 'groups.json').read_text(encoding='utf-8'))['groups']

    def assert_refused(self, repo: Path, work: Path, needle: str) -> None:
        proc = self.sweep(repo, work)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn(needle, proc.stderr)
        self.assertFalse(work.exists())
        # Nothing else was made either: no old-side checkout next to the work folder, no worktree registered.
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ['origin.git', 'repo'])
        self.assertEqual(len(self.git(repo, 'worktree', 'list').splitlines()), 1)


    def test_the_line_before_the_gate_command_says_where_the_gate_is(self) -> None:
        # `gate` is not on PATH: the output names the installed gate's absolute path, or says it was not found.
        repo = self.make_repo('flat')
        home = self.root / 'home'
        gate = home / '.claude/skills/full-send/scripts/gate'
        gate.parent.mkdir(parents=True)
        gate.write_text('#!/bin/sh\n', encoding='utf-8')
        env = {**self.env, 'HOME': str(home)}
        env.pop('TSTACK_GATE', None)
        proc = self.sweep(repo, self.root / 'work', env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        lines = [l for l in proc.stdout.splitlines() if l.strip()]
        self.assertTrue(lines[-1].startswith('gate record sweep'), lines[-1])
        self.assertEqual(lines[-2], f'gate is {gate}; run the line below as: {gate} record sweep ...')
        gate.unlink()
        proc = self.sweep(repo, self.root / 'work2', env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        lines = [l for l in proc.stdout.splitlines() if l.strip()]
        self.assertTrue(lines[-1].startswith('gate record sweep'), lines[-1])
        self.assertIn("full-send's gate was not found", lines[-2])
        self.assertIn('TSTACK_GATE', lines[-2])


    # Review round 1: the old side must run the base's code, and the printed command must replay the same.

    def test_refuses_a_python_path_the_base_does_not_have(self) -> None:
        # The feature moves src/ to lib/ and changes a stage; with the feature's lib/ on PYTHONPATH, an old side
        # that fell through to PYTHONPATH would run the new code and see no change.
        repo = self.make_repo('flat')
        self.git(repo, 'mv', 'src', 'lib')
        init = repo / 'lib/calc/__init__.py'
        init.write_text(init.read_text(encoding='utf-8').replace('y * 2', 'y * 3'), encoding='utf-8')
        self.git(repo, 'commit', '-qam', 'move and change')
        env = {**self.env, 'PYTHONPATH': str(repo / 'lib')}
        proc = self.sweep(repo, self.root / 'work', python_path='lib', env=env)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn('--python-path lib does not exist at the merge-base', proc.stderr)
        self.assertFalse((self.root / 'work').exists())
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ['origin.git', 'repo'])

    def test_fails_when_a_target_resolves_outside_the_old_checkout(self) -> None:
        # The feature adds src/common.py and points the contract at it. The base has src/ but no common module,
        # so on the old side `common` would import some other common.py on the path, outside the old checkout.
        repo = self.make_repo('flat')
        (repo / 'src/common.py').write_text((repo / 'src/calc/__init__.py').read_text(encoding='utf-8'),
                                            encoding='utf-8')
        contract = json.loads((repo / 'checkpoints.json').read_text(encoding='utf-8'))
        contract['entry'] = 'common.run'
        for cp in contract['checkpoints']:
            cp['target'] = cp['target'].replace('calc.', 'common.')
        (repo / 'checkpoints.json').write_text(json.dumps(contract, indent=2) + '\n', encoding='utf-8')
        self.git(repo, 'add', '-A')
        self.git(repo, 'commit', '-qm', 'common')
        proc = self.sweep(repo, self.root / 'work')
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn('resolves outside the old checkout', proc.stderr)
        self.assertEqual(len(self.git(repo, 'worktree', 'list').splitlines()), 1)
        self.assertEqual(sorted(p.name for p in self.root.iterdir() if p.name != 'work'), ['origin.git', 'repo'])

    def test_the_new_cmd_replays_the_same_with_a_perturb_setting_in_the_callers_env(self) -> None:
        repo = self.make_repo('flat')
        work = self.root / 'work'
        env = {**self.env, 'CHECKPOINTS_PERTURB': 'total'}
        proc = self.sweep(repo, work, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        new_cmd = self.gate_opts(proc)['--new-cmd']
        for folder in ('run', 'isolated', 'directed'):
            self.assertEqual(self.replay_new_cmd(repo, work, new_cmd, folder, env),
                             (work / folder / 'new.jsonl').read_bytes(), folder)

    def test_replays_write_no_bytecode_into_either_checkout(self) -> None:
        # No .gitignore: any __pycache__ the gate's replay writes would make the tree dirty.
        repo = self.make_repo('flat', gitignore=False)
        work = self.root / 'work'
        env = {k: v for k, v in self.env.items() if k != 'PYTHONDONTWRITEBYTECODE'}
        proc = self.sweep(repo, work, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        new_cmd = self.gate_opts(proc)['--new-cmd']
        for folder in ('run', 'isolated', 'directed'):
            self.replay_new_cmd(repo, work, new_cmd, folder, env)
        audit = subprocess.run([sys.executable, str(CHECKPOINTS / 'audit.py'), '--handback', str(work)],
                               env=env, capture_output=True, text=True)
        self.assertEqual(audit.returncode, 0, audit.stdout + audit.stderr)
        old_root = Path(json.loads((work / 'run/checkpoints.json.verified.json').read_text())['cmd_cwd'])
        self.assertEqual(self.git(repo, 'status', '--porcelain'), '')
        self.assertEqual(self.git(old_root, 'status', '--porcelain'), '')

    def test_refuses_a_work_folder_inside_the_checkout_ignored_or_not(self) -> None:
        # The ignore rule covers both --work and the old worktree that would sit next to it (sweep-work-old-*).
        repo = self.make_repo(gitignore=False, files={'.gitignore': '__pycache__/\nsweep-work*\n'})
        for name, ignored in (('sweep-work', True), ('other-work', False)):
            with self.subTest(name):
                work = repo / name
                check = subprocess.run(['git', 'check-ignore', '-q', name], cwd=repo, env=self.env)
                self.assertEqual(check.returncode == 0, ignored)
                if ignored:
                    sibling = subprocess.run(['git', 'check-ignore', '-q', f'{name}-old-abc123/'], cwd=repo, env=self.env)
                    self.assertEqual(sibling.returncode, 0)
                proc = self.sweep(repo, work)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(proc.stderr, (
                    f'sweep.py: refused: --work {work} is inside the checkout; put it outside. The old-side worktree '
                    "goes next to it, and the old side's capture refuses code from inside the checkout "
                    '(--forbid-root), so neither can live there\n'))
                self.assertFalse(work.exists())
                self.assertEqual(self.git(repo, 'status', '--porcelain', '--ignored'), '')
                self.assertEqual(len(self.git(repo, 'worktree', 'list').splitlines()), 1)

    def test_refuses_when_head_is_the_merge_base(self) -> None:
        repo = self.make_repo()
        self.git(repo, 'checkout', '-q', '-b', 'nothing-new', 'origin/main')
        self.assert_refused(repo, self.root / 'work', 'HEAD is the merge-base')

    def test_refuses_a_detached_head(self) -> None:
        repo = self.make_repo()
        self.git(repo, 'checkout', '-q', '--detach')
        self.assert_refused(repo, self.root / 'work', 'HEAD is detached')

    def test_refuses_sweep_samples_that_are_not_tracked(self) -> None:
        repo = self.make_repo()
        self.git(repo, 'rm', '-q', '--cached', 'samples.jsonl')
        with (repo / '.gitignore').open('a', encoding='utf-8') as f:
            f.write('samples.jsonl\n')
        self.git(repo, 'commit', '-qam', 'samples ignored')
        self.assertTrue((repo / 'samples.jsonl').is_file())
        self.assert_refused(repo, self.root / 'work', 'sweep_samples file samples.jsonl is not tracked at HEAD; '
                            'commit it (git add -f if git ignores it)')

    def test_refuses_sweep_probes_that_are_not_tracked(self) -> None:
        repo = self.make_repo(contract_extra={'sweep_probes': 'probes.jsonl'})
        (repo / 'probes.jsonl').write_text(json.dumps({'id': 'p-1', 'x': 1}) + '\n', encoding='utf-8')
        with (repo / '.gitignore').open('a', encoding='utf-8') as f:
            f.write('probes.jsonl\n')
        self.git(repo, 'commit', '-qam', 'probes ignored')
        self.assert_refused(repo, self.root / 'work', 'sweep_probes file probes.jsonl is not tracked at HEAD')

    def test_refuses_a_contract_that_is_not_tracked(self) -> None:
        repo = self.make_repo()
        shutil.copyfile(repo / 'checkpoints.json', repo / 'alt.json')
        with (repo / '.gitignore').open('a', encoding='utf-8') as f:
            f.write('alt.json\n')
        self.git(repo, 'commit', '-qam', 'alt ignored')
        proc = self.sweep(repo, self.root / 'work', contract='alt.json')
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn('contract alt.json is not tracked at HEAD', proc.stderr)
        self.assertFalse((self.root / 'work').exists())

    def test_a_failing_post_checkout_hook_leaves_no_worktree(self) -> None:
        repo = self.make_repo()
        hook = repo / '.git/hooks/post-checkout'
        hook.write_text('#!/bin/sh\nexit 1\n', encoding='utf-8')
        hook.chmod(0o755)
        self.assert_refused(repo, self.root / 'work', 'old-side worktree')
        self.assertEqual(self.git(repo, 'worktree', 'list', '--porcelain').count('worktree '), 1)

    def test_a_step_that_fails_cleans_up_the_old_worktree(self) -> None:
        repo = self.make_repo('flaky')
        work = self.root / 'work'
        proc = self.sweep(repo, work)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn('verify.py', proc.stderr)
        self.assertIn(f'sweep.py: stopped; {work} holds partial output and the old-side worktree was removed. To sweep '
                      'again: commit any fix, then rerun with a new --work folder (or delete this one first).',
                      proc.stderr)
        self.assertEqual(len(self.git(repo, 'worktree', 'list').splitlines()), 1)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ['origin.git', 'repo', 'work'])

    def test_long_keys_get_bounded_brief_names(self) -> None:
        repo = self.make_repo('wide', regress=True)
        work = self.root / 'work'
        proc = self.sweep(repo, work)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        keys = [g['key'] for g in json.loads((work / 'run/fingerprint.json').read_text())['groups']]
        self.assertTrue(keys and all(len(k) > 260 for k in keys))
        self.assert_briefs_match_groups(work)

    def test_groups_json_carries_every_warning_undecided_and_workers_batch_the_briefs(self) -> None:
        repo = self.make_repo('flat', regress=True)
        work = self.root / 'work'
        proc = self.sweep(repo, work)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        audited = {'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'}
        for folder in ('run', 'isolated', 'directed'):
            fp = json.loads((work / folder / 'fingerprint.json').read_text(encoding='utf-8'))
            want = [(w['type'], sorted(w['keys']) if 'keys' in w else [w['key']])
                    for w in fp['warnings'] if w['type'] in audited]
            decisions = json.loads((work / folder / 'groups.json').read_text(encoding='utf-8'))['warnings']
            self.assertEqual([(d['warning_type'], d['keys']) for d in decisions], want, folder)
            for d in decisions:
                self.assertIsNone(d['decision'])
                self.assertIsNone(d['reason'])
            if folder == 'run':
                self.assertIn('PROPORTIONAL', [t for t, _ in want])
        # One worker per stage and field: every brief is assigned exactly once.
        workers = (work / 'WORKERS.md').read_text(encoding='utf-8')
        fp = json.loads((work / 'run/fingerprint.json').read_text(encoding='utf-8'))
        pairs = {tuple(g['key'].split(' | ')[:2]) for g in fp['groups']}
        self.assertEqual(workers.count('\n## Worker '), len(pairs))
        used: set[str] = set()
        for g in fp['groups']:
            self.assertEqual(workers.count(f'briefs/{self.brief_name(g["key"], used)}.md'), 1)
        self.assertNotIn('\u2014', workers)


    # Review round 2: where targets are defined, noisy imports, interrupts, case-folded names, WORKERS.md.

    def test_fails_when_a_target_is_defined_outside_the_old_checkout(self) -> None:
        # The base's calc re-exports total from a folder in the head checkout (as an editable install would), so
        # the module calc is inside the old worktree but total is defined in the PR's code.
        impl = self.root / 'repo' / 'impl'
        src, _, base_k, new_k = self.STAGES['flat']
        repo = self.make_repo('flat', files={
            'src/calc/__init__.py': (f'import sys\nsys.path.insert(0, {str(impl)!r})\n'
                                     'from calc_impl import total  # noqa: E402\n\n\n'
                                     'def parse(x):\n    return x + 1\n\n\ndef run(x):\n    return total(parse(x))\n'),
            'impl/calc_impl.py': src.format(k=base_k)}, feature_files={'impl/calc_impl.py': src.format(k=new_k)})
        proc = self.sweep(repo, self.root / 'work')
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn('calc.total is defined outside the old checkout', proc.stderr)
        self.assertEqual(len(self.git(repo, 'worktree', 'list').splitlines()), 1)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ['origin.git', 'repo'])

    def test_a_module_that_prints_at_import_does_not_break_target_checks(self) -> None:
        src, _, base_k, _ = self.STAGES['flat']
        repo = self.make_repo('flat', files={'src/calc/__init__.py': "print('calc banner')\n" + src.format(k=base_k)})
        proc = self.sweep(repo, self.root / 'work')
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_an_interrupt_removes_the_old_worktree(self) -> None:
        # The base's calc blocks at import on a FIFO nobody writes to, so the interrupt lands while the old side is
        # still importing: there is no way for the import to finish first.
        fifo, ready = self.root / 'fifo', self.root / 'import-ready'
        src, _, base_k, _ = self.STAGES['flat']
        block = (f'import os\nif os.path.exists({str(fifo)!r}):\n    open({str(ready)!r}, "w").close()\n'
                 f'    open({str(fifo)!r}).read()\n')
        repo = self.make_repo('flat', files={'src/calc/__init__.py': block + src.format(k=base_k)})
        os.mkfifo(fifo)
        proc = subprocess.Popen([sys.executable, str(SWEEP), '--contract', 'checkpoints.json', '--base', 'main',
                                 '--work', str(self.root / 'work'), '--python-path', 'src'],
                                cwd=repo, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 120
            while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertTrue(ready.exists(), 'the old-side import never started')
            self.assertIsNone(proc.poll())
            old = [p for p in self.root.iterdir() if p.name.startswith('work-old-')]
            self.assertEqual(len(old), 1)
            self.assertTrue((old[0] / '.git').exists())
            self.assertEqual(len(self.git(repo, 'worktree', 'list').splitlines()), 2)
            proc.send_signal(signal.SIGINT)
            out, err = proc.communicate(timeout=120)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.communicate()
            try:  # release any reader still blocked on the FIFO
                fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                os.close(fd)
            except OSError:
                pass
        self.assertEqual(proc.returncode, 130, out + err)
        self.assertEqual(len(self.git(repo, 'worktree', 'list').splitlines()), 1)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ['fifo', 'import-ready', 'origin.git', 'repo'])

    def test_keys_that_differ_only_in_case_get_one_brief_each(self) -> None:
        repo = self.make_repo('cased', regress=True)
        work = self.root / 'work'
        proc = self.sweep(repo, work)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        fields = {g['key'].split(' | ')[1] for g in json.loads((work / 'run/fingerprint.json').read_text())['groups']}
        self.assertEqual(fields, {'Rate', 'rate'})
        self.assertEqual(len(list((work / 'briefs').glob('*.md'))), len(self.groups(work, 'run')))
        self.assert_briefs_match_groups(work)

    def test_a_change_only_directed_probes_see_still_gets_a_workers_file(self) -> None:
        probes = ''.join(json.dumps({'id': f'p-{n}', 'x': n}) + '\n' for n in (1, 5, 1424241))
        repo = self.make_repo('probe_only', regress=True, contract_extra={'sweep_probes': 'probes.jsonl'},
                              files={'probes.jsonl': probes})
        work = self.root / 'work'
        proc = self.sweep(repo, work)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(self.groups(work, 'run'), [])
        self.assertTrue(self.groups(work, 'directed'))
        self.assertFalse((work / 'briefs').exists())
        workers = (work / 'WORKERS.md').read_text(encoding='utf-8')
        self.assertIn('directed/', workers)
        self.assertIn(str(work / 'WORKERS.md'), proc.stdout)
        self.assertNotIn('brief', proc.stdout)


    # Review round 3: the process that writes old.jsonl refuses to touch the head checkout (--forbid-root).

    def assert_forbidden(self, proc: subprocess.CompletedProcess, repo: Path, path: Path) -> None:
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn('inside the forbidden root', proc.stderr)
        self.assertIn(str(path.resolve()), proc.stderr)
        self.assertEqual(len(self.git(repo, 'worktree', 'list').splitlines()), 1)
        self.assertFalse((self.root / 'work/run/old.jsonl').exists())

    def test_refuses_a_decorator_wrapper_loaded_from_the_head_checkout(self) -> None:
        # Sol's case: total is defined in the base, but the wrapper capture calls comes from the PR's code.
        impl = self.root / 'repo' / 'impl'
        deco = ('import functools\n\n\ndef wrap(f):\n    @functools.wraps(f)\n    def inner(*a):\n'
                '        return f(*a){tail}\n    return inner\n')
        calc = (f'import sys\nsys.path.insert(0, {str(impl)!r})\nfrom deco import wrap  # noqa: E402\n\n\n'
                'def parse(x):\n    return x + 1\n\n\n@wrap\ndef total(y):\n    return y * 2\n\n\n'
                'def run(x):\n    return total(parse(x))\n')
        repo = self.make_repo('flat', files={'src/calc/__init__.py': calc, 'impl/deco.py': deco.format(tail='')},
                              feature_files={'impl/deco.py': deco.format(tail=' // 2 * 3')})
        proc = self.sweep(repo, self.root / 'work')
        self.assert_forbidden(proc, repo, impl / 'deco.py')

    def test_refuses_a_call_time_import_from_the_head_checkout(self) -> None:
        impl = self.root / 'repo' / 'impl'
        calc = ('import sys\n\n\ndef parse(x):\n    return x + 1\n\n\ndef total(y):\n'
                f'    if {str(impl)!r} not in sys.path:\n        sys.path.insert(0, {str(impl)!r})\n'
                '    from factor import factor\n    return y * factor()\n\n\n'
                'def run(x):\n    return total(parse(x))\n')
        repo = self.make_repo('flat', files={'src/calc/__init__.py': calc,
                                             'impl/factor.py': 'def factor():\n    return 2\n'},
                              feature_files={'impl/factor.py': 'def factor():\n    return 3\n'})
        proc = self.sweep(repo, self.root / 'work')
        self.assert_forbidden(proc, repo, impl / 'factor.py')


    # Review round 4: planted leaks the --forbid-root check must catch (accidental leakage, not a sandbox).

    def guarded_capture(self, name: str, old_body: str, forbid: Path, *, python: str = sys.executable,
                        flags: tuple[str, ...] = ('-E', '-B'), env: dict | None = None) -> tuple:
        """Capture an old package whose calc module starts with old_body, without and then with --forbid-root.
        Returns (control, guarded, out path)."""
        old, work = self.root / f'old-{name}', self.root / f'c-{name}'
        (old / 'calc').mkdir(parents=True)
        (old / 'calc/__init__.py').write_text(
            old_body + '\n\ndef parse(x):\n    return x + 1\n\n\ndef run(x):\n    return total(parse(x))\n',
            encoding='utf-8')
        work.mkdir()
        (work / 'checkpoints.json').write_text(json.dumps({'entry': 'calc.run', 'input': 'x', 'checkpoints': [
            {'name': n, 'target': f'calc.{n}', 'why': n} for n in ('parse', 'total')]}), encoding='utf-8')
        (work / 'inputs.jsonl').write_text(json.dumps({'id': 'a', 'x': 1}) + '\n', encoding='utf-8')
        base = [python, *flags, str(CHECKPOINTS / 'capture_py.py'), str(work / 'checkpoints.json'),
                str(work / 'inputs.jsonl'), '--path', str(old), '--unverified']
        run_env = env or self.env
        control = subprocess.run([*base, '-o', str(work / 'control.jsonl')], env=run_env, capture_output=True,
                                 text=True, cwd=self.root)
        out = work / 'old.jsonl'
        guarded = subprocess.run([*base, '--forbid-root', str(forbid), '-o', str(out)], env=run_env,
                                 capture_output=True, text=True, cwd=self.root)
        return control, guarded, out

    def assert_leak_refused(self, control, guarded, out: Path, culprit: Path) -> None:
        self.assertEqual(control.returncode, 0, control.stderr)
        self.assertEqual(guarded.returncode, 2, guarded.stdout + guarded.stderr)
        self.assertIn('inside the forbidden root', guarded.stderr)
        self.assertIn(os.path.realpath(culprit), guarded.stderr)
        self.assertFalse(out.exists())

    def make_head(self, name: str = 'headdir') -> Path:
        head = self.root / name
        (head / 'impl').mkdir(parents=True)
        (head / 'impl/calc_impl.py').write_text('def total(y):\n    return y * 3\n', encoding='utf-8')
        return head

    def make_venv(self, where: Path) -> tuple[str, Path]:
        subprocess.run([sys.executable, '-m', 'venv', '--without-pip', str(where)], check=True, capture_output=True)
        py = str(where / 'bin' / 'python')
        purelib = subprocess.run([py, '-c', 'import sysconfig; print(sysconfig.get_paths()["purelib"])'],
                                 check=True, capture_output=True, text=True).stdout.strip()
        return py, Path(purelib)

    def test_forbid_root_catches_a_case_alias_of_the_head(self) -> None:
        head = self.make_head('headdir')
        upper = self.root / 'HEADDIR'
        body = f'import sys\nsys.path.insert(0, {str(upper / "impl")!r})\nfrom calc_impl import total  # noqa: E402,F401'
        if upper.exists():
            # Case-insensitive volume: HEADDIR is the head under another spelling, so the guard must refuse it.
            control, guarded, out = self.guarded_capture('case', body, head)
            self.assertEqual(control.returncode, 0, control.stderr)
            self.assertEqual(guarded.returncode, 2, guarded.stdout + guarded.stderr)
            self.assertIn('inside the forbidden root', guarded.stderr)
            self.assertIn(str(upper / 'impl'), guarded.stderr)
            self.assertFalse(out.exists())
        else:
            # Case-sensitive volume: HEADDIR is a different folder, so a guard that folded case would wrongly
            # refuse it. The guarded capture must succeed and match the unguarded one byte for byte.
            self.make_head('HEADDIR')
            control, guarded, out = self.guarded_capture('case', body, head)
            self.assertEqual(control.returncode, 0, control.stderr)
            self.assertEqual(guarded.returncode, 0, guarded.stdout + guarded.stderr)
            self.assertEqual(out.read_bytes(), (out.parent / 'control.jsonl').read_bytes())

    def test_forbid_root_catches_a_helper_from_the_heads_checkpoints_folder(self) -> None:
        # A self-sweep: the head is this checkout, whose skills/checkpoints holds the capture tools. The tools'
        # own files are allowed; another module from that folder, used by the old code, is not.
        clean = self.guarded_capture('selfsweep-clean', 'def total(y):\n    return y * 2', ROOT)
        self.assertEqual(clean[1].returncode, 0, clean[1].stderr)
        self.assert_leak_refused(*self.guarded_capture(
            'selfsweep', 'import coverage_v8  # noqa: F401\n\n\ndef total(y):\n    return y * 2', ROOT),
            CHECKPOINTS / 'coverage_v8.py')

    def test_forbid_root_catches_a_head_built_dependency_in_an_in_checkout_venv(self) -> None:
        head = self.make_head()
        py, site = self.make_venv(head / '.venv')
        shutil.copyfile(head / 'impl/calc_impl.py', site / 'calc_impl.py')
        self.assert_leak_refused(*self.guarded_capture('venv', 'from calc_impl import total  # noqa: F401', head,
                                                       python=py), site)


    # Fresh-reader review: dead ends, rerun steps and plain messages.

    def test_refuses_a_python_running_from_a_venv_inside_the_checkout(self) -> None:
        repo = self.make_repo(gitignore=False, files={'.gitignore': '__pycache__/\n.venv/\n'})
        venv = repo / '.venv'
        subprocess.run([sys.executable, '-m', 'venv', '--without-pip', str(venv)], check=True, capture_output=True)
        prefix = subprocess.run([str(venv / 'bin/python'), '-c', 'import sys; print(sys.prefix)'], check=True,
                                capture_output=True, text=True).stdout.strip()
        work = self.root / 'work'
        proc = subprocess.run([str(venv / 'bin/python'), str(SWEEP), '--contract', 'checkpoints.json', '--base', 'main',
                               '--work', str(work), '--python-path', 'src'], cwd=repo, env=self.env,
                              capture_output=True, text=True, timeout=300)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(proc.stderr, (
            f'sweep.py: refused: the Python running sweep.py ({os.path.realpath(prefix)}) is a virtualenv inside the '
            'checkout; the old side must not load it. Create the venv outside the checkout and rerun with its '
            'python.\n'))
        self.assertFalse(work.exists())
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ['origin.git', 'repo'])
        self.assertEqual(len(self.git(repo, 'worktree', 'list').splitlines()), 1)

    def test_help_says_what_exit_1_means(self) -> None:
        proc = subprocess.run([sys.executable, str(SWEEP), '--help'], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('the sweep worked and found changes; decide every group and warning, then record',
                      ' '.join(proc.stdout.split()))

    def test_final_lines_name_the_gate_the_audit_and_how_to_sweep_again(self) -> None:
        repo = self.make_repo('flat', regress=True)
        work = self.root / 'work'
        proc = self.sweep(repo, work)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        old_root = Path(json.loads((work / 'run/checkpoints.json.verified.json').read_text())['cmd_cwd'])
        out = proc.stdout
        self.assertIn('exit 1: the sweep worked and found changes; decide every group and warning, then record', out)
        self.assertIn(f'one brief per run/ group in {work / "briefs"}', out)
        self.assertIn(f'to sweep again after fixing code: commit the fix, remove the old worktree (git worktree remove '
                      f'{shlex.quote(str(old_root))}), and sweep into a new --work folder', out)
        self.assertIn(f'check the hand-back by itself: python3 {CHECKPOINTS / "audit.py"} --handback {work}', out)
        self.assertIn("the last line records the sweep with full-send's merge gate from tstack "
                      '(skills/full-send/scripts/gate)', out)
        self.assertIn('if the gate refuses, fix what it names and sweep again', out)

    def test_sweep_catches_off_by_one_boundary_mutant(self) -> None:
        src_tpl = (
            'def parse(rec):\n'
            '    return {{"left": rec["left"], "right": rec["right"]}}\n\n'
            'def bucket(p):\n'
            '    a, b = p["left"], p["right"]\n'
            '    lim = min(len(a), len(b))\n'
            '    idx = lim\n'
            '    for i in range(lim):\n'
            '        if a[i] != b[i]:\n'
            '            idx = i\n'
            '            break\n'
            '    if idx == lim:\n'
            '        b_str = "end"\n'
            '    elif idx {op} 15:\n'
            '        b_str = "0-15"\n'
            '    else:\n'
            '        b_str = "16+"\n'
            '    return {{"b": b_str}}\n\n'
            'def run(rec):\n'
            '    return bucket(parse(rec))\n'
        )
        samples = ''.join(
            json.dumps({'id': f's{i}', 'rec': {'left': f'ab{i}_x', 'right': f'ab{i}_y'}}) + '\n'
            for i in range(6)
        )
        contract = json.dumps({
            'entry': 'calc.run',
            'input': 'rec',
            'sweep_samples': 'samples.jsonl',
            'checkpoints': [
                {'name': 'parse', 'target': 'calc.parse', 'why': 'extract fields'},
                {'name': 'bucket', 'target': 'calc.bucket', 'why': 'classify boundary'},
            ],
        }, indent=2) + '\n'
        repo = self.make_repo(
            'flat',
            files={
                'src/calc/__init__.py': src_tpl.format(op='<='),
                'checkpoints.json': contract,
                'samples.jsonl': samples,
            },
            feature_files={
                'src/calc/__init__.py': src_tpl.format(op='<'),
            },
        )
        work = self.root / 'work'
        proc = self.sweep(repo, work)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        keys = [k for g in self.groups(work, 'run') for k in g['keys']]
        self.assertTrue(any(k.startswith('bucket | b | changed | ') for k in keys), keys)

    def test_old_side_missing_target_tells_caller_to_merge_to_base_first(self) -> None:
        # An entry module added only on the branch cannot be imported from the merge-base; the error names origin/main.
        repo = self.make_repo('flat')
        (repo / 'src/new_entry.py').write_text('import calc\n\ndef run(x):\n    return calc.run(x)\n', encoding='utf-8')
        contract = json.loads((repo / 'checkpoints.json').read_text(encoding='utf-8'))
        contract['entry'] = 'new_entry.run'
        (repo / 'checkpoints.json').write_text(json.dumps(contract, indent=2) + '\n', encoding='utf-8')
        self.git(repo, 'add', 'src/new_entry.py', 'checkpoints.json')
        self.git(repo, 'commit', '-qm', 'add branch-only entry')
        work = self.root / 'work'
        proc = self.sweep(repo, work)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn('the old side cannot import new_entry.run', proc.stderr)
        self.assertIn('. If new_entry.run is new on this branch, land it in a separate PR to main, '
                      'run `git fetch origin main`, and rebase first (the old side runs the merge-base with '
                      'origin/main)', proc.stderr)
        self.assertFalse(work.exists())

        # When the new side itself fails to import a missing target, the old-side merge-first hint is not added.
        self.git(repo, 'reset', '--hard', 'origin/main')
        calc_py = (repo / 'src/calc/__init__.py').read_text(encoding='utf-8')
        (repo / 'src/calc/__init__.py').write_text(calc_py.replace('def total(', 'def total_renamed('), encoding='utf-8')
        self.git(repo, 'commit', '-qam', 'rename stage on branch only')
        proc2 = self.sweep(repo, self.root / 'work2')
        self.assertEqual(proc2.returncode, 2, proc2.stdout + proc2.stderr)
        self.assertIn('the new side cannot import calc.total', proc2.stderr)
        self.assertNotIn('land it in a separate PR', proc2.stderr)

        # When an existing old-side module fails to import a missing dependency, surface the import error without the hint.
        calc_init = repo / 'src/calc/__init__.py'
        self.git(repo, 'checkout', '-q', 'main')
        calc_init.write_text('import nonexistent_dep_xyz\n' + calc_py, encoding='utf-8')
        self.git(repo, 'commit', '-qam', 'add missing dep on main')
        self.git(repo, 'push', '-q', 'origin', 'main')
        self.git(repo, 'checkout', '-q', 'feature')
        self.git(repo, 'reset', '--hard', 'origin/main')
        (repo / 'README').write_text('changed\n', encoding='utf-8')
        self.git(repo, 'commit', '-qam', 'touch readme')
        proc3 = self.sweep(repo, self.root / 'work3')
        self.assertEqual(proc3.returncode, 2, proc3.stdout + proc3.stderr)
        self.assertIn('import error: ModuleNotFoundError', proc3.stderr)
        self.assertNotIn('land it in a separate PR', proc3.stderr)


class GateRunnerTests(unittest.TestCase):
    """check.py's lanes and handback.py's `require` in the Rust starter's scripts, with fake tools and gates; the limits
    on downloads and installs; and scripts/sync_gates.py."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        self.bin = self.root / 'bin'
        self.env = {**ENV, 'PATH': f'{self.bin}{os.pathsep}{os.environ["PATH"]}', 'PYTHONDONTWRITEBYTECODE': '1'}

    def executable(self, name: str, text: str) -> Path:
        self.bin.mkdir(exist_ok=True)
        path = self.bin / name
        path.write_text(text)
        path.chmod(0o755)
        return path

    def git(self, *args: str, cwd: Path) -> None:
        subprocess.run(['git', *args], cwd=cwd, env=ENV, check=True, capture_output=True)

    def assert_gone(self, pid: int) -> None:
        deadline = time.monotonic() + 5
        while subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True).stdout.strip(' \nZ+s'):
            self.assertLess(time.monotonic(), deadline, f'process {pid} is still running')
            time.sleep(0.05)

    def test_journey_gates_run_together_and_none_is_skipped_silently(self) -> None:
        project, marks = self.root / 'project', self.root / 'marks'
        shutil.copytree(RUST_TEMPLATE / 'scripts', project / 'scripts', ignore=shutil.ignore_patterns('__pycache__'))
        marks.mkdir()
        (project / 'scripts/tools.py').write_text(
            'import os\n'
            'def rust_env(): return dict(os.environ)\n'
            'def tool_path(name):\n'
            '    if os.environ.get("MODE") == "bad": raise RuntimeError("no such tool")\n'
            '    return "true"\n')
        # arch and settings each wait for the other to start: run one after the other, neither would pass or finish.
        meet = ('import os, sys, time\nfrom pathlib import Path\n'
                'me, marks = Path(__file__).stem, Path(os.environ["MARKS"])\n'
                '(marks / me).touch()\ndeadline = time.monotonic() + 10\n'
                'while len(list(marks.iterdir())) < 2:\n'
                '    if time.monotonic() > deadline: sys.exit(me + " ran alone")\n'
                '    time.sleep(0.01)\n'
                'for n in range(200): print(me, n, flush=True)\n'
                'sys.exit(os.environ.get("MODE") == "bad")\n')
        for name in ('arch', 'settings'):
            (project / f'scripts/{name}.py').write_text(meet)
        (project / 'scripts/verify.py').write_text('')
        self.executable('cargo', '#!/bin/sh\n[ "$MODE" = hang ] || exit 0\n/bin/sleep 60 &\necho $! > "$MARKS/pid.new"\n'
                                 'mv "$MARKS/pid.new" "$MARKS/pid"\nwait\n')
        self.git('init', '-q', '-b', 'main', cwd=project)
        self.git('add', '-A', cwd=project)
        self.git('commit', '-qm', 'start', cwd=project)
        env = {**self.env, 'MARKS': str(marks)}

        def script(*args: str, mode: str = '') -> subprocess.CompletedProcess:
            for mark in marks.iterdir():
                mark.unlink()
            return subprocess.run([sys.executable, *args], cwd=project, env={**env, 'MODE': mode}, timeout=60,
                                  capture_output=True, text=True)

        bad = script('scripts/check.py', mode='bad')
        self.assertEqual(bad.returncode, 1, bad.stderr)
        for name in ('arch', 'settings'):  # printed whole, then its result
            self.assertRegex(bad.stdout, '\n'.join(f'{name} {n}' for n in range(200)) + rf'\nFAIL {name}  \(')
        self.assertRegex(bad.stdout, r'deny crashed before it had a result:\n(?s:.)*no such tool\n+FAIL deny')
        self.assertIn('Summary: compiler PASS, clippy PASS, deny FAIL, arch FAIL, settings FAIL, tests PASS, verify PASS, '
                      'release PASS\n', bad.stdout)
        failed = script('scripts/handback.py', 'require')
        self.assertEqual(failed.returncode, 1)
        self.assertIn('failed deny, arch, settings', failed.stderr)

        self.assertEqual(script('scripts/check.py', '--only', 'compiler', '--only', 'deny').returncode, 0)
        partial = script('scripts/handback.py', 'require')
        self.assertEqual(partial.returncode, 1)
        self.assertIn('skipped clippy, arch, settings, tests, verify, release', partial.stderr)

        for mark in marks.iterdir():
            mark.unlink()
        hung = subprocess.Popen([sys.executable, 'scripts/check.py', '--only', 'compiler', '--only', 'clippy'], cwd=project,
                                env={**env, 'MODE': 'hang'}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(hung.kill)
        deadline = time.monotonic() + 10
        while not (marks / 'pid').exists():
            self.assertLess(time.monotonic(), deadline, 'the compiler gate never started')
            time.sleep(0.02)
        hung.terminate()
        out, err = hung.communicate(timeout=50)  # the 60-second child holds the output open
        self.assertEqual((hung.returncode, out, err), (1, '', '\nStopped.\n'))
        self.assert_gone(int((marks / 'pid').read_text()))

        full = script('scripts/check.py')
        self.assertEqual(full.returncode, 0, full.stdout + full.stderr)
        self.assertEqual(script('scripts/handback.py', 'require').returncode, 0)
        (project / 'new.rs').write_text('')
        stale = script('scripts/handback.py', 'require')
        self.assertEqual((stale.returncode, stale.stderr), (1, (
            'handback.py require: no check.py run finished on exactly these files. Run python3 scripts/check.py. If it did '
            'run, it or a later step changed or created files: find them with git status, then commit them, ignore them or '
            'stop writing them.\n')))

    def test_a_stalled_download_and_a_stalled_install_end_at_the_limit(self) -> None:
        asked = []
        with socket.create_server(('127.0.0.1', 0)) as server:
            def answer() -> None:  # sends half the file, then nothing
                while True:
                    try:
                        asked.append(server.accept()[0])
                    except OSError:
                        return
                    asked[-1].sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\nabc')
            threading.Thread(target=answer, daemon=True).start()
            code = ('import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); from limits import download\n'
                    'download(sys.argv[2], Path(sys.argv[3]), timeout=0.3, tries=2, pause=0)')
            stalled = subprocess.run([sys.executable, '-c', code, str(RUST_TEMPLATE / 'scripts'),
                                      f'http://127.0.0.1:{server.getsockname()[1]}/tool', str(self.root / 'tool')],
                                     env={**self.env, 'no_proxy': '*'}, capture_output=True, text=True, timeout=30)
        for connection in asked:
            connection.close()
        self.assertEqual(stalled.returncode, 1)
        self.assertIn('failed 2 times (timed out). Check the network', stalled.stderr)
        self.assertEqual(len(asked), 2)
        self.assertFalse((self.root / 'tool').exists())

        for template, tool, command, install in (
                (RUST_TEMPLATE, 'rustup', 'rustup toolchain install', 'tools.rust_env()'),
                (TS_TEMPLATE, 'pnpm', 'pnpm install --prefer-offline', 'tools.install(dict(os.environ))')):
            with self.subTest(tool=tool):
                project, pid = self.root / tool, self.root / f'{tool}.pid'
                shutil.copytree(template / 'scripts', project / 'scripts', ignore=shutil.ignore_patterns('__pycache__'))
                (project / 'rust-toolchain.toml').write_text('[toolchain]\nchannel = "1.0.0"\n')
                self.executable(tool, f'#!/bin/sh\n/bin/sleep 60 &\necho $! > {shlex.quote(str(pid))}\nwait\n')
                code = ('import os, sys; sys.path.insert(0, sys.argv[1]); import tools\n'
                        f'tools.INSTALL_LIMIT = 4\n{install}')
                stalled = subprocess.run([sys.executable, '-c', code, str(project / 'scripts')], capture_output=True,
                                         env={**self.env, 'BSTACK_TOOLS_DIR': str(project / 'tools'),
                                              'BSTACK_CACHE_DIR': str(self.root)}, text=True, timeout=30)
                self.assertEqual(stalled.returncode, 1)
                self.assertIn(f'{command} didn\'t finish in {4 / 60:g} minutes, so it was stopped. Check the network, then '
                              'run again.\n', stalled.stderr)
                self.assert_gone(int(pid.read_text()))

    def test_sync_gates_updates_an_untouched_runner_and_leaves_an_edited_one(self) -> None:
        repo, scripts = self.root / 'b-stack', Path('starters/rust/template/scripts')
        (repo / 'scripts').mkdir(parents=True)
        shutil.copy2(ROOT / 'scripts/sync_gates.py', repo / 'scripts')
        shutil.copytree(ROOT / scripts, repo / scripts, ignore=shutil.ignore_patterns('__pycache__'))
        current = {p.name: p.read_text() for p in (repo / scripts).iterdir()}
        for name in ('limits.py', 'lanes.py'):  # as before these existed
            (repo / scripts / name).unlink()
        (repo / scripts / 'check.py').write_text('# the first version\n')
        self.git('init', '-q', '-b', 'main', cwd=repo)
        self.git('add', '-A', cwd=repo)
        self.git('commit', '-qm', 'first', cwd=repo)
        untouched, edited = self.root / 'untouched', self.root / 'edited'
        for project in (untouched, edited):
            shutil.copytree(repo / scripts, project / 'scripts')
        (edited / 'scripts/tools.py').write_text(current['tools.py'] + '# ours\n')
        for name, text in current.items():
            (repo / scripts / name).write_text(text)
        self.git('add', '-A', cwd=repo)
        self.git('commit', '-qm', 'second', cwd=repo)

        def sync(project: Path, *args: str) -> subprocess.CompletedProcess:
            return subprocess.run([sys.executable, 'scripts/sync_gates.py', 'rust', str(project), *args], cwd=repo,
                                  env=self.env, capture_output=True, text=True, timeout=60)

        def files(project: Path) -> dict[str, str]:
            return {p.name: p.read_text() for p in (project / 'scripts').iterdir()}

        before = files(untouched), files(edited)
        dry = sync(untouched)
        self.assertEqual((dry.returncode, dry.stdout.splitlines()[-1]), (0, '3 to write. Run again with --write.'))
        refused = sync(edited, '--write')
        self.assertEqual(refused.returncode, 1)
        self.assertIn('scripts/tools.py: edited by the project: left alone', refused.stdout)
        self.assertEqual((files(untouched), files(edited)), before)
        self.assertEqual(sync(untouched, '--write').returncode, 0)
        self.assertEqual(files(untouched), current)


class SuiteToolsTests(unittest.TestCase):
    """What runs these suites: parallel_tests.py, test_rules.py's shards and affected.py. A test that silently stops
    running looks like a pass."""

    FIXTURE = '''
        import os, sys, unittest
        sys.path.insert(0, {scripts!r})
        import parallel_tests

        class Whole(unittest.TestCase):
            @classmethod
            def setUpClass(cls): note('setUpClass')
            def test_a(self): note(self.id())
            def test_b(self): note(self.id())

        class Split(unittest.TestCase):
            def test_c(self): note(self.id())
            def test_d(self): note(self.id())
            def test_dies(self):
                if os.environ.get('DIE'):
                    os._exit(0)
                note(self.id())

        def note(text):
            with open(os.environ['NOTES'], 'a') as notes:
                notes.write(text.removeprefix('__main__.') + '\\n')
            with open(os.environ['NOTES'] + '.workers', 'a') as workers:
                workers.write(f"{{os.getpid()}} {{os.environ['BSTACK_TEST_WORKER']}}\\n")

        if __name__ == '__main__':
            parallel_tests.main()
    '''

    def test_shards_and_processes_run_every_test_once_and_a_dropped_test_fails(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            script, notes = Path(folder, 'fixture.py'), Path(folder, 'notes')
            script.write_text(textwrap.dedent(self.FIXTURE).format(scripts=str(ROOT / 'scripts')))

            def run(*args: str, **env: str) -> tuple[int, str, list[str]]:
                notes.write_text('')
                proc = subprocess.run([sys.executable, str(script), *args], env={**os.environ, 'NOTES': str(notes), **env},
                                      capture_output=True, text=True)
                return proc.returncode, proc.stdout + proc.stderr, notes.read_text().split()

            everything = ['Split.test_c', 'Split.test_d', 'Split.test_dies', 'Whole.test_a', 'Whole.test_b', 'setUpClass']
            code, output, ran = run('--jobs', '3')
            self.assertEqual((code, sorted(ran)), (0, everything), output)
            workers = {tuple(line.split()) for line in Path(f'{notes}.workers').read_text().splitlines()}
            self.assertEqual(len({number for _, number in workers}), len({pid for pid, _ in workers}), workers)
            shards = [run('--jobs', '2', '--shard', f'{i}/2') for i in range(2)]
            self.assertEqual([code for code, _, _ in shards], [0, 0], shards)
            self.assertTrue(all(ran for _, _, ran in shards), shards)
            self.assertEqual(sorted(t for _, _, ran in shards for t in ran), everything)
            self.assertEqual(run('Split.test_c')[2], ['Split.test_c'])
            # A process that ends early, even with exit code 0, takes its test with it; the others still run.
            code, output, ran = run('--jobs', '1', DIE='1')
            self.assertEqual(code, 1, output)
            self.assertRegex(output, r'Never ran:\n  __main__\.Split\.test_dies\n')
            self.assertEqual(sorted(ran), [t for t in everything if t != 'Split.test_dies'])

    def test_affected_names_real_checks_and_an_unknown_path_runs_everything(self) -> None:
        import affected
        named = {check for _, checks in affected.ROWS for check in checks}
        classes = {type(t).__name__ for t in parallel_tests.flat(unittest.TestLoader().loadTestsFromModule(
            sys.modules[__name__]))}
        self.assertEqual(named - {affected.ALL_CLASSES, *affected.ALL_RULES}, classes)  # every class, and nothing else
        self.assertEqual([path for path, _ in affected.ROWS if not (ROOT / path).exists()], [])
        everything = [['scripts/check_repo.py'], ['scripts/test_starter_scripts.py'],
                      *(['scripts/test_rules.py', '--platform', name] for name in affected.PLATFORMS)]
        self.assertEqual(affected.commands(affected.choose(['README.md', 'new-folder/file'])), everything)
        self.assertEqual(affected.derived(['starters/rust/template/Cargo.toml', 'scripts/derived/ios/x']), ['ios', 'rust'])
        self.assertEqual(affected.commands(affected.choose(['rules/no-io-in-logic/rust/fail-x/case.toml', 'README.md'])),
                         [['scripts/check_repo.py'], ['scripts/test_rules.py', '--platform', 'rust', '--rule', 'no-io-in-logic']])

    def test_rule_case_shards_are_a_partition_of_the_cases(self) -> None:
        def cases(*args: str) -> list[str]:
            proc = subprocess.run([sys.executable, str(ROOT / 'scripts/test_rules.py'), '--list', *args],
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            untouched, *found = proc.stdout.splitlines()
            self.assertEqual(untouched, 'RUN      (untouched project passes every gate)')  # every shard proves the project passes before its cases count
            return found

        for name, total in (('android', 3), ('typescript', 2)):
            with self.subTest(name):
                shards = [cases('--platform', name, '--shard', f'{i}/{total}') for i in range(total)]
                self.assertTrue(all(shards))
                self.assertEqual(sorted(c for shard in shards for c in shard), sorted(cases('--platform', name)))


if __name__ == '__main__':
    parallel_tests.main(alone=('SimulatorLockTests', 'HandUseTests', 'TypeScriptToolsTests',
                               'TestCheckpointGenerator.test_s8_shrink_persistent_worker_drains_large_stderr'),
                        split=('TestCheckpointGenerator',))  # its setUpClass only sets paths
