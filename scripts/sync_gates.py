"""Bring a project's gate runner (check.py and the scripts it runs on) up to this repo's current version.

A file the project never edited is byte-identical to some version of it in this repo's history, so it is safe to
replace. Any other file is the project's own: it is reported and left alone. The files call each other, so they move
together: one edited file stops the whole update. The CI workflow is only reported, since projects add their own steps.

Usage: python3 scripts/sync_gates.py <platform> <project folder> [--write]     without --write, only says what it would do
"""
from pathlib import Path
import argparse
import ast
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ['check.py', 'tools.py', 'handback.py', 'paths.py', 'limits.py']
FILES = {'ios': RUNNER, 'rust': [*RUNNER, 'lanes.py'], 'android': [*RUNNER, 'lanes.py'],
         'typescript': [*RUNNER, 'lanes.py', 'reap.py', 'deps.py']}
WORKFLOW = '.github/workflows/check.yml'


def git(*args: str) -> str:
    return subprocess.run(['git', *args], cwd=ROOT, capture_output=True, text=True, check=True, timeout=60).stdout.strip()


def state(platform: str, project: Path, path: str) -> str:
    """How the project's copy of a template file relates to ours: current, missing, old (safe to replace) or changed."""
    ours, theirs = ROOT / f'starters/{platform}/template' / path, project / path
    if not theirs.is_file():
        return 'missing'
    if theirs.read_bytes() == ours.read_bytes():
        return 'current'
    # --raw lines: ":<mode> <mode> <old blob> <new blob> <status>\t<path>"
    log = git('log', '--full-history', '-m', '--format=', '--raw', '--no-abbrev', '--', str(ours.relative_to(ROOT)))
    versions = {blob for line in log.splitlines() if line.startswith(':') for blob in line.split()[2:4]}
    return 'old' if git('hash-object', '--no-filters', str(theirs.resolve())) in versions else 'changed'


def broken_imports(scripts: dict[str, str]) -> list[str]:
    """`from <script> import <name>` lines between a project's scripts whose name isn't there."""
    trees = {name: ast.parse(text) for name, text in scripts.items()}
    names = {name: {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
             | {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
             | {a.asname or a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
             for name, tree in trees.items()}
    return [f'{name} needs {alias.name} from {node.module}.py, which doesn\'t have it' for name, tree in trees.items()
            for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and f'{node.module}.py' in names
            for alias in node.names if alias.name not in names[f'{node.module}.py']]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('platform', choices=FILES)
    parser.add_argument('project', type=Path)
    parser.add_argument('--write', action='store_true')
    args = parser.parse_args()
    project, template = args.project.resolve(), ROOT / f'starters/{args.platform}/template'
    if not (project / 'scripts/check.py').is_file():
        sys.exit(f'{project} has no scripts/check.py: not a project made from a starter.')
    if git('rev-parse', '--is-shallow-repository') == 'true':
        sys.exit('This clone has no history to compare with. Run git fetch --unshallow, then run again.')
    says = {'current': 'up to date', 'missing': 'new', 'old': 'not edited by the project: can be replaced',
            'changed': 'edited by the project: left alone'}
    states = {f'scripts/{name}': state(args.platform, project, f'scripts/{name}') for name in FILES[args.platform]}
    for path, found in states.items():
        print(f'{path}: {says[found]}')
    if (template / WORKFLOW).is_file():
        found = state(args.platform, project, WORKFLOW)
        print(f'{WORKFLOW}: ' + ('up to date' if found == 'current' else
                                 f'never replaced; compare it with starters/{args.platform}/template/{WORKFLOW} by hand'))
    changed = [path for path, found in states.items() if found == 'changed']
    if changed:
        sys.exit(f'Nothing written: these files move together, and the project edited {", ".join(changed)}. Either '
                 f'replace those with the copies in starters/{args.platform}/template/ and run again, or, to keep the edits, merge '
                 'every file above that isn\'t up to date by hand: this script can\'t update a project that keeps them.')
    updates = [path for path, found in states.items() if found != 'current']
    after = {p.name: p.read_text() for p in (project / 'scripts').glob('*.py')}
    broken = broken_imports({**after, **{Path(path).name: (template / path).read_text() for path in updates}})
    if broken:
        sys.exit('Nothing written: the project\'s other scripts don\'t fit the new ones:\n' + '\n'.join(broken))
    if not args.write:
        print(f'{len(updates)} to write. Run again with --write.' if updates else 'Nothing to do.')
        return
    for path in updates:
        (project / path).write_bytes((template / path).read_bytes())
    print(f'Wrote {len(updates)}. Run python3 scripts/check.py in the project, then review and commit.')


if __name__ == '__main__':
    main()
