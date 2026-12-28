"""
Instance messaging (Qt side of src/instances.py).
Every window listens on its own local server. Starting the program without files always opens a new window;
starting it with file paths gives them to the window that was active last (see instances.forward).
"""

import os

from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtNetwork import QLocalServer, QLocalSocket

from . import instances

ACK = b'ok'
END = b'\0'          # the message ends here; the window answers ACK after it took the paths


def send_message(server_name: str, message: str, timeout: int = 3000) -> bool:
    """True when the window at `server_name` took the message and said so."""
    socket = QLocalSocket()
    socket.connectToServer(server_name)
    if not socket.waitForConnected(500):
        return False
    socket.write(message.encode('utf-8') + END)
    socket.flush()
    socket.waitForBytesWritten(1000)
    ok = socket.waitForReadyRead(timeout) and bytes(socket.readAll()) == ACK
    socket.disconnectFromServer()
    return ok


def forward_files(args: list) -> bool:
    """Give the paths to the live window that was active last. False: nobody took them, open a new window."""
    paths = [os.path.abspath(a) for a in args]
    return instances.forward('\n'.join(paths), send_message)


class SingleInstanceManager(QObject):
    """The local server of this window."""

    message_received = pyqtSignal(str)  # paths that another start of the program sent

    def __init__(self, instance: instances.Instance):
        super().__init__()
        self.instance = instance
        self.server = None

    def start(self) -> bool:
        self.server = QLocalServer()
        QLocalServer.removeServer(self.instance.server_name)
        if not self.server.listen(self.instance.server_name):
            print(f"Warning: Could not start the instance server: {self.server.errorString()}")
            return False
        self.server.newConnection.connect(self._on_new_connection)
        # No registry entry yet: main.py publishes it (instance.touch) once the window takes files. A launch
        # that forwarded to a half-built window would time out, open its own window, and both would add the files.
        return True

    def _on_new_connection(self):
        client = self.server.nextPendingConnection()
        if not client:
            return
        data = b''
        while END not in data and (client.bytesAvailable() or client.waitForReadyRead(2000)):
            data += bytes(client.readAll())
        message, end, _ = data.partition(END)
        # A sender that gave up before the answer (this window hung) has given the files to another window.
        # Checked before the answer only: after it, the sender may close at once.
        if end and message and client.state() == QLocalSocket.LocalSocketState.ConnectedState:
            try:
                client.write(ACK)              # answer first: adding the files may take long
                client.flush()
                client.waitForBytesWritten(500)
                self.message_received.emit(message.decode('utf-8'))
            except Exception as e:
                print(f"Error handling a message: {e}")
        client.disconnectFromServer()
        client.deleteLater()

    def cleanup(self):
        if self.server:
            self.server.close()
            QLocalServer.removeServer(self.instance.server_name)
        self.instance.remove()
