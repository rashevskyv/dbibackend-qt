#!/usr/bin/env python3
"""
DBI Backend Qt - Main Entry Point
Enhanced GUI for DBI file transfer to Nintendo Switch
"""

import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent)) # Add parent directory of src to path
from PyQt6.QtWidgets import QApplication
from PyQt6.QtCore import Qt, QTimer
from src.main_window import MainWindow
from src import sd_engine as eng
from src.instances import Instance, pid_alive
from src.single_instance import SingleInstanceManager, forward_files


def main():
    """Main application entry point"""
    app = QApplication(sys.argv)
    # Set Fusion style for consistent cross-platform look and better QSS handling
    app.setStyle('Fusion')
    
    app.setApplicationName('DBI Backend Qt')
    app.setOrganizationName('DBI Backend')

    # Starting the program always opens a new window. Files given as arguments (a double-click on a
    # package or a preset) go to the window that was active last; a new window opens only if none takes them.
    args = sys.argv[1:] or None
    if args and forward_files(args):
        print("Files sent to the window that was active last.")
        sys.exit(0)

    instance = Instance()
    instance_manager = SingleInstanceManager(instance)
    instance_manager.start()

    window = MainWindow()
    window.attach_instance(instance)
    instance_manager.message_received.connect(window.handle_external_files)
    app.applicationStateChanged.connect(
        lambda state: state == Qt.ApplicationState.ApplicationActive and instance.touch())
    instance.touch()

    # Process command line arguments (for "Send to" integration)
    if args:
        window.handle_external_files("\n".join(args))

    window.show()
    QTimer.singleShot(0, window.offer_resume)

    # Cleanup on exit
    eng.sweep_probe_dirs(pid_alive)                 # probe folders of windows that crashed
    app.aboutToQuit.connect(instance_manager.cleanup)
    app.aboutToQuit.connect(lambda: shutil.rmtree(eng.probe_dir(), ignore_errors=True))

    sys.exit(app.exec())


if __name__ == '__main__':
    main()