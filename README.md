# b-stack

Clone this, and an agent can set up a new app where quality is **enforced, not requested**: architecture encoded in the compiler, checks that block workarounds, and rules that are tested to prove they fire.

It started from Lauren Tan's talk [*All Code Is Slop (Except Mine)*](https://www.youtube.com/watch?v=O_zcc6Xl12g) and is built around an **enforcement pyramid**: make the wrong thing impossible to write; failing that, block it from merging; failing that, catch it in verification. Prose comes last.

**Status: early.** Four starters. The iOS one uses TCA for state flow and enforces 18 tested rules through the compiler, unit tests, [Tuist](https://tuist.dev), [SwiftLint](https://github.com/realm/SwiftLint), [Harmonize](https://github.com/perrystreetsoftware/Harmonize), and verification: XCUITest journeys from a feature map, run against a test-mode build of the app, with screenshot evidence; it doesn't have CI or a new-feature command yet. The Rust one enforces 14 tested rules through the compiler, [Clippy](https://doc.rust-lang.org/clippy/), [cargo-deny](https://github.com/EmbarkStudios/cargo-deny), an architecture checker built on [syn](https://github.com/dtolnay/syn), and journeys that run the built binary; it has a new-feature command, packaging and a CI workflow. The TypeScript one is an Electron app laid out like [T3 Code](https://github.com/pingdotgg/t3code) (pnpm, Effect, React, vite-plus) and enforces 17 tested rules through TypeScript 7 with the Effect language service, type-aware [oxlint](https://oxc.rs) with rules of our own, a dependency and architecture check, and journeys that drive the built app through Playwright; it has a new-feature command, packaging and a CI workflow. The Android one is a Kotlin Android app (Jetpack Compose over Kotlin Multiplatform common feature logic) and enforces 24 tested rules through the compiler, [detekt](https://detekt.dev) with rules of our own, Android Lint, [Konsist](https://github.com/LemonAppDev/konsist), dependency, architecture and settings checks, and UiAutomator journeys on an emulator against both debug and R8 release builds; it has new-feature and new-client commands, release packaging and a CI workflow. b-stack's own CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs the repo checks and the Rust, TypeScript and Android rule suites; the iOS suite needs Xcode 27.2, so it runs on a Mac by hand.

## The loops

![Three nested loops: the build loop runs on every edit, the full-send driver takes a request to a merged PR, and the correction loop turns an escaped mistake into a tested rule](.github/loops.svg)

The same loops as rings, read clockwise:

![The three loops as concentric rings: build loop inside, full-send driver in the middle, correction loop outside](.github/loops-circles.svg)

The inner loop runs on every edit, through each starter's `check.py` gates. The middle loop is the full-send driver (`fullsend start` in [tstack](https://github.com/BrettHamlin/tstack)). Code runs each stage from request to merged PR, journals every stop so it can be resumed, and fills the roles in its `lock.json` with models. Steps that must pass are outlined in red in the first drawing and filled green in the second; in the full-send loop each leaves a receipt the merge gate checks. The outer loop is a separate workflow, run by hand for now: it turns a repeated mistake into a rule with test cases on each platform the rule claims. Colors show which repo owns a step.

## Using it

Ask your agent (Claude Code, Codex, …) from this repo:

> Start a new iOS app called *X* using the new-project skill.

or a Rust one ("Start a new Rust project called *X* …"), or a TypeScript desktop app ("Start a new Electron app called *X* …").

| Folder | What it is |
|---|---|
| [skills/](skills/) | Procedures for agents: new project, correction loop |
| [rules/](rules/) | Rules as data, each with fail/pass test cases per platform, run through that starter's gates |
| [starters/ios/](starters/ios/) | The iOS template a new project is created from |
| [starters/rust/](starters/rust/) | The Rust template |
| [starters/typescript/](starters/typescript/) | The TypeScript (Electron) template |
| [scripts/](scripts/) | `affected.py`, `test_rules.py`, `check_repo.py`, `verify_artifacts.py` |
| [DECISIONS.md](DECISIONS.md) | Why things are the way they are (for humans) |
| [research/](research/lauren-tan-video/) | The source talk: transcript and slide analysis |

## Checks

```sh
python3 scripts/affected.py     # only what your changed files can affect; the full suites run in CI (not iOS's rule cases)
python3 scripts/test_rules.py   # every rule case through its starter's gates (iOS 20 to 30 min, Rust ~1 min, TypeScript ~2 min; first run downloads tools)
python3 scripts/check_repo.py   # rule/case/skill format, catalog, links
```

Requires Python 3.11+. iOS: macOS with Xcode (tested with 27.2 / Swift 6.4.2) and an iOS Simulator runtime. Rust: `rustup` (tested on macOS, Apple silicon). TypeScript: macOS on Apple silicon, with a display for the journeys. Tuist, SwiftLint, cargo-deny, the Rust toolchain, Node.js, pnpm and Electron are downloaded, pinned and verified; nothing is installed globally. To keep build output and tools off your main drive, set `cache_dir = "/path"` in `~/.config/b-stack/config.toml`. The research video and images aren't in Git: `verify_artifacts.py` looks in `artifacts/`, or in `media_dir = "/path"` from the same file.
