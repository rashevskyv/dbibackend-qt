"""
Keep the PC awake while a card job runs. (The copy of the next packages was replaced by the engine's
`prestage`, see sd_prestage.py; this module only keeps `keep_awake`.)
"""
import ctypes
import sys


def keep_awake(on: bool):
    """Keep the PC from sleeping (the display may turn off). Per thread: call it in the same thread."""
    if sys.platform == 'win32':
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))
