"""The drive list shows every candidate (a bad card too) and the panel says exactly what is wrong."""
import sys

import pytest

from src import sd_engine as eng
from tests.sd_testkit import make_card


def test_every_reason_has_its_text(tmp_path):
    keys = tmp_path / 'keys'
    assert 'cannot be read' in eng.card_problems(tmp_path / 'none')[0]
    assert eng.card_problems('') == ['No card is selected.']

    card = tmp_path / 'c'
    card.mkdir()
    (card / 'switch').mkdir()
    (card / 'switch' / 'prod.keys').touch()
    (card / 'switch' / 'title.keys').touch()
    assert 'No emuMMC found' in eng.card_problems(card)[0] and 'emuMMC folder is missing' in eng.card_problems(card)[0]
    assert 'Start the emuMMC once on the console' in eng.card_problems(card)[0]

    (card / 'emuMMC').mkdir()
    text = eng.card_problems(card)[0]
    assert 'emummc.ini is missing' in text and 'press Refresh' in text

    (card / 'emuMMC' / 'emummc.ini').write_text('[emummc]\nenabled=1\nnintendo_path=emuMMC/SD00/Nintendo\n')
    text = eng.card_problems(card)[0]
    assert 'no Nintendo folder' in text and 'emuMMC/SD00/Nintendo' in text
    (card / 'emuMMC' / 'SD00' / 'Nintendo').mkdir(parents=True)
    assert eng.card_problems(card) == [] and eng.is_card_root(card)

    # a raw-partition emuMMC has no nintendo_path: valid
    (card / 'emuMMC' / 'emummc.ini').write_text('[emummc]\nenabled=1\nsector=0x2\n')
    assert eng.card_problems(card) == []

    keys.mkdir()
    (keys / 'title.keys').touch()
    text = eng.card_problems(card, keys)[0]
    assert text.startswith('prod.keys is missing') and str(keys) in text
    (keys / 'title.keys').unlink()
    (keys / 'prod.keys').touch()
    assert eng.card_problems(card, keys) == []                # title.keys is optional

    bare = tmp_path / 'bare'
    bare.mkdir()
    assert len(eng.card_problems(bare)) == 2                  # no emuMMC and no keys: both are named


def test_invalid_and_missing_drives_are_still_listed(tmp_path, monkeypatch):
    good = make_card(tmp_path / 'good')
    empty = tmp_path / 'H'
    empty.mkdir()
    reader = tmp_path / 'reader'                              # a card reader without media
    reader.mkdir()
    monkeypatch.setattr(eng, 'candidate_roots', lambda: [good, empty, reader])
    monkeypatch.setattr(eng, '_drive_facts',
                        lambda p: None if p == reader else ('SWITCH', 'exFAT', 128 << 30))
    last = tmp_path / 'last-used'                             # the last used card is gone: still selectable
    rows = eng.list_drives([str(last), str(good), ''])
    by_path = {p: (text, ok) for p, text, ok in rows}
    assert list(by_path) == [str(good), str(empty), str(last)]
    assert by_path[str(good)][1] and by_path[str(good)][0].endswith('ok')
    assert not by_path[str(empty)][1] and by_path[str(empty)][0].endswith('needs attention')
    assert 'SWITCH' in by_path[str(empty)][0] and 'exFAT' in by_path[str(empty)][0] and '128.0 GB' in by_path[str(empty)][0]
    assert not by_path[str(last)][1]
    assert eng.find_cards([str(last)]) == [good]               # the old list of valid cards is unchanged


@pytest.fixture
def window():
    from PyQt6.QtWidgets import QApplication
    from src.main_window import MainWindow
    app = QApplication.instance() or QApplication(sys.argv)
    w = MainWindow()
    yield w
    w.deleteLater()


def test_panel_selects_a_bad_drive_and_warns_once(window, tmp_path):
    panel, sd = window.sd.panel, window.sd
    bad = tmp_path / 'H'
    bad.mkdir()
    panel.set_cards([str(bad)], '', {str(bad): f'{bad}  (X, exFAT, 64.0 GB)  needs attention'})
    assert panel.selected_card() == str(bad) and 'needs attention' in panel.card_combo.currentText()
    problems = eng.card_problems(bad)
    sd._apply_actions(str(bad), {'problems': problems, 'connected': False})
    assert panel.hint_label.text() == '\n'.join(problems) and 'No emuMMC found' in panel.hint_label.text()
    assert not panel.hint_label.isHidden() and not panel.read_btn.isEnabled()
    assert panel.recovery_only                                 # Install and Empty trash stay off too
    # Refresh after the emuMMC exists: the warning goes and Read card works
    make_card(tmp_path / 'ok')
    sd._apply_actions(str(bad), {'problems': [], 'connected': True})
    assert panel.hint_label.isHidden() and panel.read_btn.isEnabled() and not panel.recovery_only
