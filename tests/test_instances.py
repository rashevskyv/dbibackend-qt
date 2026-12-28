"""Several windows at once: registry, forwarding of double-clicked files, slots, locks, ports, resume files."""
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from src import instances
from src.config_manager import ConfigManager
from src.instances import ExclusiveLock, Instance, forward, live_instances, lock_is_free, resume_name
from src.mcp_server import McpServer
from src.preset_manager import PresetManager
from src.sd_controller import CARD_IN_USE, SdController, SdError

ROOT = Path(__file__).resolve().parent.parent


def dead_pid() -> int:
    p = subprocess.Popen([sys.executable, '-c', 'pass'])
    p.wait()
    return p.pid


def entry(base, pid, active, server='s'):
    d = base / 'instances'
    d.mkdir(parents=True, exist_ok=True)
    (d / f'{pid}.json').write_text(json.dumps({'pid': pid, 'slot': 9, 'server': server, 'active': active}))


def test_registry_orders_by_activation_and_ignores_stale(tmp_path):
    entry(tmp_path, os.getpid(), 10, 'older')
    other = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
    try:
        entry(tmp_path, other.pid, 20, 'newer')
        stale = dead_pid()
        entry(tmp_path, stale, 99, 'dead')
        assert [e['server'] for e in live_instances(tmp_path)] == ['newer', 'older']
        assert not (tmp_path / 'instances' / f'{stale}.json').exists()          # the stale entry is deleted
        assert [e['server'] for e in live_instances(tmp_path, exclude_pid=other.pid)] == ['older']
    finally:
        other.kill()
        other.wait()


def test_forward_tries_the_active_window_then_the_next(tmp_path):
    other = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
    try:
        entry(tmp_path, os.getpid(), 10, 'second')
        entry(tmp_path, other.pid, 20, 'first')
        tried = []

        def send(server, text):
            tried.append((server, text))
            return server == 'second'                # the first one does not answer

        assert forward('a.nsp', send, tmp_path)
        assert tried == [('first', 'a.nsp'), ('second', 'a.nsp')]
        assert not forward('a.nsp', lambda s, t: False, tmp_path)               # nobody: the caller opens a new window
        assert not forward('a.nsp', send, tmp_path / 'empty')
    finally:
        other.kill()
        other.wait()


def test_slots_and_resume_files(tmp_path):
    a, b = Instance(tmp_path), Instance(tmp_path)
    assert (a.slot, b.slot) == (1, 2)
    assert resume_name(1) == 'resume.dbi' and resume_name(2) == 'resume-2.dbi'
    folder = tmp_path / 'app'
    folder.mkdir()
    for name in ('resume.dbi', 'resume-2.dbi', 'resume-3.dbi', 'resume.tmp', 'resume-x.dbi'):
        (folder / name).write_text('{}')
    # slot 1 is ours, slot 2 belongs to a live window: only the file of the free slot 3 is an orphan
    assert [p.name for p in a.orphan_resume_files(folder)] == ['resume-3.dbi']
    b.remove()
    assert [p.name for p in a.orphan_resume_files(folder)] == ['resume-2.dbi', 'resume-3.dbi']
    c = Instance(tmp_path)
    assert c.slot == 2                                    # the freed slot is reused
    a.remove()
    c.remove()


def test_each_window_mirrors_its_queue_to_its_own_file(tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QApplication
    from src.main_window import MainWindow
    app = QApplication.instance() or QApplication(sys.argv)
    w = MainWindow()
    inst = Instance(tmp_path / 'st')
    inst.slot = 3
    w.attach_instance(inst)
    pm = w.file_manager.preset_manager
    assert pm.resume_path.name == 'resume-3.dbi'
    assert w.windowTitle().endswith('[#3]')
    inst.remove()
    w.deleteLater()


def test_offer_resume_skips_a_live_window_and_offers_a_crashed_one_once(tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QApplication, QMessageBox
    from src.main_window import MainWindow
    app = QApplication.instance() or QApplication(sys.argv)
    base = tmp_path / 'st'
    live = Instance(base)                                  # slot 1: a live window with a queue
    mine = Instance(base)                                  # slot 2: this window
    f = tmp_path / 'g.nsp'
    f.write_bytes(b'x')
    w = MainWindow()
    w.attach_instance(mine)
    pm = w.file_manager.preset_manager
    folder = pm.resume_path.parent
    body = json.dumps({'files': [{'path': str(f), 'checked': True}]})
    (folder / 'resume.dbi').write_text(body)               # the live window's file
    (folder / 'resume-5.dbi').write_text(body)             # a crashed window's file
    asked = []
    monkeypatch.setattr(QMessageBox, 'question', staticmethod(lambda *a, **k: asked.append(a[2]) or QMessageBox.StandardButton.No))
    w.offer_resume()
    assert len(asked) == 1                                 # only the crashed one was offered
    assert (folder / 'resume.dbi').exists()                # the live window's queue stays
    assert not (folder / 'resume-5.dbi').exists()          # offered once
    w._autosave_timer.stop()
    live.remove()
    mine.remove()
    w.deleteLater()


def test_card_lock_refuses_a_second_window_and_frees_it_at_the_end(tmp_path):
    card = tmp_path / 'card'
    card.mkdir()
    a, b = SdController(lambda k, d=None: d), SdController(lambda k, d=None: d)
    lock = a._lock_card(card)
    with pytest.raises(SdError, match='in use by another DBI Backend Qt window'):
        b._lock_card(card)
    lock.release()
    b._lock_card(card).release()                            # free again
    assert CARD_IN_USE.startswith('This card is in use')


def test_exclusive_lock_and_usb_name(tmp_path):
    a, b = ExclusiveLock('usb', tmp_path), ExclusiveLock('usb', tmp_path)
    assert a.acquire() and a.acquire() and not b.acquire()
    assert not lock_is_free('usb', tmp_path)
    a.release()
    assert lock_is_free('usb', tmp_path) and b.acquire()
    b.release()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def test_mcp_takes_the_next_free_port():
    first = free_port()
    a, b = McpServer([], port=first), McpServer([], port=first)
    try:
        a.start_first_free()
        b.start_first_free()
        assert a.port == first and b.port > first
    finally:
        a.stop()
        b.stop()


def test_config_save_keeps_what_another_window_saved(tmp_path):
    path = tmp_path / 'config.json'
    a, b = ConfigManager(path), ConfigManager(path)
    a.set('sd_last_card', 'F:\\')
    a.save()
    b.set('theme', 'dark')
    b.save()
    on_disk = json.loads(path.read_text())
    assert on_disk['sd_last_card'] == 'F:\\' and on_disk['theme'] == 'dark'
    assert b.get('sd_last_card') == 'F:\\'                   # and it sees the other change now


def wait_for(cond, seconds=60):
    end = time.time() + seconds
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.2)
    return False


def start_child(work, *args):
    env = dict(os.environ, TWO_WINDOW_DIR=str(work), DBIQT_STATE_DIR=str(work / 'state'), QT_QPA_PLATFORM='offscreen')
    return subprocess.Popen([sys.executable, str(ROOT / 'tests' / 'two_window_child.py'), *args], env=env, cwd=work)


def test_two_real_windows(tmp_path):
    work = tmp_path / 'w'
    work.mkdir()
    (work / 'config.json').write_text(json.dumps({'auto_connect': False}))
    package = work / 'game.nsp'
    package.write_bytes(b'x')
    state = work / 'state'
    kids = []
    try:
        kids.append(start_child(work))
        assert wait_for(lambda: len(live_instances(state)) == 1), 'window 1 did not register'
        kids.append(start_child(work))                           # no files: always a new window
        assert wait_for(lambda: len(live_instances(state)) == 2), 'window 2 did not open'
        entries = live_instances(state)
        assert sorted(e['slot'] for e in entries) == [1, 2]
        # the window that was active last gets the file; the starter exits
        first = entries[0]
        starter = start_child(work, str(package))
        assert starter.wait(60) == 0
        assert wait_for(lambda: (work / 'received.txt').exists())
        assert (work / 'received.txt').read_text().strip() == str(package)
        assert len(live_instances(state)) == 2                   # no third window
        assert first['pid'] in (k.pid for k in kids)
    finally:
        for k in kids:
            k.kill()
            k.wait()
