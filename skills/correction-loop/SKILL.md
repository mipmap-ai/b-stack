---
name: correction-loop
description: Turn a correction or repeated review comment into a tested, enforced rule instead of a one-off fix. Use when the user corrects you, or the same issue is flagged twice.
---

# Correction loop

A correction in chat fixes one instance. A rule fixes every future instance.

## 1. Fix the instance, then name the class

Fix what was asked. Then describe the *kind* of mistake ("feature code uses raw timers to paper over ordering"), not the single instance. If it's a one-off preference rather than a recurring failure, stop here.

## 2. Check the catalog

Search `rules/*/rule.toml` in b-stack. If a rule already covers it, the project isn't enforcing it: apply that rule and go to step 6.

## 3. Push it as high as it goes

Stop at the first that works:
1. **Impossible to write:** change types, module boundaries or the API (layer 1, enforced by the compiler)
2. **Blocked by a check:** a Harmonize rule in `Rules/` for architecture, or a SwiftLint rule for syntax (layer 2)
3. **Caught by verification:** a journey, property or model test (layer 3); as a bug fix it's the one regression test outside the feature's budget (in an app, recorded under `[[regressions]]` in the feature map), and it must fail on the code with the mistake and pass once it's fixed
4. **Prose:** only if nothing above works; record why

## 4. Make sure a correct path exists

A ban without a replacement produces worse workarounds. If no supported way exists, propose one to the user before banning anything.

## 5. Write the rule with tests

Add `rules/<rule-id>/` following `rules/README.md`:
- `rule.toml`: problem, message (names the fix), escape hatches
- at least one **fail** case: code that must be rejected, with the gate that rejects it and the expected `diagnostic`
- a **pass** case: the correct alternative, which must pass every gate

Add the enforcement itself to each platform's starter the rule claims: `starters/ios/template/` (Harmonize rule, SwiftLint config, compiler setting), `starters/rust/template/` (workspace lints, `clippy.toml`, `deny.toml`, `arch/`), `starters/typescript/template/` (`arch/tsconfig/`, `vite.config.ts`, `arch/lint/`, `scripts/arch.py`) or `starters/android/template/` (`build-logic/`, `arch/shape.json`, `arch/detekt.yml`, `arch/detekt-rules/`, `arch/konsist/`, `scripts/arch.py`, `scripts/deps.py`). Cases go in `rules/<rule-id>/<platform>/`.

## 6. Prove it fires

```sh
python3 scripts/test_rules.py --rule <rule-id>
```

Then run `python3 scripts/check_repo.py`. A rule that has never fired is unproven.

## 7. Existing violations

New violations fail immediately. Record existing ones in a baseline that may only shrink, then migrate them so agents stop copying them.

## 8. Report clusters

If several rules accumulate around one area, tell the user: the architecture there probably doesn't fit, and fixing the abstraction beats adding more rules.

## Called from another skill

`full-send` calls this after its PR merges, and `full-stop` before its handoff, for each rule candidate: a kind of mistake that review found three or more times, in this run or across runs, a `test-integrity` REVERT with a named cause, or a correction from the user. Nobody is watching, so route each candidate first, then act:

- **Stop and list it** in the report, with the reason, when it is a one-off preference (step 1), when no supported correct path exists (step 4 would need the user), or when step 6 can't run on this machine (a platform's toolchain, simulator, emulator or the cache drive is missing). Open no PR for it.
- **b-stack already has the rule** (step 2) and the project doesn't enforce it: open one PR in the project that applies it. No b-stack PR.
- **Otherwise:** write the rule in b-stack, the repo this skill file lives in, from a fresh worktree on `origin/main` and its own branch. Steps 3 to 7 apply as written, and step 6 must pass before you open the PR with `file-pr`. If the project could enforce the new rule now, open that as a separate project PR too.

**Merge none of these PRs.** A rule changes every future project, so the owner approves it. Never add any of this to the PR the run was for.
