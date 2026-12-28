"""The window that sends one game update to a Switch 2 over the network (see update_share.py)."""
import time
from html import escape
from pathlib import Path

from PyQt6.QtCore import QThread, pyqtSignal
from PyQt6.QtWidgets import QDialog, QHBoxLayout, QLabel, QMessageBox, QProgressBar, QPushButton, QVBoxLayout

from . import update_share as share
from .network_transfer_handler import NetworkTransferHandler
from .sd_prefetch import keep_awake
from .utility_functions import format_size, format_time

TITLE = 'Send update to Switch 2'


class SendThread(QThread):
    state = pyqtSignal(str, str)
    progress = pyqtSignal(object)   # bytes sent: an int here would be cut to 32 bits
    ended = pyqtSignal(str)         # '' = sent, else the reason

    def __init__(self, package: share.Package, parent=None):
        super().__init__(parent)
        self.package = package
        self.stop = False
        self._shown_at = 0.0

    def _progress(self, sent: int):
        now = time.monotonic()
        if now - self._shown_at >= 0.2 or sent == self.package.total:
            self._shown_at = now
            self.progress.emit(sent)

    def run(self):
        keep_awake(True)    # per thread: set and cleared here
        try:
            share.send_update(self.package, self.state.emit, self._progress, lambda: self.stop)
            self.ended.emit('')
        except share.Cancelled:
            pass
        except (share.ShareError, OSError) as e:
            self.ended.emit(str(e))
        finally:
            keep_awake(False)


class SendUpdateDialog(QDialog):
    def __init__(self, package: share.Package, parent=None, log=lambda level, text: None):
        super().__init__(parent)
        self.package, self.log = package, log
        self.sending = False
        self._started = 0.0
        self.setWindowTitle(TITLE)
        self.setMinimumWidth(560)

        layout = QVBoxLayout(self)
        head = QLabel(f'<b>{escape(package.name)}</b><br>Update v{package.version >> 16} · {format_size(package.total)}')
        head.setWordWrap(True)
        layout.addWidget(head)
        ip, *others = NetworkTransferHandler.get_local_ips()
        steps = ('<ol><li>The game must be installed on the console. Close the game.</li>'
                 '<li>Connect the console to the same network as this PC.</li>'
                 '<li>On the console open Kefir Hub → Console Transfer → Receive game update.</li>'
                 f'<li>Enter this address: <span style="font-size:18pt"><b>{ip}</b></span></li></ol>')
        if others:
            steps += f'If the console cannot connect, try: {", ".join(others)}.<br>'
        steps += 'If Windows asks about the firewall, allow access on private networks.'
        self.steps = QLabel(steps)
        self.steps.setWordWrap(True)
        layout.addWidget(self.steps)
        self.status = QLabel('Starting…')
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.hide()
        layout.addWidget(self.bar)
        row = QHBoxLayout()
        row.addStretch()
        self.button = QPushButton('Cancel')
        self.button.clicked.connect(self.reject)
        row.addWidget(self.button)
        layout.addLayout(row)

        self.thread_ = SendThread(package, self)
        self.thread_.state.connect(self._on_state)
        self.thread_.progress.connect(self._on_progress)
        self.thread_.ended.connect(self._on_ended)
        self.thread_.start()

    def _on_state(self, what: str, address: str):
        self.sending = what == 'sending'
        text = {
            'waiting': 'Waiting for the console…',
            'asking': f'{address} is connected. Press Install on the console.',
            'declined': f'{address} closed the connection without taking the update. If it is your console, its screen shows the reason. Waiting again…',
            'sending': f'Sending to {address}…',
        }[what]
        if self.sending:
            self._started = time.monotonic()
            self.steps.hide()
            self.bar.show()
        self.status.setText(text)
        self.log('info', f'Send update "{self.package.name}": {text}')

    def _on_progress(self, sent: int):
        total = self.package.total
        speed = sent / max(time.monotonic() - self._started, 0.001)
        self.bar.setValue(sent * 1000 // total)
        self.status.setText(f'{format_size(sent)} of {format_size(total)} · {format_size(speed)}/s · '
                            f'{format_time(int((total - sent) / max(speed, 1)))} left')

    def _on_ended(self, error: str):
        self.sending = False
        self.button.setText('Close')
        # the PC never learns whether the install worked: only the console knows
        text = error or 'The whole update is sent. The console now checks and installs it: look at its screen.'
        self.status.setText(text)
        self.log('error' if error else 'success', f'Send update "{self.package.name}": {text}')

    def reject(self):   # Cancel, Close, Esc and the window's own button
        if self.sending and QMessageBox.question(
                self, TITLE, 'Stop sending? The console will not install the update.') != QMessageBox.StandardButton.Yes:
            return
        self.thread_.stop = True
        self.thread_.wait()     # it looks at `stop` several times a second
        super().reject()


def send_update_file(path: Path, parent=None, log=lambda level, text: None):
    try:
        package = share.open_package(path)
    except (share.ShareError, OSError) as e:
        QMessageBox.warning(parent, TITLE, f'{Path(path).name}\n\n{e}')
        return
    if NetworkTransferHandler.get_local_ip().startswith('127.'):
        QMessageBox.warning(parent, TITLE, 'This PC is not connected to a network. Connect it to the same network '
                                           'as the console and try again.')
        return
    dialog = SendUpdateDialog(package, parent, log)
    dialog.exec()
    dialog.deleteLater()
