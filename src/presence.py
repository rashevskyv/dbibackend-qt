"""
Which queue files are missing, found off the GUI thread. A stat on a sleeping or slow disk can block for
minutes, so the window never asks the disk: QueueManager.gone holds the answer of the last background check
(a file that was not checked yet counts as present).
"""
import threading
from pathlib import Path
from typing import Iterable, Set

from PyQt6.QtCore import QObject, pyqtSignal


def find_missing(paths: Iterable[Path]) -> Set[Path]:
    gone = set()
    for p in paths:
        try:
            if not p.exists():
                gone.add(p)
        except OSError:
            gone.add(p)
    return gone


class PresenceCheck(QObject):
    """One check at a time; asking again while one runs repeats it once more when it ends."""
    finished = pyqtSignal(object)           # set of missing paths, delivered on the GUI thread

    def __init__(self, paths_now, parent=None):
        super().__init__(parent)
        self.paths_now = paths_now          # called on the GUI thread: the paths to look at
        self.running = False
        self.again = False
        self.finished.connect(self._end)

    def ask(self):
        if self.running:
            self.again = True
            return
        self.running = True
        paths = list(self.paths_now())
        threading.Thread(target=lambda: self.finished.emit(find_missing(paths)), daemon=True,
                         name='presence').start()

    def _end(self, missing):
        self.running = False
        self.on_result(missing)
        if self.again:
            self.again = False
            self.ask()

    on_result = staticmethod(lambda missing: None)       # set by the owner
