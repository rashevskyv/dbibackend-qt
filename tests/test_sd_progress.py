"""ETA of a card queue: bytes left / average speed since the queue started (fake clock, no Qt)."""
import pytest

from src.sd_progress import Unit, QueueProgress

GB = 10 ** 9


class Clock:
    t = 0.0

    def __call__(self):
        return self.t


def make(sizes, clock):
    return QueueProgress([Unit(s, {f'f{i}': s}) for i, s in enumerate(sizes)], 'full', clock)


def run_unit(q, clock, i, seconds):
    q.start_unit(i)
    clock.t += seconds
    q.update('verify', 1, 1)                  # every earlier phase is complete too
    q.finish_unit()


def test_no_eta_at_the_start():
    c = Clock()
    q = make([10 * GB] * 4, c)
    assert q.snapshot().eta is None
    q.start_unit(0)
    c.t = 59
    q.update('stage', 5, 10)
    assert q.snapshot().eta is None           # not enough data yet


def test_the_waiting_for_the_confirmation_is_not_counted():
    c = Clock()
    q = make([10 * GB] * 2, c)
    c.t = 5000                                # the dialog waited, the queue was built
    q.start_unit(0)
    c.t += 100
    q.update('verify', 1, 1)
    assert q.average_speed == pytest.approx(10 * GB / 100)
    assert q.snapshot().eta == pytest.approx(100)


def test_the_numbers_of_the_real_run_give_about_20_hours():
    c = Clock()
    small = (759.08 - 21.06) / 130
    q = make([7.02 * GB] * 3 + [small * GB] * 130, c)
    for i in range(3):
        run_unit(q, c, i, 700)                # 3 units, 21.06 GB, 35 minutes
    q.start_unit(3)                           # a package is being prepared: the momentary speed is 1.4 MB/s
    q.update('stage', 1_400_000, 3 * GB)
    c.t += 0.1
    snap = q.snapshot()
    assert 19 * 3600 < snap.eta < 22 * 3600
    assert snap.average_speed == pytest.approx(21.06 * GB / 2100, rel=0.01)


def test_a_slow_prepare_after_a_fast_write_changes_the_eta_only_a_little():
    c = Clock()
    q = make([10 * GB] * 10, c)
    run_unit(q, c, 0, 100)                    # 100 MB/s
    before = q.snapshot().eta
    q.start_unit(1)
    c.t += 20                                 # 20 s of preparing, almost no bytes written
    q.update('stage', 200_000_000, 10 * GB)   # momentary speed 10 MB/s
    after = q.snapshot().eta
    assert before == pytest.approx(900)
    assert abs(after - before) / before < 0.25


def test_a_skipped_and_a_failed_unit_do_not_distort_the_average():
    c = Clock()
    q = make([10 * GB] * 6, c)
    run_unit(q, c, 0, 100)
    q.start_unit(1)
    c.t += 30                                 # already installed: skipped after 30 s
    q.finish_unit(counted=False)
    q.start_unit(2)
    c.t += 20                                 # failed early
    q.finish_unit(counted=False)
    snap = q.snapshot()                        # between two units: still an ETA
    assert snap.average_speed == pytest.approx(10 * GB / 100)
    assert snap.eta == pytest.approx(3 * 10 * GB / (10 * GB / 100))
    run_unit(q, c, 3, 100)
    assert q.snapshot().eta == pytest.approx(200)


def test_the_value_does_not_jump_when_a_unit_ends():
    c = Clock()
    q = make([10 * GB] * 4, c)
    run_unit(q, c, 0, 100)
    q.start_unit(1)
    c.t += 100
    q.update('verify', 1, 1)
    inside = q.snapshot().eta
    q.finish_unit()
    assert q.snapshot().eta == pytest.approx(inside)


def test_a_partly_installed_unit_counts_only_the_bytes_it_wrote():
    c = Clock()
    q = make([10 * GB] * 4, c)
    run_unit(q, c, 0, 100)
    q.start_unit(1)                           # its 9 GB base is already installed: only 1 GB is written
    c.t += 10
    q.update('verify', 1, 1)
    q.finish_unit(skipped=9 * GB)
    assert q.average_speed == pytest.approx(11 * GB / 110)


def test_the_window_label_shows_the_queue_eta(qapp, monkeypatch):
    """End to end: sd_progress snapshot -> panel -> session label, with the numbers of the real run."""
    from types import SimpleNamespace
    from src.main_window import MainWindow
    win = MainWindow()
    monkeypatch.setattr(win.mode_switch, 'mode', lambda: 'sd')
    c = Clock()
    small = (759.08 - 21.06) / 130
    q = make([7.02 * GB] * 3 + [small * GB] * 130, c)
    job = SimpleNamespace(file_total=133)
    q.start_unit(0)
    q.update('stage', 1, 10)
    win.sd.on_queue_progress(job, q.snapshot())
    assert win.eta_label.text() == 'ETA: --:--:--'          # not enough data yet: no number
    q.finish_unit()
    for i in range(1, 3):
        run_unit(q, c, i, 1050)
    q.start_unit(3)
    q.update('stage', 1_400_000, 3 * GB)
    c.t += 0.1
    snap = q.snapshot()
    win.sd.on_queue_progress(job, snap)
    file_part, total_part = win.eta_label.text()[len('ETA: '):].split(' / ')
    h, m = (int(x[:-1]) for x in total_part.split())
    assert abs(h * 3600 + m * 60 - snap.eta) < 60            # the label total is the queue ETA (about 20 h)
    assert 19 <= h <= 22
    assert file_part.endswith('s') and int(file_part.split('m')[0]) < 15   # the package: minutes at the average speed
    assert win.speed_label.text() == f'Write: {snap.speed / 2 ** 20:.1f} MB/s   Effective: {snap.average_speed / 2 ** 20:.1f} MB/s'
    win.close()


def test_usb_label_shows_the_window_speed_and_the_eta_from_the_average(qapp):
    from src.main_window import MainWindow
    win = MainWindow()
    mib = 2 ** 20
    # 1000 MiB left at the 10 MB/s average: 100 s; the 30 s window says 1.4 MB/s
    win.server_manager.on_usb_progress_updated('a.nsp', 1000 * mib, 1.4, 2000 * mib, 1, 0, 0, 10.0)
    assert win.speed_label.text() == 'Speed: 1.4 MB/s'
    assert win.eta_label.text() == 'ETA: 1m 40s'
    win.close()


def test_a_slow_first_preparation_gives_a_finite_eta_that_only_falls():
    """With a stock of prepared applications the later units are fast: the average-based ETA is high at
    first (it holds the slow start) and falls with every unit, never negative and never jumping up."""
    c = Clock()
    q = make([10 * GB] * 8, c)
    run_unit(q, c, 0, 120)                    # the first preparation took a while
    etas = [q.snapshot().eta]
    for i in range(1, 8):
        run_unit(q, c, i, 10)
        etas.append(q.snapshot().eta)
    assert etas[0] == pytest.approx(7 * 120) and etas[-1] == 0
    assert all(b <= a for a, b in zip(etas, etas[1:]))


def test_the_bytes_left_for_the_card_drop_only_with_the_write():
    c = Clock()
    q = make([10 * GB] * 3, c)
    assert q.snapshot().card_left == 30 * GB
    q.start_unit(0)
    q.update('stage', 1, 1)
    q.update('check', 1, 1)
    assert q.snapshot().card_left == 30 * GB            # staged on the PC: nothing is on the card yet
    q.update('write', 1, 4)
    assert q.snapshot().card_left == 30 * GB - 10 * GB // 4
    q.update('verify', 1, 2)
    assert q.snapshot().card_left == 20 * GB
    q.finish_unit()
    assert q.snapshot().card_left == 20 * GB


# --- effective speed: bytes done / the time the person waited ---
MB = 10 ** 6


def write_only(c, started=None, size=6000 * MB):
    return QueueProgress([Unit(size, {'f': size}, ('write',))], 'full', c, started=started)


def test_preparation_before_the_first_write_counts():
    c = Clock()
    q = write_only(c, started=c.t)             # the job starts; 60 s of preflight, inspection and preparing of file 1
    c.t += 60
    q.start_unit(0)
    q.update('write', 0, 6000 * MB)
    assert q.snapshot().eta is None and q.average_speed == 0         # nothing written: no number, not infinity
    for k in range(1, 11):                      # 600 s of writing
        c.t += 60
        q.update('write', 600 * MB * k, 6000 * MB)
    q.finish_unit()
    assert q.average_speed == pytest.approx(6000 * MB / 660)          # not 6000 / 600
    assert q.snapshot().speed == pytest.approx(600 * MB / 60)         # the instant write speed stays the writer's


def test_only_the_first_preparation_counts_a_later_wait_of_the_writer_does_not():
    c = Clock()
    q = QueueProgress([Unit(2000 * MB, {'a': 2000 * MB}, ('write',)), Unit(2000 * MB, {'b': 2000 * MB}, ('write',))],
                      'full', c, started=c.t)
    q.start_unit(0)
    for k in range(1, 11):                      # file b is prepared during this write: the clock sees only the write
        c.t += 10
        q.update('write', 200 * MB * k, 2000 * MB)
    q.finish_unit()
    assert q.average_speed == pytest.approx(2000 * MB / 100)
    c.t += 40                                   # the writer waits for file b to be prepared
    assert q.average_speed == pytest.approx(2000 * MB / 100)         # the wait does not pull the value down
    q.start_unit(1)
    for k in range(1, 11):
        c.t += 10
        q.update('write', 200 * MB * k, 2000 * MB)
    q.finish_unit()
    assert q.average_speed == pytest.approx(4000 * MB / 200)         # not 4000 / 240


def test_the_stage_phase_of_a_later_unit_is_a_wait_but_that_of_the_first_counts():
    c = Clock()
    q = make([1000 * MB] * 2, c)
    q.t0 = c.t
    q.start_unit(0)
    c.t += 30
    q.update('stage', 1, 1)                     # the first preparation: 30 s the person waits
    c.t += 70
    q.update('verify', 1, 1)
    q.finish_unit()
    assert q.average_speed == pytest.approx(1000 * MB / 100)
    q.start_unit(1)
    c.t += 30
    q.update('stage', 1, 1)                     # a later preparation: a wait of the writer
    c.t += 70
    q.update('verify', 1, 1)
    q.finish_unit()
    assert q.average_speed == pytest.approx(2000 * MB / 170)


def test_a_pause_is_not_counted_and_the_eta_follows_the_effective_speed():
    c = Clock()
    q = QueueProgress([Unit(4000 * MB, {'a': 4000 * MB}, ('write',)), Unit(4000 * MB, {'b': 4000 * MB}, ('write',))],
                      'full', c, started=c.t)
    c.t += 20
    q.start_unit(0)
    q.pause()
    c.t += 500                                  # the person thinks about a question
    q.resume()
    for k in range(1, 5):
        c.t += 25
        q.update('write', 1000 * MB * k, 4000 * MB)
    q.finish_unit()                             # 4000 MB in 20 + 100 s
    assert q.average_speed == pytest.approx(4000 * MB / 120)
    assert q.snapshot().eta == pytest.approx(4000 * MB / (4000 * MB / 120))      # remaining / effective = 120 s


def test_no_eta_before_enough_was_written():
    c = Clock()
    q = write_only(c, started=c.t)
    c.t += 300                                  # long preparation, nothing written yet
    q.start_unit(0)
    q.update('write', 0, 6000 * MB)
    assert q.snapshot().eta is None
    c.t += 5
    q.update('write', 100 * MB, 6000 * MB)
    assert q.snapshot().eta is not None and q.snapshot().eta > 0


def test_speed_text():
    from src.sd_bars import speed_text
    assert speed_text(10 << 20, 5 << 20) == 'Write: 10.0 MB/s   Effective: 5.0 MB/s'


# --- prediction from the measured writing and preparation speeds ---
def pipeline(names=('b.nsp', 'c.nsp')):
    """Unit a (1000 MB) is half written at 10 s per 100 MB; b and c wait. Returns the clock and the queue."""
    c = Clock()
    units = [Unit(1000 * MB, {n: 1000 * MB}, ('write',)) for n in ('a.nsp', *names)]
    q = QueueProgress(units, 'full', c, started=c.t)
    q.start_unit(0)
    for k in range(1, 6):
        c.t += 10
        q.update('write', 100 * MB * k, 1000 * MB)
    return c, q


def measure_prep(c, q, name, pct, seconds):
    q.set_ahead(0, name, 0)
    c.t += seconds
    q.set_ahead(0, name, pct)


def test_a_faster_preparation_is_hidden_the_eta_is_the_remaining_write_time():
    c, q = pipeline()
    measure_prep(c, q, 'b.nsp', 50, 10)                    # 20 s per GB, the writer needs 100 s per GB
    assert q.prep_seconds_per_byte('plain') == pytest.approx(20 / 1000 / MB)
    assert q.snapshot().eta == pytest.approx(50 + 100 + 100)     # (500 + 1000 + 1000) MB at 100 s per GB


def test_a_slower_preparation_stalls_the_writer_and_the_eta_follows_it():
    c, q = pipeline()
    measure_prep(c, q, 'b.nsp', 10, 30)                    # 300 s per GB: slower than the writer
    # b is ready after 270 s (90 % left), c 300 s later; the writer waits for each
    assert q.snapshot().eta == pytest.approx(270 + 100 + (570 - 370) + 100)


def test_compressed_and_plain_files_are_measured_apart():
    c, q = pipeline(('b.nsz', 'c.nsp'))
    measure_prep(c, q, 'b.nsz', 10, 30)                    # 300 s per GB
    measure_prep(c, q, 'c.nsp', 50, 10)                    # 20 s per GB
    q.set_ahead(0, 'b.nsz', 10)                            # the preparer is on b again, 10 % done
    assert q.prep_seconds_per_byte('compressed') == pytest.approx(300 / 1000 / MB)
    assert q.prep_seconds_per_byte('plain') == pytest.approx(20 / 1000 / MB)
    # b ready at 270 s, c at 290 s; the writer: a ends 50, b 270..370, c 370..470
    assert q.snapshot().eta == pytest.approx(470)


def test_ready_files_cost_only_their_write_time_and_an_idle_writer_waits_for_the_first_preparation():
    c, q = pipeline()
    measure_prep(c, q, 'b.nsp', 50, 10)
    q.set_ahead(2, '', 0)                                  # both are prepared
    assert q.snapshot().eta == pytest.approx(250)
    q.finish_unit()                                        # nothing is being written: b is prepared, c is not
    q.set_ahead(1, 'c.nsp', 0)
    assert q.snapshot().eta == pytest.approx(200)          # b writes at once (100 s); c is ready after 20 s: hidden


def test_a_unit_of_several_files_is_measured_and_counted_as_one_prepared_unit():
    c = Clock()
    units = [Unit(1000 * MB, {'a.nsp': 1000 * MB}, ('write',)),
             Unit(1000 * MB, {'b1.nsp': 600 * MB, 'b2.nsp': 400 * MB}, ('write',)),
             Unit(1000 * MB, {'c.nsp': 1000 * MB}, ('write',))]
    q = QueueProgress(units, 'full', c, started=c.t)
    q.start_unit(0)
    for k in range(1, 6):
        c.t += 10
        q.update('write', 100 * MB * k, 1000 * MB)
    measure_prep(c, q, 'b1.nsp', 10, 30)                   # 10 % of the whole unit b (100 MB) in 30 s
    assert q.prep_seconds_per_byte('plain') == pytest.approx(300 / 1000 / MB)
    q.set_ahead(1, 'c.nsp', 0)                             # b is prepared (both files), c starts
    # a ends at 50 s, b 50..150, c is ready at 300 s and ends at 400 s
    assert q.snapshot().eta == pytest.approx(400)


def test_four_phase_units_the_full_verify_is_needed_and_the_current_unit_is_counted_per_phase():
    c = Clock()
    units = [Unit(1000 * MB, {'a.nsp': 1000 * MB}), Unit(1000 * MB, {'b.nsp': 1000 * MB})]   # all four phases
    q = QueueProgress(units, 'full', c, started=c.t)
    q.start_unit(0)
    q.set_ahead(1, '', 0)                                  # b is prepared
    q.update('stage', 1000 * MB, 1000 * MB)                # prestaged: the stage is done at once
    for k in range(1, 6):
        c.t += 10
        q.update('write', 100 * MB * k, 1000 * MB)
    assert q._predict() is None                            # the full verify is not measured yet: no number
    for k in range(6, 11):
        c.t += 10
        q.update('write', 100 * MB * k, 1000 * MB)
    for k in range(1, 3):
        c.t += 10
        q.update('verify', 200 * MB * k, 1000 * MB)        # 50 s per GB
    # a: 600 MB of verify left (30 s); b: write 100 s + verify 50 s
    assert q.snapshot().eta == pytest.approx(30 + 150)


def test_no_measurement_no_prediction():
    c = Clock()
    q = QueueProgress([Unit(1000 * MB, {'a.nsp': 1000 * MB}, ('write',)),
                       Unit(1000 * MB, {'b.nsp': 1000 * MB}, ('write',))], 'full', c, started=c.t)
    assert q.snapshot().eta is None                        # nothing happened yet
    q.start_unit(0)
    for k in range(1, 4):
        c.t += 5
        q.update('write', 100 * MB * k, 1000 * MB)
    assert q.snapshot().eta is None                        # written, but b's preparation speed is unknown and 15 s are too few


def test_no_eta_while_paused_and_the_pause_is_not_install_time():
    c = Clock()
    q = QueueProgress([Unit(2000 * MB, {'a': 2000 * MB}, ('write',)), Unit(2000 * MB, {'b': 2000 * MB}, ('write',))],
                      'full', c, started=c.t)
    q.start_unit(0)
    for k in range(1, 11):
        c.t += 10
        q.update('write', 200 * MB * k, 2000 * MB)
    q.finish_unit()
    before = q.snapshot().eta
    assert before is not None
    q.pause()
    c.t += 3600
    assert q.snapshot().eta is None                      # held: no number
    q.resume()
    assert q.snapshot().eta == pytest.approx(before) and q.average_speed == pytest.approx(2000 * MB / 100)


def test_units_that_run_out_of_queue_order_are_counted_once():
    c = Clock()
    q = make([10 * GB, 20 * GB, 30 * GB], c)
    q.start_unit(0)                                     # shown while it is prepared
    run_unit(q, c, 2, 300)                              # another one was ready first
    assert q.snapshot().card_left == 30 * GB
    assert q.snapshot().eta == pytest.approx(300)       # 30 GB left at 100 MB/s
    run_unit(q, c, 0, 100)
    assert q.snapshot().card_left == 20 * GB


def test_files_for_the_card_fill_the_wait_for_a_preparation():
    c, q = pipeline(('b.nsp', 'Pack.kefir-sd.tar'))
    measure_prep(c, q, 'b.nsp', 10, 30)                 # b is ready in 270 s; the pack takes 100 s of the wait
    assert q.snapshot().eta == pytest.approx(270 + 100)
