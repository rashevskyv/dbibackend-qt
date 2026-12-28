"""Shared helpers for the SD card / MCP tests (they all run against tests/fake_nxsd.py only)."""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

FAKE = Path(__file__).resolve().parent / 'fake_nxsd.py'
GAME_NAMES = ['Super Game [0100ABCD12345000][v0] (US).nsp', 'Other Game [0100ABCD12346000][v65536].nsp']


def make_card(root: Path) -> Path:
    """Synthetic NAND and content tree used only by the fake."""
    (root / 'emuMMC').mkdir(parents=True)
    (root / 'switch').mkdir()
    (root / 'emuMMC' / 'emummc.ini').write_text('[emummc]\nenabled=1\npath=emuMMC/SD00\nnintendo_path=emuMMC/SD00/Nintendo\n')
    (root / 'switch' / 'prod.keys').write_text('')
    (root / 'switch' / 'title.keys').touch()
    emu = root / 'emuMMC' / 'SD00'
    (emu / 'eMMC').mkdir(parents=True)
    (emu / 'Nintendo' / 'Contents' / 'registered').mkdir(parents=True)
    sample = json.loads((FAKE.parent / 'data' / 'probe_sample.json').read_text(encoding='utf8'))
    (emu / 'eMMC' / '00').write_text(json.dumps(sample['titles']['emuMMC']))
    return root


def make_nsps(folder: Path, names=GAME_NAMES):
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for n in names:
        p = folder / n
        p.write_text(json.dumps({'metas': [{'name': p.stem}]}))
        out.append(p)
    return out


def calls(log: Path):
    """The fake engine's argv log: one list per call."""
    if not log.exists():
        return []
    return [json.loads(l) for l in log.read_text(encoding='utf-8').splitlines() if l]


def wait_until(cond, timeout=15.0):
    from PyQt6.QtWidgets import QApplication
    end = time.time() + timeout
    while time.time() < end:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    QApplication.processEvents()
    return bool(cond())
