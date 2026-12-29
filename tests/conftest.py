"""Window tests must not read the owner's settings, presets, rollback data or drives."""
import pytest

from src import sd_engine
from src.config_manager import ConfigManager
from src.preset_manager import PresetManager


@pytest.fixture(autouse=True)
def isolated_window(tmp_path, monkeypatch):
    init = ConfigManager.__init__
    monkeypatch.setattr(ConfigManager, '__init__',
                        lambda self, config_path=None: init(self, config_path or tmp_path / 'config.json'))
    monkeypatch.setattr(PresetManager, '_get_presets_directory', staticmethod(lambda: tmp_path / 'saved'))
    monkeypatch.setattr(sd_engine, 'candidate_roots', lambda: [])
    monkeypatch.setattr(sd_engine, 'data_dir', lambda: tmp_path / 'nxsd')
    monkeypatch.setattr(sd_engine, 'NXSD_URL', '')      # a test never downloads the engine from the network
    monkeypatch.setenv('FAKE_NXSD_PRESTAGE', 'old')     # the prestage tests turn the new engine on
    monkeypatch.setenv('FAKE_NXSD_STREAM', 'old')       # the rolling inspection tests turn the new engine on


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    """Registry, slot and card locks of the windows live in a folder of the test."""
    monkeypatch.setenv('DBIQT_STATE_DIR', str(tmp_path / 'state'))
