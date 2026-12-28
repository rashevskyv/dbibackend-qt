from src.sd_bars import install_view, prepare_view


def test_prepare_view():
    assert prepare_view({'count': 0, 'bytes': 0, 'name': '', 'percent': 0}) == ('Prepare: idle', 0)
    label, pct = prepare_view({'count': 2, 'bytes': 1 << 30, 'name': 'a.nsp', 'percent': 40})
    assert label.startswith('Prepare: a.nsp  40%') and '2 ready' in label and pct == 40
    assert prepare_view({'count': 3, 'bytes': 1 << 20, 'name': '', 'percent': 0})[1] == 100   # all ready, none in work


def test_install_view():
    assert install_view('', 0, 0, 0) == ('Install: idle', 0)
    assert install_view('g.nsp', 50, 100, 10 << 20) == ('Install: g.nsp  50%  10.0 MB/s', 50)
    assert install_view('g.nsp', 5, 0, 0) == ('Install: g.nsp  0%', 0)
    assert install_view('g.nsp', 200, 100, 0)[1] == 100


def test_pause_button_states():
    from src.sd_bars import pause_button
    assert pause_button(False, False, False) == ('Pause', True, 'Finish the file that is written now, then wait before the next one')
    text, enabled, tip = pause_button(True, False, False, 'g1.nsp')
    assert (text, enabled) == ('Pausing…', True) and 'g1.nsp' in tip      # the long name never widens the toolbar
    assert pause_button(True, True, False)[:2] == ('Paused', True)
    assert pause_button(False, False, True)[1] is False                  # stopping: no pause
