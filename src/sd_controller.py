"""
SD card mode: runs the nxsd engine for the app and for the MCP server.

SdController lives on the main thread. Every engine call runs in a worker QThread;
the worker only emits signals. A job is one user-visible operation (read the card,
install a queue, restore, empty trash) with a state the MCP tool get_job can report:

    waiting_confirmation -> running -> done | failed          (declined: never ran)

An install is one job in two workers: the first one inspects the packages (`inspect`, the
card is not touched), then ONE confirmation, then the second one writes the units one by one:
a unit is an application (all its packages: stage, then apply), the removal of titles, or a
`*.kefir-sd.tar` bundle written by this program.
"""
import hashlib
import itertools
import json
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from PyQt6.QtCore import QObject, QThread, pyqtSignal

from . import instances, sd_bundle, sd_roll
from . import sd_engine as eng
from . import sd_prefetch, sd_prestage, sd_steps
from .sd_progress import PHASES, QueueProgress, Unit
from .utility_functions import format_size

WAITING, RUNNING, DONE, FAILED, DECLINED = 'waiting_confirmation', 'running', 'done', 'failed', 'declined'
SAFE_REMOVE_HINT = 'Done. Use "Safely Remove" in Windows (or eject the card) before you pull it out.'
LAST_WRITE_NOTE = 'Only the last application written can be undone with Restore last write.'
PHASE_NAME = {'stage': 'staging', 'check': 'checking', 'write': 'writing', 'verify': 'verifying'}
PHASE_TEXT = {'dismissing': 'Closing an old harmless record…', 'planning': 'Reading what Restore would do…', 'preflight': 'Checking keys and card…', 'inspecting': 'Checking files…', 'staging': 'Preparing on the PC', 'checking': 'Checking the card',
              'writing': 'Writing to the SD card', 'verifying': 'Checking the SD card',
              'restoring': 'Restoring the card…', 'purging': "Emptying the tool's trash on the card…"}
CARD_IN_USE = 'This card is in use by another DBI Backend Qt window.'
WORK_MARGIN = 256 << 20       # free bytes that must stay on the work disk
STOCK_LIMIT = 120 << 30        # bytes of prepared applications that wait for their write
STOCK_FREE = 10 << 30          # free bytes that a stock leaves on the work disk (often the system disk)
PRESTAGE_READY_TIMEOUT = 60.0  # seconds to wait for `prestage ready` before a write may start without it
FIRST_PICK_WAIT = 15.0         # seconds the first preparation waits for a small application to be found
FIRST_PICK_SMALL = 2 << 30     # an application of this size starts at once: nothing better is worth the wait
INSPECT_READY_TIMEOUT = 600.0  # seconds to wait for `inspect ready` (the engine reads the card first)
LIST_LIMIT = 10             # names in the text of the confirmation; the details hold them all


def source_disk(path) -> str:
    """Packages of one drive are prepared one after another; every drive has its own preparer."""
    return os.path.splitdrive(os.path.abspath(str(path)))[0].lower()


class SdError(Exception):
    """A request the controller refuses before any engine call (message is for the person)."""


class Job:
    def __init__(self, job_id: str, kind: str, card: str):
        self.id, self.kind, self.card = job_id, kind, str(card)
        self.state = RUNNING
        self.phase = ''
        self.progress = 0                 # 0..100
        self.message = ''
        self.result: dict = {}
        self.total_bytes = self.done_bytes = 0
        self.log: List[str] = []
        self.current_file = ''
        self.refill = None                # set by the queue: start the next preparation
        self.unit = self.units = self.units_done = 0   # number of the unit that runs, of units, of finished units
        self.speed, self.eta = 0.0, None  # bytes per second of the running phase, seconds for the queue
        self.ahead = {'count': 0, 'bytes': 0, 'name': '', 'percent': 0}   # prepared in the background
        self.started = time.monotonic()  # the clock of the effective speed starts with the job
        self.file_percent = 0            # 0..100 of the file that is written now (the Install bar)
        self.average_speed = 0.0         # bytes per second since the queue started (the ETA comes from it)
        self.failed: Dict[str, str] = {}  # file name -> reason
        self.installed: List[str] = []
        self.already: List[str] = []
        self.held: Dict[str, List[str]] = {}   # queue file -> files left out because it has the same or a newer version
        self.stopping = False
        self.step = None                 # (n, total, verb, what) of the engine step that runs on the card
        self.recent: List[str] = []      # the last finished steps, newest last
        self.sizes: Dict[str, int] = {}  # file -> bytes, from the restore plan
        self.rate = sd_steps.ByteRate()  # speed and ETA of a restore from its BYTES lines
        self.failure_note = ''           # what failed and in which step, in plain words
        self.apply_lines: List[str] = []  # PLAN apply lines of the run that writes now
        self.plan_text = ''              # the description the person confirmed (restore)
        self.pause_requested = False     # the person asked: do not start the next unit
        self.paused = False              # the worker holds before the next unit
        self.files: List[Path] = []       # install: the packages and bundles that will be written
        self.tars: List[Path] = []        # install: save and cache bundles (cannot be written here)
        self.file_bytes: Dict[str, int] = {}
        self.file_total = 0               # files that the queue works on
        self.details = ''
        self.queue = False                # install: the writing worker has started
        self.bundle_units: list = []      # install: the files for the card (units that go last)
        self.inspected = {'done': 0, 'total': 0}   # files that the engine has read, of all package files
        self.units_final = False          # every unit is known: the count in `units` is the total

    def add_log(self, line: str):
        self.log.append(line)
        del self.log[:-500]

    def step_text(self) -> str:
        return sd_steps.step_text(*self.step, sizes=self.sizes) if self.step else ''

    def to_dict(self, tail: int = 30) -> dict:
        d = {'id': self.id, 'kind': self.kind, 'card': self.card, 'state': self.state,
             'phase': self.phase, 'progress': self.progress, 'message': self.message,
             'result': self.result, 'log_tail': self.log[-tail:]}
        if self.kind == 'install':
            d.update(current_file=self.current_file, file_percent=self.file_percent, effective_speed=round(self.average_speed), group=self.unit, groups=self.units if self.units_final else None,
                     inspected=dict(self.inspected),
                     done_bytes=self.done_bytes, total_bytes=self.total_bytes,
                     speed=round(self.speed), average_speed=round(self.average_speed), eta=None if self.eta is None else round(self.eta),
                     ahead=dict(self.ahead),
                     installed=len(self.installed), already_installed=len(self.already),
                     failed=[{'file': n, 'reason': r} for n, r in self.failed.items()], stopping=self.stopping,
                     paused=self.paused, pausing=self.pause_requested and not self.paused)
        if self.kind in ('install', 'restore', 'move'):   # what the engine does on the card, in words
            d.update(step=self.step_text(), recent=list(self.recent), failure_note=self.failure_note)
            if self.kind == 'restore':
                d.update(speed=round(self.speed), eta=None if self.eta is None else round(self.eta), plan=self.plan_text)
        return d


class _Worker(QThread):
    line = pyqtSignal(str)
    phase = pyqtSignal(str)
    # engine phase, done, total, content id. Bytes go as object: a C int wraps above 2 GiB (a 7 GB unit
    # arrived as a negative total, so its bar and the ETA did not move).
    progress = pyqtSignal(str, object, object, str)
    # prepared ahead: count, bytes (object: a C int overflows above 2 GiB); preparing now: name, percent
    ahead = pyqtSignal(int, object, str, int)
    unit = pyqtSignal(int)                      # a unit starts
    planned = pyqtSignal(str, object)           # rolling inspection: 'unit' | 'skip' | 'fail' | 'count' | 'end', payload
    unit_done = pyqtSignal(int, str, object)    # index, outcome, details
    step = pyqtSignal(int, int, str, str)       # STEP n/total verb what: the engine starts a step on the card
    bytes_done = pyqtSignal(object, object)     # BYTES done/total of the whole engine run
    held = pyqtSignal(bool)                     # the queue holds before the next unit / goes on
    done = pyqtSignal(bool, str, object)        # ok, message, result dict

    def __init__(self, target: Callable, parent=None):
        super().__init__(parent)
        self.target = target
        self.current: Optional[eng.EngineRun] = None
        self.aborted = False
        self.stop_requested = False
        self.python_write = False     # a bundle is being copied by this program: never interrupt
        self.lock = threading.Lock()

    def emit_line(self, line: str):
        p = eng.parse_progress(line)
        if p:
            self.progress.emit(*p)    # up to 4 a second: never to the log
            return
        step, count = sd_steps.parse_step(line), sd_steps.parse_bytes(line)
        if step:
            self.step.emit(*step)
        elif count:
            self.bytes_done.emit(*count)
        else:
            self.line.emit(line)

    def run_engine(self, cmd) -> eng.EngineRun:
        with self.lock:
            if self.aborted:
                raise SdError('Card job stopped.')
            self.current = r = eng.EngineRun(cmd)
        r.rc = r.run(self.emit_line)
        return r

    @property
    def protected(self) -> bool:
        return self.python_write or bool(self.current and self.current.protected)

    def abort(self):
        with self.lock:
            if self.protected:
                return False
            self.aborted = True
            if self.current:
                self.current.kill()
            return True

    def run(self):
        try:
            sd_prefetch.keep_awake(True)      # per thread: set and cleared here
            ok, msg, res = self.target(self)
        except Exception as e:  # never let a worker die silently
            ok, msg, res = False, f'{type(e).__name__}: {e}', {}
        finally:
            sd_prefetch.keep_awake(False)
        self.done.emit(ok, msg, res)


class SdController(QObject):
    log = pyqtSignal(str, str)                 # level, message
    busy_changed = pyqtSignal(bool)
    job_changed = pyqtSignal(object)
    card_read = pyqtSignal(str, object)        # card, ProbeResult
    file_state = pyqtSignal(str, str)          # file name, 'process' | 'done' | 'failed' | 'skipped' | 'unsupported'
    file_note = pyqtSignal(str, str)           # file name, why it failed
    file_progress = pyqtSignal(str, int)
    install_started = pyqtSignal(list)         # file names
    queue_progress = pyqtSignal(object, object)  # job, sd_progress.Snapshot
    checking = pyqtSignal(int, int, str)       # inspect: n, count, file name
    step_changed = pyqtSignal(object)          # job: the step on the card or its byte progress changed
    ahead_changed = pyqtSignal(object)         # job: its `ahead` (the Prepare bar) changed
    hint = pyqtSignal(str)

    def __init__(self, get_setting: Callable = lambda key, default=None: default, parent=None):
        super().__init__(parent)
        self.get_setting = get_setting
        # confirm(title, text, callback(bool)): non-blocking, answers on the main thread
        self.confirm: Optional[Callable] = None
        # external_block(): why a card job cannot start now (a transfer server runs), or ''
        self.external_block: Callable[[], str] = lambda: ''
        self.probe_out: Path = eng.probe_dir()
        self.jobs: Dict[str, Job] = {}
        self.current: Optional[Job] = None
        self.last_probe: Dict[str, eng.ProbeResult] = {}
        self._ids = itertools.count(1)
        self._worker: Optional[_Worker] = None
        self._workers: List[_Worker] = []
        self._qp: Optional[QueueProgress] = None
        self._units: list = []
        self._last_file_pct: Dict[str, int] = {}
        self._closing = False
        self._unknown_logged = set()
        self.last_failure: Dict[str, str] = {}      # card -> why its last write failed (the reason Restore is offered)

    # --- state ---
    @property
    def busy(self) -> bool:
        return self.current is not None

    @property
    def writing(self) -> bool:
        w = self._worker
        return bool(self.busy and w and w.isRunning() and w.protected)

    @property
    def queue_running(self) -> bool:
        j = self.current
        return bool(j and j.kind == 'install' and j.state == RUNNING and j.phase not in ('inspecting', 'preflight'))

    @property
    def keys(self):
        return self.get_setting('sd_keys_dir', '') or None

    @property
    def verify(self) -> str:
        return 'full' if self.get_setting('sd_full_check', False) is True else 'quick'

    def work_base(self) -> Optional[str]:
        return self.get_setting('sd_work_dir', '') or None

    def work_for(self, card) -> Path:
        """The work folder of a card: in the data folder, or in `sd_work_dir` (never on the card)."""
        return eng.work_dir(card, self.work_base())

    def card_state(self, card):
        try:
            work = self.work_for(card)
            state = self.open_record(work)
            if state and Path(state.get('target_root', card)).absolute() != Path(card).absolute():
                raise SdError(f"Reconnect this card at its original path: {state['target_root']}")
            return work, state
        except (TypeError, ValueError, OSError) as error:
            raise SdError(f'Cannot check rollback for {card}: {error}') from error

    def open_record(self, work):
        """THE one decision "is this card blocked by an unfinished record": the manifest of the work folder, unless
        the card itself called it harmless (acknowledged) or the engine closed it (restored). Install, Empty trash,
        staged(), card_state and MCP all go through here."""
        state = eng.rollback(work)
        return None if state and self._acknowledged(work, state) else state

    def _forget_ack(self, work, state):
        try:
            path = work / 'acknowledged.json'
            keep = [k for k in json.loads(path.read_text(encoding='utf-8')) if k != self._run_key(state)]
            path.write_text(json.dumps(keep), encoding='utf-8')
        except (OSError, ValueError, TypeError):
            pass

    def dismiss_record(self, w, e, card, work):
        """First step of a job the person started (a tiny card write, after the job's own confirmation): the engine
        classifies the leftover record again and closes a harmless one. Never on card selection or at startup.
        Old engine without `dismiss`: today's behavior. Needs a restore: the job stops, Restore is offered."""
        raw = eng.rollback(work)
        if not raw or not eng.unfinished(raw):
            return
        w.phase.emit('dismissing')
        run = w.run_engine(eng.dismiss_cmd(e, work, card, self.keys))
        found = eng.parse_dismiss(run.lines)
        if found is None:
            if any(x in ' '.join(run.lines).lower() for x in ('unknown command', 'invalid choice', 'unrecognized')):
                # never go on over an unfinished record: staged() would pass it (acknowledged), the apply would refuse
                raise SdError('This engine cannot close the old unfinished-write record on this card. '
                              'Update the engine, or restore the card.')
            raise SdError('Cannot close the old unfinished-write record: ' + run.message())
        if found[0] == 'refused':
            self._forget_ack(work, raw)                    # the card says Restore: let the normal offer show it
            raise SdError(f'Unfinished write. Restore this card first. {found[1]}'.strip())
        left = eng.rollback(work)                          # the record must really be closed ("none": another file)
        if run.rc != 0 or (left and eng.unfinished(left)):
            raise SdError('The old unfinished-write record was not closed: ' + run.message())
        self._forget_ack(work, raw)
        self.log.emit('info', 'An old unfinished-write record was closed on the card' +
                      (' (it was for another or an earlier emuMMC).' if found[0] == 'stale' else '.'))

    @staticmethod
    def _run_key(state) -> str:
        return str(state.get('run_id') or json.dumps(state, sort_keys=True))

    def _acknowledged(self, work, state) -> bool:
        """An old record that the card itself called harmless. The manifest stays (it is the engine's); this file
        in the same work folder remembers its run_id, so the record is never raised again."""
        try:
            return self._run_key(state) in json.loads((work / 'acknowledged.json').read_text(encoding='utf-8'))
        except (OSError, ValueError, TypeError):
            return False

    def judge_pending(self, card):
        """Ask the engine what THIS card needs (read-only, its own work folder). Returns (kind, why) or None when the
        engine cannot tell (an old build: the record is then treated as before). none/clean/stale forget the record."""
        e = self.engine()
        work = self.work_for(card)
        state = eng.rollback(work)
        if e is None or not state:
            return None
        try:
            run = eng.EngineRun(eng.pending_cmd(e, work, card, self.keys))
            rc = run.run()
        except OSError:
            return None
        found = eng.parse_pending(run.lines) if rc == 0 else None
        text = ' '.join(run.lines).lower()
        # The engine says "none" only for a finished or restored manifest. For the unfinished record read here,
        # "none" means it looked at another file (or none): never forget a record on that.
        contradicts = bool(found and found[0] == 'none' and eng.unfinished(state))
        if contradicts or rc != 0 and not any(w in text for w in ('unknown command', 'invalid choice', 'unrecognized')):
            # the engine knows the command but could not read the manifest or the card: unknown, never a restore
            key = (str(work), self._run_key(state))
            if key not in self._unknown_logged:
                self._unknown_logged.add(key)
                self.log.emit('info', 'Could not tell whether this card needs a restore: ' + (run.message() or 'engine error'))
            return 'unknown', ''
        if found and found[0] != 'needs-restore':
            try:
                path = work / 'acknowledged.json'
                old = json.loads(path.read_text(encoding='utf-8')) if path.exists() else []
                path.write_text(json.dumps(list(dict.fromkeys(old + [self._run_key(state)]))), encoding='utf-8')
            except (OSError, ValueError, TypeError):
                return found
            if found[0] == 'stale':
                self.log.emit('info', 'An old unfinished-write record for another or an earlier emuMMC was ignored.')
        return found

    def check_same(self, card, work, state):
        if self.card_state(card) != (work, state):
            raise SdError('Card or rollback changed. Reconnect the same card and try again.')

    def engine(self, fetch: bool = False) -> Optional[Path]:
        return eng.resolve_engine(self.get_setting('sd_engine_path', '') or '', fetch)

    def allow_mcp_write(self) -> bool:
        return self.get_setting('mcp_allow_card_write', False) is True

    # --- requests ---
    def _precheck(self, card) -> Path:
        """Runs in a job thread only: it may download the engine (MCP can start a job before SD mode)."""
        try:
            e = self.engine(fetch=True)
        except (OSError, eng.EngineDownloadError) as error:
            raise SdError(f'{eng.MISSING_ENGINE} ({error})')
        if e is None:
            raise SdError(eng.MISSING_ENGINE)
        problems = eng.card_problems(card, self.keys)
        if problems:
            raise SdError(f'Not a valid card: {card}. ' + ' '.join(problems))
        return e

    def _validate_idle(self):
        if self.busy:
            raise SdError(f'Another card job is active ({self.current.kind}, {self.current.state}).')
        why = self.external_block()
        if why:
            raise SdError(why)

    def _lock_card(self, card):
        """One card is written by one window only. The OS frees the lock when this window ends or crashes."""
        if not card:
            return None             # a job without a card (the MCP start of a USB transfer)
        try:
            name = eng.card_id(card)
        except (ValueError, OSError):   # no volume id: lock the path, never write unlocked
            name = 'path-' + hashlib.sha256(os.fsencode(os.path.normcase(os.path.abspath(str(card))))).hexdigest()
        lock = instances.ExclusiveLock(name)
        if not lock.acquire():
            raise SdError(CARD_IN_USE)
        return lock

    def _new_job(self, kind, card, lock=None) -> Job:
        lock = lock or self._lock_card(card)
        job = Job(f'j{next(self._ids)}', kind, card)
        job.card_lock = lock
        self.jobs[job.id] = job
        self.current = job
        self.busy_changed.emit(True)
        self.job_changed.emit(job)
        return job

    def read_card(self, card, after=None, lock=None) -> Job:
        """lock: the card lock of the write that this read follows (it is never let go in between)."""
        try:
            self._validate_idle()
        except SdError:
            if lock is not None:
                lock.release()
            raise
        job = self._new_job('read', card, lock)
        job.phase = 'reading'
        job.after = after
        keys = self.keys

        def target(w):
            e = self._precheck(card)
            if after and self.work_for(card) != after.work:
                raise SdError('Card changed. Reconnect the same card.')
            r, res = eng.probe_card(w.run_engine, e, card, self.probe_out, keys)
            pf = eng.run_preflight(w.run_engine, e, card, keys, lambda: w.current) if not after and r.rc == 0 else None
            if after and self.work_for(card) != after.work:
                raise SdError('Card changed during the final read. Reconnect the same card.')
            if r.rc != 0 or not res or not res.ok:
                steps = res.steps if res else []
                return False, '; '.join(eng.step_errors(steps)) or r.message(), {'steps': steps}
            return True, f'{len(res.apps)} application(s)', {'probe': res, 'preflight': pf}
        self._start(job, target)
        return job

    # --- install a queue ---
    @staticmethod
    def _is_tar_kind(path) -> bool:
        from .release_bundle import SAVE_SUFFIX, BundlePath
        return isinstance(path, BundlePath) and path.name.endswith(tuple(SAVE_SUFFIX.values()))

    def install(self, card, files, remove=(), via='ui') -> Job:
        from .release_bundle import BundlePath
        files = [f if isinstance(f, Path) else Path(f) for f in files]
        tars = [f for f in files if self._is_tar_kind(f)]
        files = [f for f in files if f not in tars]
        bad = [f.name for f in files if not eng.is_supported(f)]
        if bad:
            raise SdError('Not supported for the SD card in this PC: ' + ', '.join(bad))
        remove = [str(r).lower() for r in remove]
        for r in remove:
            if len(r) != 16 or any(c not in '0123456789abcdef' for c in r):
                raise SdError(f'Bad title id to remove: {r} (16 hex digits expected)')
        if not files and not remove:
            if tars:
                raise SdError(f'{sd_bundle.NOT_SUPPORTED}: ' + ', '.join(t.name for t in tars))
            raise SdError('Nothing to do: no files and nothing to remove.')
        self._validate_idle()
        work, old = self.card_state(card)
        if old and eng.unfinished(old):
            raise SdError('Unfinished write. Restore this card before another install.')
        packages = [f for f in files if not isinstance(f, BundlePath)]
        bundles = [f for f in files if isinstance(f, BundlePath)]
        job = self._new_job('install', card)
        job.files, job.work, job.remove, job.tars, job.details, job.old = files, work, remove, tars, '', old
        job.phase = 'inspecting'
        keys = self.keys
        names = {a.title_id.lower(): a.name for a in (self.last_probe.get(str(card)) or eng.ProbeResult()).apps}
        self._begin_batch([f.name for f in files + tars])

        def prepare(w):
            """Only what the question needs: the files exist, the sizes, the free space, the bundle scans."""
            self._precheck(card)
            missing = [f.name for f in packages if not f.is_file()]
            if missing:
                raise SdError('File not found: ' + ', '.join(missing))
            self.check_same(card, work, old)
            if any(f.resolve().is_relative_to(work.resolve()) for f in packages):
                raise SdError('An input file is inside the work folder.')
            scans = [sd_bundle.scan(b, Path(card)) for b in bundles]
            sizes = {}
            for f in packages:
                try:
                    sizes[f.name] = f.stat().st_size
                except OSError:
                    sizes[f.name] = 0
            return True, 'Checked', {'prep': {'scans': scans, 'sizes': sizes, 'free': shutil.disk_usage(card).free}}

        def prepared(ok, msg, res):
            if job.stopping and not ok:
                job.state, job.message = DECLINED, 'stopped before anything was written'
                self._end_batch()
                self._finish(job)
            elif not ok:
                self._on_done(job, ok, msg, res)
            else:
                self._planned(job, res, old, names, via)
        self._start(job, prepare, prepared)
        return job

    def _planned(self, job: Job, res: dict, old, names: dict, via: str):
        """The files are not inspected yet: ask the one question now. The units form while the engine reads."""
        from .release_bundle import BundlePath
        prep = res['prep']
        scans: List[sd_bundle.BundleScan] = prep['scans']
        sizes, free = prep['sizes'], prep['free']
        for tar in job.tars:
            self._unsupported(job, tar.name)
        units = []
        if job.remove:
            units.append({'kind': 'remove', 'files': [], 'size': 0, 'removes': job.remove})
        bundles = []
        for s in scans:
            if s.error:
                self._fail_file(job, s.name, s.error)
                continue
            path = next(f for f in job.files if f.name == s.name)
            bundles.append({'kind': 'bundle', 'files': [path], 'size': s.size, 'scan': s})
        packages = [f for f in job.files if not isinstance(f, BundlePath)]
        if not packages and not units and not bundles:
            reasons = '; '.join(f'{n}: {r}' for n, r in list(job.failed.items())[:3])
            self._on_done(job, False, 'No file can be installed. ' + reasons, {})
            return
        job.bundle_units = bundles
        job.units = len(units)
        job.file_total = len(packages) + len(bundles)
        self._units = units
        for u in units:
            job.file_bytes.update(self._unit_files(u))
        self._qp = QueueProgress([Unit(u['size'], self._unit_files(u), PHASES) for u in units], self.verify,
                                 started=job.started)
        self._qp.preparers = len({source_disk(f) for f in packages}) or 1
        self._qp.pending = {**{f.name: max(1, sizes.get(f.name, 0)) for f in packages},
                            **{b['files'][0].name: max(1, b['size']) for b in bundles}}
        total = sum(sizes.values())
        names_cap = lambda items: items[:LIST_LIMIT] + ([f'… and {len(items) - LIST_LIMIT} more'] if len(items) > LIST_LIMIT else [])
        job.details = '\n'.join([str(f.absolute()) for f in job.files] +
                                [f'{n}: {r}' for n, r in job.failed.items()])
        job.phase = ''
        check = 'full' if self.verify == 'full' else 'quick'
        facts = (f'Install to {job.card}: {len(packages)} package file(s) ({format_size(total)}), '
                 f'{format_size(free)} free on the card, {check} check after writing')
        if bundles:
            facts += f', {len(bundles)} file set(s) for the card'
        if job.remove:
            facts += f', remove {len(job.remove)} title(s)'
        self.log.emit('info', facts + '.')
        # What the click alone does not tell: only this is asked when the person started the install.
        danger = []
        if job.remove:
            danger.append(f'{len(job.remove)} title(s) will be removed from the card: ' + ', '.join(
                f'{names.get(r) or "Unknown title"} ({r})' for r in job.remove[:LIST_LIMIT]) + ('…' if len(job.remove) > LIST_LIMIT else '') + '.')
        replaced = sum(i.replaces for b in bundles for i in b['scan'].items)
        if replaced:
            danger.append(f'{replaced} file(s) that are on the card will be replaced by files from a '
                          '*.kefir-sd.tar bundle.')
        if packages and total + eng.RESERVE > free:
            danger.append(f'The package files ({format_size(total)}) are larger than the free space on the card '
                          f'({format_size(free)}). Applications that do not fit are left out when their turn comes.')
        if via == 'mcp':       # a request from MCP keeps its question: a short one
            text = ['Install to the SD card in this PC?', f'Card: {job.card}',
                    f'Files: {len(job.files)}, size: {format_size(total + sum(b["size"] for b in bundles))}, '
                    f'free on the card: {format_size(free)}'] + danger
            if old:
                text.append('The rollback of the previous write on this card will be discarded.')
            self._gate(job, 'Discard rollback and install to card' if old else 'Install to card',
                       '\n'.join(text), via, lambda: self._run_queue(job))
        elif danger:
            self._gate(job, 'Install to card', '\n'.join(danger), via, lambda: self._run_queue(job))
        else:
            self._run_queue(job)          # the click is the consent

    @staticmethod
    def _unit_files(u) -> Dict[str, int]:
        if u['kind'] == 'group':   # titles shared by two packages are counted once: scale to the group
            fb, raw = u['group'].file_bytes, max(1, u['size'])
            total = sum(fb.values())
            return {n: max(1, s * raw // total) for n, s in fb.items()}
        return {f.name: max(1, u['size']) for f in u['files']}

    def _fail_file(self, job: Job, name: str, why: str):
        job.failed[name] = why
        self.log.emit('warning', f'{name}: {why}')
        self.file_note.emit(name, why)
        self.file_state.emit(name, 'failed')

    def _unsupported(self, job: Job, name: str):
        job.failed[name] = sd_bundle.NOT_SUPPORTED
        self.log.emit('warning', f'{name}: {sd_bundle.NOT_SUPPORTED}')
        self.file_note.emit(name, sd_bundle.NOT_SUPPORTED)
        self.file_state.emit(name, 'unsupported')

    def _run_queue(self, job: Job):
        from .release_bundle import BundlePath
        card, work, keys, units = job.card, job.work, self.keys, list(self._units)   # `units` grows while inspecting
        verify = self.verify
        packages = [f for f in job.files if not isinstance(f, BundlePath)]
        bundle_units = list(getattr(job, 'bundle_units', []))
        job.phase = 'preflight'
        done_inspect = threading.Event()                  # every unit is known (the last one is in `units`)

        pre_root = work.parent / 'prestage'               # same volume as `work`: stage renames from it
        jobs: Dict[int, sd_prestage.PJob] = {}            # unit index -> its prestage job (also the ones not used)
        taken: set = set()                                # units that are written now or finished
        pres: Dict[str, sd_prestage.Prestage] = {}        # source disk -> its prestage process
        restarted: set = set()                            # source disks whose process was started again
        lock = threading.RLock()
        st = {'cur_need': 0, 'key': None, 'insp': None,
              'cluster': sd_roll.DEFAULT_CLUSTER,
              'pick_until': None}                         # the first preparation waits until then for a small one
        have = (self.last_probe.get(card) or eng.ProbeResult()).titles

        def on_card(u) -> bool:
            """The last card read holds every title of this unit at its version or newer: stage skips it in
            seconds, a prestage would convert all of it for nothing. A wrong guess only costs speed."""
            titles = u['group'].titles
            return bool(titles) and all(have.get(str(tid).lower(), -1) >= (v or 0) for tid, v in titles)

        def report(w):
            """The small text "Ready ahead: N (size); preparing NAME P%": only when it changes."""
            with lock:
                ready = [j for j in jobs.values() if j.state == 'done' and not j.used and not j.abandoned]
                run = next((j for j in jobs.values() if j.state == 'running' and not j.abandoned), None)
                # the full file name: the ETA measures the preparation by it; _on_ahead shortens it for the hint
                name = units[run.index]['files'][0].name if run else ''
                pct = 100 * run.done // run.total if run and run.total else 0
                key = (len(ready), name, pct // 5)
                if key != st['key']:
                    st['key'] = key
                    w.ahead.emit(len(ready), sum(j.size for j in ready), name, pct)

        def fill(w):
            """Give every idle prestage process its next application, when the stock and the disk allow."""
            with lock:
                if w.stop_requested or w.aborted or job.pause_requested:   # a pause lets go of the source disk
                    return
                for disk, pre in pres.items():
                    if not pre.alive or pre.busy:
                        continue
                    running = [j for j in jobs.values() if j.state in ('queued', 'running')]
                    stock = sum(j.size for j in jobs.values() if j in running or
                                (j.state == 'done' and not j.used and not j.abandoned))
                    anchor = work.parent
                    while not anchor.exists():
                        anchor = anchor.parent
                    # the jobs that run take the rest of their size later
                    room = shutil.disk_usage(anchor).free - st['cur_need'] - (STOCK_FREE if stock else WORK_MARGIN) - sum(
                        j.size - (j.size * j.done // j.total if j.total else 0) for j in running)
                    todo = [i for i, u in enumerate(units)
                            if u['kind'] == 'group' and i not in jobs and i not in taken and not on_card(u)
                            and source_disk(u['files'][0]) == disk and u['size'] <= room
                            and (not stock or stock + u['size'] <= STOCK_LIMIT)]   # one unit is always allowed
                    todo = [i for i in todo if not any(        # a game before its later update
                        j not in jobs and j not in taken and units[j]['kind'] == 'group' and not on_card(units[j])
                        and units[i]['group'].apps & units[j]['group'].apps for j in range(i))]
                    if not todo:
                        continue
                    small = min(todo, key=lambda i: units[i]['size'])
                    if not jobs and not taken and units[small]['size'] > FIRST_PICK_SMALL and not done_inspect.is_set():
                        if st['pick_until'] is None:
                            st['pick_until'] = time.monotonic() + FIRST_PICK_WAIT
                        if time.monotonic() < st['pick_until']:
                            continue                          # only big ones are known yet: `choose` asks again
                    # Start small, then grow: the largest one that the ready stock covers, else the smallest.
                    # ponytail: bytes stand for time; use the measured speeds if the card still waits too often
                    k = max((i for i in todo if units[i]['size'] <= stock), key=lambda i: units[i]['size'], default=small)
                    pj = jobs[k] = sd_prestage.PJob(k, units[k]['size'], pre_root / str(k), units[k]['group'].files)
                    try:
                        pre.send(str(k), pj)
                    except (OSError, ValueError) as error:
                        pj.state, pj.why = 'failed', str(error)
            report(w)

        def start_processes(w, disks):
            """Start them and wait for `ready`: no write may start before they let go of the card."""
            new = {}
            for disk in disks:
                try:
                    new[disk] = sd_prestage.Prestage(eng.prestage_cmd(self._precheck(card), card, keys),
                                                     lambda: (report(w), fill(w)))
                except Exception as error:
                    w.line.emit(f'Prestage not started: {error}')
            end = time.monotonic() + PRESTAGE_READY_TIMEOUT
            for disk, pre in new.items():
                while not pre.settled.wait(0.2) and time.monotonic() < end:
                    if w.aborted:
                        pres.update(new)
                        raise SdError('Card job stopped.')       # the queue's finally kills them
                if pre.ready:
                    with lock:
                        pres[disk] = pre
                    continue
                late = not pre.settled.is_set()
                pre.close()
                w.line.emit('Prestage was not ready in time: staging normally.' if late else    # an old engine or an error
                            f'Prestage is not available ({pre.reason()}): staging normally.')

        def between_units(w):
            """A dead process is restarted once, between two units, and `ready` is awaited before the next write."""
            for disk, pre in list(pres.items()):
                if pre.thread.is_alive():
                    continue
                w.line.emit(f'Prestage stopped ({pre.reason()}).')
                pre.close()
                with lock:
                    del pres[disk]
                if disk not in restarted:
                    restarted.add(disk)
                    start_processes(w, [disk])

        def choose(w):
            """The next unit for the card: (index, True), (index that is still being prepared, False) or (None, False).
            The card never waits for a preparation while anything else can be written: prepared applications go first,
            then the files for the card (they need no preparation), and only then the writer waits."""
            fill(w)
            with lock:
                left = [i for i in range(len(units)) if i not in taken]
                apps = {i: units[i]['group'].apps if units[i]['kind'] == 'group' else set() for i in left}
                go = [i for i in left if not any(j < i and apps[i] & apps[j] for j in left)]   # a game before its later update
                state = {i: jobs[i].state if i in jobs else '' for i in go}
                games = [i for i in left if units[i]['kind'] == 'group']
                for i in go:
                    if units[i]['kind'] == 'remove' or state[i] == 'done' or (i in games and on_card(units[i])):
                        return i, True
                files = [i for i in go if units[i]['kind'] == 'bundle']
                if files:
                    # before the games only when the games still fit after them
                    later = sum(units[i]['size'] for i in games if not on_card(units[i]))
                    if not games or not lacking(units[files[0]], later):
                        return files[0], True
                for i in go:
                    if state[i] in ('queued', 'running'):
                        return i, False
                if st['pick_until'] and not jobs and not taken and not done_inspect.is_set() \
                        and time.monotonic() < st['pick_until']:
                    return None, False                        # the first preparation is still being chosen
                # not prepared (no process, no room, a failed preparation): staged from the originals
                return next(((i, True) for i in go if i in games), (None, False))

        def take_prestage(w, index):
            """The finished job of unit `index`, or None (then it is staged from the originals)."""
            with lock:
                job = jobs.get(index)
                if job is None:                                   # never sent (limit or room): plain stage
                    return None
            if job.state == 'done' and job.out.is_dir():
                job.used = True
                report(w)
                return job
            w.line.emit(f'Prestage failed ({job.why or job.state}): staging from the original packages.')
            job.abandoned = True
            shutil.rmtree(job.out, ignore_errors=True)
            return None

        def group(w, index, u):
            g = u['group'] if u['kind'] == 'group' else None
            removes = u.get('removes', [])
            pre = take_prestage(w, index)
            st['cur_need'] = 0 if pre or not g else g.raw
            fill(w)                                               # its folder is used now: the stock is smaller
            try:
                return staged(w, index, u, g, removes, pre)
            finally:
                st['cur_need'] = 0
                if pre:
                    shutil.rmtree(pre.out, ignore_errors=True)    # the engine removes it after use; covers skips

        def staged(w, index, u, g, removes, pre):
            e = self._precheck(card)
            state = self.open_record(work)
            if state:
                if eng.unfinished(state):
                    raise SdError('Unfinished write. Restore this card first.')
                eng.clean_work(card, work, state)
                if work.exists():
                    raise SdError('Cannot safely discard the previous rollback.')
            anchor = work
            while not anchor.exists():
                anchor = anchor.parent
            free = shutil.disk_usage(anchor).free
            if g and not pre and free < g.raw + WORK_MARGIN:     # a prestaged unit is on this disk already
                return 'stage_failed', (f'Not enough space on the work disk: {format_size(g.raw + WORK_MARGIN)} '
                                        f'needed, {format_size(free)} free. Set a larger disk in Tools > '
                                        'SD card in this PC – work folder.'), [], False
            w.phase.emit('staging')
            try:
                r, rep = eng.stage_card(w.run_engine, e, card, work, g.files if g else [], removes, keys, bool(state),
                                           pre.out if pre else None)
                if pre and (r.rc != 0 or not rep or not rep.all_ok):
                    # A damaged prepared file must not fail the unit: one plain stage from the originals decides.
                    w.line.emit(f'Staging with the prepared files failed ({r.message().splitlines()[-1]}): '
                                'staging again from the original packages.')
                    shutil.rmtree(pre.out, ignore_errors=True)
                    st['cur_need'] = g.raw if g else 0   # a plain conversion: no new prestage job takes its room
                    r, rep = eng.stage_card(w.run_engine, e, card, work, g.files if g else [], removes, keys,
                                            bool(state))
                if r.rc != 0 or not rep or not rep.all_ok:
                    detail = '; '.join(rep.failed) if rep else ''
                    prefix = 'Engine refused: ' if r.rc == eng.EXIT_REFUSED else 'Staging failed: '
                    return 'stage_failed', prefix + (detail or r.message()), [], False
                skipped = [f.name for f in (g.files if g else []) if f.name in rep.skipped]
                if g and len(skipped) == len(g.files) and not removes:
                    return 'skipped', '', skipped, False
                self.check_same(card, work, None)
                st['cur_need'] = 0                   # the stage data is on the disk: the next unit may be prepared
                fill(w)
                w.phase.emit('writing')
                r = w.run_engine(eng.apply_cmd(e, work, card, keys, verify))
                started = r.proc is not None
                if r.rc != 0:
                    return 'apply_failed', ('Engine refused: ' if r.rc == eng.EXIT_REFUSED else 'Writing failed: ') + r.message(), [], started
                return 'done', '', skipped, started
            finally:
                # No-op applies and failures before the manifest also leave decrypted data.
                eng.clean_work(card, work)

        def bundle(w, index, u):
            last = [0.0]

            def progress(done, total, rel):
                now = time.monotonic()
                if now - last[0] >= 0.25 or done == total:
                    last[0] = now
                    w.progress.emit('write', done, total, rel)
            st['cur_need'] = u['size'] if u['scan'].archive else 0     # it is unpacked on the work disk first
            fill(w)
            w.phase.emit('writing')
            w.python_write = True
            try:
                sd_bundle.write(u['scan'], Path(card), progress, work.parent, lambda: w.stop_requested)
            except sd_bundle.BundleStopped:
                w.line.emit('Stopped while the files were copied. The finished files stay on the card; '
                            'the unfinished one was removed.')
                return 'stopped', '', [], True
            except (sd_bundle.BundleError, OSError) as error:
                return 'stage_failed', f'Writing the files failed: {error}', [], True
            finally:
                w.python_write = False
                st['cur_need'] = 0
            return 'done', '', [], True

        def lacking(u, later: int = 0) -> str:
            """Why the card has no room for this unit now (real size, real free space), or ''.
            later: bytes that must still fit after it."""
            if u['kind'] == 'group':
                # Titles that the card already holds at this version or newer are skipped by stage; every other
                # title is written, also an update of an installed game.
                c = st['cluster']
                need = sum(-(-s // c) * c for (tid, v), s in u['group'].titles.items()
                           if have.get(str(tid).lower(), -1) < (v or 0))
            elif u['kind'] == 'bundle':     # every file of it takes whole clusters
                need = sum(-(-i.size // st['cluster']) * st['cluster'] for i in u['scan'].items)
            else:
                return ''
            free = shutil.disk_usage(card).free
            lack = need + later + eng.RESERVE - free
            if lack <= 0:
                return ''
            return (f'Not enough space on the card: {format_size(need)} to write (sizes rounded up to '
                    f'{format_size(st["cluster"])} units) plus a {format_size(eng.RESERVE)} reserve, '
                    f'{format_size(free)} free. Free {format_size(lack)} or take this file out of the queue.')

        def add(w, u):
            """A unit is known: the window gets it first, then the writer (so the window knows it by then)."""
            with lock:
                w.planned.emit('unit', u)
                units.append(u)
            try:
                fill(w)                                       # the producer takes it as soon as it is closed
            except Exception:
                pass

        def publish(w, events):
            for ev in events:
                if ev[0] == 'unit':
                    add(w, {'kind': 'group', 'files': ev[1].files, 'size': ev[1].raw, 'group': ev[1]})
                elif ev[0] == 'skip':
                    w.planned.emit('skip', (ev[1], ev[2]))
                else:
                    w.planned.emit('fail', (ev[1], ev[2]))

        def inspected_all(w):
            for b in bundle_units:                            # `choose` writes them while games are being prepared
                add(w, b)
            w.planned.emit('end', None)
            done_inspect.set()

        def on_row(w, roller, i, row):
            try:
                publish(w, roller.feed(packages[i], row))
                w.planned.emit('count', (i + 1, len(packages), packages[i].name))
            except Exception as error:                        # the reader must go on whatever one row does
                w.line.emit(f'Inspection of {packages[i].name} failed: {error}')
                w.planned.emit('fail', (packages[i].name, f'Inspection failed: {error}'))

        def on_end(w, roller, insp):
            if insp.ready:                                    # a process that never got ready is the old engine
                try:
                    publish(w, roller.finish())
                    inspected_all(w)
                except Exception as error:
                    w.line.emit(f'Inspection ended badly: {error}')
                    done_inspect.set()

        def stopped(w):
            if w.aborted:
                raise SdError('Card job stopped.')
            return w.stop_requested

        def start_inspect(w, roller, folder):
            """Start `inspect --stream` and wait for `ready`; the old engine ends instead: check all files first."""
            e = self._precheck(card)
            insp = sd_roll.Inspector(eng.inspect_stream_cmd(e, card, folder, packages, keys), packages,
                                     lambda i, row: on_row(w, roller, i, row),
                                     lambda ins: on_end(w, roller, ins))
            st['insp'] = insp
            end = time.monotonic() + INSPECT_READY_TIMEOUT
            while not insp.settled.wait(0.1):
                if stopped(w):
                    return None
                if time.monotonic() >= end:
                    raise SdError('The engine did not become ready in time.')
            if insp.ready:
                return insp
            insp.ended.wait()
            w.line.emit(f'Rolling inspection is not available ({insp.reason()}): checking all files first.')
            insp.close()
            st['insp'] = None
            try:
                data = eng.inspect_card(w.run_engine, e, card, work, packages, keys)
            except ValueError as error:
                raise SdError(str(error))
            plan = eng.plan_groups(packages, data)
            for name, why in plan.failed.items():
                w.planned.emit('fail', (name, why))
            for g in plan.groups:
                add(w, {'kind': 'group', 'files': g.files, 'size': g.raw, 'group': g})
            inspected_all(w)
            return insp

        def run_queue(w):
            job.refill = lambda: fill(w)             # Resume: the preparation goes on at once, also during a write
            self.check_same(card, work, job.old)     # the rollback the person agreed to discard is the one still there
            started = False
            idle = False
            folder = None
            shutil.rmtree(pre_root, ignore_errors=True)   # left over from a run that ended badly
            try:
                # 1. The keys and the card databases first: a wrong key fails the whole queue once, with one reason.
                w.phase.emit('preflight')
                status, why = eng.run_preflight(w.run_engine, self._precheck(card), card, keys, lambda: w.current)
                if w.aborted:                         # Stop during the check: nothing was read or written
                    raise SdError('Card job stopped.')
                if status is False:
                    return False, f'Keys check failed: {why}', {}
                if status is None:
                    w.line.emit('This engine has no preflight check: going on.')
                st['cluster'] = sd_roll.cluster_size(card)
                eng.check_output(card, work)
                self.dismiss_record(w, self._precheck(card), card, work)
                work.parent.mkdir(parents=True, exist_ok=True)
                if packages:
                    folder = tempfile.mkdtemp(dir=work.parent)
                    if start_inspect(w, sd_roll.Roller(have, st['cluster']), folder) is None:
                        return True, '', {'stopped': True, 'apply_started': False}
                else:
                    inspected_all(w)
                start_processes(w, sorted({source_disk(f) for f in packages}))   # before the first unit, after `inspect ready`; never while a write runs
                shown = None                          # the unit that the window shows
                while True:
                    if stopped(w):
                        return True, '', {'stopped': True, 'apply_started': started}
                    finished = done_inspect.is_set()
                    if taken:
                        between_units(w)
                    pausing = job.pause_requested      # read first: nothing is prepared in a pause, so choose again after it
                    index, ready = choose(w)
                    if index is None:
                        if finished:
                            break                      # every unit is done
                        if not idle:
                            idle = True
                            w.phase.emit('inspecting')  # nothing to write yet: the files are being read
                        time.sleep(0.05)
                        continue
                    idle = False
                    if (pausing or job.pause_requested) and not stopped(w):      # the file before it is written: hold here
                        w.held.emit(True)
                        while job.pause_requested and not stopped(w):
                            time.sleep(0.05)
                        w.held.emit(False)
                        continue
                    if index != shown:
                        shown = index
                        w.unit.emit(index)
                        if not ready:
                            w.phase.emit('staging')
                    if not ready:                     # nothing else can be written: ask again until something can
                        pj = jobs[index]
                        if pj.total:
                            w.progress.emit('stage', pj.done, pj.total, '')
                        time.sleep(0.2)
                        continue
                    u = units[index]
                    with lock:
                        taken.add(index)
                    why = lacking(u)
                    if why:
                        with lock:
                            pj = jobs.get(index)
                            if pj is not None:
                                pj.abandoned = True
                                shutil.rmtree(pj.out, ignore_errors=True)
                        outcome, msg, skipped, began = 'stage_failed', why, [], False
                    elif u['kind'] == 'bundle':
                        outcome, msg, skipped, began = bundle(w, index, u)
                    else:
                        outcome, msg, skipped, began = group(w, index, u)
                    started = started or began
                    if outcome == 'stopped':           # a half-copied folder is neither written nor failed
                        return True, '', {'stopped': True, 'apply_started': started}
                    w.unit_done.emit(index, outcome, {'message': msg, 'skipped': skipped})
                    if outcome == 'apply_failed':
                        return False, msg, {'apply_started': True}
                return True, '', {'apply_started': started}
            finally:
                if st.get('insp') is not None:           # stop, abort, a failed apply or an error: no process stays
                    st['insp'].close()
                for pre in list(pres.values()):
                    pre.close()
                shutil.rmtree(pre_root, ignore_errors=True)
                if folder:
                    shutil.rmtree(folder, ignore_errors=True)
        job.queue = True
        self._start(job, run_queue, workers_unit=True)

    def _begin_batch(self, names: List[str]):
        self.install_started.emit(names)

    def _end_batch(self):
        self._qp = None
        self._units = []
        self._last_file_pct = {}

    def request_stop(self) -> bool:
        """Stop after the application that is being written: the engine is never killed in a write.
        A folder of plain files stops at once (sd_bundle.write)."""
        job, w = self.current, self._worker
        if not job or job.kind != 'install' or job.state != RUNNING or w is None or job.stopping:
            return False
        job.stopping = True
        job.pause_requested = False
        w.stop_requested = True     # also when abort refuses: the window may lag behind a write that runs
        if not (job.phase in ('inspecting', 'preflight') and job.unit == 0 and w.abort()):   # nothing written yet: end at once
            self.log.emit('info', 'Stopping the copy of the files…' if w.python_write else
                          'Stopping after the application that is being written…')
        self.job_changed.emit(job)
        return True

    PAUSABLE = ('staging', 'checking', 'writing', 'verifying')

    def pause(self) -> bool:
        """Finish the file that is written now, then do not start the next one. Nothing is suspended or killed."""
        job = self.current
        if (not job or job.kind != 'install' or job.state != RUNNING or job.stopping or job.pause_requested
                or job.phase not in self.PAUSABLE):
            return False
        job.pause_requested = True
        self.log.emit('info', f'Pausing: {job.current_file or "the current file"} is finished first…')
        self.job_changed.emit(job)
        return True

    def resume(self) -> bool:
        job = self.current
        if not job or not job.pause_requested:
            return False
        job.pause_requested = False
        if job.refill:
            threading.Thread(target=job.refill, daemon=True).start()     # it asks the disk: not in the window's thread
        self.job_changed.emit(job)
        return True

    def _on_step(self, job: Job, n: int, total: int, verb: str, what: str):
        """A step starts on the card: it is shown at once and written to the log."""
        if job.step:
            job.recent = (job.recent + [job.step_text()])[-8:]
        job.step = (n, total, verb, what)
        self.log.emit('info', job.step_text())
        if job.kind == 'restore' and total:
            job.progress = max(job.progress, min(99, 100 * (n - 1) // total))
        self.step_changed.emit(job)

    def _on_bytes(self, job: Job, done: int, total: int):
        job.rate.add(done, total)
        if job.kind == 'restore':
            job.progress = max(job.progress, min(99, job.rate.percent))
            job.speed, job.eta = job.rate.speed, job.rate.eta
        self.step_changed.emit(job)

    def _on_held(self, job: Job, on: bool):
        job.paused = on
        if on:
            job.eta = None             # no number while it is held
        if self._qp is not None:
            self._qp.pause() if on else self._qp.resume()     # the held time is not install time
        if on or not job.stopping:          # a Stop while held ends the hold: that is not a resume
            self.log.emit('info', 'Paused. Press Resume to write the next file.' if on else 'Resumed.')
        self.job_changed.emit(job)

    def restore(self, card, via='ui', failure='') -> Job:
        self._validate_idle()
        work, state = self.card_state(card)
        if not state:
            raise SdError('No rollback manifest. There is nothing to restore.')
        job = self._new_job('restore', card)
        job.work = work
        keys = self.keys

        def target(w):
            e = self._precheck(card)
            self.check_same(card, work, state)
            w.phase.emit('restoring')
            r = w.run_engine(eng.restore_cmd(e, work, card, keys, force=job.forced))
            if r.rc != 0:
                return False, 'Restore failed: ' + r.message(), {}
            eng.clean_work(card, work)
            return True, 'Restore complete.', {}
        job.forced = False
        job.retry = target
        why = failure or self.last_failure.get(str(card), '')

        def plan(w):
            """Read-only: ask the engine what Restore would do, so the question says it in plain words."""
            e = self._precheck(card)
            self.check_same(card, work, state)
            w.phase.emit('planning')
            r = w.run_engine(eng.restore_cmd(e, work, card, keys, plan=True))
            return True, '', {'plan': sd_steps.parse_plan(r.lines) if r.rc == 0 else None}

        def planned(ok, msg, res):
            if not ok or self._closing:      # no question while the app closes: the job ends, the lock is freed
                self._on_done(job, False, msg or 'App is closing.', res)
                return
            found = (res or {}).get('plan')
            job.plan_text = sd_steps.describe_plan(found, str(card), why)
            self._gate(job, 'Restore card', job.plan_text, via, lambda: self._start(job, target))
        self._start(job, plan, done=planned)
        return job

    def move(self, card, apps, via='ui') -> Job:
        """Move installed titles from the card to internal memory (emuMMC NAND). The card space is free only
        after Empty trash: the SD copies stay in the trash, so Restore can still undo the move until then."""
        apps = [str(a).lower() for a in apps]
        if not apps or any(len(a) != 16 or any(c not in '0123456789abcdef' for c in a) for a in apps):
            raise SdError('Move needs application title ids (16 hex digits each).')
        self._validate_idle()
        work, state = self.card_state(card)
        if state and eng.unfinished(state):
            raise SdError('Unfinished write. Restore this card before moving titles.')
        job = self._new_job('move', card)
        job.work = work
        names = {a.title_id.lower(): a.name for a in (self.last_probe.get(str(card)) or eng.ProbeResult()).apps}
        keys = self.keys

        def target(w):
            e = self._precheck(card)
            self.check_same(card, work, state)
            self.dismiss_record(w, e, card, work)
            old = self.open_record(work)
            if old:
                if eng.unfinished(old):
                    raise SdError('Unfinished write. Restore this card first.')
                eng.clean_work(card, work, old)
                if work.exists():
                    raise SdError('Cannot safely discard the previous rollback.')
            w.phase.emit('staging')
            try:
                r, rep = eng.stage_card(w.run_engine, e, card, work, [], [], keys, bool(old), moves=apps)
                if r.rc != 0 or not rep or not rep.all_ok:
                    detail = '; '.join(rep.failed) if rep else ''
                    return False, 'Move failed before any write: ' + (detail or r.message()), {}
                self.check_same(card, work, None)
                w.phase.emit('writing')
                r = w.run_engine(eng.apply_cmd(e, work, card, keys, 'full'))
                if r.rc != 0:
                    return False, 'Move failed: ' + r.message(), {}
                return True, (f'Moved {len(apps)} title(s) to internal memory. '
                              'Empty trash frees the space on the card.'), {}
            finally:
                eng.clean_work(card, work)     # keeps the rollback; removes only a folder without one
        listed = ', '.join(f'{names.get(a) or "Unknown title"} ({a})' for a in apps[:LIST_LIMIT])
        if eng.rollback(work):
            listed += '\nThe rollback of the previous write on this card will be discarded.'
        self._gate(job, 'Move to internal memory',
                   f'Move {len(apps)} title(s) from {card} to internal memory?\n{listed}', via,
                   lambda: self._start(job, target))
        return job

    def empty_trash(self, card, via='ui') -> Job:
        self._validate_idle()
        work, state = self.card_state(card)
        if state and eng.unfinished(state):
            raise SdError('Unfinished write. Restore this card before emptying trash.')
        job = self._new_job('purge', card)
        job.work = work

        def target(w):
            e = self._precheck(card)
            self.check_same(card, work, state)
            self.dismiss_record(w, e, card, work)
            w.phase.emit('purging')
            r = w.run_engine(eng.purge_cmd(e, card, self.keys))
            if r.rc != 0:
                return False, 'Empty trash failed: ' + r.message(), {}
            return True, r.lines[-1] if r.lines else 'Trash emptied', {}
        self._gate(job, 'Empty trash',
                   f"Permanently delete the tool's trash folder on {card}?\n\nRemoved games cannot be restored "
                   'afterwards. The card will be modified.', via, lambda: self._start(job, target))
        return job

    # --- machinery ---
    def _gate(self, job: Job, title: str, text: str, via: str, run: Callable):
        """Every card change passes here: one confirmation, unless MCP is allowed to skip it."""
        if via == 'mcp' and self.allow_mcp_write():
            run()
            return
        job.state = WAITING
        if self._qp is not None:
            self._qp.pause()           # the time the person thinks is not install time
        job.message = 'waiting for confirmation in the app'
        self.job_changed.emit(job)

        answered = False

        def answer(yes: bool):
            nonlocal answered
            if answered or job.state != WAITING:
                return
            answered = True
            if self._qp is not None:
                self._qp.resume()
            if yes:
                job.state, job.message = RUNNING, ''
                self.job_changed.emit(job)
                run()
            else:
                job.state, job.message = DECLINED, 'declined in the app'
                self._end_batch()
                self._finish(job)
        if self.confirm is None:
            answer(False)
        else:
            self.confirm(title, text, answer)

    def _start(self, job: Job, target: Callable, done: Optional[Callable] = None, workers_unit: bool = False):
        w = self._worker = _Worker(target, self)
        self._workers.append(w)
        w.finished.connect(lambda: self._release_worker(w))
        w.line.connect(lambda s: self._on_line(job, s))
        w.step.connect(lambda n, t, v, what: self._on_step(job, n, t, v, what))
        w.bytes_done.connect(lambda d, t: self._on_bytes(job, d, t))
        w.phase.connect(lambda p: self._on_phase(job, p))
        if workers_unit:
            w.progress.connect(lambda *a: self._on_progress(job, *a))
            w.ahead.connect(lambda n, size, name, pct: self._on_ahead(job, n, size, name, pct))
            w.unit.connect(lambda i: self._on_unit(job, i))
            w.planned.connect(lambda kind, p: self._on_planned(job, kind, p))
            w.unit_done.connect(lambda i, outcome, info: self._on_unit_done(job, i, outcome, info))
            w.held.connect(lambda on: self._on_held(job, on))
        w.done.connect(done or (lambda ok, msg, res: self._on_done(job, ok, msg, res)))
        job.state = RUNNING
        w.start()

    def _release_worker(self, worker):
        self._workers.remove(worker)
        if self._worker is worker:
            self._worker = None
        worker.deleteLater()

    def _finish(self, job: Job):
        lock, job.card_lock = getattr(job, 'card_lock', None), None
        if lock is not None:
            lock.release()
        job.pause_requested = job.paused = False
        self.current = None
        self.busy_changed.emit(False)
        self.job_changed.emit(job)

    def _on_line(self, job: Job, line: str):
        job.add_log(line)
        if job.state != RUNNING:
            return
        if line.startswith('PLAN apply'):            # what the write will do on the card: one sentence in the log
            job.apply_lines.append(line)
            if line.startswith('PLAN apply end'):
                found_plan = sd_steps.parse_plan(job.apply_lines, 'apply')
                if found_plan:
                    self.log.emit('info', sd_steps.describe_apply(found_plan))
                job.apply_lines = []
            return
        found = eng.parse_inspect_line(line)
        if found:
            self.checking.emit(*found)
            return
        self.log.emit('info', line)

    def _on_phase(self, job: Job, phase: str):
        job.phase = phase
        if phase != 'inspecting':
            self.log.emit('info', {'staging': 'Staging on the PC (the card is not touched)...',
                                   'writing': 'Writing to the card...'}.get(phase, PHASE_TEXT.get(phase, phase)))
        self.job_changed.emit(job)

    def _on_ahead(self, job: Job, count: int, size: int, name: str, pct: int):
        shown = job.ahead['count'] or job.ahead['name']
        if self._qp is not None:
            self._qp.set_ahead(count, name, pct)
        # "Game [0100…][v0] (1.2 GB).nsz" -> "Game": the hint is one short line
        name = Path(name).stem.split(' [')[0].split(' (')[0] if name else ''
        job.ahead = {'count': count, 'bytes': size, 'name': name, 'percent': pct}
        self.ahead_changed.emit(job)
        if job.state == RUNNING and (count or name):      # one small text; the worker sends it only when it changes
            parts = [f'Ready ahead: {count} ({format_size(size)})'] if count else []
            parts += [f'preparing {name} {pct}%'] if name else []
            text = '; '.join(parts)
            self.hint.emit(text[:1].upper() + text[1:])
        elif job.state == RUNNING and shown:              # nothing ahead any more: no stale text
            self.hint.emit('')

    def _on_unit(self, job: Job, index: int):
        u = self._units[index]
        self._qp.start_unit(index)
        job.unit = index + 1
        if job.step:                   # a failure of this unit must not name the last step of the one before
            job.recent, job.step = (job.recent + [job.step_text()])[-8:], None
        for f in u['files']:
            self.file_state.emit(f.name, 'process')
        snap = self._qp.snapshot()
        job.current_file = snap.file
        self.queue_progress.emit(job, snap)

    def _on_planned(self, job: Job, kind: str, p):
        """Rolling inspection: units, skipped and failed files arrive while the first ones are written."""
        if self._qp is None or job is not self.current:
            return
        if kind == 'unit':
            files = self._unit_files(p)
            self._units.append(p)
            job.file_bytes.update(files)
            self._qp.add_unit(Unit(p['size'], files, PHASES if p['kind'] != 'bundle' else ('write',)))
            job.units = len(self._units)
        elif kind == 'skip':
            name, by = p
            self._qp.drop([name])
            job.already.append(name)
            if by:      # its fate is the fate of `by`: see _on_unit_done
                job.held.setdefault(by, []).append(name)
                self.log.emit('info', f'{name}: the same or a newer version is in the queue ({by})')
                self.file_note.emit(name, f'The same or a newer version is in the queue: {by}')
            else:
                self.log.emit('info', f'{name}: already installed')
            self.file_state.emit(name, 'skipped')
        elif kind == 'fail':
            self._qp.drop([p[0]])
            job.file_total = max(0, job.file_total - 1)
            self._fail_file(job, *p)
        elif kind == 'count':
            job.inspected = {'done': p[0], 'total': p[1]}
            if job.phase == 'inspecting':
                self.checking.emit(*p)
        elif kind == 'end':
            job.units_final = True

    def _on_progress(self, job: Job, phase: str, done: int, total: int, content: str):
        if job.state != RUNNING or self._qp is None:
            return
        name = PHASE_NAME[phase]
        if job.phase != name:
            job.phase = name
            self.log.emit('info', PHASE_TEXT[name])
        self._qp.update(phase, done, total, content)
        snap = self._qp.snapshot()
        job.done_bytes, job.total_bytes = snap.overall_done, snap.overall_total
        job.current_file, job.speed, job.eta = snap.file, snap.speed, snap.eta
        job.average_speed = snap.average_speed
        if snap.overall_total:
            job.progress = min(99, 100 * snap.overall_done // snap.overall_total)
        if snap.file_size:
            job.file_percent = min(100, 100 * snap.file_done // snap.file_size)
            pct = min(99, 100 * snap.file_done // snap.file_size)
            if self._last_file_pct.get(snap.file) != pct:
                self._last_file_pct[snap.file] = pct
                self.file_progress.emit(snap.file, pct)
        self.queue_progress.emit(job, snap)

    def _on_unit_done(self, job: Job, index: int, outcome: str, info: dict):
        u = self._units[index]
        names = [f.name for f in u['files']]
        if outcome in ('done', 'skipped'):
            for n in names:
                if n in info['skipped']:
                    job.already.append(n)
                    self.log.emit('info', f'{n}: already installed')
                    self.file_state.emit(n, 'skipped')
                else:
                    job.installed.append(n)
                    self.file_progress.emit(n, 100)
                    self.file_state.emit(n, 'done')
        else:
            for n in names:
                job.failed[n] = info['message']
                self.file_note.emit(n, info['message'])
                self.file_state.emit(n, 'failed')
                for lower in job.held.pop(n, []):         # left out for this file: not installed either
                    if lower in job.already:
                        job.already.remove(lower)
                    why = f'Not installed: it was left out for {n}, which failed.'
                    job.failed[lower] = why
                    self.log.emit('warning', f'{lower}: {why}')
                    self.file_note.emit(lower, why)
                    self.file_state.emit(lower, 'failed')
            self.log.emit('error' if outcome == 'apply_failed' else 'warning',
                          f"{', '.join(names) or 'Removal'}: {info['message']}")
        # Skipped or failed units must not make the average speed (and so the ETA) too fast or too slow.
        sizes = self._unit_files(u)
        self._qp.finish_unit(counted=outcome == 'done' and len(info['skipped']) < len(names),
                             skipped=sum(sizes.get(n, 0) for n in info['skipped']))
        job.units_done += 1
        snap = self._qp.snapshot()
        job.done_bytes = snap.overall_done
        job.eta, job.average_speed = snap.eta, snap.average_speed
        if snap.overall_total:
            job.progress = min(99, 100 * snap.overall_done // snap.overall_total)
        self.queue_progress.emit(job, snap)

    def _summary(self, job: Job, stopped: bool) -> str:
        parts = [f'{len(job.installed)} written'] if job.installed else []
        if job.already:
            parts.append(f'{len(job.already)} already installed')
        if job.failed:
            parts.append(f'{len(job.failed)} failed or left out')
        text = ', '.join(parts)
        if stopped:
            of = f' of {job.units}' if job.units_final else ''
            return f'Stopped after {job.units_done}{of} applications' + (
                f' ({text})' if text else '') + '. Start the queue again to continue.'
        return 'Install complete.' + (f' {text}.' if job.failed or job.already else '')

    def _on_done(self, job: Job, ok: bool, msg: str, res: dict):
        res = dict(res or {})
        probe = res.pop('probe', None)
        pf = res.pop('preflight', None)
        res.pop('plan', None), res.pop('scans', None), res.pop('prep', None)
        if job.kind == 'install' and job.stopping and not ok and job.unit == 0:
            job.state, job.message = DECLINED, 'stopped before anything was written'
            self._end_batch()
            self._finish(job)
            return
        if (job.kind == 'restore' and not ok and not job.forced
                and 'use --force to overwrite it' in msg and not self._closing):
            job.forced = True
            self._gate(job, 'Force restore?', f'{msg}\n\nForce restore on {job.card}? This overwrites blocks '
                       'that match neither saved copy. Newer data can be permanently lost. Continue?',
                       'ui', lambda: self._start(job, job.retry))
            return
        if job.kind == 'restore':
            job.retry = None
        if job.kind == 'install' and getattr(job, 'queue', False) and ok:
            stopped = bool(res.get('stopped'))
            if not job.installed and not job.already and job.failed:
                ok, msg = False, 'Nothing was installed. ' + '; '.join(
                    f'{n}: {r}' for n, r in list(job.failed.items())[:3])
            else:
                msg = self._summary(job, stopped)
        job.state, job.message, job.progress = (DONE if ok else FAILED), msg, (100 if ok and not res.get('stopped') else job.progress)
        job.phase = 'done' if ok else 'failed'
        job.result = res
        self.log.emit('success' if ok else 'error', msg)
        if job.kind in ('install', 'restore', 'move') and not ok:
            job.failure_note = sd_steps.failure_note(job.step, msg)
            if job.step:
                self.log.emit('error', job.failure_note)
            if job.kind == 'install' and res.get('apply_started'):
                self.last_failure[str(job.card)] = job.failure_note
        elif job.kind == 'restore':
            self.last_failure.pop(str(job.card), None)
        if job.kind == 'read' and not ok:
            self.last_probe.pop(job.card, None)
        if probe is not None:
            self.last_probe[job.card] = probe
            job.result = {'applications': [a.__dict__ | {'installed': a.installed_text()} for a in probe.apps],
                          'steps': probe.steps}
            self.card_read.emit(job.card, probe)
            for s in probe.steps:
                self.log.emit('success' if s.get('status') == 'ok' else 'warning',
                              f"{s.get('step', '')}: {s.get('status', '')} {s.get('note', '')}".strip())
        if job.kind == 'read' and pf and pf[0] is False:     # shown before the person presses Install
            self.log.emit('warning', f'Keys check failed: {pf[1]}')
            self.hint.emit(f'Keys check failed: {pf[1]}')
        if job.kind == 'install':
            if ok and res.get('stopped') and 0 < job.unit <= len(self._units):
                for f in self._units[job.unit - 1]['files']:      # a folder that Stop cut short
                    if f.name not in job.installed + job.already and f.name not in job.failed:
                        self.file_state.emit(f.name, 'stopped')
            if ok and not res.get('stopped'):
                job.done_bytes = job.total_bytes
            self._end_batch()
        # The read after a write keeps the card lock: no other window may write the card in between.
        follow = ok and not self._closing and job.kind in ('install', 'restore', 'purge', 'move')
        keep = job.card_lock if follow else None
        if keep is not None:
            job.card_lock = None
        self._finish(job)
        if ok and not self._closing:
            if follow:
                self.read_card(job.card, after=job, lock=keep)
            elif job.kind == 'read' and job.after:
                self.hint.emit(SAFE_REMOVE_HINT)

    def abort(self, wait_ms: int = 5000) -> bool:
        """Synchronize cancellation with the worker's transition into a protected write."""
        if self.writing:
            return False
        self._closing = True
        job = self.current
        if job and job.state == WAITING:
            job.state, job.message = DECLINED, 'App is closing.'
            self._finish(job)
        for worker in self._workers:
            if worker.isRunning():
                if not worker.abort() or not worker.wait(wait_ms):
                    self._closing = False
                    return False
        return True
