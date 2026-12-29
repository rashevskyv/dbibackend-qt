"""
SD card mode UI: the panel (card picker, installed titles, restore / empty trash)
and SdMode, the glue between the panel, SdController and the main window's queue.
"""
import threading
import time
from pathlib import Path
from typing import List

from PyQt6.QtCore import QObject, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QGroupBox, QHBoxLayout, QLabel, QMessageBox,
    QPushButton, QProgressBar, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QBoxLayout,
)

from . import sd_bundle
from . import sd_engine as eng
from .queue_manager import STATUS_PROCESS, STATUS_QUEUED
from .sd_bars import BAR_STYLE, INSTALL_COLOR, PREPARE_COLOR, install_view, pause_button, prepare_view, speed_text
from .sd_steps import activity_view
from .sd_controller import PHASE_NAME, PHASE_TEXT, SdController, SdError
from .sd_storage import SdStorage
from .utility_functions import format_size
from .widgets import row_label

NOT_SUPPORTED_TEXT = 'Not supported'
MIB = 1024 * 1024
DOUBLE_CLICK = 1.5        # seconds after a start in which a click on the same button does not stop the queue
CHECK_EVERY = 10.0        # seconds between card checks while a job runs (a stat on a busy card can stall)


PAUSED_TITLE = ' | SD install paused'
DOWNLOADING = 'Downloading NXSD, the SD card engine…'


class _ScanThread(QThread):
    """Looking at every drive can stall on a network drive: never on the UI thread."""
    found = pyqtSignal(list, str)

    def __init__(self, extra, engine_path, parent=None):
        super().__init__(parent)
        self.extra = list(extra)
        self.keys = parent.get_keys()
        self.engine_path = engine_path

    def run(self):
        engine = eng.resolve_engine(self.engine_path)
        status = f'Engine: {engine}' if engine else eng.MISSING_ENGINE
        self.found.emit(eng.list_drives(self.extra, self.keys), status)


class SdPanel(QGroupBox):
    read_clicked = pyqtSignal()
    restore_clicked = pyqtSignal()
    trash_clicked = pyqtSignal()
    card_changed = pyqtSignal(str)
    titles_changed = pyqtSignal()
    refreshed = pyqtSignal()           # a scan ended: the card must be checked again
    engine_fetched = pyqtSignal(str)   # the status after a background download of nxsd

    def __init__(self, parent=None):
        super().__init__('Switch SD card in this PC', parent)
        self._scan = None
        self._fetching = False
        self.engine_fetched.connect(self._engine_fetched)
        self._busy = False
        self._has_probe = False
        self.invalid = False       # the selected card failed the check: Read card stays off
        self.get_keys = lambda: None
        self.can_restore = self.recovery_only = False
        self.engine_path = ''
        self._extra: List[str] = []
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 4, 8, 4)
        lay.setSpacing(4)

        self.instructions = QLabel('Insert the Switch SD card into this PC, press Read card, then Install to card. '
                                   'Games go to the emuMMC.')
        self.instructions.setWordWrap(True)
        lay.addWidget(self.instructions)

        self.controls = QBoxLayout(QBoxLayout.Direction.TopToBottom)
        lay.addLayout(self.controls)
        row = self.picker = QHBoxLayout()
        row.addWidget(QLabel('Card:'))
        self.card_combo = QComboBox()
        self.card_combo.setMinimumWidth(170)
        self.card_combo.currentTextChanged.connect(self.card_combo.setToolTip)
        self.card_combo.currentIndexChanged.connect(lambda _i: self.card_changed.emit(self.selected_card()))
        row.addWidget(self.card_combo, 1)
        self.refresh_btn = QPushButton('Refresh')
        self.refresh_btn.setToolTip('Look for cards among the mounted drives')
        self.refresh_btn.clicked.connect(self.refresh_cards)
        row.addWidget(self.refresh_btn)
        self.browse_btn = QPushButton('Browse folder…')
        self.browse_btn.setToolTip('Use a folder as the card (a copy of a card works too)')
        self.browse_btn.clicked.connect(self.browse_folder)
        row.addWidget(self.browse_btn)
        self.read_btn = QPushButton('Read card')
        self.read_btn.clicked.connect(self.read_clicked)
        row.addWidget(self.read_btn)
        self.controls.addLayout(row)

        self.no_card = QLabel('No card found. Insert the card and press Refresh, or use Browse folder…')
        self.no_card.hide()
        lay.addWidget(self.no_card)
        self.titles = QTreeWidget()
        self.titles.setRootIsDecorated(False)
        self.titles.setAlternatingRowColors(True)
        self.titles.setHeaderLabels(['Remove', 'Name', 'Title ID', 'Version', 'Size', 'Installed'])
        self.titles.setColumnWidth(1, 260)
        self.titles.setColumnWidth(2, 140)
        self.titles.setToolTip('Tick a title to remove it from the card with the next "Install to card"')

        row2 = self.actions = QHBoxLayout()
        self.restore_btn = QPushButton('Restore last write')
        self.restore_btn.clicked.connect(self.restore_clicked)
        row2.addWidget(self.restore_btn)
        self.trash_btn = QPushButton('Empty trash')
        self.trash_btn.clicked.connect(self.trash_clicked)
        row2.addWidget(self.trash_btn)
        self.full_check = QCheckBox('Full check after write (slower)')
        self.full_check.setToolTip('Off: after writing, sizes and the first and last 4 MiB of every file are checked.\n'
                                   'On: every written file is read back completely.')
        row2.addWidget(self.full_check)
        self.controls.addLayout(row2)

        self.restore_note = QLabel('')              # why the last write failed, next to Restore
        self.restore_note.setWordWrap(True)
        self.restore_note.setTextFormat(Qt.TextFormat.PlainText)
        self.restore_note.setStyleSheet('color: #FF9800; font-weight: bold;')
        self.restore_note.hide()
        lay.addWidget(self.restore_note)

        # The live step and the bar of a restore. An install has the Transfer Progress area and the Activity Log.
        self.activity = QGroupBox('Restoring the card')
        box = QVBoxLayout(self.activity)
        box.setContentsMargins(8, 4, 8, 4)
        box.setSpacing(2)
        self.activity_step = QLabel('')
        self.activity_step.setWordWrap(True)
        self.activity_step.setTextFormat(Qt.TextFormat.PlainText)
        self.activity_bar = QProgressBar()
        self.activity_bar.setFormat('%p%')
        self.activity_tail = QLabel('')
        for w in (self.activity_step, self.activity_bar, self.activity_tail):
            box.addWidget(w)
        self.activity.hide()
        lay.addWidget(self.activity)

        self.hint_label = QLabel('')
        self.hint_label.setStyleSheet('color: #4CAF50; font-weight: bold;')
        self.hint_label.setTextFormat(Qt.TextFormat.PlainText)
        self.hint_label.setWordWrap(True)
        self.hint_label.hide()
        lay.addWidget(self.hint_label)
        self.engine_label = QLabel('')
        self.engine_label.setWordWrap(True)
        self.engine_label.hide()
        lay.addWidget(self.engine_label)
        self._card_buttons = (self.read_btn, self.restore_btn, self.trash_btn)
        self.set_busy(False)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        needed = self.picker.minimumSize().width() + self.actions.minimumSize().width() + self.controls.spacing()
        direction = QBoxLayout.Direction
        self.controls.setDirection(direction.LeftToRight if self.controls.geometry().width() >= needed
                                   else direction.TopToBottom)

    # --- card list ---
    def selected_card(self) -> str:
        return self.card_combo.currentData() or ''

    def set_cards(self, cards: List[str], prefer: str = '', labels=None):
        labels = labels or {}
        previous = self.selected_card()
        prefer = prefer or previous
        self.card_combo.blockSignals(True)
        self.card_combo.clear()
        for c in cards:
            self.card_combo.addItem(labels.get(c, c), c)
        i = self.card_combo.findData(prefer)
        self.card_combo.setCurrentIndex(i if i >= 0 else (0 if cards else -1))
        self.card_combo.blockSignals(False)
        self.card_combo.setToolTip(self.card_combo.currentText())
        if self.selected_card() != previous:
            self.card_changed.emit(self.selected_card())
        self.set_busy(self._busy)
        self.no_card.setVisible(not cards)

    def refresh_cards(self, prefer: str = ''):
        if self._scan is not None:
            return
        prefer = prefer if isinstance(prefer, str) else ''
        want = prefer or self.selected_card()
        self.clear_probe()
        extra = [*self._extra, want]
        scan = self._scan = _ScanThread(extra, self.engine_path, self)
        scan.found.connect(lambda cards, status: self._scan_result(cards, status, want, prefer))
        scan.finished.connect(self._scan_finished)
        scan.start()
        self.set_busy(self._busy)

    def set_engine_status(self, status):
        self.engine_label.setText(status)
        shown = status == DOWNLOADING or status.startswith(eng.MISSING_ENGINE)
        self.engine_label.setVisible(shown)
        self.setToolTip('' if shown else status)

    def fetch_engine(self):
        """Download nxsd in the background: the card list and the window stay usable."""
        if self._fetching or self.engine_path or not eng.NXSD_SHA256:   # nothing is published for this computer
            return
        self._fetching = True
        self.set_engine_status(DOWNLOADING)
        self.set_busy(self._busy)

        def work():
            try:
                status = f'Engine: {eng.resolve_engine(fetch=True)}'
            except (OSError, eng.EngineDownloadError) as e:
                status = f'{eng.MISSING_ENGINE} Press Refresh to try again. ({e})'
            self.engine_fetched.emit(status)

        threading.Thread(target=work, daemon=True).start()   # daemon: closing the window never waits

    def _engine_fetched(self, status):
        self._fetching = False
        self.set_busy(self._busy)
        if not self.engine_path:        # else the user chose an engine during the download
            self.set_engine_status(status)
            self.refreshed.emit()       # check the selected card again, now with the engine

    def _scan_result(self, cards, status, want, prefer):
        if self._fetching and not self.engine_path:
            status = DOWNLOADING
        self.set_engine_status(status)
        if status == eng.MISSING_ENGINE:
            self.fetch_engine()
        if self._has_probe:
            return  # A newer read selected a card while this scan was running.
        self.set_cards([c[0] for c in cards], want, {c[0]: c[1] for c in cards})

    def _scan_finished(self):
        self._scan.deleteLater()
        self._scan = None
        self.set_busy(self._busy)
        self.refreshed.emit()

    def browse_folder(self):
        folder = QFileDialog.getExistingDirectory(self, 'SD card in this PC – select the card folder', self.selected_card())
        if not folder:
            return
        if folder not in self._extra:
            self._extra.append(folder)
        self.refresh_cards(folder)

    # --- titles ---
    def set_activity(self, view: dict):
        self.activity.show()
        self.activity_step.setText(view['step'])
        self.activity_bar.setValue(view['percent'])
        self.activity_tail.setText(view['tail'])

    def set_restore_note(self, text: str):
        self.restore_note.setText(text)
        self.restore_note.setVisible(bool(text))

    def set_hint(self, text, warn=False):
        self.hint_label.setStyleSheet(f'color: {"#FF9800" if warn else "#4CAF50"}; font-weight: bold;')
        self.hint_label.setText(text)
        self.hint_label.setVisible(bool(text))
        self.instructions.setVisible(not text and not self._has_probe)

    def clear_probe(self):
        self._has_probe = False
        self.titles.clear()
        self.titles_changed.emit()
        self.instructions.setVisible(not self.hint_label.text())

    def show_probe(self, probe: eng.ProbeResult):
        self._has_probe = True
        self.set_hint('')
        self.titles.clear()
        for a in probe.apps:
            it = QTreeWidgetItem(['', a.name, a.title_id, a.version, format_size(a.size), a.installed_text()])
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(0, Qt.CheckState.Unchecked)
            self.titles.addTopLevelItem(it)
        self.titles.resizeColumnToContents(0)
        self.titles_changed.emit()

    def removal_ids(self) -> List[str]:
        return [self.titles.topLevelItem(i).text(2) for i in range(self.titles.topLevelItemCount())
                if self.titles.topLevelItem(i).checkState(0) == Qt.CheckState.Checked]

    def set_busy(self, busy: bool):
        self._busy = busy
        for w in (self.card_combo, self.refresh_btn, self.browse_btn, self.full_check, *self._card_buttons):
            w.setEnabled(not busy and self._scan is None
                         and (w not in self._card_buttons or self.card_combo.count() > 0))
        if self.invalid:
            self.read_btn.setEnabled(False)
        if self._fetching and not self.engine_path:   # a job that waits for the download blocks closing
            for w in self._card_buttons:
                w.setEnabled(False)
        if not self.can_restore:
            self.restore_btn.setEnabled(False)
        if self.recovery_only:
            self.trash_btn.setEnabled(False)
        self.titles.setEnabled(not busy and not self.recovery_only)


class SdMode(QObject):
    """Wires the panel, the controller and the main window's queue/status widgets together."""
    actions_ready = pyqtSignal(str, object)       # card, what the background look found

    def __init__(self, main_window):
        super().__init__(main_window)
        self.mw = mw = main_window
        self.panel: SdPanel = mw.sd_panel
        self.ctl = SdController(mw.config.get, self)
        self.ctl.confirm = self.ask
        self._box = None
        self.other_sizes = None
        c, p = self.ctl, self.panel
        c.log.connect(mw.log)
        c.busy_changed.connect(self.on_busy)
        c.job_changed.connect(self.on_job_changed)
        mw.pause_btn.clicked.connect(self.toggle_pause)
        c.card_read.connect(self.on_card_read)
        c.file_state.connect(self.on_file_state)
        c.file_note.connect(self.on_file_note)
        c.file_progress.connect(self.on_file_progress)
        c.install_started.connect(self.on_install_started)
        c.queue_progress.connect(self.on_queue_progress)
        c.checking.connect(self.on_checking)
        c.ahead_changed.connect(self.on_ahead)
        c.step_changed.connect(self.refresh_activity)
        c.hint.connect(p.set_hint)
        self.storage = SdStorage(mw, lambda: c.probe_out)      # the NAND and SD bars of the cable mode
        c.external_block = self.server_block
        p.full_check.setChecked(mw.config.get('sd_full_check', False) is True)
        p.full_check.toggled.connect(lambda on: mw.config.set('sd_full_check', bool(on)))
        p.titles.itemChanged.connect(self.update_title_count)
        p.titles_changed.connect(self.update_title_count)
        p.read_clicked.connect(self.read_card)
        p.restore_clicked.connect(lambda: self.run_ui(lambda card: c.restore(card)))
        p.trash_clicked.connect(lambda: self.run_ui(lambda card: c.empty_trash(card)))
        p.card_changed.connect(self.on_card_changed)
        p.refreshed.connect(self.update_actions)      # Refresh checks the selected card again
        p.engine_path = mw.config.get('sd_engine_path', '') or ''
        p.get_keys = lambda: c.keys
        self.pending = {}
        self._actions = None              # (card, result) of the last background look
        self._looking = self._look_again = False
        self._problem_hints = set()       # the card problems the hint shows now
        self.actions_ready.connect(self._got_actions)
        self._started = 0.0               # when the queue was started by a click
        self._last_job_check = 0.0
        self._job_probe = None            # (job, result, thread) of the card check that runs off the main thread
        self.monitor = QTimer(self)
        self.monitor.timeout.connect(self.check_cards)
        self.monitor.start(1500)
        QTimer.singleShot(0, self.recover_startup)

    def recover_startup(self):
        if self.ctl._closing:
            return
        bases = [eng.data_dir(), *([Path(self.ctl.work_base())] if self.ctl.work_base() else [])]
        for work in (w for base in bases for w in base.glob('*/work')):
            try:
                state = eng.rollback(work)
                if state and eng.unfinished(state):
                    card = state['target_root']
                    if not isinstance(card, str) or not Path(card).is_absolute():
                        raise ValueError('Invalid rollback target path.')
                    # silent: the record belongs to that card; it is judged by the card when it is the selected one
                    self.pending[work] = (card, 'An earlier card write did not finish.')
            except (ValueError, OSError, KeyError) as error:
                self.mw.log('error', f'Cannot read rollback at {work}: {error}')
        self.check_cards()

    def update_actions(self):
        """The buttons follow the last known state of the card. The card itself is looked at in a thread:
        a slow reader must never block the window (is_card_root and the rollback read touch the card)."""
        p = self.panel
        card = p.selected_card()
        known = self._actions
        if card and known and known[0] == card:
            self._apply_actions(*known, offer=False)     # a stored look may be old: only a new look raises the question
        else:
            p.can_restore = p.recovery_only = False
            self._buttons()
        if card:
            self._look_actions(card)

    def _buttons(self):
        self.panel.set_busy(self.ctl.busy)
        if self.mw.mode_switch.mode() == 'sd':
            self.mw.start_server_btn.setEnabled(not self.ctl.busy and not self.panel.recovery_only)

    def _look_actions(self, card: str):
        if self._looking:
            self._look_again = True
            return
        self._looking = True
        keys = self.ctl.keys

        def look():
            res = {}
            res['problems'] = eng.card_problems(card, keys)
            res['connected'] = not res['problems']
            try:
                res['work'], res['state'] = self.ctl.card_state(card)
                if res['state'] and res['connected'] and eng.unfinished(res['state']) and not self.ctl.busy:
                    # The card decides: ask the engine what THIS card needs (its own work folder only).
                    # 'unknown' keeps the record: Install and Empty trash stay off, only no question is raised.
                    res['pending'] = self.ctl.judge_pending(card)
                    if res['pending'] and res['pending'][0] not in ('needs-restore', 'unknown'):
                        res['work'], res['state'] = self.ctl.card_state(card)       # acknowledged: nothing to restore
            except SdError as error:
                res['error'] = str(error)
            except (ValueError, OSError):
                pass
            self.actions_ready.emit(card, res)
        threading.Thread(target=look, daemon=True).start()

    def _got_actions(self, card, res):
        self._looking = False
        self._actions = (card, res)
        if self.ctl._closing:
            return
        # A look that began before a job and ends during it is stale, and _buttons would disable the Stop
        # button; on_busy(False) applies the stored result and looks again.
        if card == self.panel.selected_card() and not self.ctl.busy:
            self._apply_actions(card, res)
        if self._look_again:
            self._look_again = False
            if self.panel.selected_card():
                self._look_actions(self.panel.selected_card())

    def _apply_actions(self, card, res, offer=True):
        p = self.panel
        p.can_restore = p.recovery_only = False
        state, connected = res.get('state'), res.get('connected', False)
        problems = '\n'.join(res.get('problems') or [])
        shown = p.hint_label.text()
        p.invalid = not connected
        if 'error' in res:
            p.recovery_only = True
            p.set_hint(res['error'] if connected else problems, warn=True)
            if not connected:
                self.storage.clear()
        else:
            p.can_restore = bool(state and connected)
            p.recovery_only = not connected or bool(state and eng.unfinished(state))
            if not connected:
                self.storage.clear()
                # one warning in the panel: what is wrong with this card (a card that had a write open: reconnect it)
                p.set_hint(problems or f'Drive {card} is not connected.', warn=True)
            elif shown.startswith('Card disconnected.') or shown in self._problem_hints:
                p.set_hint('')
        self._problem_hints = {problems} if problems else set()
        found = res.get('pending')
        unknown = bool(found and found[0] == 'unknown' and connected and state)
        if unknown:
            text = 'Cannot check whether this card needs a restore (see the log). Install stays off; Restore card is available.'
            p.set_hint(text, warn=True)
            self._problem_hints.add(text)
        self._buttons()
        if offer:
            self._offer_restore(card, None if unknown else state, connected,
                                bool(found and found[0] not in ('needs-restore', 'unknown')), res.get('work'))

    def _offer_restore(self, card, state, connected, res_acked=False, mine=None):
        """A record found at startup is raised only for the selected, connected card whose own work folder holds it.
        mine: that work folder, found by the background look (a volume query must not run on the UI thread)."""
        c = self.ctl
        if res_acked:                           # the card called its record harmless: it is history
            self.pending = {w: v for w, v in self.pending.items() if v[0] != card}
        if not (connected and state and mine) or c.busy or c._closing:
            return
        for work, (pending_card, reason) in list(self.pending.items()):
            if pending_card == card and work == mine:
                try:
                    c.restore(card, failure=reason)
                except SdError as error:        # the card changed since the look: keep the record for the next one
                    self.mw.log('warning', str(error))
                    return
                del self.pending[work]
                return

    def check_cards(self):
        c, p = self.ctl, self.panel
        if c._closing:
            return
        job = c.current
        if job:
            # A stat or a volume query on a busy card can stall for many seconds (the engine reads it, Windows
            # flushes the last write): look rarely, never during a write, and never on the main thread.
            probe = self._job_probe
            if probe is None and job.card and job.state == 'running' and not c.writing and (
                    time.monotonic() - self._last_job_check >= CHECK_EVERY):
                self._last_job_check = time.monotonic()
                card, keys, base, work = job.card, c.keys, c.work_base(), getattr(job, 'work', None)
                result = {}

                def look():
                    try:
                        result['missing'] = not eng.is_card_root(card, keys) or (
                            work is not None and eng.work_dir(card, base) != work)
                    except (ValueError, OSError):
                        result['missing'] = True
                self._job_probe = (job, result, threading.Thread(target=look, daemon=True))
                self._job_probe[2].start()
                return
            if probe is None or probe[2].is_alive():
                return
            self._job_probe = None
            if probe[0] is not job or 'missing' not in probe[1]:
                return
            if probe[1]['missing']:
                self.storage.clear()
                message = f'Card disconnected. Reconnect the same card at {job.card}.'
                if job.message != message:
                    job.message = message
                    self.mw.log('warning', message)
                    p.set_hint(message)
            elif job.message.startswith('Card disconnected.'):
                job.message = ''
                p.set_hint('')
            return
        if self.mw.server_manager.get_active_handler() is not None:
            return
        if self.mw.mode_switch.mode() == 'sd':
            self.update_actions()


    # --- mode ---
    def apply_mode(self, mode: str):
        on = mode == 'sd'
        mw = self.mw
        if on and self.other_sizes is None:
            self.other_sizes = mw.splitter.sizes()
        for widget in (mw.auto_connect_checkbox, mw.skip_mode_label, mw.skip_mode_combo):
            widget.setVisible(not on)
        self.panel.setVisible(on)
        if on:
            self.storage.select(self.panel.selected_card())
            self.storage.show()
        else:
            self.storage.leave()                  # the bars are the cable mode's again
            self._show_prepare(None)              # ... and the cable mode has no Prepare bar
            self._install_color(False)
        mw.file_tabs.setCurrentIndex(0)
        mw.file_tabs.tabBar().setVisible(on)
        mw.file_tabs.setMinimumHeight(170 if on else 0)
        mw.log_text.setMinimumHeight(40 if on else 100)
        if on and not self.other_sizes[0]:
            # A collapsed queue ignores its minimum height until reopened.
            mw.splitter.setSizes([mw.splitter.height(), *self.other_sizes[1:]])
        elif not on and self.other_sizes is not None:
            mw.splitter.setSizes(self.other_sizes)
            self.other_sizes = None
        self.mark_unsupported()
        if on and not self.panel.engine_label.text():
            self.panel.engine_path = self.mw.config.get('sd_engine_path', '') or ''
            self.panel.refresh_cards(self.mw.config.get('sd_last_card', '') or '')

    def update_title_count(self):
        count = self.panel.titles.topLevelItemCount()
        removed = len(self.panel.removal_ids())
        suffix = f', remove {removed}' if removed else ''
        self.mw.file_tabs.setTabText(1, f'On the card ({count}{suffix})')

    def on_card_read(self, card, probe):
        p = self.panel
        job = self.ctl.current
        if job and job.card != card and job.card == p.selected_card():
            return
        if not eng.is_card_root(card, self.ctl.keys):
            return
        if not p.engine_label.text() or p.engine_label.text().startswith(eng.MISSING_ENGINE):
            # MCP can read a card before the first switch to SD mode; a job may have downloaded the engine.
            engine = self.ctl.engine()
            p.set_engine_status(f'Engine: {engine}' if engine else eng.MISSING_ENGINE)
        if card != p.selected_card():
            cards = [p.card_combo.itemData(i) for i in range(p.card_combo.count())]
            if card not in cards:
                cards.append(card)
            p.set_cards(cards, card)
        p.show_probe(probe)
        self.mw.file_tabs.setCurrentIndex(0)
        if card == p.selected_card():
            self.storage.select(card)
            self.storage.refresh(nand=True)

    def on_card_changed(self, card: str):
        self.panel.clear_probe()
        self.storage.select(card)
        self.panel.set_hint('')
        self.update_actions()
        self.mw.refresh_title()
        if card and card != self.mw.config.get('sd_last_card', ''):
            self.mw.config.set('sd_last_card', card)

    def mark_unsupported(self):
        if self.mw.mode_switch is None or self.mw.mode_switch.mode() != 'sd':
            return
        from PyQt6.QtGui import QColor
        fm = self.mw.file_manager
        for name, item in fm.item_map.items():
            path = fm.file_list.get(name)
            if path is not None and not eng.is_supported(path):
                item.setText(4, NOT_SUPPORTED_TEXT)
                item.setToolTip(4, sd_bundle.NOT_SUPPORTED)
                item.setForeground(4, QColor('#FF9800'))

    def server_block(self) -> str:
        sm = self.mw.server_manager
        if any(h is not None for h in (sm.usb_handler, sm.http_handler, sm.ftp_handler)):
            return ('Stop the USB, HTTP or FTP server before you use the SD card in this PC. '
                    'Both at once make the card install slow.')
        return ''

    # --- actions ---
    def _warn(self, text: str):
        self.mw.log('warning', text)
        QMessageBox.warning(self.mw, 'SD card in this PC', text)

    def run_ui(self, fn):
        card = self.panel.selected_card()
        if not card:
            return self._warn('Pick a card first (Refresh or Browse folder…).')
        try:
            fn(card)
        except SdError as e:
            self._warn(str(e))

    def read_card(self):
        self.run_ui(self.ctl.read_card)

    def start_install(self):
        """The start button in SD mode: checked queue files + ticked removals. While a queue
        runs the same button stops it after the application that is being written."""
        job = self.ctl.current
        if job and job.kind == 'install':
            if time.monotonic() - self._started >= DOUBLE_CLICK:    # the second click of a double click is no Stop
                self.ctl.request_stop()
            return
        if self.panel._fetching and not self.panel.engine_path:     # a job that waits for it blocks closing
            return self._warn('NXSD is still downloading. Start the install when it finishes.')
        self._started = time.monotonic()
        files = list(self.mw.server_manager.get_checked_files().values())
        self.run_ui(lambda card: self.ctl.install(card, files, self.panel.removal_ids()))

    def ask(self, title: str, text: str, callback):
        """One confirmation dialog for every card change (also for MCP). Not blocking."""
        box = self._box = QMessageBox(self.mw)
        box.setWindowTitle(f'SD card in this PC – {title}')
        box.setIcon(QMessageBox.Icon.Warning)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(text)
        job = self.ctl.current
        if job and job.kind == 'install' and job.details:
            box.setDetailedText(job.details)
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        if job and job.kind == 'install':
            box.button(QMessageBox.StandardButton.Yes).setText('Install')
            box.button(QMessageBox.StandardButton.No).setText('Cancel')
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.setWindowModality(Qt.WindowModality.WindowModal)
        box.finished.connect(lambda r: callback(r == QMessageBox.StandardButton.Yes.value))
        box.show()
        QApplication.alert(self.mw, 0)

    def can_close(self) -> bool:
        if self.ctl.writing:
            self.mw.statusBar.showMessage('Cannot close during a card write. Interrupting it could corrupt the card.')
            return False
        if self.panel._scan is not None and self.panel._scan.isRunning():
            self.mw.statusBar.showMessage('Wait for the SD card scan to finish before closing.')
            return False
        if not self.ctl.abort():
            self.mw.statusBar.showMessage('Wait for the card operation to finish. Closing could corrupt the card.')
            return False
        return True

    # --- queue / status presentation ---
    def on_busy(self, busy: bool):
        mw = self.mw
        if busy:
            self.panel.set_hint('')
        self.panel.set_busy(busy)
        mw.mode_switch.setEnabled(not busy and mw.server_manager.get_active_handler() is None)
        self.update_start_button()
        if not busy and not self.ctl._closing:
            self.update_actions()

    def update_start_button(self):
        """While a queue runs the start button is the Stop button (stops after the current application)."""
        mw, job = self.mw, self.ctl.current
        if mw.mode_switch.mode() != 'sd':
            return
        if job and job.kind == 'install':
            mw.server_manager._set_server_ui_state(True)
            mw.start_server_btn.setEnabled(job.state == 'running' and not job.stopping)
            mw.server_label.setText('Stopping…' if job.stopping else 'Stop queue')
            self.update_pause_button(job)
            mw.start_server_btn.setToolTip('Finish the game that is installing now, then stop the queue')
        else:
            mw.server_manager._set_server_ui_state(False)
            mw.start_server_btn.setEnabled(job is None and not self.panel.recovery_only)
            mw.start_server_btn.setToolTip('')
            self.update_pause_button(None)

    def update_pause_button(self, job):
        """Pause / Resume next to Stop, only while an install queue writes."""
        mw = self.mw
        show = bool(job and job.kind == 'install' and job.state == 'running'
                    and (job.phase in SdController.PAUSABLE or job.pause_requested or job.paused))
        mw.pause_container.setVisible(show)
        held = bool(show and job.paused)
        base = mw._base_title.removesuffix(PAUSED_TITLE)
        mw.setWindowTitle(base + PAUSED_TITLE if held else base)          # the title says it, so does the status line
        if held:
            mw.statusBar.showMessage('SD install paused. Press Resume to write the next file.')
        if not show:
            return
        text, enabled, tip = pause_button(job.pause_requested, job.paused, job.stopping, job.current_file)
        mw.pause_label.setText(text)
        mw.pause_btn.setText('▶' if job.pause_requested else '⏸')
        mw.pause_btn.setEnabled(enabled)
        mw.pause_btn.setToolTip(tip)

    def toggle_pause(self):
        job = self.ctl.current
        if job and job.pause_requested:
            self.ctl.resume()
        else:
            self.ctl.pause()

    def on_install_started(self, names: list):
        mw = self.mw
        if mw.mode_switch.mode() != 'sd':
            return
        mw.server_manager.session.prepare_session_start(len(names))
        mw.current_file_label.setText(PHASE_TEXT['inspecting'])
        self.mark_unsupported()          # the start of a session resets every row to Queued

    def on_checking(self, n: int, count: int, name: str):
        if self.mw.mode_switch.mode() == 'sd':
            self.mw.current_file_label.setText(f'{PHASE_TEXT["inspecting"]} {n} / {count}')
            self.mw.current_progress.setValue(100 * n // max(count, 1))
            self.mw.current_progress.setFormat(f'%p% – {name}')

    def refresh_activity(self, job):
        """The restore box: the step on the card, percent, speed and ETA."""
        if getattr(job, 'kind', '') != 'restore' or (job.state != 'running' and not (job.state == 'failed' and job.step)):
            return
        view = activity_view(job)
        if not view['step']:
            view['step'] = PHASE_TEXT.get(job.phase, '') or 'Starting…'
        self.panel.set_activity(view)

    def on_job_changed(self, job):
        mw = self.mw
        if job.kind in ('install', 'restore'):
            if job.kind == 'restore' and job.state in ('running', 'failed'):
                self.refresh_activity(job)
            else:                            # an install, or nothing runs on the card
                self.panel.activity.hide()
            if job.state == 'failed':
                if job.kind == 'install' and job.result.get('apply_started'):
                    self.panel.set_restore_note(job.failure_note + ' Restore card undoes this partial write.')
            if job.kind == 'restore' and job.state in ('running', 'done'):
                self.panel.set_restore_note('')
        if job.state == 'failed':
            self.panel.set_hint(job.message)
            if job.kind == 'read' and self.panel.selected_card() == job.card:
                self.panel.clear_probe()
            if not self.ctl._closing and job.card:
                work = getattr(job, 'work', None)
                if work and (job.result.get('apply_started') or 'Restore this card first' in job.message or not eng.is_card_root(job.card, self.ctl.keys)
                             or 'Card or rollback changed' in job.message):
                    self.pending[work] = (job.card, job.message)
                    self.check_cards()
        if job.kind != 'install' or mw.mode_switch.mode() != 'sd':
            return
        self.update_start_button()
        if job.state == 'running' and job.unit == 0:
            mw.current_file_label.setText(PHASE_TEXT.get(job.phase) or PHASE_TEXT['inspecting'])
        elif job.state == 'waiting_confirmation':
            mw.current_file_label.setText('Waiting for your confirmation…')
        elif job.state in ('done', 'failed', 'declined'):
            self._show_result(job)

    def _show_result(self, job):
        """Final bars and labels, counted from the job (a file that is not in the queue counts too)."""
        mw = self.mw
        stopped = bool(job.result.get('stopped'))
        text = {'done': 'Stopped' if stopped else 'Write complete', 'failed': 'Install failed',
                'declined': 'Not started'}[job.state]
        mw.current_file_label.setText(f'SD card in this PC – {text}')
        self.storage.finished()
        mw.speed_label.setText(speed_text(0, 0))
        self._show_prepare(None)
        self._install_color(False)
        if job.state == 'declined':
            return
        total = job.file_total or len(job.files)
        mw.overall_label.setText(f'{len(job.installed) + len(job.already)} / {total} files')
        mw.overall_progress.setValue(job.progress)
        mw.overall_progress.setFormat(self._progress_text(job.done_bytes, job.total_bytes))
        if job.state == 'done' and not stopped:
            size = job.file_bytes.get(job.current_file, 0)
            mw.current_progress.setValue(100)
            mw.current_progress.setFormat(f'100% ({format_size(size)} / {format_size(size)})' if size else '100%')
            mw.eta_label.setText('ETA: Done')
        else:
            mw.eta_label.setText('ETA: --:--:--')

    @staticmethod
    def _progress_text(done, total):
        return f'%p% ({format_size(done)} / {format_size(total)})' if total else '%p%'

    def on_queue_progress(self, job, snap):
        """The same widgets and the same session code as the USB mode: current row, both bars, speed, ETA."""
        mw = self.mw
        if mw.mode_switch.mode() != 'sd':
            return
        session = mw.server_manager.session
        session.transfer_stats['total_files'] = job.file_total
        # The session derives the ETA from speed; hand it the queue speed that gives our ETA.
        left = max(0, snap.overall_total - snap.overall_done)
        eff = left / snap.eta / MIB if snap.eta else 0.0
        session.on_progress_updated(snap.file, snap.overall_done, eff, snap.overall_total, job.file_total,
                                    snap.file_done, snap.file_size, 0)
        mw.speed_label.setText(speed_text(snap.speed, snap.average_speed))
        self.storage.queue(job, snap.card_left)
        phase = PHASE_TEXT.get(PHASE_NAME.get(snap.phase, 'staging'))
        row = mw.file_manager.item_map.get(snap.file)
        shown = row_label(row) if row is not None else snap.file
        text = f'{phase}: {shown}' if snap.file else phase
        n, total = getattr(job, 'inspected', None) and (job.inspected['done'], job.inspected['total']) or (0, 0)
        if total and n < total:                  # the engine still reads the other packages
            text += f'   (Checking files {n}/{total})'
        writing = snap.phase == 'write' and bool(snap.file)
        if writing:
            text, pct = install_view(shown, snap.file_done, snap.file_size, snap.speed)
        self._install_color(writing)
        mw.current_file_label.setText(text)
        if snap.file:
            self._row_text(snap.file, '🔄 In progress')

    def _install_color(self, on: bool):
        """The current bar paints itself (AnimatedProgressBar): a style sheet does not color it. Green while
        the card is written, the theme's color again otherwise."""
        bar = self.mw.current_progress
        if not hasattr(bar, 'set_theme_color'):
            return
        if on and bar.bar_color.name().lower() != INSTALL_COLOR.lower():
            self._theme_color = bar.bar_color.name()
            bar.set_theme_color(INSTALL_COLOR)
        elif not on and getattr(self, '_theme_color', None):
            bar.set_theme_color(self._theme_color)
            self._theme_color = None

    def on_ahead(self, job):
        if self.mw.mode_switch.mode() == 'sd' and job.state not in ('done', 'failed', 'declined'):
            self._show_prepare(job.ahead)

    def _show_prepare(self, ahead):
        """The Prepare bar (own color); None hides it."""
        mw = self.mw
        on = ahead is not None
        mw.prepare_label.setVisible(on)
        mw.prepare_progress.setVisible(on)
        if on:
            text, pct = prepare_view(ahead)
            mw.prepare_label.setText(text)
            mw.prepare_progress.setValue(pct)
            mw.prepare_progress.setStyleSheet(BAR_STYLE.format(PREPARE_COLOR))

    def _row_text(self, name: str, text: str, tip: str = ''):
        item = self.mw.file_manager.item_map.get(name)
        if item is not None:
            item.setText(4, text)
            if tip:
                item.setToolTip(4, tip)

    def on_file_progress(self, name: str, pct: int):
        if self.mw.mode_switch.mode() == 'sd':
            self.mw.server_manager.session.on_file_progress(name, pct)

    def on_file_note(self, name: str, why: str):
        item = self.mw.file_manager.item_map.get(name)
        if item is not None:
            item.setToolTip(4, why)
            item.setToolTip(1, why)

    def on_file_state(self, name: str, state: str):
        mw = self.mw
        job = self.ctl.current
        if mw.mode_switch.mode() != 'sd' or job is None:
            return
        fm, session = mw.file_manager, mw.server_manager.session
        path = next((p for p in [*job.files, *job.tars] if p.name == name), None)
        in_queue = path is not None and fm.file_list.get(name) == path
        if state == 'process':
            if in_queue:
                fm.set_file_status(name, STATUS_PROCESS)
                self._row_text(name, '🔄 In progress')
        elif state == 'done':
            session.on_transfer_complete(name, job.file_bytes.get(name, 0))
            if in_queue:
                self._row_text(name, '✅ Done')
        elif state == 'skipped':
            session.on_file_skipped(name, job.file_bytes.get(name, 0))
            self._row_text(name, '📦 Already installed')
        elif state == 'stopped':
            mw.progress_delegate.set_progress(name, 0)
            if in_queue:
                fm.set_file_status(name, STATUS_QUEUED)
                self._row_text(name, '⏹ Stopped')
        elif state == 'unsupported':
            self._row_text(name, NOT_SUPPORTED_TEXT, sd_bundle.NOT_SUPPORTED)
        else:
            mw.progress_delegate.set_progress(name, 0)
            if in_queue:
                fm.update_file_status(name, 'failed')
        stats = session.transfer_stats
        session._update_overall_files_label(stats['completed_files'] + stats['skipped_files'], stats['total_files'])
