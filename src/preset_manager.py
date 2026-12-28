"""
Preset and Batch File Operations for DBI Backend.
Handles saving and loading .dbi JSON presets and .bat batch export.
"""
import os
import re
import sys
import json
from pathlib import Path
from typing import Optional
from datetime import datetime

from PyQt6.QtWidgets import QFileDialog, QMessageBox
from PyQt6.QtCore import Qt

from . import release_queue
from .release_analyzer import PACKAGE_EXT, Game, parse_package


class PresetManager:
    """Manages preset file loading/saving and batch script generation."""

    def __init__(self, main_window, file_manager):
        self.main_window = main_window
        self.file_manager = file_manager
        self.presets_dir = self._get_presets_directory()

    @staticmethod
    def _get_presets_directory() -> Path:
        if getattr(sys, 'frozen', False):
            base_dir = Path(sys.executable).parent
        else:
            base_dir = Path(__file__).parent.parent
        if base_dir.name == 'src':
            base_dir = base_dir.parent
        presets_dir = base_dir / 'presets'
        presets_dir.mkdir(exist_ok=True)
        return presets_dir

    def save_file_list_as_batch(self):
        fm = self.file_manager
        if not fm.file_list:
            return
        path, _ = QFileDialog.getSaveFileName(self.main_window, "Batch", "", "Batch (*.bat)")
        if path:
            checked = [
                fm.file_list[it.text(1)]
                for it in fm.iter_checked_items()
                if it.text(1) in fm.file_list
            ]
            if not checked:
                QMessageBox.warning(self.main_window, "No Selection", "None checked.")
                return
            try:
                with open(path, 'w', encoding='utf-8') as f:
                    f.write('@echo off\n')
                    f.write('dbi_backend.exe -- files ^\n')
                    for p in checked:
                        f.write(f'"{p}" ^\n')
                self.main_window.log('success', f'Saved batch: {path}')
            except Exception as e:
                self.main_window.log('error', f'Error: {e}')

    def save_preset(self):
        fm = self.file_manager
        if not fm.file_list:
            return
        default_dir = self.main_window.config.get('last_preset_directory', str(self.presets_dir))
        path, _ = QFileDialog.getSaveFileName(
            self.main_window, "Save Preset", default_dir, "DBI Presets (*.dbi)"
        )
        if path:
            self.main_window.config.set('last_preset_directory', str(Path(path).parent))
            try:
                with open(path, 'w', encoding='utf-8') as f:
                    json.dump(self._blob(Path(path).stem), f, indent=2)
                self.main_window.update_presets_menu()
                self.main_window.log('success', f'Saved preset: {Path(path).name}')
            except Exception as e:
                self.main_window.log('error', f'Error: {e}')

    def _files(self) -> list:
        fm = self.file_manager
        from .widgets import FILE_PATH_ROLE
        data = []
        for item in fm.iter_file_items():
            p_str = item.data(5, FILE_PATH_ROLE)
            if p_str:
                rec = fm.queue.files[Path(p_str)]
                data.append({
                    "name": item.text(1),
                    "path": p_str,
                    "checked": fm.is_item_checked(item),
                    "folder": str(rec.folder_path) if rec.folder_path else None,
                    "target": item.data(3, Qt.ItemDataRole.UserRole) or 0,
                })
        return data

    def _blob(self, name: str) -> dict:
        return {"name": name, "created_at": datetime.now().isoformat(), "files": self._files(),
                "releases": release_queue.to_preset(self.file_manager)}

    @staticmethod
    def _smart(files: list, release_folders: set) -> list:
        """Smart loading (Presets menu): the package rows of one title ID load as one smart entry
        {"path": their folder, "game", "tid", "parts": kinds saved, "prefer": file names saved,
        "target"}, so a newer update or new DLC in that folder joins and the saved base stays.
        Load as files: rows without a title ID in the name, rows of a release folder, games with
        an unticked row, games spread over two drives."""
        def pkg_of(e):
            ok = isinstance(e, dict) and isinstance(e.get("path"), str) and e["path"] and "game" not in e
            return parse_package(Path(e["path"]).name) if ok else None

        def in_release(e):
            return bool(e.get("folder")) and Path(e["folder"]).resolve() in release_folders

        groups = {}
        for e in files:
            pkg = pkg_of(e)
            if pkg and pkg.tid is not None and not in_release(e):
                groups.setdefault(pkg.game_tid, []).append(e)
        out, done = [], set()
        for e in files:
            pkg = pkg_of(e)
            rows = groups.get(pkg.game_tid) if pkg and pkg.tid is not None else None
            if not rows or not any(r is e for r in rows):
                out.append(e)
                continue
            if pkg.game_tid in done:
                continue
            done.add(pkg.game_tid)
            pkgs = [pkg_of(r) for r in rows]
            try:
                path = os.path.commonpath([str(Path(r["path"]).parent) for r in rows])
            except ValueError:
                path = None
            if not path or not all(r.get("checked", True) for r in rows):
                out += rows
                continue
            base = next((i for i, p in enumerate(pkgs) if p.kind == 'base'), 0)
            # "AM2R_0100414d32524e00.nsp" -> "AM2R"
            game = re.split(r'[\s_]*[0-9A-Fa-f]{16}', Game(pkg.game_tid, '', pkgs[base]).name)[0]
            out.append({"path": path, "game": game.rsplit('.', 1)[0] if game.lower().endswith(PACKAGE_EXT) else game,
                        "tid": f'{pkg.game_tid:016X}', "parts": sorted({p.kind for p in pkgs}),
                        "prefer": [p.name for p in pkgs], "target": rows[base].get("target", 0)})
        return out

    # Resume after a crash, power loss, reboot or a console that fell asleep:
    # the live queue is mirrored to resume.dbi. Installed rows are unchecked by
    # the session, so the checked rows in it are exactly what is still to do.
    # Every window has its own resume file (slot 1: resume.dbi, slot 2: resume-2.dbi, ...), so a window
    # never offers or overwrites the queue of another live window.
    slot = 1

    @property
    def resume_path(self) -> Path:
        from .instances import resume_name
        return self.presets_dir.parent / resume_name(self.slot)

    def autosave(self):
        files = self._files()
        releases = release_queue.to_preset(self.file_manager)
        if (files, releases) == getattr(self, '_last_autosave', None):
            return
        tmp = self.resume_path.with_suffix('.tmp')
        try:
            tmp.write_text(json.dumps({"name": "resume", "created_at": datetime.now().isoformat(), "files": files,
                                       "releases": releases}, indent=2), encoding='utf-8')
            tmp.replace(self.resume_path)  # atomic: a power cut never leaves half a file
            self._last_autosave = (files, releases)
        except OSError as e:
            print(f'[resume] autosave failed: {e}')

    def pending_resume_count(self, path: Optional[Path] = None) -> int:
        try:
            files = json.loads((path or self.resume_path).read_text(encoding='utf-8'))['files']
            return sum(1 for e in files if e.get('checked', True) and Path(e['path']).exists())
        except (OSError, ValueError, KeyError, TypeError):
            return 0

    def load_preset(self, path: Optional[Path] = None):
        if not path:
            default_dir = self.main_window.config.get('last_preset_directory', str(self.presets_dir))
            s, _ = QFileDialog.getOpenFileName(
                self.main_window, "Load Preset", default_dir, "DBI Presets (*.dbi);;All Files (*)"
            )
            if s:
                path = Path(s)
                self.main_window.config.set('last_preset_directory', str(path.parent))
        if not path:
            return None
        if not path.exists():
            self.main_window.log('error', f'Preset not found: {path}')
            return {'error': f'Preset not found: {path}'}
        missing = []
        if path.exists():
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    d = json.load(f)
                raw_files = d["files"] if (isinstance(d, dict) and "files" in d and isinstance(d["files"], list)) else []
                releases = d.get("releases") if isinstance(d, dict) else None
                # rows of a smart preset game: their folder row is named after the game, not a real folder
                game_rows = {Path(k).resolve() for k, v in releases.items()
                             if isinstance(v, dict) and '_source' in v} if isinstance(releases, dict) else set()
                if self.main_window.config.get('smart_preset_load', False) and path.resolve() != self.resume_path.resolve():
                    release_folders = {Path(k).resolve() for k in releases} if isinstance(releases, dict) else set()
                    raw_files = self._smart(raw_files, release_folders)
                fm = self.file_manager
                fm.clear_file_list()
                for entry in raw_files:
                    if not isinstance(entry, dict):
                        continue
                    raw_path = entry.get("path")
                    if not isinstance(raw_path, str) or not raw_path:
                        continue
                    p = Path(raw_path)
                    if not p.exists():
                        missing.append(raw_path)
                        continue
                    p = p.resolve()
                    if isinstance(entry.get("game"), str) and p.is_dir():
                        # smart entry {"path": library folder, "game": "Animal Crossing"}
                        key = release_queue.add_game(fm, p, entry["game"], entry=entry)
                        target = entry.get("target", 0)
                        if key and target in (1, 2):
                            for f in fm.queue.folders[key].files:
                                if f.suffix.lower() in PACKAGE_EXT:
                                    fm.queue.files[f].target = fm.file_targets[f.name] = target
                        continue
                    if p.is_dir():
                        fm.queue.add_folder_hierarchical(p, fm.queue.scan_folder(p))
                        continue
                    folder_value = entry.get("folder")
                    folder = Path(folder_value).resolve() if folder_value else None
                    if folder and (folder in game_rows or folder.is_dir() and p.is_relative_to(folder)):
                        fm.queue.add_folder_hierarchical(folder, [p])
                    else:
                        fm.queue.add_flat_files([p])
                    rec = fm.queue.files[p]
                    rec.checked = bool(entry.get("checked", True))
                    target = entry.get("target", 0)
                    rec.target = target if target in (0, 1, 2) else 0
                    fm.file_targets[rec.name] = rec.target
                release_queue.restore(fm, releases)
                fm.queue.recompute_conflicts()
                fm.update_file_list()
                fm.preset_loaded = True
                self.main_window.log('info', f'Loaded preset: {path.name}')
                if missing:
                    self.main_window.log('warning', f'{len(missing)} file(s) of the preset are missing')
                return {'queue_files': len(fm.queue.files), 'checked_files': sum(r.checked for r in fm.queue.files.values()),
                        'missing': missing}
            except Exception as e:
                self.main_window.log('error', f'Error loading preset: {e}')
                return {'error': f'Error loading preset: {e}'}

    def delete_preset(self):
        default_dir = self.main_window.config.get('last_preset_directory', str(self.presets_dir))
        s, _ = QFileDialog.getOpenFileName(
            self.main_window, "Delete", default_dir, "DBI Presets (*.dbi)"
        )
        if s:
            try:
                Path(s).unlink()
                self.main_window.update_presets_menu()
                self.main_window.log('info', f'Deleted: {Path(s).name}')
            except Exception as e:
                self.main_window.log('error', f'Error: {e}')
