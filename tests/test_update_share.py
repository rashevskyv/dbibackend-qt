"""Updates sent to a console over the network: what a file may be, and both sides of the transfer.
GOLDEN_* were checked byte for byte against the console's own code (Kefir Hub, update_share.hpp)."""
import hashlib
import socket
import struct
import threading
import time

import pytest

from src import update_share as us

APP = 0x0100ABCD12340000
PROGRAM, RIGHTS = '0123456789abcdef0123456789abcdef', '0100abcd123408000000000000000011'
META_NCA = bytes(i * 5 % 251 for i in range(0x600))
META = hashlib.sha256(META_NCA).hexdigest()[:32]
NAME = 'Гра Game [0100ABCD12340800][v65536].nsp'
TOKEN = 0x1122334455667788
GOLDEN_OFFER = '2c419041949af8cd33c4c83bbcc7b28dbba379901a7929526f8623215309d1d6'
GOLDEN_ANSWERS = 'cf7ef1e880bce7d21e6eea54d093b4da4f242d8e054fc11a2e94343a30503da4'


def files():
    return {f'{META}.cnmt.nca': META_NCA, f'{PROGRAM}.nca': bytes(i * 7 % 253 for i in range(3000)),
            f'{RIGHTS}.tik': b'T' * 0x2C0, f'{RIGHTS}.cert': b'C' * 0x700}


def nsp(path, content):
    strings, table, at = b'', b'', 0
    for name, data in content.items():
        table += struct.pack('<QQI4x', at, len(data), len(strings))
        strings += name.encode() + b'\0'
        at += len(data)
    path.write_bytes(struct.pack('<4sII4x', b'PFS0', len(content), len(strings)) + table + strings
                     + b''.join(content.values()))
    return path


def ask(cmd, payload=b''):
    return struct.pack('<4sB3xQ', b'LDRq', cmd, len(payload)) + payload


def requests(p):
    return (ask(1, p.key) + ask(2, bytes.fromhex(META)) + ask(3, bytes.fromhex(RIGHTS))
            + ask(2, bytes.fromhex(PROGRAM)) + ask(4) + ask(0))


def answers(p, data):
    out, sent, pos = bytearray(), [], 0

    def recv(size):
        nonlocal pos
        if pos + size > len(data):
            raise us.Broken
        pos += size
        return data[pos - size:pos]

    with open(p.path, 'rb') as f:
        return us.serve(p, f, recv, out.extend, sent.append), bytes(out), sent


def test_same_bytes_as_the_console_code(tmp_path):
    p = us.open_package(nsp(tmp_path / NAME, files()))
    assert (p.app_id, p.version, p.platform, p.total) == (APP, 65536, 1, 0x600 + 3000)
    offer = us.build_offer(p, TOKEN)
    assert len(offer) == 0x1258 and hashlib.sha256(offer).hexdigest() == GOLDEN_OFFER
    done, out, sent = answers(p, requests(p))
    assert done and sent[-1] == p.total
    assert hashlib.sha256(out).hexdigest() == GOLDEN_ANSWERS


def test_wrong_requests_get_nothing(tmp_path):
    p = us.open_package(nsp(tmp_path / NAME, files()))
    other = bytearray(p.key)
    other[8] += 1
    for bad in (ask(1, bytes(other)), ask(1, p.key[:12]), ask(2, bytes.fromhex(RIGHTS)), ask(2),
                ask(3, bytes.fromhex(PROGRAM)), ask(9), b'LDRx' + ask(0)[4:], ask(1, b'x' * 0x10001)):
        assert answers(p, bad)[:2] == (False, b'')


def xml(kind, content):
    return (f'<ContentMeta><Type>{kind}</Type><Id>0x0100abcd12340800</Id><Version>131072</Version>'
            f'<Content><Type>Meta</Type><Id>{META}</Id></Content>'
            f'<Content><Type>Program</Type><Id>{content}</Id></Content>'
            f'<Content><Type>DeltaFragment</Type><Id>{"f" * 32}</Id></Content></ContentMeta>').encode()


def test_which_files_are_taken(tmp_path):
    def opened(name=NAME, **change):
        content = {**files(), **{k.replace('__', '.'): v for k, v in change.items()}}
        return us.open_package(nsp(tmp_path / name, content))

    # the list inside the file wins over the file name, and a missing delta is no fault
    assert opened('x.nsp', a__cnmt__xml=xml('Patch', PROGRAM)).version == 131072
    for error, name, change in (
            ('not a game update', NAME, {'a__cnmt__xml': xml('Application', PROGRAM)}),
            ('not complete', NAME, {'a__cnmt__xml': xml('Patch', RIGHTS)}),
            ('which update', 'Game.nsp', {}),
            ('which update', 'Game [0100ABCD12340800].nsp', {}),
            ('single game update', 'Game [0100ABCD12340000][v0].nsp', {}),
            ('single game update', 'Game [0100ABCD12341001][v0].nsp', {}),
            ('single game update', NAME, {PROGRAM + '__cnmt__nca': b'x'}),
            ('compressed', NAME, {PROGRAM + '__ncz': b'x'}),
            ('damaged', NAME, {META + '__cnmt__nca': META_NCA[:-1] + b'\0'})):
        with pytest.raises(us.ShareError, match=error):
            opened(name, **change)

    whole = nsp(tmp_path / NAME, files()).read_bytes()
    for bad, error in ((whole[:-1], 'not complete'), (whole[:40], 'valid'), (b'', 'valid'), (b'XXXX' + whole[4:], 'valid')):
        (tmp_path / NAME).write_bytes(bad)
        with pytest.raises(us.ShareError, match=error):
            us.open_package(tmp_path / NAME)


def ports():
    out = []
    for _ in range(2):
        with socket.create_server(('127.0.0.1', 0)) as s:
            out.append(s.getsockname()[1])
    return out


class Sender(threading.Thread):
    def __init__(self, package):
        super().__init__(daemon=True)
        self.package, self.ports, self.states, self.error, self.stop = package, ports(), [], None, False
        self.start()

    def run(self):
        try:
            us.send_update(self.package, lambda *a: self.states.append(a), lambda n: None, lambda: self.stop, *self.ports)
        except Exception as e:
            self.error = e

    def connect(self, which):
        for _ in range(100):
            try:
                return socket.create_connection(('127.0.0.1', self.ports[which]), 5)
            except ConnectionRefusedError:
                time.sleep(0.05)
        raise AssertionError('nobody listens')

    def agree(self):
        link = self.connect(0)
        assert us._recv(link, 0x1258, lambda: None)[:4] == b'SBR3'
        link.sendall(b'R')
        assert link.recv(1) == b'G'
        return link


def test_a_whole_transfer(tmp_path):
    p = us.open_package(nsp(tmp_path / NAME, files()))
    sender = Sender(p)
    sender.connect(0).close()                       # not a console, or a refusal: it waits again
    link = sender.agree()
    first = sender.connect(1)                       # the system drops one connection and comes back
    first.sendall(ask(2, bytes.fromhex(META)))
    first.close()
    conn = sender.connect(1)
    conn.sendall(requests(p))
    got = b''
    while part := conn.recv(65536):
        got += part
    conn.close()
    sender.join(10)
    link.close()
    assert not sender.is_alive() and sender.error is None
    assert got == answers(p, requests(p))[1]
    assert [s for s, _ in sender.states] == ['waiting', 'asking', 'declined', 'asking', 'sending']


def test_a_silent_device_does_not_block_the_console(tmp_path, monkeypatch):
    monkeypatch.setattr(us, 'ANSWER_SECONDS', 0.5)
    sender = Sender(us.open_package(nsp(tmp_path / NAME, files())))
    silent = sender.connect(0)
    link = sender.agree()
    sender.stop = True
    sender.join(10)
    assert isinstance(sender.error, us.Cancelled)
    silent.close()
    link.close()


def test_console_gives_up_and_user_cancels(tmp_path):
    p = us.open_package(nsp(tmp_path / NAME, files()))
    gone, cancelled, busy = Sender(p), Sender(p), Sender(p)
    gone.agree().close()
    link = cancelled.agree()
    cancelled.stop = True
    with pytest.raises(us.ShareError, match='not free'):
        us._listen(busy.ports[0]) if busy.connect(0) else None
    busy.stop = True
    for s, kind in ((gone, us.ShareError), (cancelled, us.Cancelled), (busy, us.Cancelled)):
        s.join(10)
        assert isinstance(s.error, kind)
    link.close()


def test_window(qtbot, tmp_path, monkeypatch):
    from src import update_share_dialog as ui
    p = us.open_package(nsp(tmp_path / NAME, files()))
    offer_port, content_port = ports()
    monkeypatch.setattr(ui.share, 'send_update',
                        lambda *a, send=us.send_update: send(*a, offer_port, content_port))
    dialog = ui.SendUpdateDialog(p)
    qtbot.addWidget(dialog)
    qtbot.waitUntil(lambda: 'Waiting' in dialog.status.text())
    with socket.create_connection(('127.0.0.1', offer_port), 5) as link:
        us._recv(link, 0x1258, lambda: None)
        link.sendall(b'R')
        with socket.create_connection(('127.0.0.1', content_port), 5) as conn:
            conn.sendall(requests(p))
            qtbot.waitUntil(lambda: dialog.sending)
            while conn.recv(65536):
                pass
    qtbot.waitUntil(lambda: 'whole update is sent' in dialog.status.text())
    assert dialog.bar.value() == 1000 and dialog.button.text() == 'Close'

    waiting = ui.SendUpdateDialog(p)
    qtbot.addWidget(waiting)
    qtbot.waitUntil(lambda: 'Waiting' in waiting.status.text())
    waiting.reject()
    assert not waiting.thread_.isRunning()
