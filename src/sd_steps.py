"""
What the engine does on the card, in plain words (no Qt: unit-tested).

The engine prints, while it writes or restores (one flushed line each):
    STEP <n>/<S> <text>                 the step that starts now; the text is already human ("deleting <path> (1.2 GB)")
    BYTES <done>/<total>                progress of the whole run
    PLAN restore|apply <kind> key=value ...   what a restore (`restore --plan`, nothing is written) or an apply will do:
        PLAN restore delete folders=N files=F bytes=B
        PLAN restore put_back trash=T replaced=R
        PLAN restore save name=<save> blocks=K
        PLAN restore end steps=S           (apply: write / reuse / trash / save / end the same way)
The app must never change the card without showing exactly what, so everything here turns those lines into
sentences for the confirmation, the live area of the panel and the log. Unknown lines are ignored.
"""
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Deque, Dict, List, Optional, Tuple

from .utility_functions import format_size

STEP_RE = re.compile(r'^STEP\s+(\d+)\s*/\s*(\d+)\s+(\S+)\s*(.*)$')
BYTES_RE = re.compile(r'^BYTES\s+(\d+)\s*/\s*(\d+)\s*$')
# the databases (saves) of the console in words a person knows
DATABASE_WORDS = {'8000000000000040': 'home screen game list',     # ns application records
                  '8000000000000180': 'version list',              # known and required versions of titles
                  '8000000000000045': 'required versions',
                  'save_124': 'installed content list'}            # content meta database of the SD card


def parse_step(line: str) -> Optional[Tuple[int, int, str, str]]:
    m = STEP_RE.match(line.strip())
    return (int(m[1]), int(m[2]), m[3].lower(), m[4].strip()) if m else None


def parse_bytes(line: str) -> Optional[Tuple[int, int]]:
    m = BYTES_RE.match(line.strip())
    return (int(m[1]), int(m[2])) if m else None


def step_text(n: int, total: int, verb: str, what: str, sizes=None) -> str:
    """"Step 7/20: deleting <path> (1.2 GB)": the engine's own words, numbered."""
    return f'Step {n}/{total}: {verb} {what}'.strip()


def database_word(name: str) -> str:
    return DATABASE_WORDS.get(name.lower().removeprefix('0x'), name)


def _fields(parts: List[str]) -> Dict[str, str]:
    return dict(p.split('=', 1) for p in parts if '=' in p)


def _int(fields: Dict[str, str], key: str) -> int:
    try:
        return max(0, int(fields.get(key, 0)))      # a garbled negative count says nothing
    except ValueError:
        return 0


@dataclass
class Plan:
    """The `PLAN restore ...` or `PLAN apply ...` lines of one run."""
    kind: str = ''
    items: Dict[str, Dict[str, str]] = field(default_factory=dict)       # line kind -> its key=value fields
    saves: List[Tuple[str, int]] = field(default_factory=list)           # (name, blocks)
    steps: int = 0

    def n(self, kind: str, key: str) -> int:
        return _int(self.items.get(kind, {}), key)


def parse_plan(lines: List[str], kind: str = 'restore') -> Optional[Plan]:
    """None when the engine printed no PLAN line of that kind (an engine without --plan)."""
    plan, seen = Plan(kind), False
    for line in lines:
        parts = line.strip().split()
        if len(parts) < 3 or parts[0] != 'PLAN' or parts[1] != kind:
            continue
        seen = True
        what, fields = parts[2], _fields(parts[3:])
        if what == 'save':
            plan.saves.append((fields.get('name', '?'), _int(fields, 'blocks')))
        elif what == 'end':
            plan.steps = _int(fields, 'steps')
        else:
            plan.items[what] = fields
    return plan if seen else None


def describe_plan(plan: Optional[Plan], card: str, why: str = '') -> str:
    """The confirmation text of a restore: why it is offered, what it does, what it leaves alone."""
    head = why or 'An earlier write to this card did not finish (the app was closed, the card was removed or the write failed).'
    lines = [f'Why Restore is offered: {head}', '', f'Card: {card}', '']
    if plan is None:
        lines += ['This engine cannot list the changes in advance. Restore undoes the last write: it removes what that '
                  'write added and puts the saved databases back.']
    else:
        lines.append('Restore will:')
        folders, files, size = plan.n('delete', 'folders'), plan.n('delete', 'files'), plan.n('delete', 'bytes')
        if folders or files:
            lines.append(f'- delete {files} file(s) in {folders} folder(s) that the last write added ({format_size(size)})')
        trash, replaced = plan.n('put_back', 'trash'), plan.n('put_back', 'replaced')
        if trash:
            lines.append(f'- move back {trash} folder(s) that the install moved to the trash')
        if replaced:
            lines.append(f'- put back {replaced} older folder(s) that the install replaced')
        if plan.saves:
            words = ', '.join(dict.fromkeys(database_word(n) for n, _ in plan.saves))
            lines.append(f'- put back {len(plan.saves)} database(s) ({words}) to their state before the install')
        other = [k for k in plan.items if k not in ('delete', 'put_back')]     # a newer engine: say it, do not hide it
        if other:
            lines.append('- also: ' + ', '.join(other) + ' (the engine lists it; this app has no words for it)')
        if not (folders or files or trash or replaced or plan.saves or other):
            lines.append('- nothing: the card already matches the state before the install')
        if plan.steps:
            lines.append(f'({plan.steps} steps; each one is shown while it runs)')
    lines += ['', 'Restore the card now?', '',
              'Restore before the console boots from this card again. The card will be modified.']
    return '\n'.join(lines)


def describe_apply(plan: Plan) -> str:
    """The log line of what an apply is about to write (printed by the engine before its first write)."""
    parts = []
    folders, files, size = plan.n('write', 'folders'), plan.n('write', 'files'), plan.n('write', 'bytes')
    if folders or files:
        parts.append(f'write {files} file(s) in {folders} folder(s) ({format_size(size)})')
    if plan.n('reuse', 'folders'):
        parts.append(f"reuse {plan.n('reuse', 'folders')} folder(s) that are already on the card")
    if plan.n('trash', 'folders') or plan.n('trash', 'replaced'):
        parts.append(f"move {plan.n('trash', 'folders')} folder(s) to the trash and replace {plan.n('trash', 'replaced')}")
    if plan.saves:
        parts.append('update ' + ', '.join(dict.fromkeys(database_word(n) for n, _ in plan.saves)))
    return 'On the card this install will: ' + ('; '.join(parts) or 'change nothing') + '.'


def failure_note(step: Optional[Tuple[int, int, str, str]], message: str) -> str:
    """The reason in plain words: what failed and in which step."""
    message = (message or 'The engine stopped without a reason.').strip()
    if not step:
        return message
    n, total, verb, what = step
    return f'Failed in step {n}/{total} ({verb} {what}): {message}'


class ByteRate:
    """Speed and ETA of a run from `BYTES done/total` lines (fake clock in tests)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, window: float = 10.0):
        self.clock, self.window = clock, window
        self.samples: Deque[Tuple[float, int]] = deque()
        self.done = self.total = 0

    def add(self, done: int, total: int):
        now = self.clock()
        if self.samples and done < self.samples[-1][1]:
            self.samples.clear()
        self.samples.append((now, done))
        while len(self.samples) > 2 and now - self.samples[1][0] > self.window:
            self.samples.popleft()
        self.done, self.total = done, total

    @property
    def speed(self) -> float:
        if len(self.samples) < 2:
            return 0.0
        (t0, d0), (t1, d1) = self.samples[0], self.samples[-1]
        return (d1 - d0) / (t1 - t0) if t1 > t0 and d1 > d0 else 0.0

    @property
    def eta(self) -> Optional[float]:
        s = self.speed
        return (self.total - self.done) / s if s > 0 and self.total > self.done else None

    @property
    def percent(self) -> int:
        return min(100, 100 * self.done // self.total) if self.total > 0 else 0


def activity_view(job) -> dict:
    """What the "Restoring the card" box shows: the step, the bar, the ETA and the speed."""
    tail = []
    if job.eta:
        tail.append(f'ETA {int(job.eta) // 60}m {int(job.eta) % 60:02d}s')
    if job.speed >= 1e5:
        tail.append(f'{job.speed / (1 << 20):.1f} MB/s')
    return {'step': job.step_text() if job.step else '', 'percent': job.progress, 'tail': '   '.join(tail)}
