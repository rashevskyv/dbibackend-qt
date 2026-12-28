"""A big queue must not be laid out again for every row (a preset of 280 files froze the window)."""
import os
import sys
from pathlib import Path

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PyQt6.QtWidgets import QApplication

from src.main_window import MainWindow
from src.widgets import ProgressDelegate


def test_rebuild_is_linear(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    files = [tmp_path / f'game{i}.nsp' for i in range(80)]
    for f in files:
        f.touch()
    window = MainWindow()
    window.show()
    fm = window.file_manager
    fm.queue.add_flat_files(files)

    calls = []
    original = ProgressDelegate.initStyleOption
    monkeypatch.setattr(ProgressDelegate, 'initStyleOption',
                        lambda self, option, index: (calls.append(1), original(self, option, index))[1])
    fm.update_file_list()
    app.processEvents()

    assert window.file_tree.isVisible()
    assert len(calls) < 80 * 6 * 6          # a few layouts of 80 rows x 6 columns, not one per row
    window.close()
