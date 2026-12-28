"""
The MCP tools of the app. Handlers run on the Qt main thread (McpServer.dispatch),
except the ones marked main_thread=False, which only touch the file system.
"""
import itertools
import os
import threading
from concurrent.futures import Future, TimeoutError
from pathlib import Path

from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSignal

from . import __version__
from . import sd_engine as eng
from .mcp_server import Tool, ToolError
from .queue_manager import QueueManager, SUPPORTED_EXTENSIONS
from .sd_controller import DONE, FAILED, Job, SdError
from .widgets import ModeSwitch


class MainThreadDispatcher(QObject):
    """Callable for McpServer.dispatch: runs fn on the thread that created this object."""
    _request = pyqtSignal(object)

    def __init__(self, timeout: float = 30.0):
        super().__init__()
        self.timeout = timeout
        self._request.connect(self._run, Qt.ConnectionType.QueuedConnection)

    def _run(self, call):
        future, fn = call
        if not future.set_running_or_notify_cancel():
            return
        try:
            future.set_result(fn())
        except Exception as e:
            future.set_exception(e)

    def __call__(self, fn):
        if threading.current_thread() is threading.main_thread():
            return fn()
        future = Future()
        self._request.emit((future, fn))
        try:
            return future.result(self.timeout)
        except TimeoutError:
            if future.cancel():
                raise ToolError('The app did not answer in time (a dialog may be blocking it).') from None
            return future.result()


def _str_list(desc: str) -> dict:
    return {'type': 'array', 'items': {'type': 'string'}, 'description': desc}


def _obj(props: dict, required=()) -> dict:
    return {'type': 'object', 'properties': props, 'required': list(required), 'additionalProperties': False}


CARD = {'type': 'string', 'description': 'Card root: a drive (E:\\) or a folder from sd_list_cards'}


def _queue_path(path, files) -> Path:
    """Use the queued spelling of a path when it identifies the same file."""
    absolute = Path(os.path.abspath(path))
    if absolute in files:
        return files[absolute].path
    normalized = os.path.normcase(absolute)
    for queued in files:
        if normalized == os.path.normcase(os.path.abspath(queued)):
            return queued
        try:
            if os.path.samefile(absolute, queued):
                return queued
        except OSError:
            # Either path may no longer exist.
            continue
    return absolute


def build_tools(mw, dispatch=lambda fn: fn()) -> list:
    sd = mw.sd
    ctl = sd.ctl
    fm = mw.file_manager
    sm = mw.server_manager
    jobs = {}
    ids = itertools.count(1)
    starting = False

    def new_job(kind):
        job = Job(f'mcp-{next(ids)}', kind, '')
        jobs[job.id] = job
        return job

    def complete(job, action):
        try:
            job.result = action()
            job.state, job.progress = DONE, 100
        except Exception as error:
            job.state, job.message = FAILED, str(error)

    def scan_add_paths(paths):
        prepared, rejected = {}, []
        for p in map(Path, paths):
            try:
                if p.is_dir():
                    candidates = QueueManager.scan_folder(p)
                elif p.suffix.lower() in SUPPORTED_EXTENSIONS and p.is_file():
                    candidates = [p.resolve()]
                else:
                    raise ValueError('Expected a folder or an .nsp/.nsz/.xci/.xcz file.')
                for f in candidates:
                    prepared[f] = f.stat().st_size
            except (OSError, ValueError) as error:
                rejected.append({'path': str(p), 'reason': str(error)})
        return prepared, rejected

    def background(kind, prepare, publish):
        job = new_job(kind)
        server = mw.mcp

        def run():
            try:
                result = prepare()
            except Exception as error:
                result = error

            def finish():
                if mw.mcp is not server or (server is not None and not server.running):
                    raise ToolError('The MCP server stopped.')
                if isinstance(result, Exception):
                    raise result
                return publish(result)

            try:
                dispatch(lambda: complete(job, finish))
            except ToolError:
                pass  # The event loop can be unavailable during shutdown.

        threading.Thread(target=run, name=f'mcp-{kind}', daemon=True).start()
        return job_view(job)

    def job_view(job) -> dict:
        d = job.to_dict()
        if job.state == 'waiting_confirmation':
            d['note'] = 'waiting for confirmation in the app'
        elif job.state == 'declined':
            d['note'] = 'declined'
        return d

    def sd_call(fn, *a):
        try:
            return job_view(fn(*a))
        except SdError as e:
            raise ToolError(str(e))

    def get_status(_):
        h = sm.get_active_handler()
        return {'app_version': __version__, 'mode': mw.mode_switch.mode(), 'server_running': h is not None,
                'queue_files': len(fm.queue.files), 'checked_files': len(sm.get_checked_files()),
                'sd_busy': ctl.busy, 'current_job': job_view(ctl.current) if ctl.current else None}

    def list_queue(_):
        return [{'path': str(r.path), 'name': r.name, 'size': r.size, 'checked': r.checked, 'status': r.status,
                 'supported_in_sd_mode': eng.is_supported(r.path)} for r in fm.queue.files.values()]

    def check_queue():
        if ctl.busy or (starting and mw.mode_switch.mode() in ('http', 'ftp')) or (
                sm.get_active_handler() is not None and sm.get_active_handler() is not sm.usb_handler):
            raise ToolError('The queue cannot change during a card job or network transfer.')

    def add_files(a):
        check_queue()

        def apply(result):
            check_queue()
            if ctl.busy or not mw.add_files_btn.isEnabled():
                raise ToolError('The queue cannot accept files during this operation.')
            prepared, rejected = result
            files = fm.queue.files
            added = 0
            for path, size in prepared.items():
                if _queue_path(path, files) not in files:
                    added += fm.queue.add_prepared_file(path, size)
            if added:
                fm.refresh_after_ingest()
                mw.log('info', f'Added {added} file(s)')
            return {'added': added, 'rejected': rejected, 'queue_files': len(fm.queue.files)}

        return background('add_files', lambda: scan_add_paths(a['paths']), apply)

    def set_checked(a):
        check_queue()
        files = fm.queue.files
        wanted = {_queue_path(path, files) for path in a['paths']}
        hit = 0
        for path in wanted:
            rec = files.get(path)
            if rec is not None:
                rec.checked, hit = bool(a['checked']), hit + 1
        fm.update_file_list()
        return {'changed': hit, 'not_found': len(wanted) - hit}

    def clear_queue(_):
        check_queue()
        if ctl.busy or not mw.clear_list_btn.isEnabled():
            raise ToolError('The queue cannot be cleared during a transfer.')
        fm.clear_file_list()
        return {'queue_files': 0}

    def set_mode(a):
        if starting or ctl.busy or not mw.mode_switch.isEnabled():
            raise ToolError('The mode cannot change now: a server or card job is running.')
        mw.mode_switch.setMode(a['mode'])
        return {'mode': mw.mode_switch.mode()}

    def start(_):
        nonlocal starting
        if starting or ctl.busy or sm.get_active_handler() is not None:
            raise ToolError('A server or card job is already active.')
        mode = mw.mode_switch.mode()
        if mode == 'sd':
            files = list(sm.get_checked_files().values())
            card = sd.panel.selected_card()
            if not card:
                raise ToolError('No card selected in the "SD card in this PC" panel; use sd_install with an explicit card.')
            return sd_call(lambda: ctl.install(card, files, sd.panel.removal_ids(), via='mcp'))
        usb = mode == 'usb'
        job = ctl._new_job('start', '') if usb else new_job('start')
        server = mw.mcp
        starting = not usb

        def launch():
            nonlocal starting
            try:
                def begin():
                    if mw.mcp is not server or (server is not None and not server.running):
                        raise ToolError('The MCP server stopped.')
                    if mw.mode_switch.mode() != mode or (ctl.busy and ctl.current is not job) or sm.get_active_handler() is not None:
                        raise ToolError('The transfer mode changed or another operation started.')
                    getattr(sm, f'start_{mode}_server')()
                    handler = getattr(sm, f'{mode}_handler')
                    if handler is None or not handler.isRunning():
                        raise ToolError(f'{mode.upper()} server did not start. See the app log.')
                    return {'requested': mode}

                complete(job, begin)
            finally:
                starting = False

                if usb:
                    ctl._finish(job)

        if usb:
            ctl._gate(job, 'Start USB transfer?',
                      'This session can write a marker to the microSD over MTP to start PC Install. Continue?',
                      'mcp', launch)
        else:
            QTimer.singleShot(0, launch)
        return job_view(job)

    def load_preset(a):
        check_queue()
        path = Path(a['path'])
        if path.suffix.lower() != '.dbi':
            raise ToolError('Expected a .dbi preset file.')
        result = fm.load_preset(path)       # the same code as the Presets menu
        if not result or 'error' in result:
            raise ToolError((result or {}).get('error', 'The preset was not loaded.'))
        return result

    def stop(_):
        job = ctl.current
        if job is not None and job.kind == 'install':
            if not ctl.request_stop():
                raise ToolError('The queue cannot be stopped now (it waits for the confirmation in the app, or it is already stopping).')
            return {'stopping': True, 'note': 'The application that is being written is finished, then the queue ends.'}
        h = sm.get_active_handler()
        if h is None:
            raise ToolError('No server is running.')
        for attr, fn in (('usb_handler', sm.stop_usb_server), ('http_handler', sm.stop_http_server),
                         ('ftp_handler', sm.stop_ftp_server)):
            if getattr(sm, attr) is h:
                fn()
        return {'stopping': True}

    def pause(_):
        if not ctl.pause():
            raise ToolError('There is nothing to pause: no SD install is writing, or it is already pausing or stopping.')
        return {'pausing': True, 'note': 'The file that is being written is finished, then the queue waits. Call resume to go on.'}

    def resume(_):
        if not ctl.resume():
            raise ToolError('The SD install is not paused.')
        return {'paused': False}

    def get_log(a):
        n = max(1, min(int(a.get('n', 50)), 1000))
        return mw.log_text.toPlainText().splitlines()[-n:]

    def sd_list_cards(_):
        last = mw.config.get('sd_last_card', '')
        return background('sd_list_cards', lambda: eng.find_cards([last], ctl.keys),
                          lambda cards: {'cards': [str(p) for p in cards]})

    def sd_write(fn, *args):
        if starting or sm.get_active_handler() is not None:
            raise ToolError('Stop the transfer server before starting a card write.')
        return sd_call(lambda: fn(*args, via='mcp'))

    def sd_install(a):
        files = [_queue_path(path, fm.queue.files) for path in a['files']]
        return sd_write(ctl.install, a['card'], files, a.get('remove', []))

    def get_job(a):
        job = ctl.jobs.get(a['id']) or jobs.get(a['id'])
        if job is None:
            raise ToolError(f"Unknown job: {a['id']}")
        return job_view(job)

    tools = [
        Tool('get_status', 'App version, mode, server state, queue size and the current card job.', _obj({}), get_status),
        Tool('list_queue', 'List the files in the queue with size, checked state and status.', _obj({}), list_queue),
        Tool('add_files', 'Add .nsp/.nsz/.xci/.xcz files (or folders of them) to the queue.',
             _obj({'paths': _str_list('Absolute file or folder paths')}, ['paths']), add_files),
        Tool('set_checked', 'Tick or untick queue files by path.',
             _obj({'paths': _str_list('Paths of queue files'), 'checked': {'type': 'boolean'}}, ['paths', 'checked']),
             set_checked),
        Tool('clear_queue', 'Remove every file from the queue.', _obj({}), clear_queue),
        Tool('set_mode', 'Switch the transfer mode (not while a server or card job runs).',
             _obj({'mode': {'type': 'string', 'enum': list(ModeSwitch.MODES)}}, ['mode']), set_mode),
        Tool('start', 'Start the server of the current mode; in sd mode start installing the checked files to the card.',
             _obj({}), start),
        Tool('stop', 'Stop the running USB/HTTP/FTP server, or end the SD card queue after the application that is being written.',
             _obj({}), stop),
        Tool('pause', 'Pause the SD install after the file that is being written; get_job shows pausing and paused.',
             _obj({}), pause),
        Tool('resume', 'Go on with a paused SD install: the next prepared file is written at once.', _obj({}), resume),
        Tool('load_preset', 'Load a .dbi preset into the queue (like Presets > Load). Returns queue size, checked count and missing files.',
             _obj({'path': {'type': 'string', 'description': 'Absolute path of a .dbi file'}}, ['path']), load_preset),
        Tool('get_log', 'Return the last n lines of the activity log.',
             _obj({'n': {'type': 'integer', 'description': 'Lines, 1-1000 (default 50)'}}), get_log),
        Tool('sd_list_cards', 'Scan mounted drives for valid SD card roots. Poll get_job with the returned id.',
             _obj({}), sd_list_cards),
        Tool('sd_read_card', 'Start reading installed applications. Poll get_job with the returned id.',
             _obj({'card': CARD}, ['card']), lambda a: sd_call(ctl.read_card, a['card'])),
        Tool('sd_install', 'Install .nsp/.nsz/.xci/.xcz files to the SD card in this PC and optionally remove titles; needs confirmation in the app.',
             _obj({'card': CARD, 'files': _str_list('.nsp/.nsz/.xci/.xcz file paths'),
                   'remove': _str_list('Application title ids (16 hex digits) to remove')}, ['card', 'files']),
             sd_install),
        Tool('sd_move', 'Move installed titles from the card to internal memory (NAND); needs confirmation in the app. '
                        'Card space is free only after sd_empty_trash.',
             _obj({'card': CARD, 'apps': _str_list('Application title ids (16 hex digits) to move')}, ['card', 'apps']),
             lambda a: sd_write(ctl.move, a['card'], a['apps'])),
        Tool('sd_restore', 'Undo the last write to the card; needs confirmation in the app.',
             _obj({'card': CARD}, ['card']), lambda a: sd_write(ctl.restore, a['card'])),
        Tool('sd_empty_trash', "Empty the tool's trash folder on the card; needs confirmation in the app.",
             _obj({'card': CARD}, ['card']), lambda a: sd_write(ctl.empty_trash, a['card'])),
        Tool('get_job', 'Progress and result of a job by id.', _obj({'id': {'type': 'string'}}, ['id']), get_job),
    ]
    return tools
