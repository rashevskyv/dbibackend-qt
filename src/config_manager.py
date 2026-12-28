"""
Configuration Manager
Handles application settings and persistence
"""

import json
import os
import time
from pathlib import Path
from typing import Any, Optional


class ConfigManager:
    """Manages application configuration"""

    DEFAULT_CONFIG = {
        'theme': 'auto',
        'auto_connect': True,
        'http_port': 8080,
        'http_ip': '',
        'ftp_port': 2121,
        'ftp_ip': '',
        # Separate directories for different actions
        'last_file_directory': '',
        'last_folder_directory': '',
        'last_preset_directory': '',
        'smart_preset_load': False,
        'window_geometry': None,
        'splitter_sizes': None,
        'file_tree_zoom': 0,
        # SD card mode (nxsd engine) and the MCP server
        'sd_engine_path': '',
        'sd_last_card': '',
        'sd_keys_dir': '',
        'sd_work_dir': '',
        'sd_full_check': False,
        'mcp_enabled': False,
        'mcp_port': 57332,
        'mcp_allow_card_write': False,
    }

    def __init__(self, config_path: Optional[Path] = None):
        """Initialize configuration manager"""
        if config_path is None:
            import sys
            if getattr(sys, 'frozen', False):
                app_dir = Path(sys.executable).parent
            else:
                app_dir = Path(__file__).parent.parent
            
            if app_dir.name == 'src': 
                app_dir = app_dir.parent
                
            self.config_path = app_dir / 'config.json'
        else:
            self.config_path = config_path

        self.config = {}
        self._changed = set()      # keys set here since the last save
        self.load()

    def load(self):
        """Load configuration from file"""
        if self.config_path.exists():
            try:
                with open(self.config_path, 'r', encoding='utf-8') as f:
                    self.config = json.load(f)
            except Exception as e:
                print(f'Failed to load config: {e}')
                self.config = self.DEFAULT_CONFIG.copy()
        else:
            self.config = self.DEFAULT_CONFIG.copy()

    def save(self):
        """Write only the keys this window changed into the file as it is now.
        Several windows share config.json: a plain dump of our copy would erase what another one saved."""
        from .instances import ExclusiveLock
        # One window at a time reads, merges and replaces the file: two saves at once must not lose a key.
        lock = ExclusiveLock('config', self.config_path.parent / 'state')
        end = time.monotonic() + 2.0
        while not lock.acquire() and time.monotonic() < end:
            time.sleep(0.05)                         # best effort: after 2 s the save goes on without it
        try:
            self._save_merged()
        finally:
            lock.release()

    def _save_merged(self):
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                with open(self.config_path, 'r', encoding='utf-8') as f:
                    disk = json.load(f)
                if not isinstance(disk, dict):
                    raise ValueError('not an object')
            except (OSError, ValueError):
                disk = dict(self.config)             # no usable file: write everything we have
            else:
                disk.update({k: self.config[k] for k in self._changed if k in self.config})
            tmp = self.config_path.with_suffix(f'.{os.getpid()}.tmp')
            tmp.write_text(json.dumps(disk, indent=2), encoding='utf-8')
            for attempt in range(20):                # Windows refuses the replace while another window reads it
                try:
                    tmp.replace(self.config_path)    # atomic: a reader never sees half a file
                    break
                except PermissionError:
                    if attempt == 19:
                        tmp.unlink(missing_ok=True)
                        raise
                    time.sleep(0.05)
            self.config, self._changed = disk, set()
        except Exception as e:
            print(f'Failed to save config: {e}')

    def get(self, key: str, default: Any = None) -> Any:
        """Get configuration value with fallback to default"""
        return self.config.get(key, default if default is not None else self.DEFAULT_CONFIG.get(key))

    def set(self, key: str, value: Any):
        """Set configuration value"""
        self.config[key] = value
        self._changed.add(key)
