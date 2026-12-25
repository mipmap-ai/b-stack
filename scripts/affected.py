"""Runs only the checks the changed files can affect: what to run while working. CI runs the full suites, except the iOS
rule cases, which need a Mac with Xcode 27.2.

Changed means committed since the merge base with --base, staged, unstaged or untracked. ROWS says which checks read which
paths; a file gets the checks of every row it matches, and a file no row matches means everything runs. check_repo.py
always runs. derived_project.py isn't run here: the platforms that need it are named at the end.

Usage: python3 scripts/affected.py [--base origin/main] [--list]
"""
from pathlib import Path
import argparse
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from platforms import PLATFORMS  # noqa: E402

ALL_CLASSES = 'every class'
ALL_RULES = tuple(f'rules:{name}' for name in PLATFORMS)
CHECKPOINTS = ('CheckpointsTests', 'TestCheckpointGenerator', 'SweepTests', 'FingerprintTests')
STARTERS = ('AgentsTemplateTests', 'GateGuidanceTests')  # read files of all four starters
# Path (a file, or a folder ending in /), then what reads it: classes of test_starter_scripts.py, and rules:<platform> for
# that platform's rule cases. No checks: only check_repo.py reads it, or nothing does.
ROWS: list[tuple[str, tuple[str, ...]]] = [
    ('starters/ios/template/', ('rules:ios', 'HandbackTests', 'SimulatorLockTests', 'HandUseTests', 'CheckoutBundleIdTests',
                                *STARTERS)),
    ('starters/rust/template/', ('rules:rust', 'GateRunnerTests', 'RustToolsTests', 'RustNewFeatureTests', 'WorktreeLayoutTests',
                                 *STARTERS)),
    ('starters/typescript/template/', ('rules:typescript', 'GateRunnerTests', 'TypeScriptToolsTests', 'NewFeatureTests',
                                       'WorktreeLayoutTests', *STARTERS)),
    ('starters/android/template/', ('rules:android', 'AndroidDepsTests', 'AndroidNewFeatureTests', 'AndroidFeatureInModuleTests',
                                    'AndroidNewClientTests', 'AndroidFeatureMapTests', 'AndroidWorkflowTests',
                                    'WorktreeLayoutTests', 'HistoryTests', *STARTERS)),
    # test_rules.py itself imports these three, whatever the platform; the skills' tests find the cache folder with paths.py.
    ('starters/ios/template/scripts/paths.py', (*ALL_RULES, *CHECKPOINTS)),
    ('starters/ios/template/scripts/simulator.py', ALL_RULES),
    ('starters/ios/template/scripts/verify.py', ALL_RULES),
    # The checkpoints skill's tests run the Node.js and the JDK these two starters pin.
    ('starters/typescript/template/scripts/', CHECKPOINTS),
    ('starters/typescript/template/tools.toml', CHECKPOINTS),
    ('starters/android/template/scripts/', CHECKPOINTS),
    ('starters/android/template/tools.toml', CHECKPOINTS),
    ('starters/ios/README.md', ()),
    ('starters/rust/README.md', ()),
    ('starters/typescript/README.md', ()),
    ('starters/android/README.md', ()),
    ('skills/checkpoints/', CHECKPOINTS),
    ('skills/fingerprint/', CHECKPOINTS),
    ('skills/answer-key/', ('AnswerKeyTests',)),
    ('skills/test-integrity/', ('TestIntegrityScanTests',)),
    ('skills/art-eval/', ()),
    ('skills/benchmark-author/', ()),
    ('skills/correction-loop/', ()),
    ('skills/new-project/', ()),
    ('skills/README.md', ()),
    ('rules/case-feature/ios/', ('rules:ios',)),
    ('rules/example-only.toml', ()),
    ('rules/README.md', ()),
    ('scripts/test_starter_scripts.py', (ALL_CLASSES,)),
    ('scripts/parallel_tests.py', (ALL_CLASSES, *ALL_RULES)),
    ('scripts/test_rules.py', ('SuiteToolsTests', *ALL_RULES)),
    ('scripts/platforms.py', ('SuiteToolsTests', *ALL_RULES)),
    ('scripts/affected.py', ('SuiteToolsTests',)),
    ('scripts/check_repo.py', ()),
    ('scripts/sync_gates.py', ('GateRunnerTests',)),
    ('scripts/derived_project.py', ()),
    ('scripts/derived/', ()),
    ('scripts/media.py', ()),
    ('scripts/verify_artifacts.py', ()),
    ('.github/workflows/ci.yml', ('AndroidWorkflowTests',)),
    ('.github/loops.svg', ()),
    ('.github/loops-circles.svg', ()),
    ('.gitignore', ()),
    ('research/', ()),
    ('AGENTS.md', ()),
    ('ARTIFACTS.json', ()),
    ('DECISIONS.md', ()),
    ('README.md', ()),
]
# One rule's files: rule.toml is check_repo.py's; a case is only run with its own rule.
RULE_FILE = re.compile(rf'rules/(?!case-feature/)([^/]+)/(?:rule\.toml$|({"|".join(PLATFORMS)})/)')


def checks_for(path: str) -> set[str] | None:
    """The checks a changed file can affect, or None when no row covers it."""
    rows = [checks for prefix, checks in ROWS if path == prefix or prefix.endswith('/') and path.startswith(prefix)]
    if rule := RULE_FILE.match(path):
        rows.append((f'rules:{rule[2]}:{rule[1]}',) if rule[2] else ())
    return {c for checks in rows for c in checks} if rows else None


def choose(paths: list[str]) -> dict[str, list[str]]:
    """Each check to run, with the changed files that call for it."""
    chosen: dict[str, list[str]] = {}
    for path in paths:
        checks = checks_for(path)
        for check in (ALL_CLASSES, *ALL_RULES) if checks is None else sorted(checks):
            chosen.setdefault(check, []).append(path if checks is not None else f'{path} (no row in ROWS covers it, so everything runs; add one in scripts/affected.py)')
    # A whole suite covers its parts.
    return {check: why for check, why in chosen.items() if check == ALL_CLASSES
            or (check.rpartition(':')[0] not in chosen if check.startswith('rules:') else ALL_CLASSES not in chosen)}


def commands(chosen: dict[str, list[str]]) -> list[list[str]]:
    found = [['scripts/check_repo.py']]
    if ALL_CLASSES in chosen:
        found.append(['scripts/test_starter_scripts.py'])
    elif classes := sorted(c for c in chosen if not c.startswith('rules:')):
        found.append(['scripts/test_starter_scripts.py', *classes])
    for platform in PLATFORMS:
        rules = sorted(c.split(':')[2] for c in chosen if c.startswith(f'rules:{platform}:'))
        if rules or f'rules:{platform}' in chosen:
            found.append(['scripts/test_rules.py', '--platform', platform, *(a for r in rules for a in ('--rule', r))])
    return found


def derived(paths: list[str]) -> list[str]:
    """The platforms whose derived project (derived_project.py) the changed files can affect."""
    everywhere = {'scripts/derived_project.py', 'skills/new-project/SKILL.md'} & set(paths)
    return [name for name in PLATFORMS if everywhere or any(
        path.startswith(f'scripts/derived/{name}/') or any(c.startswith(f'rules:{name}') for c in checks_for(path) or ())
        for path in paths)]


def git(*args: str) -> str:
    return subprocess.run(['git', *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout


def changed(base: str) -> list[str]:
    since = git('merge-base', base, 'HEAD').strip()
    names = ''.join(git(*args, '-z') for args in (  # no renames: a moved file counts at both its paths
        ('diff', '--name-only', '--no-renames', since), ('diff', '--name-only', '--no-renames', '--cached', since),
        ('ls-files', '--others', '--exclude-standard')))
    return sorted(set(filter(None, names.split('\0'))))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--base', default='origin/main', help='compare with the merge base of this and HEAD (default: %(default)s)')
    parser.add_argument('--list', action='store_true', help='print what would run and why, and stop')
    args = parser.parse_args()
    try:
        paths = changed(args.base)
    except subprocess.CalledProcessError as error:
        sys.exit(f'Can\'t tell what changed since {args.base}: {error.stderr.strip()}')
    chosen = choose(paths)
    print(f'{len(paths)} changed files since the merge base with {args.base}')
    for check, why in chosen.items():
        print(f'  {check}: {", ".join(why[:3])}' + (f' and {len(why) - 3} more' if len(why) > 3 else ''))
    runs = commands(chosen)
    print('Runs:' if not args.list else 'Would run:', *(f'python3 {" ".join(c)}' for c in runs), sep='\n  ', flush=True)
    also = ''.join(f'\nAlso needed before handing back: python3 scripts/derived_project.py {name}' for name in derived(paths))
    if args.list:
        print(also.strip())
        return
    failed = []
    for command in runs:
        print(f'\n== {" ".join(command)}', flush=True)
        if subprocess.run([sys.executable, *command], cwd=ROOT).returncode != 0:
            failed.append(' '.join(command))
    print('\n' + ('\n'.join(f'FAIL {c}' for c in failed) if failed else 'PASS') +
          '\nOnly the checks listed above ran. CI runs the full suites on the pull request, except the iOS rule cases, which '
          'only run on a Mac with Xcode 27.2.' + also)
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
