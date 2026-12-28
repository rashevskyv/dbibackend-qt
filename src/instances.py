"""Several DBI Backend Qt windows at once.

No Qt here, so it is unit-tested directly.
- `Instance`: one running window. It owns a slot number (the lowest free one, held by a file lock)
  and a registry entry {pid, slot, server, active, mcp_port} that other windows read.
- `ExclusiveLock`: an OS file lock. The OS frees it when the process ends, even after a crash,
  so a dead window never blocks a card, a port or the USB cable.
- `live_instances` and `forward`: give the paths of a double-clicked file to the window that was
  active last (the next one if it does not answer).
"""
import json
import os
import sys
import time
from pathlib import Path
from typing import Callable, List, Optional

MAX_SLOTS = 99


def state_dir() -> Path:
    """Registry and lock files. DBIQT_STATE_DIR moves it (tests, two real processes in a test)."""
    forced = os.environ.get('DBIQT_STATE_DIR')
    if forced:
        return Path(forced)
    base = os.environ.get('APPDATA') if sys.platform == 'win32' else None
    return (Path(base) / 'dbibackend-qt' if base else Path.home() / '.dbibackend-qt') / 'state'


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == 'win32':
        import ctypes
        kernel = ctypes.windll.kernel32
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x1000, False, pid)          # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(kernel.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


class ExclusiveLock:
    """A non-blocking exclusive lock on <state>/locks/<name>.lock, held until release() or the process ends."""

    def __init__(self, name: str, base: Optional[Path] = None):
        self.path = (base or state_dir()) / 'locks' / f'{name}.lock'
        self._file = None

    @property
    def held(self) -> bool:
        return self._file is not None

    def acquire(self) -> bool:
        if self._file is not None:
            return True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            f = open(self.path, 'a+b')
        except OSError:
            return False
        try:
            f.seek(0)
            if sys.platform == 'win32':
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            return False
        self._file = f
        return True

    def release(self):
        f, self._file = self._file, None
        if f is None:
            return
        try:
            f.seek(0)
            if sys.platform == 'win32':
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        f.close()


def lock_is_free(name: str, base: Optional[Path] = None) -> bool:
    lock = ExclusiveLock(name, base)
    free = lock.acquire()
    lock.release()
    return free


class Instance:
    """This process in the registry."""

    def __init__(self, base: Optional[Path] = None):
        self.base = base or state_dir()
        self.pid = os.getpid()
        self.server_name = f'dbibackend_qt_{self.pid}'
        self.mcp_port = 0
        self.slot = 0
        self._slot_lock: Optional[ExclusiveLock] = None
        for n in range(1, MAX_SLOTS + 1):
            lock = ExclusiveLock(f'slot-{n}', self.base)
            if lock.acquire():
                self.slot, self._slot_lock = n, lock
                break
        self.path = self.base / 'instances' / f'{self.pid}.json'
        self.active = time.time()

    def publish(self, **fields):
        for k, v in fields.items():
            setattr(self, k, v)
        entry = {'pid': self.pid, 'slot': self.slot, 'server': self.server_name,
                 'active': self.active, 'mcp_port': self.mcp_port}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix('.tmp')
            tmp.write_text(json.dumps(entry), encoding='utf-8')
            tmp.replace(self.path)
        except OSError as e:
            print(f'[instances] cannot write the registry entry: {e}')

    def touch(self):
        """This window was activated just now: it is the one a double-clicked file goes to."""
        self.publish(active=time.time())

    def remove(self):
        self.path.unlink(missing_ok=True)
        if self._slot_lock is not None:
            self._slot_lock.release()

    def orphan_resume_files(self, folder: Path) -> List[Path]:
        """resume files of slots that no live window holds (a window that crashed)."""
        out = []
        for p in sorted(Path(folder).glob('resume*.dbi')):
            tail = p.stem[len('resume'):]
            n = 1 if not tail else int(tail[1:]) if tail[:1] == '-' and tail[1:].isdigit() else 0
            if n and n != self.slot and lock_is_free(f'slot-{n}', self.base):
                out.append(p)
        return out


def resume_name(slot: int) -> str:
    return 'resume.dbi' if slot <= 1 else f'resume-{slot}.dbi'


def live_instances(base: Optional[Path] = None, exclude_pid: Optional[int] = None) -> List[dict]:
    """Registry entries of running windows, the most recently activated first. Entries of dead pids are deleted."""
    folder = (base or state_dir()) / 'instances'
    out = []
    for p in folder.glob('*.json'):
        try:
            entry = json.loads(p.read_text(encoding='utf-8'))
            pid = int(entry['pid'])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if not pid_alive(pid):
            p.unlink(missing_ok=True)
            continue
        if pid != exclude_pid:
            out.append(entry)
    return sorted(out, key=lambda e: e.get('active', 0), reverse=True)


def forward(text: str, send: Callable[[str, str], bool], base: Optional[Path] = None,
            exclude_pid: Optional[int] = None) -> bool:
    """Give `text` to the live window that was active last; if it does not answer, to the next one."""
    return any(send(e['server'], text) for e in live_instances(base, exclude_pid))
