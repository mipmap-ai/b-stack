"""Pinned tools: the JDK, Gradle and Android's command-line tools from tools.toml (downloaded, SHA-256-verified), and
the Android SDK packages tools.toml lists, installed by that sdkmanager at the pinned revisions.

Everything goes to $BSTACK_TOOLS_DIR if set, else <cache folder>/tools if one is configured (see paths.py), else
.tools/. That includes Gradle's own folder (downloaded libraries and plugins), the Android SDK, and emulators
(android-user/avd). Build output goes to .build/, a link into the cache folder. Nothing is installed globally, and
nothing large lands in the project or the home folder.

Usage: python3 scripts/tools.py <tool-name>     print the tool's folder, downloading it first if needed
       python3 scripts/tools.py sdk             install the Android SDK packages, and print the SDK's folder
       python3 scripts/tools.py gradle <args>   run Gradle on this project with the pinned tools (as check.py does)
"""
from pathlib import Path
import fcntl
import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib

sys.path.insert(0, str(Path(__file__).resolve().parent))
from limits import download, run  # noqa: E402
from paths import cache_root, link_build_dirs  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
INSTALL_LIMIT = 45 * 60  # seconds for one sdkmanager command: an emulator image is over 1 GB


def tools_dir() -> Path:
    if os.environ.get('BSTACK_TOOLS_DIR'):
        return Path(os.environ['BSTACK_TOOLS_DIR'])
    cache = cache_root()
    return cache / 'tools' if cache else ROOT / '.tools'


def pins() -> dict:
    return tomllib.loads((ROOT / 'tools.toml').read_text())


HOSTS = {('Darwin', 'arm64'): 'mac-arm64', ('Linux', 'x86_64'): 'linux-x64'}


def host() -> str:
    """This machine's name in tools.toml (mac-arm64 or linux-x64)."""
    found = HOSTS.get((platform.system(), platform.machine()))
    if not found:
        sys.exit(f'No tools are pinned for {platform.system()} {platform.machine()}: tools.toml has '
                 f'{", ".join(HOSTS.values())}.')
    return found


def spec_for(name: str) -> dict:
    """The tool's pin, with this machine's own table (url, sha256, home) if it is built per machine."""
    spec = pins()[name]
    hosts = [h for h in HOSTS.values() if h in spec]
    if not hosts:
        return spec
    if host() not in spec:
        sys.exit(f'tools.toml pins {name} for {", ".join(hosts)}, not {host()}.')
    return {**{k: v for k, v in spec.items() if k not in hosts}, **spec[host()]}


def tool_path(name: str) -> Path:
    """The tool's folder (its `home` in tools.toml), downloaded and verified first if needed."""
    spec = spec_for(name)
    folder = tools_dir() / f'{name}-{spec["version"]}'
    home = folder / spec['home']
    if (folder / '.complete').is_file():
        return home
    # Several runs (other checkouts too) share this folder: one downloads at a time, into a staging folder that is
    # renamed into place only once verified and unpacked, so no one sees a half-written tool.
    folder.parent.mkdir(parents=True, exist_ok=True)
    with (folder.parent / f'{name}.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if (folder / '.complete').is_file():
            return home
        staging = Path(tempfile.mkdtemp(dir=folder.parent, prefix=f'.{name}-'))
        try:
            archive = staging / spec['url'].rsplit('/', 1)[-1]
            download(spec['url'], archive)
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            if digest != spec['sha256']:
                sys.exit(f'{name}: checksum mismatch (expected {spec["sha256"]}, got {digest}). Refusing to use it.')
            unpacked = staging / 'tool'
            if archive.name.endswith('.zip'):
                # ditto and unzip keep the permissions inside the archive (Gradle's and sdkmanager's launchers);
                # zipfile doesn't.
                unzip = (['ditto', '-x', '-k', str(archive), str(unpacked)] if platform.system() == 'Darwin'
                         else ['unzip', '-q', str(archive), '-d', str(unpacked)])
                subprocess.run(unzip, check=True)
            else:
                with tarfile.open(archive) as tar:
                    tar.extractall(unpacked, filter='tar')
            (unpacked / '.complete').write_text(digest)
            if folder.exists():
                shutil.rmtree(folder)  # a partial folder from a run that crashed before this lock existed
            unpacked.rename(folder)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    return home


def sdk_root() -> Path:
    return tools_dir() / 'android-sdk'


def installed_revision(package: str) -> str | None:
    properties = sdk_root() / package.replace(';', '/') / 'source.properties'
    if not properties.is_file():
        return None
    for line in properties.read_text().splitlines():
        if line.startswith('Pkg.Revision='):
            return line.split('=', 1)[1].strip()
    return None


def sdk_packages() -> dict[str, str]:
    """The SDK packages tools.toml pins for every machine, and this machine's own (its emulator image)."""
    pinned = pins()['android-sdk']
    return {**pinned['packages'], **pinned.get(host(), {})}


def sdk() -> Path:
    """The Android SDK with tools.toml's packages at their pinned revisions, installed by the pinned sdkmanager."""
    wanted = sdk_packages()
    root = sdk_root()
    root.mkdir(parents=True, exist_ok=True)
    with (root.parent / 'android-sdk.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        missing = [p for p, revision in wanted.items() if installed_revision(p) != revision]
        if missing:
            sdkmanager = tool_path('cmdline-tools') / 'bin/sdkmanager'
            env = tool_env()
            quiet = {'env': env, 'stdout': subprocess.PIPE, 'stderr': subprocess.PIPE, 'limit': INSTALL_LIMIT,
                     'hint': 'Check the network, then run again.'}
            licenses = run([str(sdkmanager), f'--sdk_root={root}', '--licenses'], input='y\n' * 50, **quiet)
            if licenses.returncode != 0:
                sys.exit(f'sdkmanager --licenses failed:\n{(licenses.stdout + licenses.stderr)[-2000:]}')
            proc = run([str(sdkmanager), f'--sdk_root={root}', '--install', *missing], **quiet)
            if proc.returncode != 0:
                sys.exit(f'sdkmanager failed:\n{(proc.stdout + proc.stderr)[-3000:]}')
            moved = {p: installed_revision(p) for p in missing if installed_revision(p) != wanted[p]}
            if moved:
                sys.exit('Google has published newer Android SDK packages than tools.toml pins: ' +
                         ', '.join(f'{p} {got} (pinned {wanted[p]})' for p, got in moved.items()) +
                         '. Update the pins in tools.toml (a reviewed change), then run again.')
    return root


def tool_env() -> dict:
    """JAVA_HOME and the Android and Gradle folders, all in the tools folder, before the SDK is installed."""
    tools = tools_dir()
    jdk = tool_path('jdk')
    env = {k: v for k, v in os.environ.items() if not k.startswith(('GRADLE_', 'ANDROID_', 'JAVA_', 'KOTLIN_'))}
    env.update({
        'JAVA_HOME': str(jdk),
        'ANDROID_HOME': str(sdk_root()),
        'ANDROID_SDK_ROOT': str(sdk_root()),
        'ANDROID_USER_HOME': str(tools / 'android-user'),
        'ANDROID_AVD_HOME': str(tools / 'android-user/avd'),
        'ANDROID_EMULATOR_HOME': str(tools / 'android-user'),
        'GRADLE_USER_HOME': str(tools / 'gradle-home'),
        'PATH': os.pathsep.join([str(jdk / 'bin'), str(sdk_root() / 'platform-tools'), env.get('PATH', '')]),
    })
    return env


def android_env() -> dict:
    """The environment for every Gradle, adb and emulator command: the pinned JDK, Gradle and SDK, everything in the
    tools folder, build output in .build/ (linked into the cache folder)."""
    link_build_dirs(ROOT)
    sdk()
    tool_path('gradle')
    return tool_env()


def gradle_command(*args: str) -> list[str]:
    """Gradle on this project. Its per-project cache and Kotlin's per-project files go in .build/ too, named by their
    real path: through the .build link, Gradle 9.9.2 takes every output for a stale one, deletes it and reruns every
    task, so nothing is ever up to date."""
    link_build_dirs(ROOT)  # first, so the real path is the cache folder's even before android_env() has run
    build = (ROOT / '.build').resolve()
    # test_rules.py keeps a build from case to case; with this, a changed module compiles whole, as on a clean build.
    # (An environment variable named with dots, ORG_GRADLE_PROJECT_kotlin.incremental, doesn't survive Ubuntu's sh.)
    whole = (['-Pkotlin.incremental=false', '-Pkotlin.incremental.multiplatform=false']
             if os.environ.get('BSTACK_KOTLIN_INCREMENTAL') == 'false' else [])
    return [str(tool_path('gradle') / 'bin/gradle'), '--project-dir', str(ROOT),
            '--project-cache-dir', str(build / 'gradle-project'),
            f'-Pkotlin.project.persistent.dir={build / "kotlin"}', *whole, '--console=plain', *args]


if __name__ == '__main__':
    if len(sys.argv) >= 2 and sys.argv[1] == 'gradle':
        env = android_env()
        sys.exit(subprocess.run(gradle_command(*sys.argv[2:]), env=env).returncode)
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    print(sdk() if sys.argv[1] == 'sdk' else tool_path(sys.argv[1]))
