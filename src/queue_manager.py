"""
Queue Data Model and Conflict Resolution for DBI Backend.
Tracks folders, files, selections, and detects duplicate base name collisions.
"""
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set


SUPPORTED_EXTENSIONS = {'.nsp', '.nsz', '.xci', '.xcz'}

# Status codes
STATUS_QUEUED = 0
STATUS_PROCESS = 1
STATUS_DONE = 2
STATUS_FAILED = 3
STATUS_SKIPPED = 4
STATUS_MISSING = 5
STATUS_CONFLICT = 6


@dataclass
class FileRecord:
    path: Path
    name: str
    size: int
    folder_path: Optional[Path] = None
    target: int = 0
    checked: bool = True
    status: str = "Queued"
    status_code: int = STATUS_QUEUED
    in_conflict: bool = False   # another file with the same name is sent instead
    duplicate_of: Optional[Path] = None


@dataclass
class FolderRecord:
    path: Path
    name: str
    files: List[Path] = field(default_factory=list)
    target: int = 0
    checked: bool = True
    status: str = "Queued"
    status_code: int = STATUS_QUEUED
    release: Any = None   # release_analyzer.Release when added through the release dialog
    choice: Dict[int, Set[str]] = field(default_factory=dict)   # release_choice.Choice
    source: Optional[dict] = None   # smart preset: {"path": library, "game": name, "skip": [...]}

class QueueManager:
    """Manages queue state, folder hierarchy, explicit ordering, and name collision detection."""

    def __init__(self):
        self.folders: Dict[Path, FolderRecord] = {}
        self.files: Dict[Path, FileRecord] = {}
        self.conflicts: Set[str] = set()
        self.order: List[Path] = []
        self.gone: Set[Path] = set()    # missing files by the last background check (see presence.py)

    @staticmethod
    def scan_folder(folder_path: Path, supported_exts: Optional[Set[str]] = None) -> List[Path]:
        """Recursively scan a directory for supported Switch package files."""
        if supported_exts is None:
            supported_exts = SUPPORTED_EXTENSIONS
        found = []
        try:
            for item in folder_path.rglob('*'):
                if item.is_file() and item.suffix.lower() in supported_exts:
                    found.append(item.resolve())
        except Exception:
            pass
        return sorted(found, key=lambda p: p.name.lower())

    def add_flat_files(self, paths: List[Path]) -> int:
        """Add individual files directly as top-level queue entries."""
        added = 0
        for p in paths:
            res = p.resolve()
            if res in self.files:
                continue
            try:
                size = res.stat().st_size if res.exists() else 0
            except Exception:
                size = 0
            added += self.add_prepared_file(res, size)
        return added

    def add_prepared_file(self, path: Path, size: int) -> int:
        """Insert a resolved path with metadata collected by the caller."""
        if path in self.files:
            return 0
        self.files[path] = FileRecord(path=path, name=path.name, size=size)
        if path not in self.order:
            self.order.append(path)
        return 1

    def add_folder_hierarchical(self, folder_path: Path, child_paths: List[Path]) -> int:
        """Add a folder and its child files as a hierarchical queue entry."""
        folder_res = folder_path.resolve()
        if folder_res not in self.folders:
            self.folders[folder_res] = FolderRecord(path=folder_res, name=folder_res.name)
        if folder_res not in self.order:
            self.order.append(folder_res)

        folder_rec = self.folders[folder_res]
        added = 0
        for cp in child_paths:
            c_res = cp.resolve()
            existing = self.files.get(c_res)
            if existing and existing.folder_path not in (None, folder_res):
                continue
            if c_res not in folder_rec.files:
                folder_rec.files.append(c_res)
            if existing:
                existing.folder_path = folder_res
            else:
                try:
                    size = c_res.stat().st_size if c_res.exists() else 0
                except Exception:
                    size = 0
                rec = FileRecord(path=c_res, name=c_res.name, size=size, folder_path=folder_res)
                self.files[c_res] = rec
                added += 1
        return added

    def set_folder_files(self, folder_path: Path, child_paths: List[Path]) -> None:
        """Replace a folder's packages (a new release choice); rows that stay keep their state."""
        folder_rec = self.folders[folder_path]
        keep = [p.resolve() for p in child_paths]
        for old in folder_rec.files:
            if old not in keep:
                self.files.pop(old, None)
        folder_rec.files = []
        self.add_folder_hierarchical(folder_path, keep)
        for p in keep:   # a microSD bundle with the same name may now hold other files
            rec = self.files.get(p)
            if rec and rec.folder_path == folder_path:
                rec.path, rec.size = p, p.stat().st_size

    def remove_path(self, path: Path):
        """Remove a file or folder (and its child files) from the queue."""
        res = path.resolve()
        if res in self.order:
            self.order.remove(res)
        if res in self.folders:
            folder_rec = self.folders.pop(res)
            for cp in folder_rec.files:
                self.files.pop(cp, None)
        elif res in self.files:
            file_rec = self.files.pop(res)
            if file_rec.folder_path and file_rec.folder_path in self.folders:
                folder_rec = self.folders[file_rec.folder_path]
                if res in folder_rec.files:
                    folder_rec.files.remove(res)
                if not folder_rec.files:
                    self.folders.pop(file_rec.folder_path, None)
                    if file_rec.folder_path in self.order:
                        self.order.remove(file_rec.folder_path)

    def move_item(self, path: Path, delta: int) -> bool:
        """Move an item one position, respecting the active/completed prefix."""
        res = path.resolve()
        if res in self.order:
            idx = self.order.index(res)
            return self.reorder_top_level(idx, idx + delta)

        rec = self.files.get(res)
        if rec and rec.folder_path and rec.folder_path in self.folders:
            frec = self.folders[rec.folder_path]
            if res in frec.files:
                idx = frec.files.index(res)
                return self.reorder_child(rec.folder_path, idx, idx + delta)
        return False

    def recompute_conflicts(self) -> Set[str]:
        """
        Resolve base name collisions: the console asks for files by name, so only one
        file per name can be sent. The first existing copy in queue order is sent; the
        other copies get in_conflict + duplicate_of (shown as duplicates, not sent).
        Returns the set of names that had more than one copy.
        """
        ordered: List[Path] = []
        for p in self.order:
            if p in self.folders:
                ordered += self.folders[p].files
            else:
                ordered.append(p)
        seen = set(ordered)
        ordered += [p for p in self.files if p not in seen]
        # a copy that exists on disk wins over a missing one (stable sort keeps queue order)
        ordered.sort(key=lambda p: not (p in self.files and self.files[p].path not in self.gone))

        winner: Dict[str, Path] = {}
        self.conflicts = set()
        for p in ordered:
            rec = self.files.get(p)
            if rec is None:
                continue
            if rec.name in winner:
                rec.in_conflict = True
                rec.duplicate_of = winner[rec.name]
                self.conflicts.add(rec.name)
            else:
                winner[rec.name] = p
                rec.in_conflict = False
                rec.duplicate_of = None
        return self.conflicts

    def get_transfer_file_list(self) -> Dict[str, Path]:
        """
        Returns an ordered mapping of {name: path} for all valid, non-duplicate files.
        Order strictly follows self.order and folder hierarchy.
        Duplicate copies (in_conflict) are left out; their first copy is sent.
        """
        result: Dict[str, Path] = {}
        for p in self.order:
            if p in self.folders:
                folder_rec = self.folders[p]
                for cp in folder_rec.files:
                    rec = self.files.get(cp)
                    if rec and not rec.in_conflict and rec.path not in self.gone:
                        result[rec.name] = rec.path
            elif p in self.files:
                rec = self.files[p]
                if rec.folder_path is None and not rec.in_conflict and rec.path not in self.gone:
                    result[rec.name] = rec.path

        for rec in self.files.values():
            if rec.name not in result and not rec.in_conflict and rec.path not in self.gone:
                result[rec.name] = rec.path

        return result

    def get_checked_file_list(self) -> Dict[str, Path]:
        """
        Returns an ordered mapping of {name: path} for checked, non-conflicting files.
        Order strictly follows self.order and folder hierarchy.
        """
        result: Dict[str, Path] = {}
        for p in self.order:
            if p in self.folders:
                folder_rec = self.folders[p]
                for cp in folder_rec.files:
                    rec = self.files.get(cp)
                    if rec and rec.checked and not rec.in_conflict and rec.path not in self.gone:
                        result[rec.name] = rec.path
            elif p in self.files:
                rec = self.files[p]
                if rec.folder_path is None and rec.checked and not rec.in_conflict and rec.path not in self.gone:
                    result[rec.name] = rec.path

        for rec in self.files.values():
            if rec.checked and rec.name not in result and not rec.in_conflict and rec.path not in self.gone:
                result[rec.name] = rec.path

        return result

    def clear(self):
        """Clear all folders and files from the queue."""
        self.folders.clear()
        self.files.clear()
        self.conflicts.clear()
        self.order.clear()
        self.gone.clear()

    def _is_active_or_done(self, p: Path) -> bool:
        if p in self.files:
            return self.files[p].status_code in (STATUS_PROCESS, STATUS_DONE)
        if p in self.folders:
            folder_rec = self.folders[p]
            return any(
                self.files.get(cp) and self.files[cp].status_code in (STATUS_PROCESS, STATUS_DONE)
                for cp in folder_rec.files
            )
        return False

    def _file_active_or_done(self, p: Path) -> bool:
        rec = self.files.get(p)
        return bool(rec and rec.status_code in (STATUS_PROCESS, STATUS_DONE))

    @staticmethod
    def _frozen_len(seq, is_frozen) -> int:
        """The leading run of installing or installed rows; nothing is moved into it."""
        n = 0
        while n < len(seq) and is_frozen(seq[n]):
            n += 1
        return n

    @classmethod
    def _can_move(cls, seq, from_idx: int, to_idx: int, is_frozen) -> bool:
        """A row that is not installing or installed may leave the frozen prefix (a failed
        or skipped game sitting between finished ones) but only to land after it."""
        if is_frozen(seq[from_idx]):
            return False
        frozen = cls._frozen_len(seq, is_frozen)
        if from_idx < frozen:
            frozen -= 1  # the prefix is one row shorter once this row is out of it
        return to_idx >= frozen

    @classmethod
    def _to_next(cls, seq: list, chosen: List[Path], is_frozen) -> bool:
        """Put the chosen rows (queue order kept) right after the frozen prefix."""
        chosen_set = set(chosen)
        movable = [p for p in seq if p in chosen_set and not is_frozen(p)]
        if not movable:
            return False
        rest = [p for p in seq if p not in set(movable)]
        frozen = cls._frozen_len(rest, is_frozen)
        new = rest[:frozen] + movable + rest[frozen:]
        if new == seq:
            return False
        seq[:] = new
        return True

    def sort_by(self, column: str, descending: bool = False, status_mode: int = 0) -> bool:
        """Sort the queue by 'name', 'size', 'target', 'status' or 'path'. Installing and
        installed rows keep their places (frozen prefix); folder children sort inside
        their folder. Equal keys keep their queue order.

        'status' ignores the frozen prefix and `descending`; `status_mode` (0..3) picks the order.
        In progress is always first. Modes 0/1: unchecked rows last; 2/3: unchecked rows right
        after the in-progress ones. Modes 0/2: queued before done; 1/3: done before queued."""
        def rec(p):
            return self.files.get(p) or self.folders[p]

        def children(p):
            return [self.files[c] for c in self.folders[p].files if c in self.files]

        def code(r):
            return STATUS_CONFLICT if r.in_conflict else r.status_code

        queued_first = status_mode in (0, 2)
        unchecked_top = status_mode >= 2

        def state_rank(c):  # in progress, then queued/done in the chosen order, then the rest
            if c == STATUS_PROCESS:
                return 0
            if c == STATUS_QUEUED:
                return 1 if queued_first else 2
            if c == STATUS_DONE:
                return 2 if queued_first else 1
            return 3 + c

        def status(p):
            if p in self.folders:
                rank = min((state_rank(code(r)) for r in children(p)), default=3)
                checked = any(r.checked for r in children(p))
            else:
                rank, checked = state_rank(code(self.files[p])), self.files[p].checked
            if rank == 0:
                return 0, 0
            first_group = (not checked) if unchecked_top else checked
            return (1 if first_group else 2), rank

        key = {
            'name': lambda p: rec(p).name.lower(),
            'size': lambda p: sum(r.size for r in children(p)) if p in self.folders else self.files[p].size,
            'target': lambda p: rec(p).target,
            'status': status,
            'path': lambda p: str(p).lower(),
        }[column]

        def sort_tail(seq, is_frozen) -> bool:
            frozen = 0 if column == 'status' else self._frozen_len(seq, is_frozen)
            descending_ = descending and column != 'status'
            new = seq[:frozen] + sorted(seq[frozen:], key=key, reverse=descending_)
            if new == seq:
                return False
            seq[:] = new
            return True

        changed = sort_tail(self.order, self._is_active_or_done)
        for folder in self.folders.values():
            changed = sort_tail(folder.files, self._file_active_or_done) or changed
        return changed

    def reorder_top_level(self, from_idx: int, to_idx: int) -> bool:
        n = len(self.order)
        if from_idx < 0 or from_idx >= n or to_idx < 0 or to_idx >= n:
            return False
        if from_idx == to_idx:
            return False
        if not self._can_move(self.order, from_idx, to_idx, self._is_active_or_done):
            return False
        item = self.order.pop(from_idx)
        self.order.insert(to_idx, item)
        return True

    def reorder_child(self, folder_path: Path, from_idx: int, to_idx: int) -> bool:
        folder = self.folders.get(folder_path.resolve())
        if not folder:
            return False
        files = folder.files
        n = len(files)
        if from_idx < 0 or from_idx >= n or to_idx < 0 or to_idx >= n:
            return False
        if from_idx == to_idx:
            return False
        if not self._can_move(files, from_idx, to_idx, self._file_active_or_done):
            return False
        item = files.pop(from_idx)
        files.insert(to_idx, item)
        return True

    def move_top_level_to_next(self, paths: List[Path]) -> bool:
        """Move specified top-level items to immediately follow active/completed items."""
        return self._to_next(self.order, [p.resolve() for p in paths], self._is_active_or_done)

    def move_child_items_to_next(self, folder_path: Path, child_paths: List[Path]) -> bool:
        """Move specified child items in a folder to immediately follow active/completed items in that folder."""
        folder = self.folders.get(folder_path.resolve())
        if not folder:
            return False
        return self._to_next(folder.files, [p.resolve() for p in child_paths], self._file_active_or_done)

    def reorder_dragged_path(
        self,
        src_path: Path,
        is_child: bool,
        parent_path: Optional[Path],
        tgt_path: Optional[Path],
        after: bool = False
    ) -> bool:
        if is_child:
            if not parent_path or not tgt_path:
                return False
            folder = self.folders.get(parent_path.resolve())
            if not folder:
                return False
            src_res = src_path.resolve()
            tgt_res = tgt_path.resolve()
            if src_res not in folder.files or tgt_res not in folder.files:
                return False
            from_idx = folder.files.index(src_res)
            target_pos = folder.files.index(tgt_res)
            insert_pos = target_pos + 1 if after else target_pos
            if from_idx < insert_pos:
                insert_pos -= 1
            return self.reorder_child(parent_path, from_idx, insert_pos)
        else:
            src_res = src_path.resolve()
            if src_res not in self.order:
                return False
            from_idx = self.order.index(src_res)
            if tgt_path is None:
                insert_pos = len(self.order) - 1
            else:
                tgt_res = tgt_path.resolve()
                if tgt_res not in self.order:
                    return False
                target_pos = self.order.index(tgt_res)
                insert_pos = target_pos + 1 if after else target_pos
                if from_idx < insert_pos:
                    insert_pos -= 1
            return self.reorder_top_level(from_idx, insert_pos)
