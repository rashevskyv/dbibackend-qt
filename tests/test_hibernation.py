"""Hibernation safeguard: a countdown only when nobody is at the PC, else just a button.
execute_hibernation is always replaced here: a test must never hibernate the real PC."""
import sys
from pathlib import Path
from PyQt6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import main_window as mw  # noqa: E402
from src.hibernation import countdown_step, COUNTDOWN_SECONDS, USER_AWAY_SECONDS  # noqa: E402

APP = QApplication.instance() or QApplication(sys.argv)


def test_countdown_step():
    assert countdown_step(None, None) == (None, False)            # unknown: treat as someone there
    assert countdown_step(5, None) == (None, False)               # someone at the PC
    assert countdown_step(USER_AWAY_SECONDS, None) == (COUNTDOWN_SECONDS, False)
    assert countdown_step(999, 2) == (1, False)
    assert countdown_step(999, 1) == (0, True)
    assert countdown_step(3, 50) == (None, False)                 # they came back: countdown gone


def test_checkbox_is_off_at_start():
    win = mw.MainWindow()
    assert not win.hibernate_checkbox.isChecked()


def _ticked_window(monkeypatch):
    """A window with the box ticked, a fake clock and a fake mouse; run(n) = n seconds."""
    commands = []
    monkeypatch.setattr('os.system', commands.append)  # never the real shutdown
    clock, idle = [1000.0], [999.0]
    monkeypatch.setattr(mw.time, 'time', lambda: clock[0])
    monkeypatch.setattr(mw, 'user_idle_seconds', lambda: idle[0])
    win = mw.MainWindow()
    win.hibernate_checkbox.setChecked(True)

    def run(seconds):
        for _ in range(seconds):
            clock[0] += 1
            idle[0] += 1
            win._check_inactivity()

    return win, run, clock, idle, commands


def test_self_wake_after_a_console_session(monkeypatch):
    win, run, clock, idle, commands = _ticked_window(monkeypatch)
    session = win.server_manager.session          # the console finished and went quiet
    session.session_active = session.has_communicated = True
    session.manual_stop = False
    session.last_activity_time = clock[0]

    run(600)
    assert len(commands) == 1
    clock[0] += 3600                              # wakes by itself
    run(400)
    assert len(commands) >= 2
    assert win.hibernate_checkbox.isChecked()


def test_failed_hibernation_then_the_person_returns(monkeypatch):
    win, run, _clock, idle, _commands = _ticked_window(monkeypatch)
    win.execute_hibernation()                     # a driver blocks it: no sleep at all
    run(30)
    assert win.hibernate_checkbox.isChecked()
    idle[0] = 0.0
    run(1)
    assert not win.hibernate_checkbox.isChecked()


def test_checkbox_clears_only_when_a_person_is_back(monkeypatch):
    win, run, clock, idle, commands = _ticked_window(monkeypatch)

    win.execute_hibernation()
    clock[0] += 3600                              # an hour asleep, then it wakes by itself
    idle[0] = 0.0                                 # and Windows counts the wake as input
    run(10)
    assert win.hibernate_checkbox.isChecked()

    run(400)                                      # nobody comes: it goes to sleep again
    assert len(commands) == 2
    assert win.hibernate_checkbox.isChecked()

    clock[0] += 3600                              # a person wakes it and moves the mouse
    idle[0] += 3600
    run(30)
    idle[0] = 0.0
    run(1)
    assert not win.hibernate_checkbox.isChecked()
    assert win._hibernate_box is None
    run(600)
    assert len(commands) == 2                     # and it leaves the PC alone


def test_box_follows_the_person(monkeypatch):
    win = mw.MainWindow()
    slept = []
    monkeypatch.setattr(win, 'execute_hibernation', lambda: slept.append(1))
    idle = [5.0]
    monkeypatch.setattr(mw, 'user_idle_seconds', lambda: idle[0])

    win.offer_hibernation()                       # someone at the PC: button only
    assert 'will not hibernate by itself' in win._hibernate_box.text()
    for _ in range(COUNTDOWN_SECONDS + 5):
        win._hibernation_tick()
    assert not slept

    idle[0] = 999.0                               # they left: countdown starts
    win._hibernation_tick()
    assert 'hibernate in 3:00' in win._hibernate_box.text()
    idle[0] = 1.0                                 # back again: countdown stops
    win._hibernation_tick()
    assert 'will not hibernate by itself' in win._hibernate_box.text()

    idle[0] = 999.0
    for _ in range(COUNTDOWN_SECONDS + 1):
        if win._hibernate_box is None:
            break
        win._hibernation_tick()
    assert slept == [1]


def test_hibernate_now_button(monkeypatch):
    win = mw.MainWindow()
    slept = []
    monkeypatch.setattr(win, 'execute_hibernation', lambda: slept.append(1))
    monkeypatch.setattr(mw, 'user_idle_seconds', lambda: 0.0)
    win.offer_hibernation()
    win._hibernate_now_btn.click()
    assert slept == [1] and win._hibernate_box is None


def test_a_running_card_job_is_activity_and_blocks_hibernation(monkeypatch):
    from src.sd_controller import SdController
    win, run, clock, idle, commands = _ticked_window(monkeypatch)
    session = win.server_manager.session
    session.session_active = session.has_communicated = True
    session.manual_stop = False
    session.last_activity_time = clock[0]
    busy = [True]
    monkeypatch.setattr(SdController, 'busy', property(lambda self: busy[0]))
    run(900)                                      # far past 5 minutes + the countdown
    assert commands == [] and win._hibernate_box is None
    win.execute_hibernation()                     # even a direct call refuses
    assert commands == []
    busy[0] = False
    run(600)                                      # the normal 5 minutes start after the job
    assert len(commands) == 1
