import functools
import hashlib
import http.client
import http.server
import io
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from src import sd_engine as eng
from src import sd_panel


def _serve(folder, name, payload):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(payload)
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(folder))
    handler.log_message = lambda *args: None
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f'http://127.0.0.1:{server.server_address[1]}/{name}'


def test_download_keeps_only_a_matching_file(tmp_path):
    payload = b'fake nxsd build'
    server, url = _serve(tmp_path / 'www', 'nxsd.exe', payload)
    try:
        dest = tmp_path / 'out' / 'nxsd.exe'
        with pytest.raises(eng.EngineDownloadError):
            eng.download_engine(dest, url, '0' * 64)
        assert not dest.exists()
        assert not dest.with_suffix('.part').exists()
        assert eng.download_engine(dest, url, hashlib.sha256(payload).hexdigest()) == dest
        assert dest.read_bytes() == payload
    finally:
        server.shutdown()


def test_download_refuses_when_not_set_up(tmp_path):
    with pytest.raises(eng.EngineDownloadError):
        eng.download_engine(tmp_path / 'nxsd.exe', '', '')


def test_a_broken_reply_is_a_download_error(tmp_path, monkeypatch):
    def broken(url, timeout):
        raise http.client.IncompleteRead(b'')

    monkeypatch.setattr(urllib.request, 'urlopen', broken)
    with pytest.raises(eng.EngineDownloadError):
        eng.download_engine(tmp_path / 'nxsd.exe', 'u', '0' * 64)
    assert list(tmp_path.iterdir()) == []


def test_a_second_download_cannot_damage_the_first(tmp_path, monkeypatch):
    payload, dest = b'0123456789', tmp_path / 'nxsd.exe'
    sha = hashlib.sha256(payload).hexdigest()

    def second():
        monkeypatch.setattr(urllib.request, 'urlopen', lambda url, timeout: io.BytesIO(b'junk'))
        with pytest.raises(eng.EngineDownloadError):
            eng.download_engine(dest, 'u', sha)

    class Slow(io.BytesIO):
        reads = 0

        def read(self, size=-1):
            Slow.reads += 1
            if Slow.reads == 2:      # the first download has written half of its file
                second()
            return super().read(5)

    monkeypatch.setattr(urllib.request, 'urlopen', lambda url, timeout: Slow(payload))
    eng.download_engine(dest, 'u', sha)
    assert dest.read_bytes() == payload
    assert list(tmp_path.iterdir()) == [dest]


def test_the_panel_downloads_in_the_background(qapp, monkeypatch):
    release = threading.Event()

    def slow(configured='', fetch=False):
        release.wait(5)
        return Path('nxsd.exe')

    monkeypatch.setattr(eng, 'NXSD_SHA256', '0' * 64)   # a computer with a published build
    monkeypatch.setattr(eng, 'resolve_engine', slow)
    panel = sd_panel.SdPanel()
    panel.fetch_engine()
    assert panel.engine_label.text() == sd_panel.DOWNLOADING and panel._scan is None
    assert not panel.restore_btn.isEnabled() and panel.refresh_btn.isEnabled()
    release.set()
    end = time.monotonic() + 5
    while panel._fetching and time.monotonic() < end:
        qapp.processEvents()
    assert panel.toolTip() == 'Engine: nxsd.exe'


def test_each_computer_gets_its_own_build():
    assert eng.engine_build('win32', 'AMD64')[0] == 'nxsd.exe' and eng.engine_build('win32', 'ARM64')[1]
    name, sha = eng.engine_build('linux', 'x86_64')
    assert name == 'nxsd' and len(sha) == 64 and sha != eng.engine_build('win32', 'AMD64')[1]
    assert eng.engine_build('linux', 'aarch64')[1] == '' and eng.engine_build('darwin', 'arm64')[1] == ''


def test_resolve_downloads_only_when_asked_and_only_once(tmp_path, monkeypatch):
    monkeypatch.setattr(eng, 'NXSD_SHA256', '0' * 64)
    monkeypatch.setattr(eng, 'app_dir', lambda: tmp_path / 'empty')
    monkeypatch.setattr(eng, 'DEV_ENGINE_PATH', tmp_path / 'empty' / 'nxsd.exe')
    monkeypatch.setattr(eng, 'data_dir', lambda: tmp_path / 'data')
    fetched = []

    def fake_download(dest, url='', sha256=''):
        fetched.append(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b'x')
        return dest

    monkeypatch.setattr(eng, 'download_engine', fake_download)
    assert eng.resolve_engine('') is None
    assert fetched == []
    first = eng.resolve_engine('', fetch=True)
    assert first == (eng.engine_cache_dir() / eng.ENGINE_NAME).absolute()
    assert eng.resolve_engine('', fetch=True) == first
    assert len(fetched) == 1
    assert eng.resolve_engine(str(tmp_path / 'missing.exe'), fetch=True) is None
    assert len(fetched) == 1
