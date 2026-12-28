"""MCP JSON-RPC layer and HTTP endpoint, and the app's SD card mode driven through the real
MainWindow. The engine is always tests/fake_nxsd.py."""
import http.client
import json
import os
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtGui import QFontMetrics, QHelpEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMessageBox, QToolTip

from sd_testkit import FAKE, calls, make_card, make_nsps, wait_until

from src.mcp_server import McpServer, Tool, ToolError

TOOL_NAMES = {'get_status', 'list_queue', 'add_files', 'set_checked', 'clear_queue', 'set_mode', 'start', 'stop',
              'get_log', 'sd_list_cards', 'sd_read_card', 'sd_install', 'sd_restore', 'sd_empty_trash', 'get_job',
              'load_preset', 'pause', 'resume', 'sd_move'}


def rpc(method, params=None, rid=1):
    m = {'jsonrpc': '2.0', 'method': method}
    if rid is not None:
        m['id'] = rid
    if params is not None:
        m['params'] = params
    return m


# ---------------------------------------------------------------- protocol layer (no sockets, no Qt)

def make_server(**kw):
    def boom(_):
        raise RuntimeError('kaput')

    def refuse(_):
        raise ToolError('nope')
    tools = [Tool('echo', 'Echo text.', {'type': 'object', 'properties': {
                  'text': {'type': 'string'}, 'n': {'type': 'integer'}, 'tags': {'type': 'array', 'items': {'type': 'string'}},
                  'mode': {'type': 'string', 'enum': ['a', 'b']}}, 'required': ['text']}, lambda a: {'echo': a['text']}),
             Tool('boom', 'Fails.', handler=boom), Tool('refuse', 'Refuses.', handler=refuse)]
    return McpServer(tools, port=0, **kw)


def test_initialize_ping_and_notifications():
    s = make_server()
    r = s.handle_message(rpc('initialize', {'protocolVersion': '2025-03-26'}))['result']
    assert r['protocolVersion'] == '2025-03-26' and r['capabilities'] == {'tools': {'listChanged': False}}
    assert r['serverInfo']['name'] == 'dbibackend-qt'
    assert s.handle_message(rpc('initialize', {'protocolVersion': '1999-01-01'}))['result']['protocolVersion'] == '2025-11-25'
    assert s.handle_message(rpc('ping'))['result'] == {}
    assert s.handle_message(rpc('notifications/initialized', rid=None)) is None


def test_tools_list_and_call_round_trip():
    s = make_server()
    tools = s.handle_message(rpc('tools/list'))['result']['tools']
    assert [t['name'] for t in tools] == ['echo', 'boom', 'refuse']
    assert all(t['description'] and t['inputSchema']['type'] == 'object' for t in tools)
    ok = s.handle_message(rpc('tools/call', {'name': 'echo', 'arguments': {'text': 'čао [x]'}}, rid='a'))
    assert ok['id'] == 'a' and ok['result']['isError'] is False
    assert json.loads(ok['result']['content'][0]['text']) == {'echo': 'čао [x]'}


@pytest.mark.parametrize('params', [
    {'name': 'nope', 'arguments': {}},                                  # unknown tool
    {'arguments': {}}, 'text', None,                                   # no name / params not an object
    {'name': 'echo', 'arguments': {}},                                  # missing required
    {'name': 'echo', 'arguments': {'text': 5}},                         # wrong type
    {'name': 'echo', 'arguments': {'text': 'x', 'n': True}},            # bool is not an integer
    {'name': 'echo', 'arguments': {'text': 'x', 'tags': ['a', 1]}},     # wrong item type
    {'name': 'echo', 'arguments': {'text': 'x', 'mode': 'c'}},          # not in enum
    {'name': 'echo', 'arguments': ['text']},                            # arguments not an object
])
def test_bad_tool_calls_are_invalid_params(params):
    r = make_server().handle_message(rpc('tools/call', params))
    assert r['error']['code'] == -32602 and 'result' not in r


def test_tool_failures_are_error_results_not_protocol_errors():
    s = make_server()
    r = s.handle_message(rpc('tools/call', {'name': 'refuse'}))['result']
    assert r['isError'] and r['content'][0]['text'] == 'nope'
    r = s.handle_message(rpc('tools/call', {'name': 'boom'}))['result']
    assert r['isError'] and 'RuntimeError: kaput' in r['content'][0]['text']


def test_malformed_requests():
    s = make_server()
    assert s.handle_message(rpc('no/such'))['error']['code'] == -32601
    assert s.handle_message({'id': 1, 'method': 'ping'})['error']['code'] == -32600      # no jsonrpc
    assert s.handle_message([1])['error']['code'] == -32600
    assert s.handle_body(b'{oops')[0] == 400 and s.handle_body(b'{oops')[1]['error']['code'] == -32700
    status, out = s.handle_body(json.dumps([rpc('ping', rid=1), rpc('notifications/initialized', rid=None)]).encode())
    assert status == 200 and [o['id'] for o in out] == [1]
    assert s.handle_body(json.dumps([rpc('notifications/initialized', rid=None)]).encode()) == (202, None)


def test_dispatch_decides_which_thread_runs_main_thread_tools():
    seen = []
    s = make_server(dispatch=lambda fn: (seen.append('dispatched'), fn())[1])
    s.tools['echo'].main_thread = False
    s.tools['refuse'].main_thread = True
    s.handle_message(rpc('tools/call', {'name': 'echo', 'arguments': {'text': 'a'}}))
    assert seen == []
    s.handle_message(rpc('tools/call', {'name': 'refuse'}))
    assert seen == ['dispatched']


# ---------------------------------------------------------------- HTTP

def post(server, body, headers=None, path='/mcp', method='POST'):
    c = http.client.HTTPConnection('127.0.0.1', server.port, timeout=10)
    c.request(method, path, body=body, headers={'Content-Type': 'application/json', **(headers or {})})
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, (json.loads(data) if data else None)


def test_http_endpoint():
    s = make_server()
    s.start()
    try:
        assert s.host == '127.0.0.1' and s.url == f'http://127.0.0.1:{s.port}/mcp' and s.port != 0
        status, out = post(s, json.dumps(rpc('initialize', {'protocolVersion': '2025-11-25'})))
        assert status == 200 and out['result']['protocolVersion'] == '2025-11-25'
        status, out = post(s, json.dumps(rpc('tools/list')), {'MCP-Protocol-Version': '2025-11-25'})
        assert status == 200 and {t['name'] for t in out['result']['tools']} == {'echo', 'boom', 'refuse'}
        body = json.dumps(rpc('tools/call', {'name': 'echo', 'arguments': {'text': 'hi'}}))
        status, out = post(s, body, {'Content-Type': 'application/json'})
        assert status == 200 and json.loads(out['result']['content'][0]['text']) == {'echo': 'hi'}
        assert post(s, json.dumps(rpc('notifications/initialized', rid=None))) == (202, None)
        assert post(s, '{bad')[0] == 400
        assert post(s, '', method='GET')[0] == 405
        assert post(s, body, path='/other')[0] == 404
        assert post(s, body, {'Host': 'evil.example:57332'})[0] == 403           # DNS rebinding
        assert post(s, body, {'Origin': 'http://evil.example'})[0] == 403
        assert post(s, body, {'Origin': 'http://localhost:3000'})[0] == 403
        assert post(s, body, {'Origin': ''})[0] == 403
        assert post(s, body, {'Content-Type': 'text/plain'})[0] == 415
        assert post(s, body, {'Content-Type': 'application/json; charset=utf-8'})[0] == 200
    finally:
        s.stop()
    assert not s.running
    with pytest.raises(OSError):
        post(s, '{}')


# ---------------------------------------------------------------- the app: SD mode and MCP tools

@pytest.fixture
def app(qapp, monkeypatch):
    from src import sd_engine
    from src.main_window import MainWindow
    from src.mcp_tools import MainThreadDispatcher, build_tools
    monkeypatch.setattr(sd_engine, 'candidate_roots', lambda: [])
    monkeypatch.setattr(QMessageBox, 'warning', lambda *a, **k: warnings.append(a[2]) or QMessageBox.StandardButton.Ok)
    warnings = []
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        monkeypatch.setattr(sd_engine, 'data_dir', lambda: t / 'nxsd')
        win = MainWindow()
        win.warnings = warnings
        win.card = str(make_card(t / 'card'))
        win.files = make_nsps(t / 'games')
        win.log_file = t / 'calls.jsonl'
        monkeypatch.setenv('FAKE_NXSD_LOG', str(win.log_file))
        win.config.set('sd_engine_path', str(FAKE))          # in memory: tests never save the user's config
        win.config.set('sd_last_card', win.card)
        win.config.set('mcp_allow_card_write', False)
        win.questions, win.answers = [], []
        win.sd.ctl.confirm = lambda title, text, cb: (win.questions.append(text), win.answers.append(cb))
        win.sd.panel.set_cards([win.card])
        win.dispatcher = MainThreadDispatcher()
        win.mcp = McpServer(build_tools(win, win.dispatcher), win.dispatcher, port=0)
        win.mcp.start()
        win.pool = ThreadPoolExecutor(2)
        yield win
        win.mcp.stop()
        win.pool.shutdown()
        win.sd.ctl.abort()
        win.mcp = None
        win.hide()


def tool(win, name, **args):
    """Call an MCP tool over HTTP from another thread while the main thread keeps running Qt events."""
    def go():
        body = json.dumps(rpc('tools/call', {'name': name, 'arguments': args}))
        return post(win.mcp, body, {'Content-Type': 'application/json'})[1]
    fut = win.pool.submit(go)
    assert wait_until(fut.done, 20)
    out = fut.result()
    if 'error' in out:
        return out
    text = out['result']['content'][0]['text']
    return {'isError': out['result']['isError'], 'value': json.loads(text) if not out['result']['isError'] else text}


def answer(win, yes, index=0):
    assert wait_until(lambda: len(win.answers) > index)
    win.answers[index](yes)


def test_tools_list_over_http_matches_the_spec(app):
    fut = app.pool.submit(lambda: post(app.mcp, json.dumps(rpc('tools/list')))[1])
    assert wait_until(fut.done)
    tools = fut.result()['result']['tools']
    assert {t['name'] for t in tools} == TOOL_NAMES
    assert all(t['description'] and t['inputSchema']['type'] == 'object' for t in tools)
    assert all(t['name'] == t['name'].lower() for t in tools)


def test_queue_and_mode_tools_run_on_the_main_thread(app):
    seen = []
    orig = app.file_manager.update_file_list
    app.file_manager.update_file_list = lambda: (seen.append(threading.current_thread() is threading.main_thread()), orig())[1]
    st = tool(app, 'get_status')['value']
    assert st['mode'] == 'usb' and st['queue_files'] == 0 and st['current_job'] is None and st['app_version']
    r = wait_for_job(app, 'add_files', paths=[str(app.files[0]), str(app.files[1].parent / 'missing.nsp')])['result']
    assert r['added'] == 1 and len(r['rejected']) == 1
    assert wait_for_job(app, 'add_files', paths=[str(app.files[0].parent)])['result']['added'] == 1
    q = tool(app, 'list_queue')['value']
    assert [x['name'] for x in q] == [f.name for f in app.files] and all(x['checked'] for x in q)
    assert tool(app, 'set_checked', paths=[str(app.files[0])], checked=False)['value'] == {'changed': 1, 'not_found': 0}
    assert [x['checked'] for x in tool(app, 'list_queue')['value']] == [False, True]
    assert seen and all(seen)
    for m in ('http', 'ftp', 'sd', 'usb'):
        assert tool(app, 'set_mode', mode=m)['value'] == {'mode': m}
    assert tool(app, 'set_mode', mode='tape')['error']['code'] == -32602
    assert 'Added' in ' '.join(tool(app, 'get_log', n=50)['value'])
    assert tool(app, 'clear_queue')['value'] == {'queue_files': 0}
    assert tool(app, 'stop')['isError']                     # nothing runs


@pytest.mark.skipif(os.name != 'nt', reason='Windows 8.3 paths only')
def test_mcp_file_tools_match_windows_short_paths(app):
    import ctypes
    from ctypes import wintypes

    long_path = str(app.files[0].resolve())
    get_short_path = ctypes.WinDLL('kernel32', use_last_error=True).GetShortPathNameW
    get_short_path.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    get_short_path.restype = wintypes.DWORD
    size = get_short_path(long_path, None, 0)
    if not size:
        raise ctypes.WinError(ctypes.get_last_error())
    buffer = ctypes.create_unicode_buffer(size)
    assert get_short_path(long_path, buffer, size) == size - 1
    short_path = buffer.value
    if os.path.normcase(short_path) == os.path.normcase(long_path):
        pytest.skip('No 8.3 alias for the test file')
    assert os.path.samefile(short_path, long_path)

    assert wait_for_job(app, 'add_files', paths=[long_path])['result']['added'] == 1
    assert tool(app, 'set_checked', paths=[short_path], checked=False)['value'] == {'changed': 1, 'not_found': 0}
    assert tool(app, 'list_queue')['value'][0]['checked'] is False
    assert wait_for_job(app, 'add_files', paths=[short_path])['result']['added'] == 0

    job = tool(app, 'sd_install', card=app.card, files=[short_path])['value']
    assert job['state'] == 'running' and job['phase'] == 'inspecting'     # the engine reads the packages first
    answer(app, False)
    assert app.sd.ctl.jobs[job['id']].files == [Path(long_path)]


@pytest.mark.parametrize('points', [9, 14])
@pytest.mark.parametrize('theme', ['dark', 'light'])
def test_mode_segments_fit_next_to_storage(app, points, theme):
    from src.theme_manager import ThemeManager
    app.setStyleSheet(ThemeManager().get_theme(theme))
    ms = app.mode_switch
    font = ms.font()
    font.setPointSize(points)
    ms.setFont(font)
    header = ms.parentWidget()
    header.ensurePolished()
    header.resize(app.minimumWidth() - 60, header.sizeHint().height())
    header.layout().activate()
    assert header.rect().contains(ms.geometry())
    assert not ms.geometry().intersects(app.storage_bars.geometry())
    assert ms.LABELS == ('USB', 'HTTP', 'FTP', 'SD in PC')
    for i, text in enumerate(ms.LABELS):
        for bold in (False, True):
            font = ms.font()
            font.setBold(bold)
            fm = QFontMetrics(font, ms)
            rect = ms.segmentRect(i).adjusted(2, 2, -2, -2)
            assert fm.horizontalAdvance(text) <= rect.width()
            assert fm.height() <= rect.height()


def test_segment_clicks_tooltips_and_keyboard(qapp, monkeypatch):
    from src.widgets import ModeSwitch
    ms = ModeSwitch()
    ms.resize(ms.sizeHint())
    tips = []
    monkeypatch.setattr(QToolTip, 'showText', lambda pos, text, w, rect: tips.append(text))
    ms.setMode('ftp')
    for i, mode in enumerate(ms.MODES):
        pos = ms.segmentRect(i).center()
        QTest.mouseClick(ms, Qt.MouseButton.LeftButton, pos=pos)
        assert ms.mode() == mode
        QApplication.sendEvent(ms, QHelpEvent(QEvent.Type.ToolTip, pos, ms.mapToGlobal(pos)))
    assert tips == [
        'Send games to the Switch over a USB cable',
        'Send games to the Switch over the network (HTTP)',
        'Send games to the Switch over the network (FTP)',
        'Install games straight onto the Switch SD card inserted in this PC. '
        'The console is not needed. Works with emuMMC.',
    ]
    QTest.keyClick(ms, Qt.Key.Key_Left)
    assert ms.mode() == 'ftp'
    ms.setDisabled(True)
    QTest.mouseClick(ms, Qt.MouseButton.LeftButton, pos=ms.segmentRect(0).center())
    assert ms.mode() == 'ftp'


def test_four_modes_and_the_panel(app):
    ms = app.mode_switch
    assert ms.MODES == ('usb', 'http', 'ftp', 'sd')
    labels = {}
    for m in ('http', 'ftp', 'sd', 'usb'):      # the app starts in usb mode
        ms.setMode(m)
        labels[m] = app.server_label.text()
        assert app.sd_panel.isVisibleTo(app) == (m == 'sd')
        assert app.storage_bars.isVisibleTo(app)               # the SD mode shows the NAND and SD bars too
    assert labels == {'usb': 'Start USB', 'http': 'Start HTTP', 'ftp': 'Start FTP', 'sd': 'Install to card'}
    ms.setMode('sd')
    assert app.sd.panel.selected_card() == app.card


@pytest.mark.parametrize('theme', ['dark', 'light'])
def test_sd_tabs_at_900_by_750(app, theme):
    app.apply_theme(theme)
    app.resize(900, 750)
    app.show()
    QApplication.processEvents()
    app.splitter.setSizes([215, 165, 213])
    original = app.splitter.sizes()
    tabs, panel = app.file_tabs, app.sd_panel
    controls = (app.auto_connect_checkbox, app.skip_mode_label, app.skip_mode_combo)
    app.mode_switch.setMode('sd')
    assert wait_until(lambda: panel._scan is None)
    app.file_manager.ingest_paths(make_nsps(app.files[0].parent, [f'game{i}.nsp' for i in range(10)]))
    assert tabs.tabText(0) == 'To install (10)' and tabs.tabText(1) == 'On the card (0)'
    assert not any(w.isVisible() for w in controls)
    assert not panel.engine_label.isVisible() and str(FAKE) in panel.toolTip()
    tabs.setCurrentIndex(1)
    app.sd.read_card()
    assert wait_until(lambda: not app.sd.ctl.busy)
    assert tabs.currentIndex() == 0 and tabs.tabText(1) == 'On the card (16)'

    for index, tree in enumerate((app.file_tree, panel.titles)):
        tabs.setCurrentIndex(index)
        QApplication.processEvents()
        assert (app.width(), app.height()) == (900, 750)
        for widget in (tabs.tabBar(), tree, tree.header(), tree.viewport(), panel.card_combo,
                       panel.refresh_btn, panel.browse_btn, panel.read_btn, panel.restore_btn,
                       panel.trash_btn, panel.full_check, app.current_progress, app.overall_progress,
                       app.log_text.viewport()):
            assert widget.isVisible() and widget.height() > 0
            assert widget.parentWidget().rect().contains(widget.geometry())
        assert tree.header().height() >= tree.header().sizeHint().height()
        for row in range(4):
            rect = tree.visualItemRect(tree.topLevelItem(row))
            assert rect.height() >= tree.fontMetrics().height()
            assert tree.viewport().rect().contains(rect), (tree.viewport().size(), rect)

    first = panel.titles.topLevelItem(0)
    first.setCheckState(0, Qt.CheckState.Checked)
    assert tabs.tabText(1) == 'On the card (16, remove 1)'
    first.setCheckState(0, Qt.CheckState.Unchecked)
    assert tabs.tabText(1) == 'On the card (16)'
    app.splitter.setSizes([370, 145, 78])
    for mode in ('usb', 'http', 'ftp'):
        app.mode_switch.setMode(mode)
        QApplication.processEvents()
        assert not tabs.tabBar().isVisible() and app.file_tree.isVisible()
        assert all(w.isVisible() for w in controls)
        assert app.splitter.sizes() == original


def test_sd_scan_uses_current_keys_and_shows_missing_engine(app):
    panel = app.sd_panel
    app.mode_switch.setMode('sd')
    assert wait_until(lambda: panel._scan is None)
    keys = Path(app.card, 'switch').rename(Path(app.card, 'new-keys'))
    app.config.set('sd_keys_dir', str(keys))
    panel.engine_path = str(keys / 'missing.exe')
    panel.refresh_cards()
    assert wait_until(lambda: panel._scan is None)
    assert panel.selected_card() == app.card
    assert panel.engine_label.isVisibleTo(app) and 'not found' in panel.engine_label.text()
    assert not panel.toolTip()


def test_mcp_read_selects_unlisted_card_unless_another_job_owns_selection(app):
    panel = app.sd_panel
    panel.set_cards([])
    assert wait_for_job(app, 'sd_read_card', card=app.card)['state'] == 'done'
    app.mode_switch.setMode('sd')
    assert wait_until(lambda: panel._scan is None)
    assert panel.selected_card() == app.card and not panel.no_card.isVisibleTo(app)
    assert panel.titles.topLevelItemCount() == 16
    other = str(make_card(Path(app.card).parent / 'other'))
    app.sd.ctl.install(app.card, app.files)
    app.sd.ctl.card_read.emit(other, app.sd.ctl.last_probe[app.card])
    assert panel.selected_card() == app.card and panel.card_combo.count() == 1
    assert wait_until(lambda: not app.sd.ctl.busy)             # the click is the consent: no question
    assert wait_for_job(app, 'sd_read_card', card=other)['state'] == 'done'
    assert panel.selected_card() == other and panel.card_combo.count() == 2


def test_sd_confirmation_shows_summary_and_full_paths_in_details(app):
    from src.utility_functions import format_size
    app.sd.ctl.confirm = app.sd.ask
    app.sd.ctl.install(app.card, app.files, ['01009b500007c000'])     # a removal is the reason to ask
    assert wait_until(lambda: app.sd._box is not None)
    box = app.sd._box
    assert 'removed' in box.text() and '01009b500007c000' in box.text()
    assert box.button(QMessageBox.StandardButton.Yes).text() == 'Install'
    for f in app.files:
        assert str(f) in box.detailedText()
    box.button(QMessageBox.StandardButton.No).click()


def test_install_from_the_start_button_updates_the_queue_rows(app, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.03')
    other = app.files[0].with_suffix('.txt')
    other.write_bytes(b'x')
    app.mode_switch.setMode('http')
    app.file_manager.ingest_paths(app.files + [other])
    app.mode_switch.setMode('sd')
    assert app.file_manager.item_map[other.name].text(4) == 'Not supported'
    app.server_manager.toggle_server()
    assert app.warnings and 'Not supported' in app.warnings[-1] and not app.questions
    for rec in app.file_manager.queue.files.values():
        rec.checked = rec.path.suffix == '.nsp'
    app.file_manager.update_file_list()
    app.server_manager.toggle_server()
    assert not app.questions                                                # the click is the consent
    assert wait_until(lambda: app.sd.ctl.queue_running)
    assert app.start_server_btn.isEnabled() and app.server_label.text() == 'Stop queue'
    assert not app.mode_switch.isEnabled()
    assert wait_until(lambda: not app.sd.ctl.busy)
    assert app.mode_switch.isEnabled() and app.start_server_btn.isEnabled() and app.server_label.text() == 'Install to card'
    rows = {f.name: app.file_manager.item_map[f.name].text(4) for f in app.files}
    assert all('Done' in t for t in rows.values()), rows
    assert app.file_manager.item_map[other.name].text(4) == 'Not supported'
    assert 'Safely Remove' in app.sd_panel.hint_label.text()
    assert wait_until(lambda: app.sd_panel.titles.topLevelItemCount() == 18)         # the card was read again
    assert app.overall_progress.value() == 100 and app.overall_label.text() == '2 / 2 files'
    assert [c[0] for c in calls(app.log_file)] == ['inspect', 'stage', 'apply', 'stage', 'apply', 'probe']


def test_sd_instructions_and_no_card(app):
    panel = app.sd_panel
    app.mode_switch.setMode('sd')
    assert wait_until(lambda: panel._scan is None)
    assert panel.title() == 'Switch SD card in this PC'
    assert panel.instructions.isVisibleTo(app)
    app.sd.read_card()
    assert wait_until(lambda: not app.sd.ctl.busy)
    assert not panel.instructions.isVisibleTo(app)
    panel.set_cards([])
    assert panel.instructions.isVisibleTo(app)
    assert panel.no_card.isVisibleTo(app) and 'Refresh' in panel.no_card.text()


@pytest.mark.parametrize('suffix', ['nsz', 'xcz'])
def test_sd_progress_uses_unpacked_bytes(app, suffix):
    from src.utility_functions import format_size
    package, = make_nsps(app.files[0].parent, [f'game.{suffix}'])
    app.mode_switch.setMode('sd')
    app.file_manager.ingest_paths([package])
    app.sd.start_install()
    assert wait_until(lambda: not app.sd.ctl.busy)
    # The fake writes the title name and its JSON metadata as two NCAs.
    total = len(b'game') + len(b'{"name": "game"}')
    assert total != package.stat().st_size
    for bar in (app.current_progress, app.overall_progress):
        assert bar.text() == f'100% ({format_size(total)} / {format_size(total)})'


def test_sd_engine_refusal_shows_filename_and_reason(app, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_FAIL', 'refuse-file')
    files = make_nsps(app.files[0].parent, ['broken.xcz'])
    app.mode_switch.setMode('sd')
    app.file_manager.ingest_paths(files)
    app.sd.start_install()
    assert wait_until(lambda: not app.sd.ctl.busy)
    assert 'broken.xcz: invalid package header' in app.sd_panel.hint_label.text()
    assert 'invalid package header' in app.file_manager.item_map['broken.xcz'].toolTip(4)   # the reason on the row
    assert '❌' in app.file_manager.item_map['broken.xcz'].text(4)
    assert [c[0] for c in calls(app.log_file)] == ['inspect', 'stage']


def test_ticked_titles_are_removed_and_the_question_names_them(app):
    app.mode_switch.setMode('sd')
    app.sd.read_card()
    assert wait_until(lambda: app.sd_panel.titles.topLevelItemCount() == 16)
    top = app.sd_panel.titles.topLevelItem(0)
    top.setCheckState(0, Qt.CheckState.Checked)
    assert app.sd_panel.removal_ids() == [top.text(2)]
    app.sd.start_install()                                 # nothing checked in the queue, one removal
    assert wait_until(lambda: app.questions)
    assert top.text(1) in app.questions[0] and top.text(2) in app.questions[0]
    assert 'removed' in app.questions[0]
    answer(app, True)
    assert wait_until(lambda: not app.sd.ctl.busy) and '--remove' in calls(app.log_file)[1]


def test_closing_during_a_write_is_blocked(app, monkeypatch):
    app.sd.ctl.get_setting = lambda k, d=None: str(FAKE) if k == 'sd_engine_path' else d
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.04')
    app.sd.ctl.install(app.card, app.files, via='ui')
    assert wait_until(lambda: app.sd.ctl.writing, 20)
    assert not app.sd.can_close() and 'corrupt' in app.statusBar.currentMessage()
    assert app.sd.ctl.busy and not app.sd.ctl.abort()
    assert wait_until(lambda: not app.sd.ctl.busy, 20)


# ---- the card-changing tools and the confirmation gate

def test_sd_install_waits_for_the_person_and_declined_runs_nothing(app):
    r = tool(app, 'sd_install', card=app.card, files=[str(f) for f in app.files])['value']
    assert r['state'] == 'running'                       # the packages are inspected first, the card is not written
    assert wait_until(lambda: app.questions)
    assert wait_until(lambda: tool(app, 'get_job', id=r['id'])['value']['state'] == 'waiting_confirmation')
    assert tool(app, 'get_job', id=r['id'])['value']['note'] == 'waiting for confirmation in the app'
    assert app.card in app.questions[0] and calls(app.log_file) == []      # nothing runs before the answer
    answer(app, False)
    job = tool(app, 'get_job', id=r['id'])['value']
    assert job['state'] == 'declined' and job['note'] == 'declined'
    assert calls(app.log_file) == [] and not app.sd.ctl.busy
    assert tool(app, 'sd_restore', card=app.card)['isError']
    assert tool(app, 'sd_empty_trash', card=app.card)['value']['state'] == 'waiting_confirmation'
    answer(app, False, 1)
    assert calls(app.log_file) == []


def test_sd_move_stages_with_move_and_writes(app):
    apps = wait_for_job(app, 'sd_read_card', card=app.card)['result']['applications']
    title = apps[0]['title_id']
    assert tool(app, 'sd_move', card=app.card, apps=['nothex'])['isError']
    app.log_file.unlink(missing_ok=True)
    app.config.set('mcp_allow_card_write', True)
    r = tool(app, 'sd_move', card=app.card, apps=[title])['value']
    assert app.questions == [] and wait_until(lambda: not app.sd.ctl.busy, 20)
    assert tool(app, 'get_job', id=r['id'])['value']['state'] == 'done'
    ran = calls(app.log_file)
    stage = next(c for c in ran if c[0] == 'stage')
    assert stage[stage.index('--move') + 1] == title.lower() and '--nsp-list' not in stage
    assert [c[0] for c in ran if c[0] in ('stage', 'apply')] == ['stage', 'apply']


def test_mcp_start_in_sd_mode_requires_confirmation(app):
    assert wait_for_job(app, 'add_files', paths=[str(app.files[0])])['state'] == 'done'
    assert tool(app, 'set_mode', mode='sd')['value'] == {'mode': 'sd'}
    initial = tool(app, 'start')['value']
    assert initial['state'] == 'running'
    answer(app, False)
    assert tool(app, 'get_job', id=initial['id'])['value']['state'] == 'declined'
    assert calls(app.log_file) == []


def test_sd_install_after_a_yes_runs_and_get_job_reports_progress(app, monkeypatch):
    files = make_nsps(app.files[0].parent, ['one.nsp', 'two.nsz', 'three.xci', 'four.xcz'])
    app.file_manager.ingest_paths(files)
    rows = tool(app, 'list_queue')['value']
    assert len(rows) == 4 and all(row['supported_in_sd_mode'] for row in rows)
    lists = files[0].parent / 'lists.jsonl'
    monkeypatch.setenv('FAKE_NXSD_LISTS', str(lists))
    jid = tool(app, 'sd_install', card=app.card, files=list(map(str, files)))['value']['id']
    answer(app, True)
    assert wait_until(lambda: tool(app, 'get_job', id=jid)['value']['state'] in ('done', 'failed'))
    job = tool(app, 'get_job', id=jid)['value']
    assert job['state'] == 'done' and job['progress'] == 100 and any('copied' in l for l in job['log_tail'])
    assert job['groups'] == 4 and job['group'] == 4 and job['failed'] == [] and job['done_bytes'] == job['total_bytes'] > 0
    assert job['current_file'] and job['installed'] == 4 and 'average_speed' in job and 'eta' in job
    inspected = json.loads(lists.read_text(encoding='utf-8').splitlines()[0])
    assert inspected == [str(p.resolve()) for p in files]
    assert tool(app, 'get_job', id='j999')['isError']


def test_failed_apply_offers_restore_and_declining_it_runs_nothing(app, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_FAIL', 'apply')
    app.mode_switch.setMode('sd')
    job = app.sd.ctl.install(app.card, app.files)
    assert wait_until(lambda: job.state == 'failed')
    assert wait_until(lambda: app.questions)             # the restore plan is read first, then the question comes
    assert 'disk full' in app.questions[0] and 'Restore the card now?' in app.questions[0]
    answer(app, False, 0)
    assert wait_until(lambda: not app.sd.ctl.busy)
    done = [call for call in calls(app.log_file) if '--plan' not in call and call[0] != 'pending']       # the plan is a read-only dry run
    assert [call[0] for call in done] == ['inspect', 'stage', 'apply']
    assert not [call for call in calls(app.log_file) if call[0] == 'restore' and '--confirm-write' in call]


def test_the_setting_lets_mcp_write_without_asking(app):
    app.config.set('mcp_allow_card_write', True)
    r = tool(app, 'sd_install', card=app.card, files=[str(app.files[0])])['value']
    assert r['state'] == 'running' and app.questions == []
    assert wait_until(lambda: not app.sd.ctl.busy)
    assert [c[0] for c in calls(app.log_file)][:3] == ['inspect', 'stage', 'apply']


def wait_for_job(app, name, **args):
    initial = tool(app, name, **args)['value']
    assert initial['state'] == 'running'
    job = {}

    def finished():
        job.update(tool(app, 'get_job', id=initial['id'])['value'])
        return job['state'] in ('done', 'failed')

    assert wait_until(finished)
    return job


def test_card_tools_refuse_bad_requests_and_read_works(app):
    assert wait_for_job(app, 'sd_list_cards')['result']['cards'] == [app.card]
    r = wait_for_job(app, 'sd_read_card', card=app.card)
    assert r['state'] == 'done' and len(r['result']['applications']) == 16 and r['result']['applications'][0]['installed']
    bad = tool(app, 'sd_install', card=app.card, files=[str(app.files[0].with_suffix('.txt'))])
    assert bad['isError'] and 'Not supported' in bad['value']
    bad_card = wait_for_job(app, 'sd_read_card', card=str(Path(app.card).parent))
    assert bad_card['state'] == 'failed' and 'Not a valid card' in bad_card['message']
    assert app.questions == []


def test_main_thread_timeout_is_reported(qapp):
    from src.mcp_tools import MainThreadDispatcher
    d = MainThreadDispatcher(timeout=0.2)
    out = []

    def worker():
        try:
            d(lambda: 1)
        except ToolError as e:
            out.append(str(e))
    th = threading.Thread(target=worker)
    th.start()
    th.join(5)                                            # the main thread never processes events here
    assert out and 'did not answer' in out[0]
    QApplication.processEvents()                          # the late call is dropped, not run


def test_usb_start_marker_requires_consent(app):
    tool(app, 'set_mode', mode='usb')
    request = tool(app, 'start')['value']
    assert request['state'] == 'waiting_confirmation' and 'microSD' in app.questions[-1]
    answer(app, False)
    assert app.server_manager.usb_handler is None


@pytest.mark.parametrize('mode', ['http', 'ftp'])
def test_active_network_queue_is_locked(app, monkeypatch, mode):
    tool(app, 'set_mode', mode=mode)
    handler = object()
    monkeypatch.setattr(app.server_manager, 'get_active_handler', lambda: handler)
    for verb, args in [('set_checked', dict(paths=[str(app.files[0])], checked=False)),
                       ('clear_queue', {}), ('add_files', dict(paths=[str(app.files[0])]))]:
        assert tool(app, verb, **args)['isError']


def test_reconnect_interrupted_card_on_startup(app, monkeypatch):
    app.mode_switch.setMode('sd')           # the card is judged only while it is the selected card of the SD panel
    monkeypatch.setenv('FAKE_NXSD_FAIL', 'apply')
    job = app.sd.ctl.install(app.card, app.files)
    assert wait_until(lambda: job.state == 'failed')
    answer(app, False, 0)
    assert wait_until(lambda: not app.sd.ctl.busy)
    card = Path(app.card)
    gone = card.with_name('gone')
    assert wait_until(lambda: not app.sd._looking)
    card.rename(gone)
    app.sd.recover_startup()
    # the startup scan is silent: a card that is not there raises no warning and no status message
    assert 'Reconnect' not in app.sd_panel.hint_label.text() and not app.statusBar.currentMessage()
    assert len(app.questions) == 1
    gone.rename(card)
    app.sd.check_cards()
    assert wait_until(lambda: len(app.questions) == 2) and 'Restore the card now?' in app.questions[-1]
    answer(app, True, 1)
    assert wait_until(lambda: not app.sd.ctl.busy) and not job.work.exists()


# ---- the queue of many applications: look, Stop, presets, stalls

def test_file_outside_the_queue_ends_at_100_percent_and_is_counted(app):
    solo = make_nsps(app.files[0].parent / 'outside', ['solo.nsp'])[0]
    assert tool(app, 'set_mode', mode='sd')['value'] == {'mode': 'sd'}
    assert not app.file_manager.file_list                       # the file is not in the queue
    tool(app, 'sd_install', card=app.card, files=[str(solo)])
    answer(app, True)
    assert wait_until(lambda: not app.sd.ctl.busy)
    assert app.current_progress.value() == 100 and app.current_progress.text().startswith('100%')
    assert app.overall_progress.value() == 100 and app.overall_label.text() == '1 / 1 files'
    assert app.eta_label.text() == 'ETA: Done' and app.current_file_label.text().endswith('Write complete')


def test_the_start_button_stops_after_the_application_and_a_restart_continues(app, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.03')
    files = make_nsps(app.files[0].parent / 'many', [f'g{i}.nsp' for i in range(3)])
    app.mode_switch.setMode('sd')
    app.file_manager.ingest_paths(files)
    app.server_manager.toggle_server()
    job = app.sd.ctl.current
    assert wait_until(lambda: job.unit == 1)
    assert app.server_label.text() == 'Stop queue' and app.start_server_btn.isEnabled()
    app.server_manager.toggle_server()                              # the second click of a double click: ignored
    assert not job.stopping
    app.sd._started -= 2.0                                          # 1.5 s have passed since the start
    app.server_manager.toggle_server()                              # the same button
    assert job.stopping and app.server_label.text() == 'Stopping…' and not app.start_server_btn.isEnabled()
    assert wait_until(lambda: not app.sd.ctl.busy, 30)
    assert job.state == 'done' and job.result['stopped'] and 'Stopped after 1 of 3' in job.message
    assert app.current_file_label.text().endswith('Stopped')
    status = {f.name: app.file_manager.item_map[f.name].text(4) for f in files}
    assert 'Done' in status['g0.nsp'] and status['g1.nsp'] == 'Queued' and status['g2.nsp'] == 'Queued'
    assert app.server_label.text() == 'Install to card' and app.start_server_btn.isEnabled()
    app.server_manager.toggle_server()                              # start again: the rest is done
    assert wait_until(lambda: not app.sd.ctl.busy, 30)
    rows = {f.name: app.file_manager.item_map[f.name].text(4) for f in files}
    # g0 was finished (and unticked) before the stop: the restart runs only the two that were left
    assert 'Done' in rows['g1.nsp'] and 'Done' in rows['g2.nsp'], rows
    assert app.overall_label.text() == '2 / 2 files'


def test_rows_show_already_installed_and_the_reason_a_file_failed(app):
    folder = app.files[0].parent / 'rows'
    good, = make_nsps(folder, ['good.nsp'])
    bad = folder / 'bad.nsp'
    bad.write_text('{"error": "No title key for this rights id"}')
    app.mode_switch.setMode('sd')
    app.file_manager.ingest_paths([good, bad])
    app.sd.start_install()
    assert wait_until(lambda: not app.sd.ctl.busy)
    items = app.file_manager.item_map
    assert 'Done' in items['good.nsp'].text(4) and '❌' in items['bad.nsp'].text(4)
    assert items['bad.nsp'].toolTip(4) == 'No title key for this rights id'
    assert 'No title key' in ' '.join(app.log_text.toPlainText().splitlines())
    for rec in app.file_manager.queue.files.values():                # tick again: the installed one is skipped
        rec.checked = rec.name == 'good.nsp'
    app.file_manager.update_file_list()
    app.sd.start_install()
    assert wait_until(lambda: not app.sd.ctl.busy)
    items = app.file_manager.item_map
    assert 'Already installed' in items['good.nsp'].text(4)
    assert app.overall_label.text() == '1 / 1 files'


def test_full_check_box_is_saved_and_named_in_the_question(app):
    panel = app.sd_panel
    assert not panel.full_check.isChecked() and app.config.get('sd_full_check') is False
    assert panel.full_check.text() == 'Full check after write (slower)'
    logs = []
    app.sd.ctl.log.connect(lambda level, text: logs.append(text))
    app.sd.ctl.install(app.card, app.files[:1])
    assert wait_until(lambda: not app.sd.ctl.busy)
    assert any('quick check' in t for t in logs) and not app.questions
    panel.full_check.setChecked(True)
    assert app.config.get('sd_full_check') is True
    app.sd.ctl.install(app.card, app.files[1:])
    assert wait_until(lambda: not app.sd.ctl.busy)
    assert any('full check' in t for t in logs) and not app.questions
    apply = [c for c in calls(app.log_file) if c[0] == 'apply'][-1]
    assert apply[apply.index('--verify') + 1] == 'full'


def test_mcp_load_preset_and_stop_for_the_card_queue(app, monkeypatch):
    import json as _json
    present = app.files[0]
    preset = present.parent / 'p.dbi'
    preset.write_text(_json.dumps({'name': 'p', 'files': [
        {'name': present.name, 'path': str(present), 'checked': True, 'folder': None, 'target': 0},
        {'name': 'gone.nsp', 'path': str(present.parent / 'gone.nsp'), 'checked': True, 'folder': None, 'target': 0}]}))
    r = tool(app, 'load_preset', path=str(preset))['value']
    assert r['queue_files'] == 1 and r['checked_files'] == 1 and r['missing'] == [str(present.parent / 'gone.nsp')]
    assert tool(app, 'load_preset', path=str(preset.with_suffix('.txt')))['isError']
    assert tool(app, 'load_preset', path=str(present.parent / 'nope.dbi'))['isError']
    assert tool(app, 'get_status')['value']['queue_files'] == 1
    # stop for the card queue
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.03')
    app.config.set('mcp_allow_card_write', True)
    files = make_nsps(present.parent / 'many', [f'm{i}.nsp' for i in range(3)])
    tool(app, 'sd_install', card=app.card, files=list(map(str, files)))
    job = app.sd.ctl.current
    assert wait_until(lambda: job.unit == 1)
    status = tool(app, 'get_status')['value']['current_job']
    assert status['group'] >= 1 and status['groups'] == 3 and status['current_file'] and 'eta' in status
    assert tool(app, 'stop')['value']['stopping'] is True
    assert tool(app, 'stop')['isError']                               # already stopping
    assert wait_until(lambda: not app.sd.ctl.busy, 30)
    done = tool(app, 'get_job', id=job.id)['value']
    assert done['state'] == 'done' and done['result']['stopped'] and done['installed'] < 3


def test_a_queue_of_300_files_does_not_block_the_window(app, monkeypatch):
    import json as _json
    from PyQt6.QtCore import QTimer
    folder = app.files[0].parent / 'big'
    folder.mkdir()
    files = []
    for i in range(300):                                      # 10 applications: a base and updates each
        p = folder / f'file{i:03d}.nsp'
        app_id = f'0100{i % 10:02x}' + '0' * 10
        p.write_text(_json.dumps({'metas': [{'name': f'file{i}', 'title_id': f'{0x0100200000000000 + i * 0x1000:016x}',
                                              'application_id': app_id}]}))
        files.append(p)
    app.mode_switch.setMode('sd')
    app.file_manager.ingest_paths(files)
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.0005')
    gaps, last = [], [time.monotonic()]

    def tick():
        now = time.monotonic()
        gaps.append(now - last[0])
        last[0] = now
    timer = QTimer()
    timer.timeout.connect(tick)
    timer.start(5)
    wait_until(lambda: False, 2.0)                            # an idle window on this machine: the base for a busy one
    idle = max(gaps)
    gaps.clear()
    last[0] = time.monotonic()
    app.server_manager.toggle_server()
    assert wait_until(lambda: not app.sd.ctl.busy, 120)
    timer.stop()
    job = list(app.sd.ctl.jobs.values())[0]
    assert job.state == 'done' and len(job.installed) == 300 and job.units == 10
    big = sorted(range(len(gaps)), key=gaps.__getitem__)[-3:]
    # A stall that comes with every unit shows in the 99th percentile; one scheduler hiccup of a busy test
    # machine (builds run beside the tests) does not. No single stall may pass 1 s.
    p99 = sorted(gaps)[int(len(gaps) * 0.99)]
    assert p99 < 0.2 and max(gaps) < 1.0, f'the window stalled: p99 {p99:.3f} s, max {max(gaps):.3f} s (idle {idle:.3f}): {[(i, round(gaps[i], 3)) for i in big]}'
    assert app.overall_label.text() == '300 / 300 files'
