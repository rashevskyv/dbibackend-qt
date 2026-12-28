"""
Write the members of a `*.kefir-sd.tar` bundle (release_bundle.py) onto the SD card in this PC.

The Hub does this on the console; here the PC does it. Loose members go to their SD path. A
`.kefir/rules` member (lines "archive prefix<TAB>SD prefix") plus `.kefir/<archive>` is
extracted with 7-Zip (the project's only archive reader) and mapped by those rules.
Every target must stay inside the card: no `..`, no drive, no link, never emuMMC, Nintendo or
the key files. A file is written to `<name>.tmp`, flushed, compared by size and then replaced.
"""
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from .release_analyzer import find_7zip

FORBIDDEN_TOP = ('emummc', 'nintendo')
FORBIDDEN_PATHS = ('switch/prod.keys', 'switch/title.keys')
CHUNK = 4 << 20
NOT_SUPPORTED = 'Not supported for the SD card in this PC'


class BundleError(Exception):
    pass


class BundleStopped(Exception):
    """The person pressed Stop: the files written before stay, the one that was being written is removed."""


def safe_rel(rel: str) -> str:
    """Normalised SD path, or BundleError. Windows spellings count: `:`, trailing dot or space, `\\`."""
    if not isinstance(rel, str) or not rel or '\\' in rel or rel.startswith('/'):
        raise BundleError(f'Unsafe path: {rel!r}')
    parts = rel.split('/')
    for p in parts:
        if (p in ('', '.', '..') or ':' in p or p != p.rstrip(' .') or any(ord(c) < 32 for c in p)
                or any(c in '<>"|?*' for c in p)):
            raise BundleError(f'Unsafe path: {rel!r}')
    low = '/'.join(parts).casefold()
    if parts[0].casefold() in FORBIDDEN_TOP or low in FORBIDDEN_PATHS:
        raise BundleError(f'Not allowed on the card: {rel}')
    return '/'.join(parts)


def target_path(root: Path, rel: str) -> Path:
    """The file on the card for an SD path. Links and junctions on the way are refused."""
    rel = safe_rel(rel)
    root = Path(root)
    real_root = Path(os.path.realpath(root))
    cur = root
    for part in rel.split('/'):
        cur = cur / part
        if cur.exists() or cur.is_symlink():
            if cur.is_symlink() or getattr(cur, 'is_junction', lambda: False)():
                raise BundleError(f'A link is in the way: {cur}')
            if not Path(os.path.realpath(cur)).is_relative_to(real_root):
                raise BundleError(f'Outside the card: {rel}')
    return root / rel


def parse_rules(text: str) -> List[Tuple[str, str]]:
    rules = []
    for line in text.splitlines():
        if '\t' in line:
            src, dst = line.split('\t', 1)
            rules.append((src.replace('\\', '/'), dst))
    return rules


def map_entry(entry: str, rules: List[Tuple[str, str]]) -> Optional[str]:
    """The SD path of an archive entry, or None when no rule extracts it (longest rule wins)."""
    best = None
    for src, dst in rules:
        if (src.endswith('/') and entry.startswith(src)) or entry == src:
            if best is None or len(src) > len(best[0]):
                best = (src, dst)
    if best is None:
        return None
    src, dst = best
    return dst + entry[len(src):] if src.endswith('/') else dst


@dataclass
class Item:
    rel: str                # SD path
    size: int
    source: object          # path on this PC (str), or a path inside the extracted archive
    replaces: bool = False


@dataclass
class BundleScan:
    name: str
    items: List[Item] = field(default_factory=list)
    archive: Optional[str] = None
    rules: List[Tuple[str, str]] = field(default_factory=list)
    error: str = ''

    @property
    def size(self) -> int:
        return sum(i.size for i in self.items)


def _list_archive(archive: str) -> List[Tuple[str, int]]:
    seven = find_7zip()
    if not seven:
        raise BundleError('7-Zip is not installed: needed to read the archive in this release.')
    res = subprocess.run([seven, 'l', '-slt', '-ba', '-sccUTF-8', archive], capture_output=True, timeout=300,
                         creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if res.returncode != 0:
        raise BundleError(f'7-Zip cannot read {Path(archive).name}.')
    out = []
    for block in res.stdout.decode('utf-8', errors='replace').replace('\r\n', '\n').split('\n\n'):
        rec = dict(line.split(' = ', 1) for line in block.split('\n') if ' = ' in line)
        if rec.get('Path') and 'D' not in rec.get('Attributes', '') and rec.get('Folder') != '+':
            out.append((rec['Path'].replace('\\', '/'), int(rec.get('Size') or 0)))
    return out


def scan(bundle, root: Path) -> BundleScan:
    """What the bundle would write. Errors (unsafe path, no 7-Zip) are in `error`, nothing is written."""
    s = BundleScan(bundle.name)
    members = list(getattr(bundle, 'members', []) or [])
    try:
        names = {m[0]: m for m in members}
        if '.kefir/rules' in names:
            archives = [m for m in members if m[0].startswith('.kefir/') and m[0] != '.kefir/rules']
            if len(archives) != 1:
                raise BundleError('The bundle has rules but no single archive.')
            raw = names['.kefir/rules'][1]
            s.rules = parse_rules((raw if isinstance(raw, bytes) else Path(raw).read_bytes()).decode('utf-8'))
            s.archive = str(archives[0][1])
            for entry, size in _list_archive(s.archive):
                rel = map_entry(entry, s.rules)
                if rel is not None:
                    s.items.append(Item(rel, size, entry))
        else:
            for rel, src, size in members:
                if not isinstance(src, str):
                    raise BundleError(f'Not a file member: {rel}')
                s.items.append(Item(rel, size, src))
        for item in s.items:
            item.replaces = target_path(root, item.rel).exists()
    except (BundleError, OSError, ValueError, subprocess.SubprocessError) as error:
        s.error = str(error)
    return s


def _extract(seven: str, archive: str, out: str, stop: Callable[[], bool]):
    p = subprocess.Popen([seven, 'x', '-y', f'-o{out}', archive], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    while p.poll() is None:
        if stop():
            p.kill()
            p.wait()
            raise BundleStopped()
        time.sleep(0.05)
    if p.returncode != 0:
        raise BundleError(f'7-Zip failed on {Path(archive).name}.')


def write(s: BundleScan, root: Path, progress: Callable[[int, int, str], None], tmp_base: Optional[Path] = None,
          stop: Callable[[], bool] = lambda: False):
    """Write every item. progress(done bytes, total bytes, SD path). Raises BundleError/OSError, and
    BundleStopped when stop() is true: it is asked before every block, not only between files."""
    total = s.size
    done = 0
    replaced = sum(target_path(root, i.rel).stat().st_size for i in s.items if target_path(root, i.rel).is_file())
    if shutil.disk_usage(root).free + replaced < total:
        raise BundleError('Not enough free space on the card for these files.')
    with tempfile.TemporaryDirectory(dir=tmp_base) as tmp:
        if s.archive:
            seven = find_7zip()
            if not seven:
                raise BundleError('7-Zip is not installed.')
            _extract(seven, s.archive, tmp, stop)
        for item in s.items:
            if stop():
                raise BundleStopped()
            dest = target_path(root, item.rel)
            src = Path(tmp, *item.source.split('/')) if s.archive else Path(item.source)
            if s.archive and not Path(os.path.realpath(src)).is_relative_to(os.path.realpath(tmp)):
                raise BundleError(f'Unsafe archive entry: {item.source}')
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp_file = dest.with_name(dest.name + '.tmp')
            written = 0
            try:
                with open(src, 'rb') as r, open(tmp_file, 'wb') as w:
                    while chunk := r.read(CHUNK):
                        if stop():
                            raise BundleStopped()
                        w.write(chunk)
                        written += len(chunk)
                        progress(done + written, total, item.rel)
                    w.flush()
                    os.fsync(w.fileno())
                if tmp_file.stat().st_size != written or written != item.size:
                    raise BundleError(f'Size mismatch after writing {item.rel}.')
                os.replace(tmp_file, dest)
            except BaseException:
                tmp_file.unlink(missing_ok=True)      # no `.tmp` is left on any error
                raise
            done += written
            progress(done, total, item.rel)
