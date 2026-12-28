"""
The background `nxsd prestage` process: ONE process for the whole queue. It reads the keys, lets go of the
card (`prestage ready`) and then converts jobs that it reads from stdin, one JSON per line:
    {"id": "5", "out": "<dir>", "nsp": ["<path>", ...]}
and prints `prestage start <id>`, `progress stage ...`, then `prestage done <id>` or `prestage failed <id> <why>`.
It is a second engine process with its own handle: its lines never reach the queue progress, and it is never
the `protected` apply process.
"""
import json
import shutil
import threading
from pathlib import Path
from typing import Callable, Dict, List, Optional

from . import sd_engine as eng

READY = 'prestage ready'


class PJob:
    """One prepared application: queued -> running -> done | failed; `abandoned` = its unit was staged plainly."""

    def __init__(self, index: int, size: int, out: Path, files: List[Path]):
        self.index, self.size, self.out, self.files = index, size, Path(out), files
        self.state = 'queued'
        self.done = self.total = 0
        self.why = ''
        self.abandoned = False
        self.used = False                    # its folder was handed to `stage --prestaged`


class Prestage:
    def __init__(self, cmd: List[str], on_event: Callable[[], None] = lambda: None):
        self.run = eng.EngineRun(cmd, pipe_stdin=True)
        self.on_event = on_event             # called from the reader thread when a job changes state or moves
        self.jobs: Dict[str, PJob] = {}
        self.lock = threading.RLock()
        self.settled = threading.Event()     # `prestage ready` was printed, or the process ended
        self.ready = False
        self.rc: Optional[int] = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    # --- reader thread ---
    def _line(self, line: str):
        text = line.strip()
        if text == READY:
            self.ready = True
            self.settled.set()
            return
        parts = text.split(None, 3)
        with self.lock:
            if parts[:2] == ['prestage', 'start'] and len(parts) > 2 and parts[2] in self.jobs:
                self.jobs[parts[2]].state = 'running'
            elif parts[:2] in (['prestage', 'done'], ['prestage', 'failed']) and len(parts) > 2 and parts[2] in self.jobs:
                job = self.jobs[parts[2]]
                job.state = parts[1]
                job.why = parts[3] if len(parts) > 3 else ''
                if job.state == 'done':
                    job.done = job.total = max(job.total, 1)
                if job.state == 'failed' or job.abandoned:
                    shutil.rmtree(job.out, ignore_errors=True)
            else:
                p = eng.parse_progress(text)
                running = [j for j in self.jobs.values() if j.state == 'running']
                if p and p[0] == 'stage' and p[2] > 0 and running:
                    running[0].done, running[0].total = p[1], p[2]
        self._notify()

    def _run(self):
        try:
            self.rc = self.run.run(self._line)
        except Exception as error:   # a prestage problem never fails a unit by itself
            self.rc = -1
            self.run._lines.append(f'{type(error).__name__}: {error}')
        with self.lock:               # the jobs that did not finish are lost
            for job in self.jobs.values():
                if job.state in ('queued', 'running'):
                    job.state, job.why = 'failed', 'the prestage process ended'
        self.settled.set()
        self._notify()

    def _notify(self):
        try:
            self.on_event()
        except Exception:        # the reader must go on reading whatever the listener does
            pass

    # --- worker thread ---
    @property
    def alive(self) -> bool:
        return self.thread.is_alive() and self.ready and self.rc is None    # rc: the process is gone, its thread not yet

    @property
    def busy(self) -> bool:
        with self.lock:
            return any(j.state in ('queued', 'running') for j in self.jobs.values())

    def send(self, job_id: str, job: PJob):
        """Queue one job. The paths go as UTF-8 JSON (any letters), one line."""
        line = json.dumps({'id': job_id, 'out': str(job.out), 'nsp': [str(f.absolute()) for f in job.files]},
                          ensure_ascii=False) + '\n'
        with self.lock:
            self.jobs[job_id] = job
        stdin = self.run.proc.stdin
        stdin.buffer.write(line.encode('utf-8'))
        stdin.buffer.flush()

    def reason(self) -> str:
        lines = self.run.lines
        return f'exit {self.rc}: {lines[-1]}' if lines else f'exit {self.rc}'

    def close(self):
        """Kill the process, wait for it and remove every folder it made."""
        self.run.kill()
        self.thread.join()
        for job in list(self.jobs.values()):
            shutil.rmtree(job.out, ignore_errors=True)
