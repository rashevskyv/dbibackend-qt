"""
Rolling inspection of a card queue (no Qt).

`nxsd inspect --stream` prints `inspect ready`, then one `inspected <json>` line per file, in queue order.
The Roller turns these rows into units while they come in, so the first application can be written while the
engine still reads the other packages:

* a unit (Group) is closed when a file of another application follows, and at the end;
* a file of an application that was already closed becomes its own unit;
* a file already on the card (or scheduled at the same or a higher version) is skipped at once;
* an update or DLC whose base game is neither on the card nor seen yet waits for the end of the inspection.
Files keep the queue order. The Inspector is the one engine process and its reader thread.
"""
import os
import threading
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import sd_engine as eng

READY = 'inspect ready'
DEFAULT_CLUSTER = 32768
NO_ROW = 'The engine did not report this file.'


def cluster_size(card) -> int:
    """Allocation unit of the card's volume (bytes); sizes are rounded up to it."""
    try:
        if os.name == 'nt':
            import ctypes
            root = os.path.splitdrive(os.path.abspath(str(card)))[0] + '\\'
            sectors, per, _free, _total = (ctypes.c_ulong() for _ in range(4))
            if ctypes.windll.kernel32.GetDiskFreeSpaceW(root, ctypes.byref(sectors), ctypes.byref(per),
                                                        ctypes.byref(_free), ctypes.byref(_total)):
                return max(512, sectors.value * per.value)
        else:
            return max(512, os.statvfs(card).f_frsize)
    except (OSError, AttributeError, ValueError):
        pass
    return DEFAULT_CLUSTER


def _is_base(t: dict) -> bool:
    # The engine writes the CNMT type as hex: 0x80 application, 0x81 patch, 0x82 add-on content.
    return str(t.get('type') or '0x80').lower() == '0x80'


def _app(t: dict) -> str:
    return str(t.get('application_id') or t.get('title_id')).lower()


def make_group(items: List[Tuple[Path, List[dict]]], unit: int) -> eng.Group:
    g = eng.Group()
    for path, titles in items:
        g.files.append(path)
        own = {}
        for t in titles:
            own[(str(t.get('title_id')).lower(), t.get('version'))] = int(t.get('size') or 0)
            g.apps.add(_app(t))
        g.file_bytes[path.name] = max(1, sum(own.values()))
        g.titles.update(own)
    g.raw = sum(g.titles.values())
    g.size = sum(-(-s // unit) * unit for s in g.titles.values())
    return g


class Roller:
    """Rows in queue order in, events out: ('unit', Group) | ('skip', name, by) | ('fail', name, why).
    `by` is '' for a file that the card holds, else the queue file that holds the same or a newer version."""

    def __init__(self, have: Dict[str, int], unit: int = DEFAULT_CLUSTER):
        self.have = {str(k).lower(): int(v or 0) for k, v in have.items()}   # title id -> version: card and scheduled
        self.unit = max(1, unit)
        self.items: List[Tuple[Path, List[dict]]] = []     # the open group
        self.apps: set = set()
        self.bases: set = set()                            # applications whose base title was seen
        self.waiting: List[Tuple[Path, dict]] = []
        self.by: Dict[str, str] = {}                       # title id -> the queue file that schedules it

    def _close(self, out: list):
        if self.items:
            out.append(('unit', make_group(self.items, self.unit)))
        self.items, self.apps = [], set()

    def _covered(self, titles: List[dict]) -> Optional[str]:
        """None: something is new. '' : the card holds it all. Else the queue file that holds a title of it."""
        ids = [str(t.get('title_id')).lower() for t in titles]
        if not titles or any(self.have.get(i, -1) < (t.get('version') or 0) for i, t in zip(ids, titles)):
            return None
        return next((self.by[i] for i in ids if i in self.by), '')

    def feed(self, path: Path, row, final: bool = False) -> list:
        out: list = []
        if not isinstance(row, dict):
            return [('fail', path.name, NO_ROW)]
        if not row.get('ok'):
            return [('fail', path.name, str(row.get('error') or 'The package cannot be read.'))]
        titles = [t for t in row.get('titles') or [] if isinstance(t, dict)]
        by = self._covered(titles)
        if by is not None:
            return [('skip', path.name, by)]
        apps = {_app(t) for t in titles}
        has_base = any(_is_base(t) for t in titles)
        if has_base:
            self.bases.update(a for t in titles if _is_base(t) for a in [_app(t)])
        joins = bool(apps & self.apps)
        if not joins and not has_base and not final and not all(
                a in self.bases or a in self.have for a in apps):
            self.waiting.append((path, row))          # its base game is not known yet
            return out
        if not joins:
            self._close(out)
        self.items.append((path, titles))
        self.apps |= apps
        for t in titles:                               # scheduled: a lower version of it later is skipped
            tid = str(t.get('title_id')).lower()
            if (t.get('version') or 0) > self.have.get(tid, -1) or tid not in self.by:
                self.by[tid] = path.name
            self.have[tid] = max(self.have.get(tid, -1), t.get('version') or 0)
        return out

    def finish(self) -> list:
        out: list = []
        waiting, self.waiting = self.waiting, []
        for path, row in waiting:
            out += self.feed(path, row, final=True)
        self._close(out)
        return out


class Inspector:
    """One `inspect --stream` process. Rows reach `on_row(index, row)` in queue order (a late row waits for
    the ones before it); `on_end(self)` runs once when the process has ended."""

    def __init__(self, cmd: List[str], files: List[Path], on_row: Callable, on_end: Callable):
        self.run = eng.EngineRun(cmd)
        self.files, self.on_row, self.on_end = files, on_row, on_end
        self.index = {os.path.normcase(os.path.abspath(str(f))): i for i, f in enumerate(files)}
        self.rows: Dict[int, dict] = {}
        self.next = 0                      # the next file that is handed on
        self.seen = 0
        self.ready = False
        self.closed = False                # we ended it (Stop, abort, a failure): the files left stay queued
        self.rc: Optional[int] = None
        self.settled = threading.Event()   # `ready` was printed, or the process ended
        self.ended = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _line(self, line: str):
        text = line.strip()
        if text == READY:
            self.ready = True
            self.settled.set()
            return
        row = eng.parse_inspected(text)
        if row is None or not self.ready:
            return
        i = self.index.get(os.path.normcase(os.path.abspath(str(row.get('file', '')))))
        if i is None or i in self.rows:
            i = next((k for k in range(len(self.files)) if k not in self.rows), None)   # in order
        if i is None:
            return
        self.rows[i] = row
        self.seen += 1
        while self.next in self.rows:
            self.on_row(self.next, self.rows[self.next])
            self.next += 1

    def _run(self):
        try:
            self.rc = self.run.run(self._line)
        except Exception as error:
            self.rc = -1
            self.run._lines.append(f'{type(error).__name__}: {error}')
        self.settled.set()
        if self.closed:
            self.ended.set()
            return
        if self.ready:
            for i in range(len(self.files)):    # rows that never came: the engine stopped
                if i not in self.rows:
                    self.rows[i] = None
            while self.next in self.rows:
                self.on_row(self.next, self.rows[self.next])
                self.next += 1
        self.ended.set()
        self.on_end(self)

    def reason(self) -> str:
        lines = self.run.lines
        return f'exit {self.rc}: {lines[-1]}' if lines else f'exit {self.rc}'

    def close(self):
        self.closed = True
        self.run.kill()
        self.thread.join()
