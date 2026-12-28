"""
The NAND and SD storage bars of the cable mode (SwitchStorageWidget), fed by the "SD in PC" mode.

SD: total and free of the card drive from shutil.disk_usage, read in a background thread (a stat on a busy
card can hang) at card read, after every finished application and about every 5 s while a write runs.
NAND: `nand_user` {"total", "free"} of the engine's probe report, read when the card is read. Installing to the
card does not change it, and no engine process is started for the bars. Null or an old engine: the NAND bar
shows "--", the way the cable mode shows a console that sent nothing.
"""
import json
import shutil
import threading
import time
from pathlib import Path
from typing import Callable, Optional, Tuple

from PyQt6.QtCore import QObject, pyqtSignal

EVERY = 5.0      # seconds between two disk reads while a write runs


def read_nand(probe_json: Path) -> Optional[Tuple[int, int]]:
    """(free, total) of the console's user NAND from the probe report, or None."""
    try:
        data = json.loads(Path(probe_json).read_text(encoding='utf-8-sig', errors='replace'))
        nand = data.get('nand_user')
        free, total = int(nand['free']), int(nand['total'])
        return (free, total) if total > 0 and 0 <= free <= total else None
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


class SdStorage(QObject):
    loaded = pyqtSignal(str, object, object, bool)       # card, (free, total) or None, nand or None, nand was read

    def __init__(self, main_window, probe_file: Callable[[], Path]):
        super().__init__(main_window)
        self.mw = main_window
        self.probe_file = probe_file
        self.card = ''
        self.sd: Optional[Tuple[int, int]] = None
        self.nand: Optional[Tuple[int, int]] = None
        self.running = False                              # a read is under way (set and cleared on the main thread)
        self.again = False                                # ... and the report of the engine is wanted after it
        self.last = 0.0
        self.units_done = 0
        self.loaded.connect(self._apply)

    @property
    def bars(self):
        return self.mw.storage_bars

    def _sd_mode(self) -> bool:
        return self.mw.mode_switch.mode() == 'sd'

    def select(self, card: str):
        """Another card is chosen: its drive now, the NAND after the next read."""
        if card != self.card:
            self.card, self.sd, self.nand = card, None, None
            self.show()
        if card:
            self.refresh()

    def refresh(self, nand: bool = False):
        """Read the drive (and the probe report) off the main thread. One read at a time."""
        card = self.card
        if not card:
            return
        if self.running:
            self.again = self.again or nand
            return
        self.running = True
        self.last = time.monotonic()
        probe = self.probe_file() / 'probe.json'

        def look():
            try:
                u = shutil.disk_usage(card)
                sd = (u.free, u.total)
            except OSError:
                sd = None                                 # the card is gone
            self.loaded.emit(card, sd, read_nand(probe) if nand else None, nand)
        threading.Thread(target=look, daemon=True).start()

    def _apply(self, card, sd, nand, nand_read):
        self.running = False
        if card != self.card:
            if self.card:
                self.refresh(self.again)
            return
        if sd is None:
            self.clear()
            return
        self.sd = sd
        if nand_read:
            self.nand = nand
        self.show()
        if self.again:
            self.again = False
            self.refresh(nand=True)

    def show(self):
        if not self._sd_mode():
            return
        (sd_free, sd_total), (nand_free, nand_total) = self.sd or (0, 0), self.nand or (0, 0)
        self.bars.set_storage_info(nand_free, nand_total, sd_free, sd_total)

    def clear(self):
        """The card is gone: the bars go away as after a disconnect in the cable mode."""
        self.sd = self.nand = None
        self.card = ''
        self.again = False
        if self._sd_mode():
            self.bars.set_storage_info(0, 0, 0, 0)
            self.bars.clear_projection()

    def queue(self, job, remaining: int):
        """A queue runs: the rest of it as the planned part of the SD bar; the drive again after each unit."""
        if not self._sd_mode():
            return
        card = getattr(job, 'card', self.card)
        if card != self.card:
            self.select(card)
        self.bars.set_projection(0, max(0, remaining))
        if getattr(job, 'units_done', 0) != self.units_done or time.monotonic() - self.last >= EVERY:
            self.units_done = getattr(job, 'units_done', 0)
            self.refresh()

    def finished(self):
        self.units_done = 0
        if self._sd_mode():
            self.bars.clear_projection()
        self.refresh()

    def leave(self):
        """Back to the cable mode: what the console sent last, or empty bars."""
        s = self.mw.server_manager.session
        self.bars.clear_projection()
        self.bars.set_storage_info(s.nand_free, getattr(s, 'nand_total', 0), s.sd_free, getattr(s, 'sd_total', 0))
