"""A release folder through the real add pipeline, the queue row action and presets."""
import sys
from pathlib import Path

from PyQt6.QtWidgets import QApplication, QFileDialog, QStyleOptionViewItem

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.main_window import MainWindow
from src.folder_dialog import FolderModeDialog
from src.release_dialog import ReleaseDialog
from src import release_queue

BASE = 'Game [0100B7C00933A000][v0].nsp'
UPD4 = 'Game [0100B7C00933A800][v262144].nsp'
UPD2 = 'Game [0100B7C00933A800][v131072].nsp'
TID = 0x0100B7C00933A000
MOD = 'Russian Translation'


def make_release(root: Path) -> Path:
    rel = root / 'Pikmin'
    for r in (BASE, UPD4, f'{MOD}/{UPD2}', f'{MOD}/atmosphere/contents/0100B7C00933A000/romfs/a.bin'):
        (rel / r).parent.mkdir(parents=True, exist_ok=True)
        (rel / r).write_bytes(b'x' * 64)
    return rel


def names(fm, folder):
    return [p.name for p in fm.queue.folders[folder.resolve()].files]


def test_release_add_edit_and_preset(monkeypatch, tmp_path):
    app = QApplication.instance() or QApplication(sys.argv)
    win = MainWindow()
    fm = win.file_manager
    folder = make_release(tmp_path)
    asked = []

    def fake_ask(rel, choice, title, parent=None, allow_plain=True):
        asked.append(allow_plain)
        return ReleaseDialog.SMART, choice

    monkeypatch.setattr(ReleaseDialog, 'ask', fake_ask)
    monkeypatch.setattr(FolderModeDialog, 'ask_mode', lambda *a, **kw: (_ for _ in ()).throw(AssertionError('old dialog')))
    fm.ingest_paths([folder])
    # one mod: ticked by default, so its update replaces the newer one; its files follow as one tar
    bundle = f'Game - {MOD}.kefir-sd.tar'
    assert names(fm, folder) == [BASE, UPD2, bundle]
    with fm.file_list[bundle].open('rb') as f:   # what the USB handler serves
        assert f.read(512)[:len('atmosphere/')] in (b'atmosphere/', b'./PaxHeade')
    assert fm.file_list[bundle].stat().st_size % 512 == 0
    assert fm.file_targets[bundle] == 1   # SD card
    row, tree = fm.item_map[bundle], win.file_tree
    shown = []
    for col in (1, 5):                    # what the row paints; text(1) stays the key
        opt = QStyleOptionViewItem()
        win.progress_delegate.initStyleOption(opt, tree.indexFromItem(row, col))
        shown.append(opt.text)
    assert shown == ['atmosphere/contents/0100B7C00933A000/romfs', str(folder.resolve())] and row.text(1) == bundle

    assert release_queue.can_edit(fm, folder.resolve())
    monkeypatch.setattr(ReleaseDialog, 'ask', lambda rel, choice, *a, **kw: (ReleaseDialog.SMART, {TID: set(), 0: set()}))
    release_queue.edit(fm, folder.resolve())
    assert names(fm, folder) == [BASE, UPD4]
    assert set(fm.file_list) == {BASE, UPD4}   # the tree and the transfer list follow

    preset = tmp_path / 'p.dbi'
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **kw: (str(preset), ''))
    fm.save_preset()
    fm.clear_file_list()
    fm.load_preset(preset)
    assert names(fm, folder) == [BASE, UPD4]
    assert fm.queue.folders[folder.resolve()].choice[TID] == set()
    assert asked == [True]


def test_plain_folder_and_only_packages_use_the_old_path(monkeypatch, tmp_path):
    app = QApplication.instance() or QApplication(sys.argv)
    win = MainWindow()
    fm = win.file_manager
    plain = tmp_path / 'plain'
    plain.mkdir()
    (plain / BASE).write_bytes(b'x')
    folder = make_release(tmp_path)
    monkeypatch.setattr(FolderModeDialog, 'ask_mode', lambda *a, **kw: (FolderModeDialog.MODE_FOLDER, False))
    monkeypatch.setattr(ReleaseDialog, 'ask', lambda rel, choice, *a, **kw: (ReleaseDialog.PLAIN, choice))
    fm.ingest_paths([plain, folder])
    assert names(fm, plain) == [BASE]
    assert sorted(names(fm, folder)) == sorted([BASE, UPD4, UPD2])   # every package, as before
    assert fm.queue.folders[folder.resolve()].release is None

    monkeypatch.setattr(ReleaseDialog, 'ask', lambda *a, **kw: (None, {}))
    fm.clear_file_list()
    fm.ingest_paths([folder])
    assert folder.resolve() not in fm.queue.folders


def test_lone_translation_archives_get_their_own_rows_and_survive_a_preset(monkeypatch, tmp_path):
    """Translations dropped next to the games in one library folder (G:/games): each archive is a
    release of its own, its files go to the microSD as one tar, and a preset brings it back."""
    import zipfile
    app = QApplication.instance() or QApplication(sys.argv)
    win = MainWindow()
    fm = win.file_manager
    lib = tmp_path / 'games'
    lib.mkdir()
    (lib / BASE).write_bytes(b'x' * 64)
    ru = lib / 'Xenoblade_DE_Russian_v1.0.zip'          # <TID>/romfs at the top, no atmosphere/
    with zipfile.ZipFile(ru, 'w') as z:
        z.writestr('0100FF500E34A000/romfs/bdat/gb/a.bdat', b'x')
        z.writestr('SHA256SUMS.txt', b'x')
    dlc = lib / 'xenoblade 2 rus ex.zip'                # romfs.bin of two DLCs of one game
    with zipfile.ZipFile(dlc, 'w') as z:
        z.writestr('atmosphere/contents/0100E95004039001/romfs.bin', b'x')
        z.writestr('atmosphere/contents/0100E95004039002/romfs.bin', b'x')
        z.writestr('ReadMe.txt', b'x')
    monkeypatch.setattr(ReleaseDialog, 'ask', lambda rel, choice, *a, **kw: (ReleaseDialog.SMART, choice))
    fm.ingest_paths([lib / BASE, ru, dlc])
    assert ru.resolve() in fm.queue.folders and dlc.resolve() in fm.queue.folders
    assert names(fm, ru) == ['0100FF500E34A000 - Xenoblade_DE_Russian_v1.0.kefir-sd.tar']
    assert names(fm, dlc) == ['0100E95004038000 - xenoblade 2 rus ex.kefir-sd.tar']   # one game, not two DLCs
    assert BASE in fm.file_list

    preset = tmp_path / 'p.dbi'
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **kw: (str(preset), ''))
    fm.save_preset()
    fm.clear_file_list()
    monkeypatch.setattr(ReleaseDialog, 'ask', lambda *a, **kw: (_ for _ in ()).throw(AssertionError('asked')))
    fm.load_preset(preset)
    assert names(fm, ru) == ['0100FF500E34A000 - Xenoblade_DE_Russian_v1.0.kefir-sd.tar']
    assert names(fm, dlc) == ['0100E95004038000 - xenoblade 2 rus ex.kefir-sd.tar']
    assert BASE in fm.file_list
