"""Rolling inspection (`inspect --stream`) and the queue that is written while it runs; fake engine only."""
import threading
from pathlib import Path

import pytest

from sd_testkit import calls, make_card, wait_until
from test_sd_controller import env, events, pkg  # noqa: F401  (the controller fixture and helpers)

from src import sd_controller as sc
from src.sd_progress import QueueProgress, Unit
from src.sd_roll import Roller


HEX = {'Application': '0x80', 'Patch': '0x81', 'AddOnContent': '0x82'}   # as the engine writes it


def row(name, tid, app=None, type='Application', version=0, size=100):
    t = {'title_id': tid, 'application_id': app or tid, 'type': HEX.get(type, type), 'version': version, 'size': size}
    return Path(name), {'file': name, 'ok': True, 'error': '', 'titles': [t]}


def feed(roller, *rows):
    out = []
    for path, r in rows:
        out += roller.feed(path, r)
    return out + roller.finish()


def kinds(events_):
    return [(e[0], [f.name for f in e[1].files] if e[0] == 'unit' else e[1]) for e in events_]


# ---------------------------------------------------------------- the pure rules

def test_a_unit_closes_when_a_file_of_another_application_follows_and_later_files_make_new_units():
    r = Roller({}, 4096)
    first = r.feed(*row('a.nsp', 'a0'))
    assert first == []                                           # still open: an update may follow
    assert kinds(r.feed(*row('b.nsp', 'b0'))) == [('unit', ['a.nsp'])]
    assert r.feed(*row('a-up.nsp', 'a800', 'a0', 'Patch', 1)) != []   # `a` was closed: its update is its own unit
    out = r.finish()
    assert kinds(out) == [('unit', ['a-up.nsp'])] or kinds(out) == []


def test_an_update_of_the_open_application_joins_it():
    out = feed(Roller({}, 4096), row('a.nsp', 'a0'), row('a-up.nsp', 'a800', 'a0', 'Patch', 1), row('b.nsp', 'b0'))
    assert kinds(out) == [('unit', ['a.nsp', 'a-up.nsp']), ('unit', ['b.nsp'])]


def test_files_on_the_card_are_skipped_at_once_and_a_lower_scheduled_version_too():
    r = Roller({'c0': 0}, 4096)
    assert r.feed(*row('c.nsp', 'c0')) == [('skip', 'c.nsp', '')]
    out = feed(r, row('d.nsp', 'd0'), row('u2.nsp', 'd800', 'd0', 'Patch', 2), row('u1.nsp', 'd800', 'd0', 'Patch', 1))
    assert ('skip', 'u1.nsp', 'u2.nsp') in out and 'u1.nsp' not in [f.name for e in out if e[0] == 'unit' for f in e[1].files]


def test_an_update_without_its_base_waits_until_the_end():
    r = Roller({}, 4096)
    assert r.feed(*row('up.nsp', 'a800', 'a0', 'Patch', 1)) == []     # base unknown: waits, no unit
    assert kinds(r.feed(*row('b.nsp', 'b0'))) == []
    assert kinds(r.feed(*row('a.nsp', 'a0'))) == [('unit', ['b.nsp'])]
    assert kinds(r.finish()) == [('unit', ['a.nsp', 'up.nsp'])]      # grouped with its base at the end


def test_an_update_whose_base_is_on_the_card_does_not_wait():
    r = Roller({'a0': 0}, 4096)
    assert r.feed(*row('up.nsp', 'a800', 'a0', 'Patch', 1)) == []     # open group, not waiting
    assert kinds(r.finish()) == [('unit', ['up.nsp'])]


def test_failed_rows_and_missing_rows_are_reported():
    r = Roller({}, 4096)
    assert r.feed(Path('x.nsp'), {'ok': False, 'error': 'No title key'}) == [('fail', 'x.nsp', 'No title key')]
    assert r.feed(Path('y.nsp'), None)[0][:2] == ('fail', 'y.nsp')


def test_the_total_may_grow_but_the_percentage_never_falls():
    qp = QueueProgress([], 'quick')
    qp.pending = {'a.nsz': 100, 'b.nsz': 100}
    qp.add_unit(Unit(100, {'a.nsz': 100}))
    qp.start_unit(0)
    qp.update('stage', 100, 100)
    qp.update('write', 100, 100)
    before = qp.snapshot()
    qp.finish_unit()
    mid = qp.snapshot()
    qp.add_unit(Unit(900, {'b.nsz': 900}))                       # the real size is 9 times the file size
    after = qp.snapshot()
    assert after.overall_done == mid.overall_done >= before.overall_done
    assert after.overall_done / after.overall_total >= mid.overall_done / mid.overall_total - 1e-9


# ---------------------------------------------------------------- the controller

@pytest.fixture
def roll(env, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_STREAM', 'ok')
    monkeypatch.setenv('FAKE_NXSD_EVENTS', str(env.root / 'events.jsonl'))
    env.units = lambda n, folder='q': [pkg(env.root / folder, f'u{i}', f'0100000{i:x}00000000', meta={'size': 100})
                                       for i in range(n)]
    return env


def test_the_first_write_starts_before_the_last_file_is_inspected(roll, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_INSPECT_DELAY', '0.3')
    job = roll.ctl.install(roll.card, roll.units(4))
    assert roll.idle(60) and job.state == sc.DONE and len(job.installed) == 4 and roll.questions == []
    evs = events(roll)
    first_write = next(e['t'] for e in evs if e['ev'] == 'apply-start')
    last_read = [e['t'] for e in evs if e['ev'] == 'inspected'][-1]
    assert first_write < last_read
    assert [c[0] for c in calls(roll.log)].count('inspect') == 1 and job.units_final and job.units == 4
    assert job.to_dict()['groups'] == 4 and job.to_dict()['inspected'] == {'done': 4, 'total': 4}


def test_the_unit_count_and_the_inspection_progress_while_it_runs(roll, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_INSPECT_DELAY', '0.4')
    texts = []
    roll.ctl.queue_progress.connect(lambda job, snap: texts.append((job.inspected['done'], job.to_dict()['groups'])))
    job = roll.ctl.install(roll.card, roll.units(3))
    assert roll.idle(60) and job.state == sc.DONE
    assert any(done < 3 and groups is None for done, groups in texts)       # "35", not "35 of 133", until it is known
    assert texts[-1][1] == 3


def test_stop_ends_the_inspect_process_too(roll, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_INSPECT_DELAY', '0.3')
    job = roll.ctl.install(roll.card, roll.units(8))
    assert wait_until(lambda: job.unit == 1, 30)
    assert roll.ctl.request_stop()
    assert roll.idle(30) and job.result['stopped'] is True
    assert job.failed == {} and 'failed' not in [s for _, s in roll.events]    # the files not read yet stay queued
    seen = len([e for e in events(roll) if e['ev'] == 'inspected'])
    wait_until(lambda: False, 1.0)
    assert len([e for e in events(roll) if e['ev'] == 'inspected']) == seen < 8       # the process is gone


def test_abort_while_waiting_for_ready_kills_the_inspect_process(roll, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_READY_DELAY', '5')
    job = roll.ctl.install(roll.card, roll.units(2))
    assert wait_until(lambda: job.queue and roll.ctl._worker and roll.ctl._worker.isRunning())
    wait_until(lambda: False, 0.5)
    assert roll.ctl.abort() and roll.idle(10)
    assert 'apply' not in [c[0] for c in calls(roll.log)] and 'inspect-ready' not in [e['ev'] for e in events(roll)]


def test_a_failed_apply_ends_the_inspect_process(roll, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_INSPECT_DELAY', '0.3')
    files = roll.units(8)
    files[0] = pkg(roll.root / 'q', 'bad', '0100000b00000000', meta={'fail_apply': True, 'size': 100})
    job = roll.ctl.install(roll.card, files)
    assert roll.idle(60) and job.state == sc.FAILED
    seen = len([e for e in events(roll) if e['ev'] == 'inspected'])
    wait_until(lambda: False, 1.0)
    assert len([e for e in events(roll) if e['ev'] == 'inspected']) == seen < 8


def test_files_on_the_card_are_skipped_without_a_unit(roll):
    files = roll.units(2)
    first = roll.ctl.install(roll.card, files)
    assert roll.idle(30) and first.state == sc.DONE
    again = roll.ctl.install(roll.card, files)
    assert roll.idle(30) and again.state == sc.DONE
    assert again.already == [f.name for f in files] and again.units == 0 and again.installed == []
    assert [c[0] for c in calls(roll.log)].count('stage') == 2             # nothing was staged the second time


def test_a_late_file_of_a_written_application_is_its_own_unit(roll):
    a, b = '0100aaaa00000000', '0100bbbb00000000'
    files = [pkg(roll.root / 'q', 'a-base', a, a), pkg(roll.root / 'q', 'b-base', b, b),
             pkg(roll.root / 'q', 'a-update', '0100aaaa00000800', a, meta={'type': 'Patch', 'version': 65536})]
    job = roll.ctl.install(roll.card, files)
    assert roll.idle(30) and job.state == sc.DONE and job.units == 3 and len(job.installed) == 3


def test_an_update_before_its_base_is_written_after_it(roll):
    a = '0100aaaa00000000'
    files = [pkg(roll.root / 'q', 'a-update', '0100aaaa00000800', a, meta={'type': 'Patch', 'version': 65536}),
             pkg(roll.root / 'q', 'b-base', '0100bbbb00000000'), pkg(roll.root / 'q', 'a-base', a, a)]
    job = roll.ctl.install(roll.card, files)
    assert roll.idle(30) and job.state == sc.DONE and job.installed == ['b-base.nsp', 'a-base.nsp', 'a-update.nsp']


def test_a_bad_file_does_not_stop_the_stream(roll):
    games = roll.root / 'q'
    games.mkdir()
    bad = games / 'bad.nsp'
    bad.write_text('{"error": "No title key"}')
    job = roll.ctl.install(roll.card, [bad, *roll.units(2)])
    assert roll.idle(30) and job.state == sc.DONE and job.failed == {'bad.nsp': 'No title key'} and len(job.installed) == 2


def test_the_space_is_checked_before_each_unit_with_the_real_size(roll, monkeypatch):
    monkeypatch.setattr(sc.sd_roll, 'cluster_size', lambda card: 4096)
    files = [pkg(roll.root / 'q', f'u{i}', f'0100000{i:x}00000000', meta={'size': 10000}) for i in range(3)]

    def usage(p):
        free = sc.eng.RESERVE + 20000 - 12288 * [c[0] for c in calls(roll.log)].count('apply')
        return type('U', (), {'free': free if str(p).startswith(roll.card) else 1 << 40, 'total': 1 << 41, 'used': 0})()
    monkeypatch.setattr(sc.shutil, 'disk_usage', usage)
    job = roll.ctl.install(roll.card, files)
    assert roll.idle(30)
    assert job.installed == ['u0.nsp'] and set(job.failed) == {'u1.nsp', 'u2.nsp'}      # the queue goes on, the rest fail
    assert all('Not enough space on the card' in why for why in job.failed.values())
    assert [c[0] for c in calls(roll.log)].count('apply') == 1


def test_a_stream_engine_that_dies_after_ready_fails_the_files_it_did_not_report(roll, monkeypatch):
    from src import sd_roll
    real = sd_roll.Inspector._line
    seen = []

    def line(self, text):
        real(self, text)
        if text.startswith('inspected') and len(seen) < 1:
            seen.append(1)
            self.run.kill()                                              # the engine dies after the first file
    monkeypatch.setattr(sd_roll.Inspector, '_line', line)
    job = roll.ctl.install(roll.card, roll.units(3))
    assert roll.idle(30) and job.installed == ['u0.nsp'] and len(job.failed) == 2


# ---------------------------------------------------------------- the questions of a click, of MCP and of danger

def test_a_click_on_install_asks_nothing_and_the_facts_go_to_the_log(roll):
    logs = []
    roll.ctl.log.connect(lambda level, text: logs.append(text))
    job = roll.ctl.install(roll.card, roll.units(2))
    assert roll.idle(30) and roll.questions == []
    assert job.state == sc.DONE, job.message + ' ' + str(job.log[-6:])
    assert any(t.startswith('Install to ') and '2 package file(s)' in t and 'free on the card' in t for t in logs)


def test_removing_titles_asks_a_short_question(roll):
    roll.answer = False
    job = roll.ctl.install(roll.card, roll.units(1), ['01009b500007c000'])
    assert roll.idle(30) and job.state == sc.DECLINED and len(roll.questions) == 1
    assert 'removed' in roll.questions[0][1] and len(roll.questions[0][1].splitlines()) <= 2


def test_replacing_files_of_the_card_asks(roll, tmp_path):
    from src.release_bundle import BundlePath
    src = tmp_path / 'nro.bin'
    src.write_bytes(b'data')
    (Path(roll.card) / 'switch' / 'a.nro').write_bytes(b'old')
    bundle = BundlePath(tmp_path / 'Pack.kefir-sd.tar', members=[('switch/a.nro', str(src), 4)])
    roll.answer = False
    job = roll.ctl.install(roll.card, [bundle])
    assert roll.idle(30) and job.state == sc.DECLINED and 'replaced' in roll.questions[0][1]
    roll.answer = True
    job = roll.ctl.install(roll.card, [bundle])
    assert roll.idle(30) and job.state == sc.DONE, job.message
    assert (Path(roll.card) / 'switch' / 'a.nro').read_bytes() == b'data'


def test_new_files_for_the_card_need_no_question(roll, tmp_path):
    from src.release_bundle import BundlePath
    src = tmp_path / 'nro.bin'
    src.write_bytes(b'data')
    bundle = BundlePath(tmp_path / 'Pack.kefir-sd.tar', members=[('switch/new.nro', str(src), 4)])
    job = roll.ctl.install(roll.card, [bundle])
    assert roll.idle(30) and roll.questions == [] and job.state == sc.DONE, job.message


def test_stop_ends_a_folder_copy_at_once_and_the_folder_is_not_counted_as_written(roll, tmp_path, monkeypatch):
    from src import sd_bundle
    from src.release_bundle import BundlePath
    monkeypatch.setattr(sd_bundle, 'CHUNK', 1)
    src = tmp_path / 'nro.bin'
    src.write_bytes(b'data')
    states = []
    roll.ctl.file_state.connect(lambda n, s: states.append((n, s)))
    copying, go = threading.Event(), threading.Event()
    real = sd_bundle.write

    def write(s, root, progress, tmp=None, stop=lambda: False):
        def held(done, total, rel):
            progress(done, total, rel)
            if rel == 'switch/b.nro' and done == 5:
                copying.set()
                go.wait(10)
        real(s, root, held, tmp, stop)
    monkeypatch.setattr(sd_bundle, 'write', write)
    bundle = BundlePath(tmp_path / 'Pack.kefir-sd.tar', members=[(f'switch/{n}.nro', str(src), 4) for n in 'abc'])
    job = roll.ctl.install(roll.card, [bundle])
    assert wait_until(copying.is_set)
    assert roll.ctl.request_stop()
    go.set()
    assert roll.idle(30) and job.state == sc.DONE and job.result['stopped'], job.message
    assert job.installed == [] and not job.failed and states[-1] == (bundle.name, 'stopped')
    names = [p.name for p in (Path(roll.card) / 'switch').iterdir()]
    assert 'a.nro' in names and not {'b.nro', 'b.nro.tmp', 'c.nro'} & set(names)


def test_the_sum_of_sizes_larger_than_the_free_space_asks(roll, monkeypatch):
    monkeypatch.setattr(sc.shutil, 'disk_usage', lambda p: type('U', (), {
        'free': sc.eng.RESERVE + 10 if str(p).startswith(roll.card) else 1 << 40, 'total': 1 << 41, 'used': 0})())
    roll.answer = False
    job = roll.ctl.install(roll.card, roll.units(1))
    assert roll.idle(30) and job.state == sc.DECLINED and 'larger than the free space' in roll.questions[0][1]


def test_mcp_keeps_a_short_question_and_the_setting_skips_it(roll):
    job = roll.ctl.install(roll.card, roll.units(2), via='mcp')
    assert roll.idle(30) and len(roll.questions) == 1
    text = roll.questions[0][1]
    assert roll.card in text and 'Files: 2' in text and 'free on the card' in text and len(text.splitlines()) <= 4
    roll.settings['mcp_allow_card_write'] = True
    job = roll.ctl.install(str(make_card(roll.root / 'other')), roll.units(2, 'q2'), via='mcp')
    assert roll.idle(30) and len(roll.questions) == 1 and job.state == sc.DONE


def test_an_unfinished_write_still_refuses_the_start(roll, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_FAIL', 'apply')
    job = roll.ctl.install(roll.card, roll.units(1))
    assert roll.idle(30) and job.state == sc.FAILED
    with pytest.raises(sc.SdError, match='Restore'):
        roll.ctl.install(roll.card, roll.units(1))


def test_the_old_engine_without_stream_checks_all_files_first(env, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_STREAM', 'old')
    job = env.ctl.install(env.card, [pkg(env.root / 'q', f'u{i}', f'0100000{i:x}00000000') for i in range(2)])
    assert env.idle(30) and job.state == sc.DONE and env.questions == []
    assert any('Rolling inspection is not available' in line for line in job.log)
    assert [c[0] for c in calls(env.log)][:2] == ['inspect', 'stage']


def test_a_lower_update_left_out_for_a_higher_one_that_fails_is_named(roll):
    a, up = '0100aaaa00000000', '0100aaaa00000800'
    files = [pkg(roll.root / 'q', 'a-base', a, a),
             pkg(roll.root / 'q', 'a-up2', up, a, meta={'type': 'Patch', 'version': 131072}, fail_stage=True),
             pkg(roll.root / 'q', 'a-up1', up, a, meta={'type': 'Patch', 'version': 65536})]
    job = roll.ctl.install(roll.card, files)
    assert roll.idle(30)
    assert 'a-up2.nsp' in job.failed and 'a-up1.nsp' not in job.already
    assert 'a-up2.nsp' in job.failed['a-up1.nsp']


# ---------------------------------------------------------------- preflight: the keys and the card first

def verbs(env):
    return [c[0] for c in calls(env.log)]


def test_preflight_comes_first_and_then_the_queue_rolls(roll, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_PREFLIGHT', 'ok')
    phases, logs = [], []
    roll.ctl.job_changed.connect(lambda job: phases.append(job.phase))
    roll.ctl.log.connect(lambda level, text: logs.append(text))
    job = roll.ctl.install(roll.card, roll.units(2))
    assert roll.idle(30) and job.state == sc.DONE and len(job.installed) == 2
    assert verbs(roll)[:3] == ['preflight', 'inspect', 'stage']
    names = [e['ev'] for e in events(roll)]
    assert names.index('preflight') < names.index('inspect-ready')
    assert 'preflight' in phases and 'Checking keys and card…' in logs


def test_a_failed_preflight_stops_the_whole_queue_with_one_message(roll, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_PREFLIGHT', 'fail')
    logs = []
    roll.ctl.log.connect(lambda level, text: logs.append(text))
    job = roll.ctl.install(roll.card, roll.units(5))
    assert roll.idle(30) and job.state == sc.FAILED
    assert job.message == 'Keys check failed: prod.keys do not match this card (the NAND does not decrypt)'
    assert verbs(roll) == ['preflight']                                 # nothing was inspected, prepared or written
    assert job.failed == {} and not [s for _, s in roll.events if s == 'failed']      # no "Staging failed" per game
    assert logs.count(job.message) == 1 and job.state == sc.FAILED


def test_an_engine_without_preflight_goes_on(roll):
    job = roll.ctl.install(roll.card, roll.units(2))                    # FAKE_NXSD_PREFLIGHT unset: an old engine
    assert roll.idle(30) and job.state == sc.DONE
    assert any('no preflight check' in line for line in job.log) and 'preflight' not in verbs(roll)


def test_reading_the_card_shows_a_failed_check_before_install(roll, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_PREFLIGHT', 'fail')
    job = roll.ctl.read_card(roll.card)
    assert roll.idle(30) and job.state == sc.DONE                       # the read itself works
    assert any(h.startswith('Keys check failed: prod.keys') for h in roll.hints)
    monkeypatch.setenv('FAKE_NXSD_PREFLIGHT', 'ok')
    roll.hints.clear()
    roll.ctl.read_card(roll.card)
    assert roll.idle(30) and not roll.hints
    assert verbs(roll) == ['probe', 'preflight', 'probe', 'preflight']


def test_a_crashed_preflight_fails_the_queue(roll, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_PREFLIGHT', 'crash')
    job = roll.ctl.install(roll.card, roll.units(2))
    assert roll.idle(30) and job.state == sc.FAILED and job.message.startswith('Keys check failed: ')
    assert 'not ready' in job.message and verbs(roll) == ['preflight']


def test_stop_during_preflight_ends_the_queue_before_anything(roll, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_PREFLIGHT', 'ok')
    monkeypatch.setenv('FAKE_NXSD_PREFLIGHT_DELAY', '5')
    job = roll.ctl.install(roll.card, roll.units(2))
    assert wait_until(lambda: 'preflight' in [e['ev'] for e in events(roll)], 15)
    assert roll.ctl.request_stop()
    assert roll.idle(10) and job.state == sc.DECLINED
    assert verbs(roll) == ['preflight']
