"""The NAND and SD bars of the cable mode, shown in the "SD in PC" mode (fake engine only)."""
import os
import shutil
from collections import namedtuple
from pathlib import Path

from sd_testkit import wait_until
from test_mcp_and_sd_mode import app  # noqa: F401  (the window fixture)

Usage = namedtuple('Usage', 'total used free')
SHOTS = os.environ.get('SD_BARS_SHOT', '')


def read(app):
    app.mode_switch.setMode('sd')
    app.sd_panel.read_clicked.emit()


def test_both_bars_show_after_the_card_is_read(app, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_NAND', f'{6 << 30},{26 << 30}')
    read(app)
    bars = app.storage_bars
    assert wait_until(lambda: bars.nand_row.total_bytes > 0 and bars.sd_row.total_bytes > 0)
    u = shutil.disk_usage(app.card)
    assert (bars.nand_row.free_bytes, bars.nand_row.total_bytes) == (6 << 30, 26 << 30)
    assert bars.sd_row.total_bytes == u.total and abs(bars.sd_row.free_bytes - u.free) < (1 << 30)
    assert not bars.isHidden() and bars.nand_row.get_value_text().endswith('free')
    if SHOTS:
        app.resize(1100, 760)
        app.show()
        Path(SHOTS).parent.mkdir(parents=True, exist_ok=True)
        assert app.grab().save(SHOTS)


def test_null_and_old_engine_leave_the_nand_bar_unknown(app, monkeypatch):
    for value in ('null', ''):
        monkeypatch.setenv('FAKE_NXSD_NAND', value)
        app.sd.storage.select('')
        read(app)
        assert wait_until(lambda: app.storage_bars.sd_row.total_bytes > 0)
        assert wait_until(lambda: not app.sd.ctl.busy)
        assert app.storage_bars.nand_row.total_bytes == 0 and app.storage_bars.nand_row.get_value_text() == '--'
        assert app.storage_bars.sd_row.get_value_text().endswith('free')


def test_the_sd_bar_follows_the_queue_and_the_nand_bar_stays(app, monkeypatch):
    from src import sd_storage
    monkeypatch.setenv('FAKE_NXSD_NAND', f'{6 << 30},{26 << 30}')
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.03')
    state = {'free': 100 << 30, 'n': 0}

    def usage(path):
        state['n'] += 1
        state['free'] -= 1 << 30
        return Usage(200 << 30, 0, state['free'])
    monkeypatch.setattr(sd_storage.shutil, 'disk_usage', usage)
    read(app)
    assert wait_until(lambda: app.storage_bars.nand_row.total_bytes > 0)
    assert wait_until(lambda: not app.sd.ctl.busy)
    start, calls_before = app.storage_bars.sd_row.free_bytes, state['n']
    planned = []
    orig = app.storage_bars.set_projection
    monkeypatch.setattr(app.storage_bars, 'set_projection', lambda *a, **k: (planned.append(a), orig(*a, **k))[1])
    app.mode_switch.setMode('http')
    app.file_manager.ingest_paths(app.files)
    app.mode_switch.setMode('sd')
    app.server_manager.toggle_server()
    assert wait_until(lambda: not app.sd.ctl.busy)
    assert wait_until(lambda: app.storage_bars.sd_row.free_bytes < start)       # after each unit and at the end
    assert state['n'] - calls_before >= 2
    assert planned and any(p[1] > 0 for p in planned)                          # the rest of the queue, on the SD row
    assert not app.storage_bars.sd_row.projecting
    assert (app.storage_bars.nand_row.free_bytes, app.storage_bars.nand_row.total_bytes) == (6 << 30, 26 << 30)


def test_the_bars_go_away_when_the_card_is_removed(app, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_NAND', f'{6 << 30},{26 << 30}')
    read(app)
    assert wait_until(lambda: app.storage_bars.nand_row.total_bytes > 0 and app.storage_bars.sd_row.total_bytes > 0)
    assert wait_until(lambda: not app.sd.ctl.busy)
    shutil.rmtree(app.card)
    app.sd.check_cards()
    assert wait_until(lambda: app.storage_bars.sd_row.total_bytes == 0)      # found by the background look
    assert app.storage_bars.nand_row.total_bytes == 0
    assert app.storage_bars.sd_row.get_value_text() == '--'


def test_leaving_the_mode_gives_the_bars_back_to_the_cable_mode(app, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_NAND', f'{6 << 30},{26 << 30}')
    app.server_manager.session.on_storage_info_received(1 << 30, 10 << 30, 2 << 30, 20 << 30)
    read(app)
    assert wait_until(lambda: app.storage_bars.nand_row.free_bytes == 6 << 30)
    app.mode_switch.setMode('usb')
    assert (app.storage_bars.nand_row.free_bytes, app.storage_bars.sd_row.free_bytes) == (1 << 30, 2 << 30)


def test_the_idle_card_check_never_runs_on_the_gui_thread(app, monkeypatch):
    import threading
    from src import sd_engine
    app.mode_switch.setMode('sd')
    assert wait_until(lambda: not app.sd._looking)
    seen = []
    real = sd_engine.card_problems
    monkeypatch.setattr(sd_engine, 'card_problems',
                        lambda *a, **k: (seen.append(threading.current_thread() is threading.main_thread()), real(*a, **k))[1])
    app.sd.check_cards()
    app.sd.update_actions()
    assert wait_until(lambda: seen and not app.sd._looking)
    assert not any(seen)                                         # a slow reader cannot block the window


def test_a_late_card_look_does_not_disable_the_stop_button(app, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.05')
    app.mode_switch.setMode('http')
    app.file_manager.ingest_paths(app.files)
    app.mode_switch.setMode('sd')
    app.server_manager.toggle_server()
    if app.questions:
        answer(app, True)
    assert wait_until(lambda: app.sd.ctl.busy and app.start_server_btn.isEnabled())
    app.sd.actions_ready.emit(app.card, {'connected': True, 'state': None})   # began before the job
    wait_until(lambda: False, 0.2)
    assert app.start_server_btn.isEnabled()
    assert wait_until(lambda: not app.sd.ctl.busy, 60)


def test_the_install_bar_is_green_while_writing_and_the_theme_color_comes_back(app):
    from types import SimpleNamespace
    from src.sd_bars import INSTALL_COLOR
    from src.sd_progress import Snapshot
    bar = app.current_progress
    theme = bar.bar_color.name()
    job = SimpleNamespace(state='running', file_total=1, inspected={'done': 1, 'total': 1}, units_done=0, card='',
                          ahead={'count': 1, 'bytes': 1 << 30, 'name': 'Next', 'percent': 30})
    app.mode_switch.setMode('sd')
    app.sd.on_ahead(job)
    assert not app.prepare_progress.isHidden() and app.prepare_progress.value() == 30
    app.sd.on_queue_progress(job, Snapshot('write', 1, 1, 'a.nsp', 50, 100, 50, 100, 1 << 20, 5.0))
    assert bar.bar_color.name().lower() == INSTALL_COLOR.lower()
    app.sd.on_queue_progress(job, Snapshot('verify', 1, 1, 'a.nsp', 90, 100, 90, 100, 0.0, 1.0))
    assert bar.bar_color.name() == theme
    app.sd.on_queue_progress(job, Snapshot('write', 1, 1, 'a.nsp', 60, 100, 60, 100, 1 << 20, 5.0))
    app.mode_switch.setMode('usb')
    assert bar.bar_color.name() == theme and app.prepare_progress.isHidden()
