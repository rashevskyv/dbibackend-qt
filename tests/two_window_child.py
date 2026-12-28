"""One real window for tests/test_instances.py: main.main() with the settings, presets and resume
files in a folder of the test. Files that other starts hand over are written to RECEIVED."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
work = Path(os.environ['TWO_WINDOW_DIR'])

import main                                       # noqa: E402
from src import main_window as mw                 # noqa: E402
from src.config_manager import ConfigManager      # noqa: E402
from src.preset_manager import PresetManager     # noqa: E402

init = ConfigManager.__init__
ConfigManager.__init__ = lambda self, config_path=None: init(self, work / 'config.json')
PresetManager._get_presets_directory = staticmethod(lambda: work / 'saved')
(work / 'saved').mkdir(exist_ok=True)
mw.windows_driver_missing = lambda: False
received = work / 'received.txt'
real = mw.MainWindow.handle_external_files


def record(self, message):
    with open(received, 'a', encoding='utf-8') as f:
        f.write(message + '\n')
    real(self, message)


mw.MainWindow.handle_external_files = record
os.chdir(work)
main.main()
