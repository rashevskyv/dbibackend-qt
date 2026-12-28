#!/usr/bin/env python3
"""
DBI Backend Qt - Main Window
"""

import sys
import time
import base64
from concurrent.futures import ThreadPoolExecutor
from html import escape
from pathlib import Path
from datetime import datetime

from PyQt6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QMessageBox, QMenu, QApplication, QFileDialog, QInputDialog
)
from PyQt6.QtCore import QPoint, Qt, QTimer
from PyQt6.QtGui import QDragEnterEvent, QDropEvent, QAction, QIcon, QKeySequence, QShortcut

from . import __version__
from .taskbar_manager import TaskbarManager
from .config_manager import ConfigManager
from .theme_manager import ThemeManager
from .widgets import CustomSplitter, CustomSplitterHandle, FILE_PATH_ROLE, IS_FOLDER_ROLE
from . import release_queue
from .ui_manager import UIManager
from .file_operations import FileManager
from .server_operations import ServerManager
from .utility_functions import format_time
from .hibernation import countdown_step, user_came_back, user_idle_seconds, RETRY_SECONDS
from .usb_driver import DriverInstallThread, UDEV_RULE_PATH, windows_driver_missing
from . import sd_engine as eng
from .sd_panel import SdMode
from .update_share_dialog import send_update_file
from .mcp_server import McpServer
from .mcp_tools import MainThreadDispatcher, build_tools


class MainWindow(QMainWindow):
    """Main application window with enhanced UI"""

    instance = None            # instances.Instance once main.py attached it (None in tests)
    _base_title = ''
    sending_update = False     # the "Send update to Switch 2" window is open

    def __init__(self):
        super().__init__()

        self.config = ConfigManager()
        self.theme_manager = ThemeManager()
        
        self.ui_manager = UIManager(self)
        self.file_manager = FileManager(self)
        self.server_manager = ServerManager(self)
        
        # UI Placeholders
        self.file_tree = None
        self.header_checkbox = None
        self._updating_header_checkbox = False
        self.file_count_label = None
        self.search_box = None
        self.search_clear_btn = None
        self.start_server_btn = None
        self.server_label = None
        
        self.mode_switch = None
        
        self.ip_label = None
        self.current_file_label = None
        self.current_progress = None
        self.overall_label = None
        self.eta_label = None
        self.overall_progress = None
        self.speed_label = None
        self.session_time_label = None
        self.log_text = None
        self.connection_status = None
        self.presets_menu = None
        self.hibernate_checkbox = None
        self.switch_storage_label = None
        self._hibernate_box = None
        self._hibernate_left = None
        self._woke_at = None  # set once we hibernate the PC: waiting for a person to come back
        self._last_check = 0.0
        self._inactivity_check_timer = QTimer(self)
        self._inactivity_check_timer.timeout.connect(self._check_inactivity)
        self._inactivity_check_timer.start(1000)
        
        self.taskbar_manager = None
        self.sd = None          # SdMode, created once the UI exists
        self.mcp = None         # McpServer while enabled
        self._mcp_dispatch = None
        self._log_writer = None

        self.init_ui()
        self.sd = SdMode(self)
        
        self.apply_theme(self.config.get('theme', 'auto'))
        QApplication.styleHints().colorSchemeChanged.connect(self.on_system_theme_changed)

        self.restore_geometry()
        self.restore_splitter_sizes()
        self.restore_zoom_level()
        self.update_presets_menu()
        self._init_log_file()
        
        self._driver_thread = None
        self._driver_offered = False
        self._autosave_timer = QTimer(self)
        self._autosave_timer.timeout.connect(self.file_manager.preset_manager.autosave)
        # Tests build this window too: they must never open the real console (a test
        # once auto-started a server against a console that was installing and kept
        # offering to install the USB driver).
        if 'pytest' in sys.modules:
            self._inactivity_check_timer.stop()  # and never count down to hibernating the PC
            return
        self.server_manager.reconnect_timer.timeout.connect(self.server_manager.check_connection)
        self.server_manager.reconnect_timer.start(2000)
        if self.config.get('mcp_enabled', False):
            self.start_mcp()
        if windows_driver_missing():
            QTimer.singleShot(500, lambda: self.offer_usb_driver_install('no_driver'))

    def offer_resume(self):
        """Offer the unfinished queue from resume.dbi, then start mirroring the queue to it.
        Autosave starts only after this, so an empty start-up list never overwrites it.
        Called by main.py, not __init__, so tests never touch the real resume.dbi."""
        pm = self.file_manager.preset_manager
        # own file first, then the file of a window that crashed (its slot is free); a live window's file is never offered
        orphans = self.instance.orphan_resume_files(pm.resume_path.parent) if self.instance else []
        for source in [pm.resume_path, *orphans]:
            if self.file_manager.file_list:      # files from Send to / CLI win
                break
            left = pm.pending_resume_count(source)
            if left and QMessageBox.question(
                self, 'Resume',
                f'The last queue did not finish: {left} file(s) are not installed yet.\n\nRestore that queue?',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            ) == QMessageBox.StandardButton.Yes:
                pm.load_preset(source)
                self.log('info', f'Restored unfinished queue: {left} file(s) left. Start the USB server or connect the console.')
                if source != pm.resume_path:
                    source.unlink(missing_ok=True)      # it is ours now (mirrored to our own file)
                break
            if source != pm.resume_path:
                source.unlink(missing_ok=True)          # offered once
        self._autosave_timer.start(5000)

    # --- several windows at once ---
    def attach_instance(self, instance):
        """Called by main.py: this window's slot number, registry entry and resume file."""
        self.instance = instance
        self.file_manager.preset_manager.slot = instance.slot
        if instance.slot > 1:                    # do not open exactly on top of the other windows
            self.move(self.pos() + QPoint(32, 32) * (instance.slot - 1))
        if self.mcp is not None:
            instance.publish(mcp_port=self.mcp.port)
        self.refresh_title()

    def instance_tag(self) -> str:
        """#2 (and the card in SD mode): tells the windows apart in the task bar."""
        if self.instance is None:
            return ''
        tag = f'#{self.instance.slot}'
        try:
            if self.mode_switch.mode() == 'sd' and self.sd is not None and self.sd.panel.selected_card():
                tag += f' {self.sd.panel.selected_card()}'
        except (AttributeError, RuntimeError):
            pass
        return tag

    def setWindowTitle(self, title: str):
        self._base_title = title
        tag = self.instance_tag()
        super().setWindowTitle(f'{title}  [{tag}]' if tag else title)

    def refresh_title(self):
        self.setWindowTitle(self._base_title)

    def refuse(self, title: str, text: str):
        """A resource (card, USB cable, port) is held by another window: log it and tell the person."""
        self.log('error', text)
        QMessageBox.warning(self, title, text)

    def showEvent(self, event):
        super().showEvent(event)
        if sys.platform == 'win32' and self.taskbar_manager is None:
            self.taskbar_manager = TaskbarManager(self.windowHandle())

    def init_ui(self):
        self.setWindowTitle(f'DBI Backend Qt v{__version__}')
        self.setMinimumSize(900, 700)

        icon_path = Path(__file__).parent.parent / 'icons' / 'icon.png'
        if icon_path.exists():
            self.setWindowIcon(QIcon(str(icon_path)))
        
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)

        self.ui_manager.create_menu_bar()
        self.ui_manager.create_toolbar(main_layout)

        self.splitter = CustomSplitter(Qt.Orientation.Vertical)
        self.splitter.setHandleWidth(10)
        self.splitter.splitterMoved.connect(self.update_splitter_handles)
        self.splitter.sizes_changed.connect(self.update_splitter_handles)

        file_section = self.ui_manager.create_file_section()
        self.splitter.addWidget(file_section)
        
        self.file_tree.space_pressed.connect(self.file_manager.invert_selected_files)

        self.shortcut_move_up = QShortcut(QKeySequence("Alt+Up"), self)
        self.shortcut_move_up.activated.connect(self.move_selected_up)
        self.shortcut_move_down = QShortcut(QKeySequence("Alt+Down"), self)
        self.shortcut_move_down.activated.connect(self.move_selected_down)

        progress_section = self.ui_manager.create_progress_section()
        self.splitter.addWidget(progress_section)
        log_section = self.ui_manager.create_log_section()
        self.splitter.addWidget(log_section)

        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setStretchFactor(2, 2)
        main_layout.addWidget(self.splitter)
        self.ui_manager.create_status_bar()
        self.setAcceptDrops(True)

    # --- Delegation ---
    def add_files(self): self.file_manager.add_files()
    def add_folder(self): self.file_manager.add_folder()
    def clear_file_list(self): self.file_manager.clear_file_list()
    def move_selected_up(self): self.file_manager.move_selected_items(-1)
    def move_selected_down(self): self.file_manager.move_selected_items(1)
    def move_selected_next(self): self.file_manager.move_selected_next()
    def save_file_list_as_batch(self): self.file_manager.save_file_list_as_batch()
    def save_preset(self): self.file_manager.save_preset()
    def load_preset(self, path=None): self.file_manager.load_preset(path)
    def delete_preset(self): self.file_manager.delete_preset()

    # --- UI Events ---
    def on_search_text_changed(self, text):
        self.search_clear_btn.setVisible(bool(text))
        self.file_manager.filter_files(text)

    def clear_search(self):
        self.search_box.clear()
        self.file_manager.filter_files("")

    def _get_btn_style(self, color, hover_color):
        return f'''
            QPushButton {{
                background-color: {color};
                color: white;
                font-size: 32px;
            }}
            QPushButton:hover:enabled {{
                background-color: {hover_color};
            }}
            QPushButton:pressed {{
                background-color: {color};
            }}
            QPushButton:disabled {{
                background-color: #BDBDBD;
                color: #757575;
            }}
        '''

    MODE_STATUS = {'usb': '🔴 Not connected', 'http': '🌐 HTTP Mode', 'ftp': '🌐 FTP Mode', 'sd': '💾 SD card in this PC'}

    def on_mode_switched(self, mode):
        self.connection_status.setText(self.MODE_STATUS.get(mode, ''))
        self.server_manager._set_server_ui_state(False)    # button colour and label of the new mode
        self.sd.apply_mode(mode)
        self.refresh_title()

        # Reset progress bars and visuals on mode switch
        self.file_manager.handle_server_stop()

    def toggle_server(self): self.server_manager.toggle_server()

    def on_header_checkbox_changed(self, state):
        if self._updating_header_checkbox: return
        is_checked = (state == 2)
        for item in self.file_manager.iter_top_level_items():
            self.file_manager.set_item_checked(item, is_checked)
        self.file_manager.update_count_label()

    def on_item_checked(self):
        self._updating_header_checkbox = True
        total = sum(1 for _ in self.file_manager.iter_file_items())
        checked = sum(1 for _ in self.file_manager.iter_checked_items())

        if checked == 0: self.header_checkbox.setCheckState(Qt.CheckState.Unchecked)
        elif checked == total and total > 0: self.header_checkbox.setCheckState(Qt.CheckState.Checked)
        else: self.header_checkbox.setCheckState(Qt.CheckState.PartiallyChecked)
        self._updating_header_checkbox = False
        self.file_manager.update_count_label()

        if self.server_manager.usb_handler and self.server_manager.usb_handler.is_running:
            checked_names = {item.text(1) for item in self.file_manager.iter_checked_items()}
            self.server_manager.sync_usb_files(self.file_manager.file_list, checked_names, self.file_manager.file_targets)

    def show_context_menu(self, position):
        item = self.file_tree.itemAt(position)
        if item and not item.isSelected():
            self.file_tree.clearSelection()
            item.setSelected(True)

        menu = QMenu()
        target_menu = menu.addMenu("Set Target")
        act_auto = target_menu.addAction("Auto")
        act_auto.triggered.connect(lambda: self.file_manager.set_target_for_selected(0))
        act_sd = target_menu.addAction("microSD")
        act_sd.triggered.connect(lambda: self.file_manager.set_target_for_selected(1))
        act_nand = target_menu.addAction("System memory (NAND)")
        act_nand.triggered.connect(lambda: self.file_manager.set_target_for_selected(2))

        retry = [it.text(1) for it in self.file_tree.selectedItems()
                 if (it.data(4, Qt.ItemDataRole.UserRole) or 0) in (3, 4)]  # failed, skipped
        if retry:
            menu.addSeparator()
            act_retry = menu.addAction(f"Retry ({len(retry)})" if len(retry) > 1 else "Retry")
            act_retry.triggered.connect(lambda: self.server_manager.session.retry(retry))

        folder = Path(item.data(5, FILE_PATH_ROLE)) if item and item.data(0, IS_FOLDER_ROLE) else None
        if folder and release_queue.can_edit(self.file_manager, folder):
            menu.addSeparator()
            act_release = menu.addAction("Choose What to Install...")
            act_release.triggered.connect(lambda: release_queue.edit(self.file_manager, folder))

        if len(self.file_tree.selectedItems()) == 1 and item and not folder:
            path = Path(item.data(5, FILE_PATH_ROLE) or '')
            if path.suffix.lower() == '.nsp':
                menu.addSeparator()
                act_send = menu.addAction("Send Update to Switch 2 (Wi-Fi)...")
                act_send.triggered.connect(lambda: self.send_update_to_switch2(path))

        menu.addSeparator()
        act_next = menu.addAction("Set as Next in Queue")
        act_next.triggered.connect(self.move_selected_next)
        act_up = menu.addAction("Move Up (Alt+Up)")
        act_up.triggered.connect(self.move_selected_up)
        act_down = menu.addAction("Move Down (Alt+Down)")
        act_down.triggered.connect(self.move_selected_down)
        menu.addSeparator()

        remove_action = QAction("Remove Selected", self)
        remove_action.triggered.connect(self.remove_selected_files)
        menu.addAction(remove_action)
        menu.exec(self.file_tree.viewport().mapToGlobal(position))

    def send_update_to_switch2(self, path=None):
        """Sends one game update over the network; without `path` the user picks the file."""
        if not path:
            path, _ = QFileDialog.getOpenFileName(self, 'Choose a game update', '',
                                                  'Game update (*.nsp)')
        if not path:
            return
        self.sending_update = True
        try:
            send_update_file(Path(path), self, self.log)
        finally:
            self.sending_update = False

    def remove_selected_files(self):
        selected = self.file_tree.selectedItems()
        if not selected: return
        self.file_manager.remove_selected_items(selected)

    def update_presets_menu(self):
        if not self.presets_menu: return
        for action in self.presets_menu.actions():
            if action.data(): self.presets_menu.removeAction(action)
        if self.file_manager.presets_dir.exists():
            for p in sorted(self.file_manager.presets_dir.glob('*.dbi')):
                a = QAction(p.stem, self)
                a.setData(str(p))
                a.triggered.connect(lambda c, f=p: self.file_manager.load_preset(f))
                self.presets_menu.addAction(a)

    def log(self, level, message):
        t = datetime.now().strftime('%H:%M:%S')
        print(f"[{t}] [{level.upper()}] {message}") # Console logging
        c = {'debug':'#9E9E9E','info':'#2196F3','success':'#4CAF50','warning':'#FF9800','error':'#F44336'}.get(level,'#000')
        i = {'debug':'🔍','info':'ℹ️','success':'✓','warning':'⚠','error':'✗'}.get(level,'')
        display = escape(str(message)).replace('\n', '<br>')
        self.log_text.append(f'<span style="color:{c};">[{t}] {i} {display}</span>')
        if self.log_text.document().lineCount() > 1000:
             self.log_text.setPlainText(self.log_text.toPlainText()[-5000:])
        if self._log_writer is not None:
            self._log_writer.submit(self._append_log, self.log_path, f"[{t}] [{level.upper()}] {message}\n")

    @staticmethod
    def _append_log(path, line):
        try:
            with open(path, 'a', encoding='utf-8') as f:
                f.write(line)
        except OSError:
            pass

    def clear_log(self): self.log_text.clear()

    def apply_theme(self, theme_mode: str):
        self.config.set('theme', theme_mode)
        target = self.theme_manager.get_system_theme() if theme_mode == 'auto' else theme_mode
        self.setStyleSheet(self.theme_manager.get_theme(target))
        
        if self.progress_delegate:
            if target == 'dark': self.progress_delegate.set_theme_color('#2196F3')
            else: self.progress_delegate.set_theme_color('#4CAF50')
            self.file_tree.viewport().update()

        if hasattr(self, 'current_progress') and hasattr(self.current_progress, 'set_theme_color'):
            if target == 'dark': self.current_progress.set_theme_color('#2196F3')
            else: self.current_progress.set_theme_color('#4CAF50')

        if theme_mode != 'auto': self.log('info', f'Applied {theme_mode} theme')

    def on_system_theme_changed(self):
        if self.config.get('theme') == 'auto': self.apply_theme('auto')

    def show_about(self):
        QMessageBox.about(self, 'About', f'<h2>DBI Backend Qt</h2><p>Version {__version__}</p>')

    def offer_usb_driver_install(self, problem: str = 'manual'):
        """Ask once per run (always when chosen from the menu) and install the
        driver or udev rule the console needs."""
        if self._driver_thread is not None and self._driver_thread.isRunning():
            return
        if problem != 'manual':
            if self._driver_offered:
                return
            self._driver_offered = True
        if sys.platform == 'win32':
            text = ('Install the WinUSB driver for the Nintendo Switch?\n\n'
                    'Without it Windows does not let DBI Backend talk to the console over USB. '
                    'Windows will ask for administrator permission.')
        else:
            text = ('Allow your user to access the Nintendo Switch over USB?\n\n'
                    f'This installs a udev rule ({UDEV_RULE_PATH}) and asks for your password.')
        if QMessageBox.question(self, 'USB Driver', text) != QMessageBox.StandardButton.Yes:
            self.log('warning', 'USB driver not installed. Use Help > Install USB Driver to install it later.')
            return
        self.log('info', 'Installing USB driver...')
        self._driver_thread = DriverInstallThread(self)
        self._driver_thread.done.connect(self._on_usb_driver_installed)
        self._driver_thread.start()

    def _on_usb_driver_installed(self, ok: bool, message: str):
        self.log('success' if ok else 'error', message.splitlines()[0])
        if ok:
            QMessageBox.information(self, 'USB Driver', message)
        else:
            QMessageBox.warning(self, 'USB Driver', message)

    def handle_external_files(self, message: str):
        lines = [line.strip() for line in message.strip().split('\n') if line.strip()]
        if not lines:
            return
        if len(lines) == 1:
            p = Path(lines[0])
            if p.suffix.lower() == '.dbi' and p.exists():
                self.file_manager.load_preset(p)
                self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized | Qt.WindowState.WindowActive)
                self.activateWindow()
                self.raise_()
                return

        paths = [Path(line) for line in lines]
        self.file_manager.ingest_paths(paths)
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized | Qt.WindowState.WindowActive)
        self.activateWindow()
        self.raise_()

    def dragEnterEvent(self, e: QDragEnterEvent):
        if e.mimeData().hasUrls(): e.acceptProposedAction()

    def dropEvent(self, e: QDropEvent):
        urls = e.mimeData().urls()
        if not urls:
            return
        if len(urls) == 1:
            p = Path(urls[0].toLocalFile())
            if p.suffix.lower() == '.dbi' and p.exists():
                self.file_manager.load_preset(p)
                return

        paths = [Path(url.toLocalFile()) for url in urls]
        self.file_manager.ingest_paths(paths)

    def restore_geometry(self):
        g = self.config.get('window_geometry')
        if g:
            try: self.restoreGeometry(base64.b64decode(g))
            except: pass

    def restore_splitter_sizes(self):
        s = self.config.get('splitter_sizes')
        if s: self.splitter.setSizes(s)

    def restore_zoom_level(self):
        z = self.config.get('file_tree_zoom', 0)
        self.file_tree.zoom_level = z
        self.file_tree.apply_zoom()

    def update_splitter_handles(self):
        s = self.splitter.sizes()
        for i in range(self.splitter.count() - 1):
            h = self.splitter.handle(i + 1)
            if isinstance(h, CustomSplitterHandle):
                h.is_collapsed = (s[i + 1] == 0)
                h.update()


    def skip_mode(self) -> int:
        return self.skip_mode_combo.currentIndex()

    def on_skip_mode_changed(self, mode: int):
        self.config.set('skip_installed_mode', mode)
        self.config.save()
        uh = self.server_manager.usb_handler
        if uh:
            uh.skip_mode = mode  # goes out with the next list the console polls
        self.log('info', f'Already installed: {self.skip_mode_combo.currentText()}')

    def on_hibernate_toggled(self, checked: bool):
        # not saved: every start begins with it off, so an overnight run is a choice made that day
        self._woke_at = None
        if checked:
            self.server_manager.snooze_inactivity()
        self.log('info', f"Auto-hibernation {'enabled (5 min idle)' if checked else 'disabled'}")

    def _check_inactivity(self):
        """Every second: after 5 minutes without the console, offer hibernation."""
        if not (self.hibernate_checkbox and self.hibernate_checkbox.isChecked()):
            return
        if self.sd.ctl.busy or self.sending_update:     # a card job is activity: the 5 minutes start after it has ended
            if self._hibernate_box is not None:
                self._close_hibernation_box(None)
            self.server_manager.snooze_inactivity()
            return
        now = time.time()
        if self._woke_at is not None:
            if now - self._last_check > 30:  # this 1 s timer stood still: the PC slept
                self._woke_at = now
                self.log('info', f'The PC woke up (last input {user_idle_seconds()} s ago).')
            self._last_check = now
            if user_came_back(user_idle_seconds(), now - self._woke_at):
                self._close_hibernation_box(None)
                self.log('info', 'You are back at the PC.')
                self.hibernate_checkbox.setChecked(False)
                return
        box = getattr(self, '_hibernate_box', None)
        if box is not None and box.isVisible():
            handler = self.server_manager.get_active_handler()
            inactivity = handler.get_inactivity_seconds() if handler else None
            if inactivity is not None and inactivity < 5.0:
                self._close_hibernation_box('Client activity detected: hibernation cancelled.')
            else:
                self._hibernation_tick()
            return

        inactivity_sec = self.server_manager.get_inactivity_seconds()
        if inactivity_sec is not None and inactivity_sec >= 300.0:  # 5 minutes
            self.log('warning', 'No client activity for 5 minutes. Preparing hibernation.')
            self.offer_hibernation()
        elif inactivity_sec is None and self._woke_at is not None and now - self._woke_at >= RETRY_SECONDS:
            # the servers were stopped before sleeping, so there is no client to wait for
            self.log('warning', 'The PC woke up and nobody is back. Preparing hibernation again.')
            self.offer_hibernation()

    def offer_hibernation(self):
        """Nobody at the PC: a 3 minute countdown. Someone at it: only a button, the PC
        never goes to sleep under a person who did not notice the window. The box
        follows the person: it switches mode while it is open. The taskbar button
        flashes in both cases."""
        self._hibernate_left = None
        box = self._hibernate_box = QMessageBox(self)
        box.setWindowTitle('PC Hibernation')
        box.setIcon(QMessageBox.Icon.Warning)
        self._hibernate_now_btn = box.addButton('Hibernate now', QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton('Cancel', QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.setModal(False)
        box.finished.connect(self._on_hibernation_box_closed)
        self._hibernation_tick()
        box.show()
        QApplication.alert(self, 0)  # flash the taskbar button until the window is looked at

    def _hibernation_tick(self):
        was_counting = self._hibernate_left is not None
        self._hibernate_left, now = countdown_step(user_idle_seconds(), self._hibernate_left)
        if now:
            self._close_hibernation_box(None)
            self.execute_hibernation()
            return
        if self._hibernate_left is None:
            text = ('The console has been idle for over 5 minutes.\n\n'
                    'Someone is using this PC, so it will not hibernate by itself. '
                    'Press "Hibernate now" to hibernate it.')
        else:
            m, sec = divmod(self._hibernate_left, 60)
            text = ('The console has been idle for over 5 minutes.\n\n'
                    f'Nobody is using this PC. It will hibernate in {m}:{sec:02d}.\n'
                    'Move the mouse or press Cancel to stop it.')
            if not was_counting:
                QApplication.alert(self, 0)
        self._hibernate_box.setText(text)

    def _close_hibernation_box(self, message):
        box = self._hibernate_box
        self._hibernate_box = None
        if box is not None:
            box.finished.disconnect(self._on_hibernation_box_closed)
            box.close()
        if message:
            self.server_manager.snooze_inactivity()
            self.log('info', message)

    def _on_hibernation_box_closed(self, _result):
        box, self._hibernate_box = self._hibernate_box, None
        if box is not None and box.clickedButton() is self._hibernate_now_btn:
            self.execute_hibernation()
        else:
            self.server_manager.snooze_inactivity()
            self.log('info', 'PC Hibernation cancelled by user.')

    def execute_hibernation(self):
        if self.sd.ctl.busy:
            self.log('warning', 'Not hibernating: a card job is running.')
            return
        self.log('warning', 'Putting PC into hibernation now...')
        # Safely stop any running servers before hibernation
        try:
            if self.server_manager.usb_handler:
                self.server_manager.stop_usb_server()
            if self.server_manager.http_handler:
                self.server_manager.stop_http_server()
            if self.server_manager.ftp_handler:
                self.server_manager.stop_ftp_server()
        except Exception as e:
            self.log('error', f'Error stopping servers before hibernation: {e}')

        import os
        if sys.platform == 'win32':
            # the box stays ticked until a person is back: a PC that woke by itself sleeps again
            self._woke_at = self._last_check = time.time()
            os.system("shutdown /h")
        else:
            self.log('error', 'Hibernation is only supported on Windows')

    # --- SD card engine and MCP settings (Tools menu) ---
    def choose_sd_engine(self):
        if self.sd.ctl.busy or self.sd.panel._scan is not None:
            self.statusBar.showMessage('Wait for the operation on the SD card in this PC to finish.', 5000)
            return
        path, _ = QFileDialog.getOpenFileName(
            self, 'SD card in this PC – nxsd engine', self.config.get('sd_engine_path', '') or '', 'nxsd (nxsd.exe nxsd);;All Files (*)')
        if path:
            self.config.set('sd_engine_path', path)
            self.sd.panel.engine_path = path
            self.sd.panel.engine_label.clear()
            self.sd.panel.refresh_cards()

    def set_sd_work_dir(self, folder: str) -> str:
        """Save the work folder; returns an error text, or '' when it was saved. Empty = the default."""
        if folder:
            here = Path(folder).absolute()
            if any(eng.is_card_root(p, self.sd.ctl.keys) for p in (here, *here.parents)):
                return 'The work folder cannot be on the SD card.'
            if not here.is_dir():
                return 'The work folder does not exist.'
        self.config.set('sd_work_dir', folder)
        return ''

    def choose_sd_work_dir(self):
        if self.sd.ctl.busy:
            self.statusBar.showMessage('Wait for the operation on the SD card in this PC to finish.', 5000)
            return
        folder = QFileDialog.getExistingDirectory(
            self, 'SD card in this PC – folder for the work data (empty disk space of 100 GB or more)',
            self.config.get('sd_work_dir', '') or '')
        if folder:
            error = self.set_sd_work_dir(folder)
            if error:
                QMessageBox.warning(self, 'SD card in this PC', error)

    def start_mcp(self):
        """Serve MCP on 127.0.0.1:<port>/mcp. Tool calls are handed to this (main) thread."""
        self.stop_mcp()
        self._mcp_dispatch = self._mcp_dispatch or MainThreadDispatcher()
        port = self.mcp_port()
        server = McpServer(build_tools(self, self._mcp_dispatch), self._mcp_dispatch,
                           port=port, version=__version__)
        try:
            server.start_first_free()       # the first window keeps the chosen port, the next ones take the next free ports
        except OSError as e:
            self.log('error', f'MCP server could not start on port {port}: {e}')
            self.mcp_action.setChecked(False)
            return
        self.mcp = server
        if server.port != port:
            self.log('info', f'MCP port {port} is taken by another window: using {server.port}')
        if self.instance is not None:
            self.instance.publish(mcp_port=server.port)
        self.mcp_status.setText(f'MCP: {server.url}')
        self.log('info', f'MCP server listening on {server.url} (loopback only, no authentication)')

    def stop_mcp(self):
        if self.mcp is not None:
            self.mcp.stop()
            self.mcp = None
            if self.instance is not None:
                self.instance.publish(mcp_port=0)
            self.mcp_status.setText('')
            self.log('info', 'MCP server stopped')

    def on_mcp_toggled(self, on: bool):
        self.config.set('mcp_enabled', on)
        if on and self.mcp is None:
            self.start_mcp()
        elif not on:
            self.stop_mcp()

    def choose_mcp_port(self):
        port, ok = QInputDialog.getInt(self, 'MCP port', 'Port (127.0.0.1 only):',
                                       self.mcp_port(), 1024, 65535)
        if ok:
            self.config.set('mcp_port', port)
            if self.mcp is not None:
                self.start_mcp()

    def mcp_port(self):
        port = self.config.get('mcp_port')
        return port if type(port) is int and 1024 <= port <= 65535 else 57332

    def on_mcp_allow_write_toggled(self, on: bool):
        if on and QMessageBox.question(
            self, 'MCP',
            'Let MCP clients install, restore and empty trash on the SD card in this PC without asking you?\n\n'
            'Any program on this PC can reach the MCP server (no authentication).',
        ) != QMessageBox.StandardButton.Yes:
            self.mcp_write_action.blockSignals(True)
            self.mcp_write_action.setChecked(False)
            self.mcp_write_action.blockSignals(False)
            return
        self.config.set('mcp_allow_card_write', on)

    def closeEvent(self, e):
        usb = self.server_manager.usb_handler
        if usb and usb.is_running:
            if QMessageBox.question(self, 'Confirm', 'Server running. Exit?') != QMessageBox.StandardButton.Yes:
                e.ignore()
                return
        if self.sd is not None and not self.sd.can_close():
            e.ignore(); return
        if usb and usb.is_running:
            self.server_manager.stop_usb_server()
        if self.server_manager.http_handler and self.server_manager.http_handler.is_running:
            self.server_manager.stop_http_server()
        if self.server_manager.ftp_handler and self.server_manager.ftp_handler.is_running:
            self.server_manager.stop_ftp_server()
        self.stop_mcp()
        if self._log_writer is not None:
            writer, self._log_writer = self._log_writer, None
            writer.shutdown(wait=False)

        self.config.set('window_geometry', base64.b64encode(self.saveGeometry()).decode('utf-8'))
        self.config.set('splitter_sizes', self.sd.other_sizes or self.splitter.sizes())
        self.config.set('file_tree_zoom', self.file_tree.zoom_level)
        self.config.save()
        e.accept()

    log_path = None

    def _init_log_file(self):
        # Tests build MainWindow too; they must not wipe the user's log.
        if 'pytest' in sys.modules:
            return
        self.log_path = 'log.txt'
        self._log_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix='app-log')
        try:
            # keep the previous run: after a crash or a reboot it is the only record
            if Path(self.log_path).exists():
                Path(self.log_path).replace('log.prev.txt')
            with open(self.log_path, 'w', encoding='utf-8') as f:
                f.write(f"=== Log {datetime.now()} ===\n")
        except: pass

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Space:
            self.file_manager.invert_selected_files()
            e.accept()
        else: super().keyPressEvent(e)
