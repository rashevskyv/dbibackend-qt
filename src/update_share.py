"""
Sends a game update (.nsp) to a console over the network: this PC plays the sending console of
Nintendo's own "Match Version with Local Users". The receiving system downloads, checks and installs
the update itself, so no keys are needed here or there (the only way in on a Switch 2).

Port of Kefir Hub's sphaira/include/update_share.hpp + update_share_net.cpp (SendFile); the protocol was
worked out by ShareBridge (https://github.com/Cristonimus/ShareBridge, MIT, (c) 2026 Cristonimus).
No Qt here. Everything is little-endian.
"""
import hashlib
import re
import secrets
import select
import socket
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable, Dict, List, Optional, Tuple

OFFER_PORT = 55555      # "this is what I have": answered by a person on the console
CONTENT_PORT = 55556    # the receiving system fetches the files here
CHUNK = 1024 * 1024
MAX_SEND = 128 * 1024
ANSWER_SECONDS = 120    # a silent device must not keep the console out for ever
RECONNECT_SECONDS = 15  # the system may come back on a new connection after a broken one
META_TYPE_PATCH = 0x81
FLAG_FROM_FILE = 4

_OFFER = struct.Struct('<4sBB2xQQIII16s256s4x')     # 18 NcmContentMetaKey and 16 share records follow
_OFFER_SIZE = 0x1258
_HEAD = struct.Struct('<4sB3xQ')

Span = Tuple[int, int]  # offset in the .nsp, size


class ShareError(Exception):
    """The text is for the user."""


class Cancelled(Exception):
    pass


class Broken(Exception):
    """A connection ended early."""


@dataclass
class Package:
    path: Path
    title_id: int               # of the update (…800)
    version: int
    platform: int               # 1 Switch 1, 2 Switch 2
    meta_id: bytes
    meta_hash: bytes
    contents: Dict[bytes, Span]  # content id -> place, the metadata nca included
    tickets: Dict[bytes, Span]   # rights id -> place
    cert: Span

    @property
    def total(self) -> int:
        return sum(size for _, size in self.contents.values())

    @property
    def app_id(self) -> int:
        return self.title_id & ~0x800

    @property
    def key(self) -> bytes:     # NcmContentMetaKey
        return struct.pack('<QIBB2x', self.title_id, self.version, META_TYPE_PATCH, 0)

    @property
    def name(self) -> str:
        return re.sub(r'\[[^\]]*\]', '', self.path.stem).strip() or self.path.stem


# --- the file -------------------------------------------------------------------------------------

def _read_at(f: BinaryIO, offset: int, size: int) -> bytes:
    f.seek(offset)
    data = f.read(size)
    if len(data) != size:
        raise ShareError('The file ends too early. Copy or download it again.')
    return data


def read_entries(f: BinaryIO) -> List[Tuple[str, int, int]]:
    """(name, absolute offset, size) of every file in the NSP."""
    size = f.seek(0, 2)
    not_nsp = ShareError('This is not a valid .nsp file.')
    if size < 16:
        raise not_nsp
    magic, count, strings_size = struct.unpack('<4sII4x', _read_at(f, 0, 16))
    data_at = 16 + count * 24 + strings_size
    if magic != b'PFS0' or data_at > size:
        raise not_nsp
    table = _read_at(f, 16, count * 24)
    strings = _read_at(f, 16 + count * 24, strings_size)
    out = []
    for offset, length, name_at in struct.iter_unpack('<QQI4x', table):
        if name_at >= strings_size:
            raise not_nsp
        if data_at + offset + length > size:
            raise ShareError('The file is not complete. Copy or download it again.')
        out.append((strings[name_at:].split(b'\0', 1)[0].decode('utf-8', 'replace'), data_at + offset, length))
    return out


def _content_id(name: str) -> Optional[bytes]:
    return bytes.fromhex(name) if re.fullmatch(r'[0-9a-fA-F]{32}', name) else None


def _tag(xml: str, tag: str) -> str:
    m = re.search(f'<{tag}>(.*?)</{tag}>', xml, re.S)
    return m.group(1) if m else ''


def _identity(xml: str, file_name: str, contents: Dict[bytes, Span]) -> Tuple[int, int]:
    """(title id, version) from the .cnmt.xml, else from [id][vN] in the file name."""
    head, *items = xml.split('<Content>')
    tid, version = re.fullmatch(r'(?:0[xX])?([0-9a-fA-F]{1,16})', _tag(head, 'Id')), _tag(head, 'Version')
    if tid and re.fullmatch('[0-9]{1,10}', version) and int(version) < 1 << 32:
        if _tag(head, 'Type') != 'Patch':
            raise ShareError('This file is not a game update. Only updates can be sent this way.')
        for item in items:
            item = item.split('</Content>')[0]
            if _tag(item, 'Type') not in ('Meta', 'DeltaFragment') and _content_id(_tag(item, 'Id')) not in contents:
                raise ShareError('The update is not complete: a part named in its own list is missing.')
        return int(tid.group(1), 16), int(version)

    tid = re.search(r'\[([0-9a-fA-F]{16})\]', file_name)
    named = re.search(r'\[v([0-9]{1,10})\]', file_name)
    if not tid or not named or int(named.group(1)) >= 1 << 32:
        raise ShareError('The file does not say which update it is. Its name must have the title ID and the '
                         'version, for example: Game [0100ABCD12340800][v65536].nsp')
    return int(tid.group(1), 16), int(named.group(1))


def open_package(path: Path) -> Package:
    """Checks that the file is one complete game update; ShareError tells the user why not."""
    path = Path(path)
    with open(path, 'rb') as f:
        return _open_package(f, path)


def _open_package(f: BinaryIO, path: Path) -> Package:
    not_update = ShareError('This file is not a single game update. Only updates can be sent this way: '
                            'no games, DLC or files with several titles.')
    meta: Optional[Tuple[bytes, Span]] = None
    contents: Dict[bytes, Span] = {}
    tickets: Dict[bytes, Span] = {}
    cert, xml = (0, 0), ''
    for name, offset, size in read_entries(f):
        stem, _, ext = name.partition('.')
        cid = _content_id(stem)
        if ext == 'ncz':
            raise ShareError('This update is compressed (NSZ). The console accepts only the original .nsp.')
        if ext == 'cnmt.nca':
            if meta or not cid:
                raise not_update
            meta = cid, (offset, size)
            contents[cid] = offset, size
        elif ext == 'nca' and cid:
            contents.setdefault(cid, (offset, size))
        elif ext == 'tik' and cid and size <= 0x4000:
            tickets.setdefault(cid, (offset, size))
        elif ext == 'cert' and not cert[1] and size <= 0x4000:
            cert = offset, size
        elif ext == 'cnmt.xml' and not xml and 0 < size <= CHUNK:
            xml = _read_at(f, offset, size).decode('utf-8', 'replace')
    if not meta:
        raise not_update
    title_id, version = _identity(xml, path.name, contents)
    if title_id & 0xFFF != 0x800:
        raise not_update

    meta_id, span = meta
    if not 0x400 <= span[1] <= 16 * CHUNK:
        raise not_update
    data = _read_at(f, *span)
    digest = hashlib.sha256(data).digest()
    if digest[:16] != meta_id:      # a content is named after its hash
        raise ShareError('The update is damaged. Copy or download it again.')
    platform = 2 if data[0x200:0x204] == b'NHR0' else 1     # plain on Switch 2, encrypted on Switch 1
    return Package(path, title_id, version, platform, meta_id, digest, contents, tickets, cert)


# --- the protocol ---------------------------------------------------------------------------------

def build_offer(p: Package, token: int) -> bytes:
    """ShareBridge "SBR3": what the console shows before its user agrees."""
    name = p.name.encode('utf-8')[:255].decode('utf-8', 'ignore').encode('utf-8')
    head = _OFFER.pack(b'SBR3', p.platform, FLAG_FROM_FILE, token, p.app_id, p.version, 1, 0,
                       f'v{p.version >> 16}'.encode(), name)
    return (head + p.key).ljust(_OFFER_SIZE, b'\0')


def serve(p: Package, f: BinaryIO, recv: Callable[[int], bytes], send: Callable[[bytes], None],
          progress: Callable[[int], None]) -> bool:
    """Answers the receiving system on one connection: True = it has everything, False = it asked for
    something that is not in this update. recv/send raise Broken when the connection ends."""
    served = 0

    def reply(cmd: int, size: int, data: bytes = b''):
        send(_HEAD.pack(b'LDRs', cmd, size) + data)

    while True:
        magic, cmd, size = _HEAD.unpack(recv(_HEAD.size))
        if magic != b'LDRq' or size > 0x10000:
            return False
        payload = recv(size) if size else b''
        if cmd == 0:
            return True
        elif cmd == 1:      # the update's metadata: its hash and its NcmContentInfo
            if len(payload) < 13 or payload[:13] != p.key[:13]:
                return False
            info = p.meta_hash + p.meta_id + p.contents[p.meta_id][1].to_bytes(5, 'little')
            reply(1, 56, info.ljust(56, b'\0'))
        elif cmd == 2:      # a content, as it is in the file
            if payload[:16] not in p.contents:
                return False
            offset, left = p.contents[payload[:16]]
            reply(2, left)
            while left:
                part = _read_at(f, offset, min(CHUNK, left))
                send(part)
                offset, left, served = offset + len(part), left - len(part), served + len(part)
                progress(served)
        elif cmd == 3:      # a ticket and its certificate
            if payload[:16] not in p.tickets:
                return False
            ticket, cert = _read_at(f, *p.tickets[payload[:16]]), _read_at(f, *p.cert)
            reply(3, 8 + len(ticket) + len(cert), struct.pack('<II', len(ticket), len(cert)) + ticket + cert)
        elif cmd == 4:
            reply(4, 0)
        else:
            return False


# --- the network ----------------------------------------------------------------------------------

def _listen(port: int) -> socket.socket:
    try:
        s = socket.create_server(('', port), backlog=2)     # on Windows: no address reuse, one owner per port
    except OSError as e:
        raise ShareError(f'Port {port} is not free on this PC ({e.strerror}). Another window of this app may '
                         'be sending an update: close it and try again.') from e
    s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, CHUNK)
    s.settimeout(0.2)
    return s


def _closed(s: socket.socket) -> bool:
    try:
        return bool(select.select([s], [], [], 0)[0]) and not s.recv(1, socket.MSG_PEEK)
    except OSError:
        return True


def _recv(s: socket.socket, size: int, idle: Callable[[], None]) -> bytes:
    """Exactly `size` bytes. `idle` runs at least every 0.2 s of silence and may raise."""
    out = bytearray()
    while len(out) < size:
        try:
            part = s.recv(size - len(out))
        except TimeoutError:
            idle()
            continue
        except OSError as e:
            raise Broken from e
        if not part:
            raise Broken
        out += part
    return bytes(out)


def _send(s: socket.socket, data: bytes, idle: Callable[[], None], cancelled: Callable[[], bool]):
    view = memoryview(data)
    while view:
        if cancelled():
            raise Cancelled
        try:
            view = view[s.send(view[:MAX_SEND]):]
        except TimeoutError:
            idle()
        except OSError as e:
            raise Broken from e


def send_update(p: Package, state: Callable[[str, str], None], progress: Callable[[int], None],
                cancelled: Callable[[], bool], offer_port: int = OFFER_PORT, content_port: int = CONTENT_PORT):
    """Blocks until the console has the whole update. `state(what, address)`: 'waiting', 'asking',
    'declined' (waiting again), 'sending'. Raises Cancelled, ShareError or OSError (the file)."""

    def check():
        if cancelled():
            raise Cancelled

    def answer():
        check()
        if time.monotonic() > deadline:
            raise Broken

    with open(p.path, 'rb') as f, _listen(offer_port) as offers, _listen(content_port) as files:
        state('waiting', '')
        # a refusal, or a device that is not a console, goes back to waiting: only the user ends this
        while True:
            check()
            try:
                link, (peer, _) = offers.accept()
            except (TimeoutError, ConnectionError):
                continue
            with link:
                link.settimeout(0.2)
                state('asking', peer)
                deadline = time.monotonic() + ANSWER_SECONDS
                try:
                    _send(link, build_offer(p, secrets.randbits(64) | 1), answer, cancelled)
                    if _recv(link, 1, answer) != b'R':
                        raise Broken
                    _send(link, b'G', check, cancelled)
                except Broken:
                    state('declined', peer)
                    continue
                state('sending', peer)
                _serve_files(p, f, files, link, peer, progress, cancelled)
                return


def _serve_files(p: Package, f: BinaryIO, files: socket.socket, link: socket.socket, peer: str,
                 progress: Callable[[int], None], cancelled: Callable[[], bool]):
    gone_at = broken_at = 0.0

    def idle():
        nonlocal gone_at
        if cancelled():
            raise Cancelled
        # the console closes `link` only after its system is done or has failed
        gone_at = gone_at or (time.monotonic() if _closed(link) else 0.0)
        if gone_at and time.monotonic() - gone_at > 1:
            raise ShareError('The console stopped the transfer. Its screen shows the reason.')

    while True:
        try:
            conn, (address, _) = files.accept()
        except (TimeoutError, ConnectionError):
            idle()
            if broken_at and time.monotonic() - broken_at > RECONNECT_SECONDS:
                raise ShareError('The connection to the console was lost.')
            continue
        with conn:
            if address != peer:
                continue
            conn.settimeout(0.2)
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                if not serve(p, f, lambda n: _recv(conn, n, idle), lambda d: _send(conn, d, idle, cancelled), progress):
                    raise ShareError('The console asked for a part that this file does not have.')
            except Broken:
                broken_at = time.monotonic()
                continue
            # like a sending console: close our side, the receiving system closes its own
            until = time.monotonic() + 5
            try:
                conn.shutdown(socket.SHUT_WR)
                while time.monotonic() < until and not cancelled() and not _closed(conn):
                    time.sleep(0.05)
            except OSError:
                pass
            return
