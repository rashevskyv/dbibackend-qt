"""
A small MCP server ("Streamable HTTP", JSON responses only) built on the standard library.

Why not the official `mcp` package: it is not a dependency of this app and it pulls in
pydantic/starlette/uvicorn, which complicates the PyInstaller build. The subset an agent
needs is small: POST /mcp with JSON-RPC 2.0 for initialize, notifications/initialized,
ping, tools/list and tools/call. No SSE stream, no sessions.

Security: binds to 127.0.0.1 only, checks the Host and Origin headers (DNS rebinding),
and has NO authentication beyond being loopback: any local program can call the tools.

Tool handlers run through `dispatch`, so the app can hand them to the Qt main thread.
"""
import json
import sys
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlsplit

PROTOCOL_VERSIONS = ('2025-11-25', '2025-06-18', '2025-03-26')
MAX_BODY = 1 << 20

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS = -32700, -32600, -32601, -32602


class ToolError(Exception):
    """A tool refused or failed: reported to the agent as an error result, not a protocol error."""


@dataclass
class Tool:
    name: str
    description: str
    schema: dict = field(default_factory=lambda: {'type': 'object', 'properties': {}})
    handler: Callable[[dict], Any] = lambda args: {}
    main_thread: bool = True      # False: pure/thread-safe, runs on the HTTP thread


_TYPES = {'string': str, 'integer': int, 'boolean': bool, 'array': list, 'object': dict}


def validate_args(args: Any, schema: dict) -> Optional[str]:
    """Minimal JSON-schema check (type, required, enum, array items). Returns a problem or None."""
    if not isinstance(args, dict):
        return 'arguments must be an object'
    props = schema.get('properties', {})
    for name in schema.get('required', []):
        if name not in args:
            return f'missing required argument: {name}'
    for name, value in args.items():
        spec = props.get(name)
        if spec is None:
            if schema.get('additionalProperties') is False:
                return f'unknown argument: {name}'
            continue
        py = _TYPES.get(spec.get('type'))
        if py is not None and (not isinstance(value, py) or (py is int and isinstance(value, bool))):
            return f'argument {name} must be of type {spec["type"]}'
        if 'enum' in spec and value not in spec['enum']:
            return f'argument {name} must be one of {spec["enum"]}'
        if spec.get('type') == 'array' and 'items' in spec:
            item_py = _TYPES.get(spec['items'].get('type'))
            if item_py is not None and not all(isinstance(v, item_py) for v in value):
                return f'every item of {name} must be of type {spec["items"]["type"]}'
    return None


def _err(rid, code: int, message: str) -> dict:
    return {'jsonrpc': '2.0', 'id': rid, 'error': {'code': code, 'message': message}}


class _LoopbackServer(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second window bind a port that is already served: refuse it there.
    allow_reuse_address = sys.platform != 'win32'


class McpServer:
    def __init__(self, tools: List[Tool], dispatch: Callable = lambda fn: fn(), host: str = '127.0.0.1',
                 port: int = 57332, name: str = 'dbibackend-qt', version: str = '0'):
        if host != '127.0.0.1':
            raise ValueError('The MCP server requires IPv4 loopback.')
        self.tools: Dict[str, Tool] = {t.name: t for t in tools}
        self.dispatch = dispatch
        self.host, self.port = host, port
        self.info = {'name': name, 'version': version}
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    # --- JSON-RPC layer (no sockets: unit-testable) ---
    def handle_message(self, msg: Any) -> Optional[dict]:
        if not isinstance(msg, dict) or msg.get('jsonrpc') != '2.0' or not isinstance(msg.get('method'), str):
            return _err(msg.get('id') if isinstance(msg, dict) else None, INVALID_REQUEST, 'not a JSON-RPC 2.0 request')
        method, rid, params = msg['method'], msg.get('id'), msg.get('params')
        if rid is not None and type(rid) not in (str, int, float):
            return _err(None, INVALID_REQUEST, 'Invalid request id')
        is_notification = 'id' not in msg
        if is_notification:
            return None            # notifications/initialized, notifications/cancelled, ...
        if method == 'initialize':
            if params is not None and not isinstance(params, dict):
                return _err(rid, INVALID_PARAMS, 'initialize params must be an object')
            asked = params.get('protocolVersion') if isinstance(params, dict) else None
            return {'jsonrpc': '2.0', 'id': rid, 'result': {
                'protocolVersion': asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                'capabilities': {'tools': {'listChanged': False}},
                'serverInfo': self.info}}
        if method == 'ping':
            return {'jsonrpc': '2.0', 'id': rid, 'result': {}}
        if method == 'tools/list':
            return {'jsonrpc': '2.0', 'id': rid, 'result': {'tools': [
                {'name': t.name, 'description': t.description, 'inputSchema': t.schema}
                for t in self.tools.values()]}}
        if method == 'tools/call':
            return self._call(rid, params)
        return _err(rid, METHOD_NOT_FOUND, f'Method not found: {method}')

    def _call(self, rid, params) -> dict:
        if not isinstance(params, dict) or not isinstance(params.get('name'), str):
            return _err(rid, INVALID_PARAMS, 'tools/call needs params.name')
        tool = self.tools.get(params['name'])
        if tool is None:
            return _err(rid, INVALID_PARAMS, f"Unknown tool: {params['name']}")
        args = params.get('arguments', {})
        problem = validate_args(args, tool.schema)
        if problem:
            return _err(rid, INVALID_PARAMS, problem)
        try:
            def invoke():
                if not self.running and self._thread is not None:
                    raise ToolError('The MCP server stopped.')
                return tool.handler(args)

            result = self.dispatch(invoke) if tool.main_thread else invoke()
            text, is_error = json.dumps(result, ensure_ascii=False, default=str), False
        except ToolError as e:
            text, is_error = str(e), True
        except Exception as e:
            text, is_error = f'{type(e).__name__}: {e}', True
        return {'jsonrpc': '2.0', 'id': rid, 'result': {'content': [{'type': 'text', 'text': text}], 'isError': is_error}}

    def handle_body(self, body: bytes):
        """-> (http status, response object or None). A list of requests (batch) is allowed."""
        try:
            msg = json.loads(body.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            return 400, _err(None, PARSE_ERROR, 'Parse error')
        if isinstance(msg, list):
            out = [r for r in map(self.handle_message, msg) if r is not None] if msg else [_err(None, INVALID_REQUEST, 'empty batch')]
            return (200, out) if out else (202, None)
        out = self.handle_message(msg)
        return (200, out) if out is not None else (202, None)

    # --- HTTP ---
    @property
    def url(self) -> str:
        return f'http://{self.host}:{self.port}/mcp'

    @property
    def running(self) -> bool:
        return self._httpd is not None

    def start(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            timeout = 10

            def log_message(self, *a):
                pass

            def _send(self, status: int, obj=None, extra=None):
                body = b'' if obj is None else json.dumps(obj, ensure_ascii=False).encode('utf-8')
                if status >= 400:
                    self.close_connection = True       # an unread request body must not confuse the next request
                self.send_response(status)
                if obj is not None:
                    self.send_header('Content-Type', 'application/json')
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def _local_only(self) -> bool:
                hosts = self.headers.get_all('Host') or []
                origins = self.headers.get_all('Origin') or []
                if len(hosts) != 1 or origins:
                    return False
                try:
                    host = urlsplit('//' + hosts[0])
                except ValueError:
                    return False
                allowed = ('127.0.0.1', 'localhost', '::1')
                return (host.hostname in allowed and host.username is None and not host.path
                        and not host.query and not host.fragment)

            def do_POST(self):
                if self.path.partition('?')[0] != '/mcp':
                    return self._send(404)
                if not self._local_only():
                    return self._send(403)
                types = self.headers.get_all('Content-Type') or []
                if len(types) != 1 or types[0].partition(';')[0].strip().lower() != 'application/json':
                    return self._send(415)
                version = self.headers.get('MCP-Protocol-Version')
                if version is not None and version not in PROTOCOL_VERSIONS:
                    return self._send(400)
                if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length') or []) != 1:
                    return self._send(400)
                try:
                    n = int(self.headers.get('Content-Length') or 0)
                except ValueError:
                    n = -1
                if n < 0 or n > MAX_BODY:
                    return self._send(413)
                body = self.rfile.read(n)
                if len(body) != n:
                    return self._send(400)
                status, obj = server.handle_body(body)
                self._send(status, obj)

            def do_GET(self):      # no SSE stream
                self._send(405, extra={'Allow': 'POST'})

            do_DELETE = do_GET

        self._httpd = _LoopbackServer((self.host, self.port), Handler)
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]          # port 0 = pick a free one (tests)
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={'poll_interval': 0.05},
                                        name='mcp-http', daemon=True)
        self._thread.start()

    def start_first_free(self, tries: int = 50):
        """start() on self.port, or on the next free port when several windows run. OSError when none is free."""
        first = self.port
        for port in range(first, min(first + tries, 65536)):
            self.port = port
            try:
                return self.start()
            except OSError:
                self._httpd = None
        self.port = first
        raise OSError(f'no free port from {first} to {first + tries - 1}')

    def stop(self):
        httpd, self._httpd = self._httpd, None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
