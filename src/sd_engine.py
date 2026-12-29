"""
Adapter for the external `nxsd` engine (installs titles straight onto an SD card).

Everything that knows the engine's command line, its output files or its output
lines lives here, so a change in the engine touches only this module. Nothing here
needs Qt, so it is unit-tested against tests/fake_nxsd.py.

The engine never prints key material and this module never reads prod.keys.
"""
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import tempfile
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .queue_manager import SUPPORTED_EXTENSIONS

DEV_ENGINE_PATH = Path(r'D:\git\dev\nxsd\src\Nxsd\bin\Release\net10.0\nxsd.exe')
# nxsd is downloaded when no copy is found. A new nxsd release needs a new version and new SHA-256 values here.
NXSD_VERSION = '0.2.1'
NXSD_BUILDS = {   # the published builds; macOS and ARM Linux have none
    'win32': ('nxsd.exe', 'f9fb8ccac09741a2d7fece322f3f64346b7e5ebed099f4ec2d094b78dd909c87'),
    'linux': ('nxsd', '97d98e74a8689025669f9177e413519d65837e1e04581a7e5333d63956a34d3c'),
}


def engine_build(system: str = '', machine: str = ''):
    """(file name, SHA-256) of the engine for this computer; the SHA-256 is empty when nothing is published for it."""
    system, machine = system or sys.platform, machine or platform.machine()
    if system == 'linux' and machine != 'x86_64':
        return 'nxsd', ''
    return NXSD_BUILDS.get(system, ('nxsd', ''))


ENGINE_NAME, NXSD_SHA256 = engine_build()
NXSD_URL = f'https://github.com/rashevskyv/nxsd/releases/download/v{NXSD_VERSION}/{ENGINE_NAME}'
MISSING_ENGINE = (f'Engine {ENGINE_NAME} was not found. Set its path in Tools > SD card in this PC – engine path...'
                  if NXSD_SHA256 else 'SD card mode needs Windows or Linux x86-64: there is no NXSD build for this computer.')
EXIT_OK, EXIT_REFUSED = 0, 2
HEX32 = re.compile(r'[0-9a-fA-F]{32}')


def app_dir() -> Path:
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).parent
    return Path(__file__).absolute().parent.parent


def data_dir() -> Path:
    """Where the engine's work and probe folders live (never the project folder)."""
    base = os.environ.get('APPDATA') if sys.platform == 'win32' else None
    root = Path(base) / 'dbibackend-qt' if base else Path.home() / '.dbibackend-qt'
    return root / 'nxsd'


def card_id(card) -> str:
    p = Path(card).resolve(strict=True)
    if not p.is_dir():
        raise ValueError('Expected a card folder.')
    if p.is_mount():
        if sys.platform == 'win32':
            import ctypes
            serial = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetVolumeInformationW(
                    str(p) + ('' if str(p).endswith('\\') else '\\'), None, 0,
                    ctypes.byref(serial), None, None, None, 0):
                raise ctypes.WinError()
            return f'volume-{serial.value:08x}'
        if sys.platform == 'darwin':
            import plistlib
            info = subprocess.check_output(['diskutil', 'info', '-plist', str(p)])
            return 'volume-' + plistlib.loads(info)['VolumeUUID']
        for link in Path('/dev/disk/by-uuid').glob('*'):
            if link.stat().st_rdev == p.stat().st_dev:
                return 'volume-' + link.name
        raise ValueError('Cannot identify the mounted volume.')
    return 'folder-' + hashlib.sha256(os.fsencode(os.path.normcase(p))).hexdigest()


def check_output(card, folder):
    root, dest = Path(card).resolve(), Path(folder).resolve()
    if dest.is_relative_to(root) or root.is_relative_to(dest):
        raise ValueError('The output folder must be outside the card and separate from it.')
    if any(p.is_symlink() or getattr(p, 'is_junction', lambda: False)()
           for p in (Path(folder), *Path(folder).parents)):
        raise ValueError('The output folder cannot use links or junctions.')


def work_dir(card, base=None) -> Path:
    base = Path(base).absolute() if base else data_dir()
    if base.is_relative_to(Path(card).absolute()):
        raise ValueError('Choose a work folder outside the SD card.')
    work = base / card_id(card) / 'work'
    check_output(card, work)
    return work


def has_state(data, key):
    value = data.get(key)
    return value is True or (isinstance(value, str) and bool(value.strip()))


def rollback(work):
    """Fail closed on malformed or ambiguous rollback data."""
    active = []
    if work.exists():
        for path in work.iterdir():
            if not path.match('apply-manifest-*.json'):
                continue
            data = json.loads(path.read_text(encoding='utf-8-sig', errors='replace'))
            if not isinstance(data, dict):
                raise ValueError('Invalid rollback manifest.')
            if not has_state(data, 'restored'):
                if not (has_state(data, 'started') or has_state(data, 'finished')):
                    raise ValueError('Unknown rollback state. Keep the work folder.')
                active.append(data)
    if len(active) > 1:
        raise ValueError('Multiple rollback manifests. Keep the work folder.')
    return active[0] if active else None


def unfinished(state):
    return not has_state(state, 'finished') or has_state(state, 'restoring')


def clean_work(card, work, discard=None):
    check_output(card, work)
    marker = work / '.nxsd-work'
    if work.name != 'work' or not marker.is_file() or marker.is_symlink():
        return
    state = rollback(work)
    if state and (unfinished(state) or state != discard):
        return
    shutil.rmtree(work)


def probe_dir() -> Path:
    """One folder per window: two windows probing two cards must not share probe.json."""
    return data_dir() / 'probe' / f'p{os.getpid()}'


def sweep_probe_dirs(alive=lambda pid: False):
    """Delete the probe folders of windows that no longer run."""
    for p in (data_dir() / 'probe').glob('p*'):
        if p.name[1:].isdigit() and not alive(int(p.name[1:])):
            shutil.rmtree(p, ignore_errors=True)


DOWNLOAD_CHUNK = 1 << 20
_FETCH_LOCK = threading.Lock()   # one download per window; a second caller waits for it


class EngineDownloadError(RuntimeError):
    pass


def engine_cache_dir() -> Path:
    return data_dir() / 'engine' / NXSD_VERSION


def download_engine(dest: Path, url: str = '', sha256: str = '') -> Path:
    """Fetch the engine to dest. Keep it only when its SHA-256 matches; no partial file stays behind."""
    import http.client
    import urllib.request
    url, sha256 = url or NXSD_URL, sha256 or NXSD_SHA256
    if not url or not sha256:
        raise EngineDownloadError('nxsd download is not set up in this build.')
    dest.parent.mkdir(parents=True, exist_ok=True)
    for old in dest.parent.glob('*.part'):   # left by a window that closed during a download
        try:
            old.unlink()
        except OSError:
            pass                             # another window is writing it
    handle, name = tempfile.mkstemp(suffix='.part', dir=dest.parent)   # never shared between downloads
    part, digest = Path(name), hashlib.sha256()
    try:
        with os.fdopen(handle, 'wb') as out, urllib.request.urlopen(url, timeout=30) as response:
            for chunk in iter(lambda: response.read(DOWNLOAD_CHUNK), b''):
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != sha256.lower():
            raise EngineDownloadError(f'{dest.name} checksum does not match. The download was discarded.')
        os.chmod(part, 0o755)                # mkstemp gives 0600; Linux must be able to run it
        try:
            os.replace(part, dest)
        except OSError:
            if not dest.is_file():           # else another window installed it and runs it now
                raise
    except http.client.HTTPException as e:   # not an OSError: a cut or malformed reply
        raise EngineDownloadError(f'The server sent a broken reply: {e!r}') from e
    finally:
        part.unlink(missing_ok=True)
    return dest


def resolve_engine(configured: str = '', fetch: bool = False) -> Optional[Path]:
    """Setting first, then the engine next to the app, then the dev build path, then the download.
    fetch=True may download; call it only from a background thread."""
    if configured:   # a path the user set is the only one: never replaced by a copy
        return Path(configured).absolute() if Path(configured).is_file() else None
    for p in (app_dir() / ENGINE_NAME, DEV_ENGINE_PATH):
        if p.is_file():
            return p.absolute()
    cached = engine_cache_dir() / ENGINE_NAME
    if cached.is_file():
        return cached.absolute()
    if fetch and NXSD_SHA256:
        with _FETCH_LOCK:
            return (cached if cached.is_file() else download_engine(cached)).absolute()
    return None


def engine_prefix(engine: Path) -> List[str]:
    """Command prefix: a .py engine (the test fake) runs through this Python."""
    return [sys.executable, str(engine)] if Path(engine).suffix.lower() == '.py' else [str(engine)]


def is_supported(path) -> bool:
    from .release_bundle import BundlePath, SUFFIX
    return (isinstance(path, BundlePath) and path.name.endswith(SUFFIX)
            or Path(path).suffix.lower() in SUPPORTED_EXTENSIONS)


# --- command lines (argv lists: spaces and [ ] in game file names need no quoting) ---

def _keys(keys: Optional[str]) -> List[str]:
    return ['--keys', str(keys)] if keys else []


def probe_cmd(engine, sd, out, keys=None) -> List[str]:
    return [*engine_prefix(engine), 'probe', '--sd', str(sd), *_keys(keys), '--out', str(out)]


def prestage_cmd(engine, sd, keys=None) -> List[str]:
    """One process for the whole queue. It prints `prestage ready` when it has read the keys and let go
    of the card (a write may start then), and converts the jobs that it reads from stdin."""
    return [*engine_prefix(engine), 'prestage', '--sd', str(sd), *_keys(keys)]


def stage_cmd(engine, sd, work, nsps, removes=(), keys=None, discard=False, prestaged=None, moves=()) -> List[str]:
    cmd = [*engine_prefix(engine), 'stage', '--sd', str(sd), '--work', str(work), *_keys(keys)]
    if prestaged:
        cmd += ['--prestaged', str(prestaged)]
    for n in nsps:
        cmd += ['--nsp', str(n)]
    for r in removes:
        cmd += ['--remove', str(r)]
    for m in moves:
        cmd += ['--move', str(m)]
    if discard:
        cmd.append('--discard-rollback')
    return cmd


def apply_cmd(engine, work, sd, keys=None, verify='full') -> List[str]:
    """verify: 'full' reads everything back, 'quick' checks sizes and the first and last 4 MiB."""
    return [*engine_prefix(engine), 'apply', '--work', str(work), '--sd', str(sd), *_keys(keys),
            '--verify', verify, '--confirm-write']


def restore_cmd(engine, work, sd, keys=None, force=False, plan=False) -> List[str]:
    """plan=True: only print what a restore would do (PLAN lines); it writes nothing."""
    cmd = [*engine_prefix(engine), 'restore', '--work', str(work), '--sd', str(sd), *_keys(keys)]
    return cmd + ['--plan'] if plan else cmd + ['--confirm-write', *(['--force'] if force else [])]


def pending_cmd(engine, work, sd, keys=None) -> List[str]:
    """Read-only: does THIS card need a restore? The last line is `PENDING none|stale|clean|needs-restore [why]`."""
    return [*engine_prefix(engine), 'pending', '--work', str(work), '--sd', str(sd), *_keys(keys)]


def dismiss_cmd(engine, work, sd, keys=None) -> List[str]:
    """A tiny card write: closes a harmless leftover record properly. Only as the first step of a job the person started."""
    return [*engine_prefix(engine), 'dismiss', '--work', str(work), '--sd', str(sd), *_keys(keys), '--confirm-write']


def parse_dismiss(lines):
    """(kind, rest) from the last DISMISS line: none | stale | clean before|after | refused needs-restore <why>.
    None when the engine printed none (an old build without the command, or an error)."""
    for line in reversed(list(lines)):
        parts = line.strip().split(None, 2)
        if len(parts) >= 2 and parts[0] == 'DISMISS' and parts[1] in ('none', 'stale', 'clean', 'refused'):
            return parts[1], parts[2] if len(parts) > 2 else ''
    return None


def parse_pending(lines):
    """(kind, why) from the last PENDING line, or None for an engine that does not know the command."""
    for line in reversed(list(lines)):
        parts = line.strip().split(None, 2)
        if len(parts) >= 2 and parts[0] == 'PENDING' and parts[1] in ('none', 'stale', 'clean', 'needs-restore'):
            return parts[1], parts[2] if len(parts) > 2 else ''
    return None


def purge_cmd(engine, sd, keys=None) -> List[str]:
    return [*engine_prefix(engine), 'purge-trash', '--sd', str(sd), *_keys(keys), '--confirm-write']


# --- running ---

class EngineRun:
    """One engine process. run() blocks (call it from a worker thread); kill() is thread safe."""

    def __init__(self, cmd: List[str], pipe_stdin: bool = False):
        self.cmd = cmd
        self.pipe_stdin = pipe_stdin      # the prestage process reads its jobs from stdin
        self.protected = '--confirm-write' in cmd
        self.proc: Optional[subprocess.Popen] = None
        self.killed = False
        self._lines = deque(maxlen=100)
        self._lock = threading.Lock()

    @property
    def lines(self) -> List[str]:
        return list(self._lines)

    def run(self, on_line: Callable[[str], None] = lambda s: None) -> int:
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        with self._lock:
            if self.killed:
                return -1
            self.proc = subprocess.Popen(
                self.cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.PIPE if self.pipe_stdin else subprocess.DEVNULL,
                text=True, encoding='utf-8', errors='replace', creationflags=flags,
                start_new_session=True,  # Linux: Ctrl+C or a closed terminal must not stop a card write
                env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
        with self.proc as process:
            for raw in process.stdout:
                line = raw.rstrip('\r\n')
                if line.startswith('Done.') and 'safely remove' in line.lower():
                    line = 'Done.'
                if line.strip():
                    self._lines.append(line)
                    on_line(line)
            return process.wait()

    def kill(self):
        if self.protected:
            return
        with self._lock:
            self.killed = True
            p = self.proc
        if p is not None and p.poll() is None:
            try:
                p.kill()
            except OSError:
                pass

    def message(self) -> str:
        """The engine's own words for a failure: its last few lines, without the lines for the app
        (progress, STEP, BYTES, PLAN): the person reads this text."""
        words = [s for s in self.lines if not parse_progress(s) and s.split(' ', 1)[0] not in ('STEP', 'BYTES', 'PLAN')]
        return '\n'.join(words[-5:]) or f'engine exited without output (cmd: {self.cmd[0]})'


# --- output files ---

@dataclass
class CardApp:
    title_id: str
    name: str
    version: str = ''
    size: int = 0
    base: int = 0
    updates: int = 0
    dlc: int = 0

    def installed_text(self) -> str:
        parts = []
        if self.base:
            parts.append('base')
        if self.updates:
            parts.append(f'{self.updates} update' + ('s' if self.updates > 1 else ''))
        if self.dlc:
            parts.append(f'{self.dlc} DLC')
        return ', '.join(parts)


@dataclass
class ProbeResult:
    steps: List[dict] = field(default_factory=list)
    apps: List[CardApp] = field(default_factory=list)
    titles: Dict[str, int] = field(default_factory=dict)    # title id (lower hex) -> highest version on the card

    @property
    def ok(self) -> bool:
        return all(s.get('status') == 'ok' for s in self.steps)


def probe_card(run, engine, sd, out, keys=None):
    check_output(sd, out)
    out.mkdir(parents=True, exist_ok=True)
    (out / 'probe.json').unlink(missing_ok=True)
    result = run(probe_cmd(engine, sd, out, keys))
    return result, read_probe(out) if result.rc in (0, 1) and (out / 'probe.json').is_file() else None


def write_list(folder, files):
    paths = [str(p.absolute()) for p in files]
    if any('\n' in p or '\r' in p for p in paths):
        raise ValueError('A package path contains a line break.')
    path = Path(folder) / 'packages.txt'
    path.write_text(''.join(p + '\n' for p in paths), encoding='utf-8')
    return str(path)


def preflight_cmd(engine, sd, keys=None) -> List[str]:
    return [*engine_prefix(engine), 'preflight', '--sd', str(sd), *_keys(keys)]


PREFLIGHT_TIMEOUT = 300.0     # seconds; a slow card reader needs a while, a hung check must not block the queue


def run_preflight(run, engine, sd, keys=None, current=None, timeout=PREFLIGHT_TIMEOUT):
    """Do the keys fit this card and do its databases open? -> (True, '') | (False, reason) | (None, why)
    when the engine has no `preflight` command (an old engine: the caller goes on).
    Contract: exit 0 and the last line `PREFLIGHT OK`, else `PREFLIGHT FAILED: <check>: <reason>`.
    A crash, a kill, a timeout or any other exit without that line is a failure, never "an old engine".
    current(): the EngineRun that runs now (to end it after `timeout`)."""
    cmd = preflight_cmd(engine, sd, keys)
    late = threading.Event()

    def expire():
        late.set()
        r = current() if current else None
        if r is not None and r.cmd is cmd:
            r.kill()
    timer = threading.Timer(timeout, expire)
    timer.daemon = True
    timer.start()
    try:
        r = run(cmd)
    finally:
        timer.cancel()
    lines = [l.strip() for l in r.lines]
    last = next((l for l in reversed(lines) if l.startswith('PREFLIGHT')), None)
    if last == 'PREFLIGHT OK' and r.rc == 0 and not late.is_set():
        return True, ''
    if last and last.startswith('PREFLIGHT FAILED'):
        return False, last.partition(':')[2].strip() or last
    if late.is_set():
        return False, f'the check did not end in {int(timeout)} s'
    # An engine without the command: exit 2 with its usage text (the fake says "Unknown command").
    if last is None and r.rc == 2 and any(l.startswith('usage: nxsd') or "Unknown command 'preflight'" in l
                                          for l in lines):
        return None, r.message()
    return False, (f'{last}, ' if last else '') + f'exit {r.rc}: ' + r.message().replace('\n', ' | ')


def inspect_stream_cmd(engine, sd, folder, files, keys=None) -> List[str]:
    """`inspect --stream`: prints `inspect ready` when the card handles are closed, then one line
    `inspected <json>` per file (the object of today's report). It never touches the card after `ready`."""
    return [*engine_prefix(engine), 'inspect', '--stream', '--sd', str(sd), *_keys(keys),
            '--nsp-list', write_list(folder, files), '--out', str(Path(folder) / 'inspect.json')]


def parse_inspected(line: str) -> Optional[dict]:
    """`inspected <json>` -> the row, or None."""
    if line.startswith('inspected '):
        try:
            row = json.loads(line[10:])
        except ValueError:
            return None
        return row if isinstance(row, dict) else None
    return None


def inspect_card(run, engine, sd, work, files, keys=None):
    check_output(sd, work)
    work.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work.parent) as folder:
        out = Path(folder) / 'inspect.json'
        result = run([*engine_prefix(engine), 'inspect', '--sd', str(sd), *_keys(keys),
                      '--nsp-list', write_list(folder, files), '--out', str(out)])
        if result.rc not in (0, 1) or not out.is_file():
            raise ValueError('Inspection failed: ' + result.message())
        return json.loads(out.read_text(encoding='utf-8-sig'))


PHASES = ('stage', 'check', 'write', 'verify')
RESERVE = 1 << 30                 # free space that must stay on the card after the write


def parse_progress(line: str):
    """`progress <phase> <done> <total> <current>` -> (phase, done, total, content id) or None."""
    parts = line.split()
    if len(parts) >= 4 and parts[0] == 'progress' and parts[1] in PHASES:
        try:
            return parts[1], int(parts[2]), int(parts[3]), (parts[4] if len(parts) > 4 else '')
        except ValueError:
            pass
    return None


def parse_inspect_line(line: str):
    """`inspect <n> <count> <file name>` -> (n, count, name) or None."""
    parts = line.split(None, 3)
    if len(parts) == 4 and parts[0] == 'inspect' and parts[1].isdigit() and parts[2].isdigit():
        return int(parts[1]), int(parts[2]), parts[3]
    return None


@dataclass
class Group:
    """Packages of one application (base, updates, DLC): one engine run, stage then apply."""
    files: List[Path] = field(default_factory=list)
    file_bytes: Dict[str, int] = field(default_factory=dict)    # file name -> bytes it adds to the card
    size: int = 0                                                 # bytes to write, rounded to the allocation unit
    raw: int = 0
    titles: Dict[tuple, int] = field(default_factory=dict)       # (title id, version) -> size
    apps: set = field(default_factory=set)                        # application ids (lower case hex)


@dataclass
class QueuePlan:
    groups: List[Group] = field(default_factory=list)
    failed: Dict[str, str] = field(default_factory=dict)         # file name -> reason it is left out
    free: int = 0
    unit: int = 1

    @property
    def need(self) -> int:
        return sum(g.size for g in self.groups)

    def short_of_space(self) -> Optional[int]:
        """Bytes missing on the card (with the reserve), or None when everything fits."""
        lack = self.need + RESERVE - self.free
        return lack if lack > 0 else None


def plan_groups(files, data: dict) -> QueuePlan:
    """Group the inspected packages by application id. Two packages that share an application id
    (or one package that carries two) are one group; groups keep the order of the queue."""
    unit = max(1, int(data.get('allocation_unit') or 1))
    entries = data.get('files') or []
    by_path = {os.path.normcase(os.path.abspath(str(e.get('file', '')))): e for e in entries if isinstance(e, dict)}
    plan = QueuePlan(free=int(data.get('card_free_bytes') or 0), unit=unit)
    parent: Dict[str, str] = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    ok_files = []
    for i, f in enumerate(files):
        row = by_path.get(os.path.normcase(os.path.abspath(str(f))))
        if row is None and len(entries) == len(files):
            row = entries[i]
        if not isinstance(row, dict):
            plan.failed[f.name] = 'The engine did not report this file.'
        elif not row.get('ok'):
            plan.failed[f.name] = str(row.get('error') or 'The package cannot be read.')
        else:
            titles = row.get('titles') or []
            for t in titles:
                app = str(t.get('application_id') or t.get('title_id')).lower()
                parent[find(f'f{i}')] = find(f'a{app}')
            ok_files.append((i, f, titles))
    groups: Dict[str, Group] = {}
    for i, f, titles in ok_files:
        g = groups.setdefault(find(f'f{i}'), Group())
        g.files.append(f)
        own = {}
        for t in titles:
            own[(str(t.get('title_id')).lower(), t.get('version'))] = int(t.get('size') or 0)
            g.apps.add(str(t.get('application_id') or t.get('title_id')).lower())
        g.file_bytes[f.name] = max(1, sum(own.values()))
        g.titles.update(own)
    for g in groups.values():
        g.raw = sum(g.titles.values())
        g.size = sum(-(-s // unit) * unit for s in g.titles.values())
        plan.groups.append(g)
    return plan


def stage_card(run, engine, sd, work, files, removes, keys=None, discard=False, prestaged=None, moves=()):
    check_output(sd, work)
    work.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work.parent) as folder:
        cmd = stage_cmd(engine, sd, work, [], removes, keys, discard, prestaged, moves)
        if files:
            cmd += ['--nsp-list', write_list(folder, files)]
        result = run(cmd)
    report = work / 'stage-report.json'
    return result, read_stage_report(work) if result.rc in (0, 1) and report.is_file() else None


def parse_probe(data: dict) -> ProbeResult:
    res = ProbeResult(steps=list(data.get('steps') or []))
    emu = (data.get('titles') or {}).get('emuMMC') or {}
    for label, target in (data.get('titles') or {}).items():
        if isinstance(target, dict) and target.get('switchfs_error'):
            res.steps.append({'step': f'6 titles ({label})', 'status': 'failed',
                              'note': 'switchfs_error: ' + str(target['switchfs_error'])})
    apps: Dict[int, CardApp] = {}
    for a in emu.get('applications') or []:
        tid = str(a.get('title_id', ''))
        try:
            key = int(tid, 16)
        except ValueError:
            continue
        version = a.get('display_version') or a.get('version')
        apps[key] = CardApp(tid, a.get('name') or tid, str(version) if version is not None else '')
    for t in emu.get('titles') or []:
        try:
            key = int(str(t['id']), 16)
        except (KeyError, ValueError):
            continue
        if isinstance(t.get('version_raw'), int):
            tid = f'{key:016x}'
            res.titles[tid] = max(res.titles.get(tid, -1), t['version_raw'])
        kind = t.get('type')
        if kind == 'Patch':
            key -= 0x800
        elif kind in ('AddOnContent', 'DataPatch'):
            key = (key & ~0xFFF) - 0x1000
        elif kind != 'Application':
            continue
        app = apps.setdefault(key, CardApp(f'{key:016x}', f'({key:016x})'))
        app.size += int(t.get('total_size') or 0)
        if not app.version and t.get('version') is not None:
            app.version = str(t['version'])
        if kind == 'Application':
            app.base += 1
        elif kind == 'Patch':
            app.updates += 1
        elif kind == 'AddOnContent':
            app.dlc += 1
    res.apps = sorted(apps.values(), key=lambda a: a.name.lower())
    return res


def read_probe(out_dir) -> ProbeResult:
    with open(Path(out_dir) / 'probe.json', encoding='utf-8-sig', errors='replace') as f:
        return parse_probe(json.load(f))


@dataclass
class StageResult:
    all_ok: bool
    failed: List[str] = field(default_factory=list)       # "step: note" of every step that is not ok
    nsp_ncas: Dict[str, List[str]] = field(default_factory=dict)   # file name -> NCA ids it carries
    nca_sizes: Dict[str, int] = field(default_factory=dict)  # unpacked bytes by NCA id
    skipped: set = field(default_factory=set)


def step_errors(steps):
    return [f"{s.get('step', '?')}: {s.get('note', '')}".strip()
            for s in steps if s.get('status') not in ('ok', 'not run')]


def parse_stage_report(data: dict) -> StageResult:
    failed = step_errors(data.get('steps') or [])
    written = {match.group().lower(): int(item.get('Size') or 0)
               for item in (data.get('ncas') or {}).get('written') or []
               if (match := HEX32.search(item.get('path', '')))}
    skipped = {tuple(line.split()[:2]) for line in (data.get('plan') or {}).get('skipped') or []}
    nsp_ncas, installed = {}, set()
    for n in data.get('nsp') or []:
        name = str(n.get('file', '')).replace('\\', '/').rsplit('/', 1)[-1]
        if (n.get('title_id'), f"v{n.get('version')}") in skipped:
            installed.add(name)
            continue
        ids = {m.group().lower() for x in n.get('ncas') or [] if (m := HEX32.match(x.get('Name', '')))}
        nsp_ncas.setdefault(name, set()).update(ids & written.keys())
    nsp_ncas = {name: sorted(ids) for name, ids in nsp_ncas.items()}
    return StageResult(data.get('all_ok') is True, failed, nsp_ncas, written, installed - nsp_ncas.keys())


def read_stage_report(work) -> StageResult:
    with open(Path(work) / 'stage-report.json', encoding='utf-8-sig', errors='replace') as f:
        return parse_stage_report(json.load(f))


def line_nca_id(line: str) -> Optional[str]:
    if not line.startswith(('copied ', 'present and valid, reused:')):
        return None
    m = HEX32.match(line.replace('\\', '/').rsplit('/', 1)[-1])
    return m.group(0).lower() if m else None


# --- card discovery ---

def _ini_value(ini: Path, key: str) -> str:
    try:
        for line in ini.read_text(encoding='utf-8-sig', errors='replace').splitlines():
            name, sep, value = line.partition('=')
            if sep and name.strip().lower() == key:
                return value.strip()
    except OSError:
        pass
    return ''


EMUMMC_AGAIN = 'Start the emuMMC once on the console so it creates its folders, then press Refresh.'


def card_problems(path, keys=None) -> List[str]:
    """Why `path` is not a usable card: one text per problem, [] when it is valid. A few stat calls, no card read.
    The single source of the reasons: is_card_root, the controller and the SD panel all use it."""
    if not path:
        return ['No card is selected.']
    p = Path(path)
    try:
        if not p.is_dir():
            return [f'The card {p} cannot be read (the folder or drive is not there).']
        ini = p / 'emuMMC' / 'emummc.ini'
        out = []
        if not (p / 'emuMMC').is_dir():
            out.append(f'No emuMMC found on {p} : the emuMMC folder is missing. {EMUMMC_AGAIN}')
        elif not ini.is_file():
            out.append(f'No emuMMC found on {p} : emuMMC\\emummc.ini is missing. {EMUMMC_AGAIN}')
        else:
            nintendo = _ini_value(ini, 'nintendo_path')
            if nintendo and not (p / nintendo.replace('\\', '/').lstrip('/')).is_dir():
                out.append(f'The emuMMC on {p} has no Nintendo folder ({nintendo} is missing). {EMUMMC_AGAIN}')
        folder = Path(keys) if keys else p / 'switch'
        if not (folder / 'prod.keys').is_file():   # title.keys is optional: installs take title keys from the NSP tickets
            out.append(f'prod.keys is missing in the keys folder {folder}. '
                       f'Put the keys there, or set the keys folder in the SD card settings.')
        return out
    except OSError as e:
        return [f'The card {p} cannot be read: {e}']


def is_card_root(path, keys=None) -> bool:
    return not card_problems(path, keys)


def candidate_roots() -> List[Path]:
    """Mounted drives (removable and fixed), or the usual mount points elsewhere."""
    if sys.platform == 'win32':
        if hasattr(os, 'listdrives'):
            return [Path(d) for d in os.listdrives()]
        return [Path(f'{c}:\\') for c in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ' if os.path.exists(f'{c}:\\')]
    out: List[Path] = []
    for base in ('/media', '/mnt', '/Volumes', '/run/media'):
        try:
            for d in Path(base).iterdir():
                # /media/<user>/<card> and /run/media/<user>/<card> have one more level
                out.append(d)
                if base.endswith('media'):
                    out.extend(s for s in d.iterdir() if s.is_dir())
        except OSError:
            pass
    return out


def find_cards(extra=(), keys=None) -> List[Path]:
    """Valid card roots among the mounted drives plus any extra (browsed) folders. Can be slow (network drives)."""
    seen, found = set(), []
    for p in [*candidate_roots(), *(Path(e) for e in extra if e)]:
        key = os.path.normcase(str(p))
        if key not in seen and is_card_root(p, keys):
            seen.add(key)
            found.append(p)
    return found


def _drive_facts(p: Path):
    """(label, file system, size in bytes) of a drive that has media and may hold a card, else None."""
    if sys.platform != 'win32':
        try:
            return p.name or str(p), '', shutil.disk_usage(p).total
        except OSError:
            return None
    import ctypes
    root = str(p) if str(p).endswith('\\') else str(p) + '\\'
    kind = ctypes.windll.kernel32.GetDriveTypeW(root)       # 2 removable, 3 fixed, 4 network, 5 optical
    label, fs = ctypes.create_unicode_buffer(261), ctypes.create_unicode_buffer(261)
    if not ctypes.windll.kernel32.GetVolumeInformationW(root, label, 260, None, None, None, fs, 260):
        return None                                            # no media in the reader
    if kind not in (2, 3) or (kind == 3 and fs.value.upper() not in ('FAT', 'FAT32', 'EXFAT')):
        return None
    try:
        return label.value, fs.value, shutil.disk_usage(p).total
    except OSError:
        return None


def list_drives(extra=(), keys=None) -> List[tuple]:
    """The card list: (path, text, ok). All removable drives and all fixed FAT32/exFAT volumes, plus the extra
    folders (the last used card, browsed folders), are listed even when the card check fails. The person can
    always select one; the panel then says what is wrong."""
    seen, out = set(), []
    for p, forced in [*((q, False) for q in candidate_roots()), *((Path(e), True) for e in extra if e)]:
        key = os.path.normcase(str(p))
        facts = _drive_facts(p) or (('', '', 0) if forced else None)
        if key in seen or facts is None:
            continue
        seen.add(key)
        ok = not card_problems(p, keys)
        label, fs, size = facts
        detail = ', '.join(x for x in (label, fs, f'{size / (1 << 30):.1f} GB' if size else '') if x)
        out.append((str(p), f'{p}  {f"({detail})  " if detail else ""}{"ok" if ok else "needs attention"}', ok))
    return out
