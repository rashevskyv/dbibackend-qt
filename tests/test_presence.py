"""Missing queue files are found in a thread: the queue and the window never ask the disk themselves."""
import threading
from pathlib import Path

from sd_testkit import wait_until
from test_mcp_and_sd_mode import app  # noqa: F401  (the window fixture)

from src.queue_manager import QueueManager


def test_the_queue_model_never_touches_the_disk_for_presence(tmp_path, monkeypatch):
    files = []
    for name in ('a.nsp', 'b.nsp', 'c.nsp'):
        p = tmp_path / name
        p.write_bytes(b'x')
        files.append(p)
    qm = QueueManager()
    qm.add_flat_files(files)

    def boom(self):
        raise AssertionError('the queue asked the disk')
    monkeypatch.setattr(Path, 'exists', boom)          # a hung disk would block here
    monkeypatch.setattr(Path, 'is_file', boom)
    qm.recompute_conflicts()
    assert list(qm.get_transfer_file_list()) == ['a.nsp', 'b.nsp', 'c.nsp']
    assert list(qm.get_checked_file_list()) == ['a.nsp', 'b.nsp', 'c.nsp']
    qm.gone = {files[1].resolve()}                     # what the background check found
    qm.recompute_conflicts()
    assert list(qm.get_transfer_file_list()) == ['a.nsp', 'c.nsp'] and list(qm.get_checked_file_list()) == ['a.nsp', 'c.nsp']


def test_a_file_that_disappears_is_dropped_by_the_background_check(app, monkeypatch):
    import src.presence as presence
    seen = []
    real = presence.find_missing
    monkeypatch.setattr(presence, 'find_missing', lambda paths: (seen.append(threading.current_thread()), real(paths))[1])
    fm = app.file_manager
    fm.ingest_paths(app.files)
    assert wait_until(lambda: not fm.presence.running)
    assert set(fm.file_list) == {f.name for f in app.files}
    app.files[0].unlink()
    fm.update_file_list()                                # sort, tick, reorder: nothing here stats a file
    assert app.files[0].name in fm.file_list             # not yet known: the answer comes from the thread
    assert wait_until(lambda: app.files[0].name not in fm.file_list)
    assert seen and all(t is not threading.main_thread() for t in seen)
    assert set(fm.file_list) == {app.files[1].name}


def test_sorting_the_queue_does_not_ask_the_disk(app, monkeypatch):
    fm = app.file_manager
    fm.ingest_paths(app.files)
    assert wait_until(lambda: not fm.presence.running)
    main = threading.main_thread()
    calls = []
    real = Path.exists

    def watch(self):
        calls.append(threading.current_thread() is main)
        return real(self)
    monkeypatch.setattr(Path, 'exists', watch)
    app.file_tree.header().sectionClicked.emit(1)        # a click on a column header
    fm.update_file_list()
    assert not any(calls)                                # only the checker thread may look at the disk
