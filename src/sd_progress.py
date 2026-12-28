"""
Progress, speed and ETA of a card queue (no Qt: unit-tested with a fake clock).

The engine reports `progress <phase> <done> <total> <current>` for the phases stage, check,
write and verify of one unit (one application). The queue is shown like a USB session: one
overall bar over all units, one bar for the file that is being worked on, one speed. Every
unit goes through its phases, each phase has a weight, and the fraction of the unit is the
weighted sum; the overall value never goes back.
"""
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Deque, Dict, List, Optional, Tuple

PHASES = ('stage', 'check', 'write', 'verify')
BASE_WEIGHT = {'stage': 1.0, 'check': 0.1, 'write': 1.0}
VERIFY_WEIGHT = {'full': 1.0, 'quick': 0.03}
WINDOW = 10.0           # seconds of the moving average for the speed
MIN_SECONDS = 60.0      # no ETA before this much work has been measured
MIN_MEASURED = 1_000_000  # bytes a speed needs before it is believed
COMPRESSED = ('.nsz', '.xcz')
WRITER_PHASES = ('write', 'check', 'verify')   # what the writer does per unit (the stage phase is the preparation)


def prep_kind(name: str) -> str:
    """Compressed packages are prepared at another speed than plain ones; files for the card need no preparation."""
    if name.lower().endswith('.tar'):
        return ''
    return 'compressed' if name.lower().endswith(COMPRESSED) else 'plain'


@dataclass
class Unit:
    size: int                                   # bytes this unit adds to the card
    files: Dict[str, int]                       # file name -> bytes, in order
    phases: Tuple[str, ...] = PHASES


@dataclass
class Snapshot:
    phase: str = ''
    unit: int = 0                   # 1-based number of the unit that runs
    units: int = 0
    file: str = ''
    file_done: int = 0              # bytes of the content
    file_size: int = 0
    overall_done: int = 0
    overall_total: int = 0
    speed: float = 0.0              # bytes per second of the phase that runs now
    eta: Optional[float] = None     # seconds for the whole queue, None while unknown
    content: str = ''
    average_speed: float = 0.0      # effective speed: bytes done / time waited since the job started
    card_left: int = 0              # bytes not yet written to the card (the planned part of the SD bar)


class QueueProgress:
    def __init__(self, units: List[Unit], verify: str = 'full', clock: Callable[[], float] = time.monotonic,
                 started: Optional[float] = None):
        """started: when the job began (preflight and inspection count as time the person waits)."""
        self.units, self.clock = list(units), clock
        self.weight = {**BASE_WEIGHT, 'verify': VERIFY_WEIGHT.get(verify, 1.0)}
        self.verify_share = 1.0 if verify == 'full' else VERIFY_WEIGHT['quick']
        self.current = -1
        self.frac: Dict[str, float] = {}
        self.finished = 0                       # bytes of the units that are done
        self.high = 0                           # highest overall value shown so far
        self.rate: Dict[str, float] = {}        # last speed measured per phase, bytes per second
        self.window: Dict[str, Deque[Tuple[float, int]]] = {}
        self.phase = ''
        self.cur_done = self.cur_total = 0
        self.content = ''
        self.t0: Optional[float] = started      # when the job started (else: the first unit)
        self.paused = 0.0                       # seconds the person held the job (a confirmation, a pause): not counted
        self._paused_since: Optional[float] = None
        self.prep: Dict[str, List[float]] = {'plain': [0.0, 0.0], 'compressed': [0.0, 0.0]}   # [source bytes, seconds]
        self._prep_last: Optional[Tuple[str, float, int]] = None   # name, time, percent of the last report
        self.ahead = (0, '', 0)                 # prepared files waiting, the file in preparation, its percent
        self.phase_bytes: Dict[str, List[float]] = {p: [0.0, 0.0] for p in WRITER_PHASES}   # [bytes, seconds] measured
        self._phase_last: Dict[str, Tuple[float, float]] = {}
        self.wrote = False                      # a byte reached the card: before that there is no ETA
        self.unit_t0 = 0.0
        self.done: set = set()                  # indexes of the finished units (they do not run in queue order)
        self.preparers = 1                      # source disks that are prepared at the same time
        self.counted = 0                        # bytes of the units that count for the average
        self.excluded = 0.0                     # seconds spent on units that do not count
        self.pending: Dict[str, int] = {}       # file name -> estimate (its file size) until its unit is known
        self.ratio_high = 0.0                   # highest done/total shown: the total may grow, the bar never goes back
        # Only the preparation of the first file is time the person waits; later ones run while the writer works.
        self.prep_wait = 0.0                    # seconds the writer waited for a later preparation: not counted
        self._writer_started = False            # the writer worked on some unit already (the first preparation is over)
        self._unit_writer = False               # the writer worked on the current unit
        self._idle: Optional[Tuple[float, float]] = None   # (time the writer became free, self.paused then)
        self._unit_prep = 0.0                   # part of the current unit's wait that lies inside the unit

    @property
    def total(self) -> int:
        return sum(u.size for u in self.units) + sum(self.pending.values())

    def add_unit(self, unit: Unit):
        """A unit became known (rolling inspection): its real size replaces the estimate of its files."""
        self.units.append(unit)
        for n in unit.files:
            self.pending.pop(n, None)

    def pause(self):
        if self._paused_since is None:
            self._paused_since = self.clock()

    def resume(self):
        if self._paused_since is not None:
            self.paused += self.clock() - self._paused_since
            self._paused_since = None

    def _size_of(self, name: str) -> int:
        """The preparer works per unit and reports its percent of the whole unit: the size is the unit's."""
        for u in self.units:
            if name in u.files:
                return u.size
        return self.pending.get(name, 0)

    def set_ahead(self, count: int, name: str, pct: int):
        """The preparer reports: `count` files are ready, `name` is in preparation at `pct` percent.
        The seconds it needs per source byte are measured here, apart for plain and compressed files."""
        now, size = self.clock(), self._size_of(name)
        last = self._prep_last
        if name and size and prep_kind(name):
            if last and last[0] == name and pct > last[2] and now > last[1]:
                m = self.prep[prep_kind(name)]
                m[0] += size * (pct - last[2]) / 100
                m[1] += now - last[1]
            self._prep_last = (name, now, pct)
        self.ahead = (count, name, pct)

    def prep_seconds_per_byte(self, kind: str) -> Optional[float]:
        b, s = self.prep[kind]
        return s / b if b >= MIN_MEASURED and s > 0 else None

    def drop(self, names):
        """Files that are skipped or failed: they will not be written."""
        for n in names:
            self.pending.pop(n, None)

    def start_unit(self, index: int):
        self.current, self.frac, self.phase = index, {}, ''
        self._phase_last = {}
        self.cur_done = self.cur_total = 0
        self.unit_t0 = self.clock()
        self._unit_writer, self._unit_prep, self._stage_end = False, 0.0, None
        if self.t0 is None:          # the clock starts with the first unit, not with the confirmation
            self.t0 = self.unit_t0
        if self._idle is not None:   # the gap between two units: the writer waited; its stage phase may follow
            self.prep_wait += self._wait_now()
        self._idle = (self.unit_t0, self.paused) if self._writer_started else None

    def _wait_now(self) -> float:
        """Seconds the writer has waited (not held) for the current preparation since it became free."""
        if self._idle is None:
            return 0.0
        held = self.paused - self._idle[1] + (self.clock() - self._paused_since if self._paused_since is not None else 0.0)
        return max(0.0, self.clock() - self._idle[0] - held)

    def finish_unit(self, counted: bool = True, skipped: int = 0):
        """counted=False: skipped (already installed) or failed early: its bytes and time stay out of the average.
        skipped: bytes of the packages of a counted unit that were already installed (not written)."""
        if 0 <= self.current < len(self.units):
            self.finished += self.units[self.current].size
            if counted:
                self.counted += max(0, self.units[self.current].size - skipped)
            else:            # the unit's own time is excluded; a wait before it stays a wait
                self.excluded += self.clock() - self.unit_t0 - self._unit_prep
        if self._writer_started:
            self._idle = (self.clock(), self.paused)
        self.done.add(self.current)
        self.frac, self.current = {}, -1

    def update(self, phase: str, done: int, total: int, content: str = ''):
        if self.current < 0 or phase not in self.units[self.current].phases:
            return
        order = self.units[self.current].phases
        for earlier in order[:order.index(phase)]:
            self.frac[earlier] = 1.0
        self.frac[phase] = max(self.frac.get(phase, 0.0), min(1.0, done / total) if total > 0 else 0.0)
        now = self.clock()
        if phase == 'stage':
            self._stage_end = (now, self.paused)
        elif not self._unit_writer:              # the writer starts on this unit: its wait ended with the stage phase
            self._unit_writer = self._writer_started = True
            if self._idle is not None:
                end, paused = self._stage_end or (self.unit_t0, self._idle[1])
                self._unit_prep = max(0.0, end - self._idle[0] - (paused - self._idle[1]))
                self.prep_wait += self._unit_prep
            self._idle = None
        if phase in self.phase_bytes:            # measure the writer: bytes and seconds between two reports of one unit
            before = self._phase_last.get(phase)
            if before and self.frac[phase] > before[1] and now > before[0]:
                self.phase_bytes[phase][0] += (self.frac[phase] - before[1]) * self.units[self.current].size
                self.phase_bytes[phase][1] += now - before[0]
            self._phase_last[phase] = (now, self.frac[phase])
        w = self.window.setdefault(phase, deque())
        if w and done < w[-1][1]:                # a new run of the phase (next unit): measure again
            w.clear()
        w.append((now, done))
        while len(w) > 2 and now - w[1][0] > WINDOW:
            w.popleft()
        if len(w) >= 2 and w[-1][0] > w[0][0] and w[-1][1] > w[0][1]:
            self.rate[phase] = (w[-1][1] - w[0][1]) / (w[-1][0] - w[0][0])
        self.phase, self.cur_done, self.cur_total, self.content = phase, done, total, content
        if phase != 'stage' and done > 0:        # the preparation alone puts nothing on the card
            self.wrote = True

    def _rest(self) -> List[Unit]:
        """The units that did not run yet, without the current one."""
        return [u for i, u in enumerate(self.units) if i != self.current and i not in self.done]

    def _fraction(self) -> float:
        phases = self.units[self.current].phases
        return sum(self.weight[p] * self.frac.get(p, 0.0) for p in phases) / sum(self.weight[p] for p in phases)

    def _average(self) -> Tuple[float, float]:
        """The one place of the effective speed: (bytes done, seconds the person waited). The seconds run from the
        start of the job. Only the preparation of the first file counts: later files are prepared while the writer
        works, so a wait of the writer for one of them (its stage phase, the gap between units) is left out.
        Units that were skipped or failed early are left out of both, and so is time the person held the job."""
        if self.t0 is None:
            return 0.0, 0.0
        inside = self.units[self.current].size * self._fraction() if self.current >= 0 else 0.0
        held = self.paused + (self.clock() - self._paused_since if self._paused_since is not None else 0.0)
        return self.counted + inside, self.clock() - self.t0 - self.excluded - held - self.prep_wait - self._wait_now()

    @property
    def average_speed(self) -> float:
        done, secs = self._average()
        return done / secs if secs > 0 and done > 0 else 0.0

    def _predict(self) -> Optional[float]:
        """Seconds to the end from the measured speeds: the writer works through the queue and a unit starts when
        the writer is free AND its data is prepared. Prepared files are ready at once; the others come one after
        another at the measured preparation speed. A preparation faster than the writing is hidden; a slower one
        stalls the writer. None while a speed that is needed was not measured (no number is invented)."""
        rate = {p: s / b for p, (b, s) in self.phase_bytes.items() if b >= MIN_MEASURED and s > 0}
        if 'write' not in rate:
            return None
        if self.verify_share == 1.0 and 'verify' not in rate and any('verify' in u.phases for u in self.units):
            return None                                 # a full verify takes about as long as the write: not left out
        per_byte = sum(rate.values())

        def secs_of(u: Unit, frac: Dict[str, float]) -> float:
            """Writer seconds left in a unit, phase by phase (the stage phase is the preparer's)."""
            return sum(u.size * (1.0 - frac.get(p, 0.0)) * r for p, r in rate.items() if p in u.phases)
        items = []                                      # (writer seconds, [(file, size)] to prepare)
        if self.current >= 0:
            items.append((secs_of(self.units[self.current], self.frac), []))
        later = [(secs_of(u, {}), [(n, s) for n, s in u.files.items() if prep_kind(n)]) for u in self._rest()]
        later += [(size * per_byte, [(n, size)] if prep_kind(n) else []) for n, size in self.pending.items()]
        # The files for the card fill the time in which a game is prepared: the writer never waits before them.
        writer_free = sum(secs for secs, files in later if not files)
        items += [x for x in later if x[1]]
        ready, name, pct = self.ahead
        writer, preparer = (items[0][0] if self.current >= 0 else 0.0) + writer_free, 0.0
        for secs, files in items[1:] if self.current >= 0 else items:
            need = 0.0
            if ready > 0:                               # the preparer counts prepared units, not files
                ready -= 1
                files = []
            for n, size in files:
                spb = self.prep_seconds_per_byte(prep_kind(n))
                if spb is None:
                    return None
                need += size * spb
            if any(n == name for n, _ in files):        # its percent is of the whole unit
                need *= max(0.0, 1 - pct / 100)
            preparer += need / self.preparers   # ponytail: as if the disks shared the work evenly
            writer = max(writer, preparer if need else 0.0) + secs
        return writer

    def _eta(self) -> Optional[float]:
        """Predicted from the measured writing and preparation speeds; else bytes left / effective speed."""
        if self._paused_since is not None:        # held: no number until it goes on
            return None
        predicted = self._predict()
        if predicted is not None:
            return predicted
        return self._eta_effective()

    def _eta_effective(self) -> Optional[float]:
        """Bytes left / effective speed since the job started: it does not jump with the phase."""
        done, secs = self._average()
        if secs < MIN_SECONDS or done <= 0 or not self.wrote:
            return None
        left = sum(u.size for u in self._rest())
        if self.current >= 0:
            left += self.units[self.current].size * (1.0 - self._fraction())
        left += sum(self.pending.values())
        return left * secs / done

    def snapshot(self) -> Snapshot:
        i = max(self.current, 0)
        unit = self.units[i] if i < len(self.units) else Unit(0, {})
        frac = self._fraction() if self.current >= 0 else 0.0
        total = self.total
        self.high = max(self.high, min(self.finished + int(unit.size * frac), total))
        if total > 0:       # a later, larger real size must not make the percentage fall
            ratio = self.high / total
            if ratio < self.ratio_high:
                total = int(self.high / self.ratio_high)
            else:
                self.ratio_high = ratio
        inside, name, file_size = unit.size * frac, '', 0
        for n, size in (unit.files.items() if self.current >= 0 else ()):
            name, file_size = n, size
            if inside < size:
                break
            inside -= size
        speed = 0.0
        w = self.window.get(self.phase)
        if w and len(w) >= 2 and w[-1][0] > w[0][0]:
            speed = max(0.0, (w[-1][1] - w[0][1]) / (w[-1][0] - w[0][0]))
        # Only the write phase puts bytes on the card; staging and checking do not.
        card_left = sum(u.size for u in self._rest()) + sum(self.pending.values()) + (unit.size * (1.0 - self.frac.get('write', 0.0)) if self.current >= 0 else 0)
        return Snapshot(self.phase, self.current + 1, len(self.units), name,
                        int(max(0.0, min(inside, file_size))), file_size, self.high, total, speed,
                        self._eta(), self.content, self.average_speed, int(card_left))
