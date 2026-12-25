# b-stack: agent instructions

This repo is a toolkit agents use to create new apps with enforcement built in. Its main contents are rules with tests, starter templates, and skills. Prose is kept minimal.

## Layout

- `skills/`: procedures (`SKILL.md`), plus principles for judgment calls in `skills/README.md`
- `rules/<id>/`: `rule.toml` + `<platform>/<case>/` test cases (`ios/`, `rust/`, `typescript/`, `android/`). Format in `rules/README.md`.
- `starters/ios/`, `starters/rust/`, `starters/typescript/`, `starters/android/`: the templates a new project is copied from. Each `README.md` lists what's built.
- `scripts/`: `test_rules.py` (runs every case through its platform's starter `scripts/check.py`), `check_repo.py`, `test_starter_scripts.py` (the starters' helpers outside the gates, and the skills' tools), `parallel_tests.py` (runs its tests in several processes and shards, and fails if one didn't run), `affected.py` (picks the checks a change can affect; a new test class, a file a suite starts to read or a new top-level path needs a row in its table), `platforms.py` (what differs per platform), `derived_project.py` (makes a project from a starter the way the new-project skill does, from a linked worktree, and runs its gates and the rule cases on it; what it writes for the example's place is in `scripts/derived/<platform>/`), `verify_artifacts.py`
- `DECISIONS.md`: the human owner's summary. Update it when a decision is made or a finding changes.
- `research/lauren-tan-video/`: source material. Keep the raw transcript unchanged.

## Before handing back

```sh
python3 scripts/affected.py
```

While working and before handing back: it runs the checks your changed files can affect and prints which and why (`--list` only prints; a path its table doesn't cover runs everything). Zero FAIL. The full suites (`check_repo.py`, `test_starter_scripts.py`, `test_rules.py`) run in CI on every pull request, except the iOS rule cases, and must be green before merge; don't run a whole suite yourself unless affected.py picks it. Also run the `python3 scripts/derived_project.py <platform>` commands affected.py names at the end (iOS on a Mac with the simulator, as below); CI runs it for Rust, TypeScript and Android (`derived-*` jobs, not required). The iOS cases need Xcode 27.2 and an iOS simulator. affected.py starts them on any machine; where those are missing that one command fails, so run it on a Mac that has them and put its result in the pull request. Every other command must pass. `test_rules.py` runs the iOS cases, then the Rust ones, the TypeScript ones and the Android ones; `--platform ios`, `--platform rust`, `--platform typescript` or `--platform android` runs one. iOS: the first run downloads pinned tools and builds TCA and the Harmonize rules (a few minutes more); later runs take 20 to 30 minutes on a laptop, mostly simulator runs for the verify cases. Needs an iOS Simulator runtime. Rust: about a minute; needs `rustup`, which installs the pinned toolchain into the cache folder. TypeScript: about two minutes; downloads Node.js, pnpm and Electron into the cache folder, and its verify cases open the app's window. Android: needs an Apple silicon Mac or x64 Linux with KVM; the first run downloads the JDK, Gradle, the Android SDK and an emulator image into the cache folder (about 5 GB), and its verify cases boot a headless emulator. CI runs them on Linux, in shards. Each checkout has its own work folder; a second run in the same checkout is refused until the first finishes. Anything on this Mac that needs a simulator another run is using (this suite, or `check.py`'s tests and verify gates in any checkout) waits for it and prints who holds it. Run it as shown: how many cases or simulators run at once (`rule_jobs`, `verify_workers` in `~/.config/b-stack/config.toml`) is the owner's per-machine setting, not something to change for a run.

## Rules for changing this repo

- **Every rule claim is tested.** A new rule needs a fail case naming the gate that rejects it and the exact `diagnostic`, for each platform it claims. The enforcement itself goes in that platform's starter: `starters/ios/template/` (compiler setting, Harmonize rule, SwiftLint rule), `starters/rust/template/` (workspace lints, `clippy.toml`, `deny.toml`, `arch/`) `starters/typescript/template/` (`tsconfig.base.json`, `arch/tsconfig/`, `vite.config.ts`, `arch/lint/`, `scripts/arch.py`, `scripts/deps.py`) or `starters/android/template/` (`build-logic/`, `arch/shape.json`, `arch/detekt.yml`, `arch/detekt-rules/`, `arch/konsist/`, `scripts/arch.py`, `scripts/deps.py`). Never edit a case just to make it pass. If the toolchain disagrees with the rule, the rule or `DECISIONS.md` is what changes.
- **Record the toolchain version** for any compiler finding.
- **Tests have a budget, fixed before any code.** A new feature gets a test budget from its rule count, set before any code: under full-send, the numbered rules in the spec the answer key was written from; otherwise the rules you derive from the request and write in the PR first (fewer than one counts as one). 1 to 3 rules: one journey (an end-to-end run, for a script) and one test; 4 to 7: one journey and two tests; 8 or more: one journey and four tests, never more. A test is one test function. Pick the tests that matter most; a reviewer can't ask for more. A real bug fix adds exactly one regression test outside the budget, which fails on the code before the fix and passes after; show both runs in the PR. Exempt from the budget: rule cases and the starters' own example tests. Decision: `DECISIONS.md` (2026-12-05).
- **Starters only list what exists.** Don't describe planned pieces as built.
- **No new prose docs** beyond skills, `rules/README.md`, starter READMEs and `DECISIONS.md`.
- **A PR that changes guidance or gate messages gets one fresh-reader review**: an agent that hasn't seen the change reads the changed guidance (`AGENTS.template.md`, a skill, a starter README) and gate messages as a builder would, and reports anything unclear or contradictory. Put its result in the PR.
- When citing the talk, check `research/lauren-tan-video/ANALYSIS.md`; don't attribute our ideas to her.

## Large files

Build output, package checkouts and downloaded tools go to the cache folder set by `$BSTACK_CACHE_DIR` or `cache_dir` in `~/.config/b-stack/config.toml` (logic in `starters/ios/template/scripts/paths.py`). On the owner's machine that's an external drive. If the folder is unavailable, scripts stop; never work around that by building on the internal drive. Say the drive isn't mounted.

## Research media

Video and images live in the folder set by `$BSTACK_MEDIA_DIR` or `media_dir` in `~/.config/b-stack/config.toml` (logic in `scripts/media.py`); `artifacts/` links there, or is the folder when nothing is set. Never copy them into Git. `scripts/verify_artifacts.py` checks them. `research/lauren-tan-video/build_report.py` rewrites files in that folder; inspect before running.

## Scope

Don't deploy, publish, install global tools, or start automated workflows without asking. Tools come from each starter's `tools.toml` (pinned, checksum-verified, local).
