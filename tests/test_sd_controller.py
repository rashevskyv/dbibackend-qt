"""SdController job state machine against the fake engine (no real card, no real engine)."""
import json
import tempfile
import time
from pathlib import Path

import pytest

from sd_testkit import FAKE, calls, make_card, make_nsps, wait_until

from src import sd_controller as sc
from src.sd_controller import SdController, SdError


class Env:
    def __init__(self, root: Path, monkeypatch, settings=None):
        self.root = root
        self.card = str(make_card(root / 'card'))
        self.files = make_nsps(root / 'games')
        self.log = root / 'calls.jsonl'
        monkeypatch.setenv('FAKE_NXSD_LOG', str(self.log))
        self.settings = {'sd_engine_path': str(FAKE), **(settings or {})}
        monkeypatch.setattr(sc.eng, 'data_dir', lambda: root / 'nxsd')
        self.ctl = SdController(lambda k, d=None: self.settings.get(k, d))
        self.questions = []
        self.answer = True
        self.ctl.confirm = lambda title, text, cb: (self.questions.append((title, text)), cb(self.answer))
        self.events = []
        self.ctl.file_state.connect(lambda n, s: self.events.append((n, s)))
        self.hints = []
        self.ctl.hint.connect(self.hints.append)
        self.busy = []
        self.ctl.busy_changed.connect(self.busy.append)

    def idle(self, timeout=15.0):
        return wait_until(lambda: not self.ctl.busy, timeout)

    def verbs(self):
        return [c[0] for c in calls(self.log)]


@pytest.fixture
def env(qapp, monkeypatch):
    with tempfile.TemporaryDirectory() as t:
        e = Env(Path(t), monkeypatch)
        yield e
        e.ctl.abort()


def test_read_card_lists_applications(env):
    shown = []
    env.ctl.card_read.connect(lambda card, probe: shown.append((card, probe)))
    job = env.ctl.read_card(env.card)
    assert job.state == sc.RUNNING and env.ctl.busy
    assert env.idle()
    assert job.state == sc.DONE and len(job.result['applications']) == 16
    assert shown[0][0] == env.card and len(shown[0][1].apps) == 16
    assert env.questions == [] and env.verbs() == ['probe']        # reading never asks and never writes
    assert env.busy == [True, False]


def test_install_stage_then_apply_with_per_file_states(env):
    progress = []
    env.ctl.file_progress.connect(lambda n, p: progress.append((n, p)))
    job = env.ctl.install(env.card, env.files, ['01009b500007c000'])
    assert job.state == sc.RUNNING and job.phase == 'inspecting'     # nothing is written before the answer
    assert env.idle()
    assert job.state == sc.DONE and job.progress == 100 and job.result == {'apply_started': True}
    # inspect, the removal, then one run per application; probe = the re-read after the write
    assert env.verbs() == ['inspect'] + ['stage', 'apply'] * 3 + ['probe']
    stage, apply = calls(env.log)[1:3]
    assert stage[stage.index('--remove') + 1] == '01009b500007c000'
    assert Path(stage[stage.index('--work') + 1]).name == 'work' and '--confirm-write' in apply
    assert apply[apply.index('--verify') + 1] == 'quick'
    names = [f.name for f in env.files]
    assert all((n, 'process') in env.events for n in names)
    assert sorted(n for n, s in env.events if s == 'done') == sorted(names)
    assert {n for n, _ in progress} == set(names) and max(p for _, p in progress) == 100
    assert env.hints and 'Safely Remove' in env.hints[0]
    assert env.ctl.last_probe[env.card].apps               # the card was read again
    assert len(env.questions) == 1                          # only the removal is asked: the click covers the rest
    assert '01009b500007c000' in env.questions[0][1] and 'removed' in env.questions[0][1]


def test_declined_runs_nothing(env):
    env.answer = False
    job = env.ctl.install(env.card, env.files, ['01009b500007c000'])      # a removal is asked
    assert env.idle() and job.state == sc.DECLINED
    assert env.verbs() == [] and env.events == [] and env.busy == [True, False]   # the card is not touched
    with pytest.raises(SdError, match='nothing to restore'):
        env.ctl.restore(env.card)
    assert env.ctl.empty_trash(env.card).state == sc.DECLINED
    assert env.verbs() == []


def test_no_confirm_handler_means_declined(env):
    env.ctl.confirm = None
    assert env.ctl.empty_trash(env.card).state == sc.DECLINED and env.verbs() == []


def test_waiting_for_confirmation_blocks_other_jobs(env):
    pending = []
    env.ctl.confirm = lambda title, text, cb: pending.append(cb)
    job = env.ctl.install(env.card, env.files, ['01009b500007c000'])
    assert wait_until(lambda: job.state == sc.WAITING) and env.ctl.busy and env.verbs() == []
    with pytest.raises(SdError, match='Another card job'):
        env.ctl.read_card(env.card)
    pending[0](True)
    assert env.idle() and job.state == sc.DONE
    pending[0](False)                                    # a late second answer changes nothing
    assert job.state == sc.DONE


def test_mcp_needs_the_setting_to_skip_the_question(env):
    env.ctl.install(env.card, env.files[:1], via='mcp')
    assert env.idle() and len(env.questions) == 1
    env.settings['mcp_allow_card_write'] = True
    job = env.ctl.empty_trash(env.card, via='mcp')
    assert job.state == sc.RUNNING and len(env.questions) == 1 and env.idle() and job.state == sc.DONE
    env.ctl.empty_trash(env.card, via='ui')              # the person's own click always asks
    assert len(env.questions) == 2 and env.idle()


@pytest.mark.parametrize('mode, text, verbs, started', [
    # a group that fails in stage did not touch the card: the next group still runs
    ('stage', 'Staging failed', ['stage', 'stage'], False),
    ('stage-notok', 'not enough free space', ['stage', 'stage'], False),
    # a group that fails in apply ends the queue
    ('apply', 'Writing failed', ['stage', 'apply'], True),
    ('space', 'not enough free space', ['stage', 'apply'], True),
    ('refuse', 'Engine refused', ['stage', 'stage'], False),
])
def test_failures_report_the_engine_message(env, monkeypatch, mode, text, verbs, started):
    monkeypatch.setenv('FAKE_NXSD_FAIL', mode)
    job = env.ctl.install(env.card, env.files)
    assert env.idle()
    assert job.state == sc.FAILED and text in job.message
    assert env.verbs() == ['inspect'] + verbs            # a failed stage never reaches apply
    assert bool(job.result.get('apply_started')) is started
    assert {s for _, s in env.events if s in ('done', 'failed')} == {'failed'} and not env.hints


def test_restore_and_empty_trash(env, monkeypatch):
    with pytest.raises(SdError, match='nothing to restore'):
        env.ctl.restore(env.card)
    assert not env.questions
    env.ctl.install(env.card, env.files)
    assert env.idle()
    job = env.ctl.restore(env.card)
    assert env.idle() and job.state == sc.DONE and 'Safely Remove' in env.hints[-1]
    job = env.ctl.empty_trash(env.card)
    assert env.idle() and job.state == sc.DONE and 'no trash folder' in job.message
    assert 'purge-trash' in env.verbs()
    assert 'work' not in [c[0] for c in calls(env.log) if c[0] == 'purge-trash']


def test_requests_refused_before_any_engine_call(env):
    with pytest.raises(SdError, match='Not supported.*game.zip'):
        env.ctl.install(env.card, [env.files[0].with_name('game.zip')])
    missing = env.ctl.install(env.card, [env.files[0].with_name('gone.nsp')])
    assert env.idle() and missing.state == sc.FAILED and 'File not found' in missing.message
    with pytest.raises(SdError, match='Nothing to do'):
        env.ctl.install(env.card, [])
    with pytest.raises(SdError, match='Bad title id'):
        env.ctl.install(env.card, env.files, ['xyz'])
    invalid = env.ctl.read_card(env.root / 'games')
    assert env.idle() and invalid.state == sc.FAILED and 'Not a valid card' in invalid.message
    env.settings['sd_engine_path'] = str(env.root / 'missing.exe')
    env.ctl.get_setting = lambda k, d=None: env.settings.get(k, d)
    missing_engine = env.ctl.read_card(env.card)
    assert env.idle() and missing_engine.state == sc.FAILED and 'nxsd.exe was not found' in missing_engine.message
    assert env.verbs() == [] and not env.ctl.busy


def test_abort_kills_a_running_engine(env, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '3')
    job = env.ctl.read_card(env.card)
    assert wait_until(lambda: job.log or env.ctl._worker.current is not None and env.ctl._worker.current.proc)
    env.ctl.abort()
    assert env.idle(5) and job.state == sc.FAILED


def test_job_view(env):
    job = env.ctl.read_card(env.card)
    assert env.idle()
    d = env.ctl.jobs[job.id].to_dict(tail=2)
    assert d['id'] == job.id and d['kind'] == 'read' and d['state'] == 'done' and len(d['log_tail']) == 2


def test_per_card_rollback_and_discard_prompt(env):
    env.settings['mcp_allow_card_write'] = True
    first = env.ctl.install(env.card, env.files, via='mcp')
    assert env.idle() and first.work.is_dir()
    other = make_card(env.root / 'other')
    second = env.ctl.install(other, env.files, via='mcp')
    assert env.idle() and first.work != second.work and env.questions == []
    env.answer = False
    env.settings['mcp_allow_card_write'] = False
    declined = env.ctl.install(env.card, env.files, via='mcp')
    assert env.idle() and declined.state == sc.DECLINED       # without the setting, MCP asks before the discard
    assert 'Discard' in env.questions[-1][0] and 'discarded' in env.questions[-1][1] and sc.eng.rollback(first.work)
    env.answer = True
    env.settings['mcp_allow_card_write'] = True
    asked = len(env.questions)
    noop = env.ctl.install(env.card, env.files, via='mcp')     # with the setting: discards without a question
    assert env.idle() and noop.state == sc.DONE and not first.work.exists() and len(env.questions) == asked
    assert '--discard-rollback' in calls(env.log)[-3]          # the first stage after the discard
    assert len(noop.already) == 2 and 'apply' not in env.verbs()[-3:]   # installed: skipped, nothing to write
    assert second.work.is_dir()


def test_interrupted_apply_and_force_gate(env, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_FAIL', 'apply')
    job = env.ctl.install(env.card, env.files)
    assert env.idle() and job.state == sc.FAILED
    with pytest.raises(SdError, match='Restore'):
        env.ctl.install(env.card, env.files)
    with pytest.raises(SdError, match='Restore'):
        env.ctl.empty_trash(env.card)
    monkeypatch.setenv('FAKE_NXSD_FAIL', 'restore')
    env.settings['mcp_allow_card_write'] = True
    restored = env.ctl.restore(env.card, via='mcp')
    assert env.idle() and restored.state == sc.DONE
    assert 'Force restore' in env.questions[-1][0] and 'permanently lost' in env.questions[-1][1]
    normal, forced = [c for c in calls(env.log) if c[0] == 'restore' and '--plan' not in c]
    assert '--force' not in normal and '--force' in forced and not job.work.exists()


def test_custom_keys_including_purge(env):
    keys = env.root / 'custom keys'
    (Path(env.card) / 'switch').rename(keys)
    env.settings['sd_keys_dir'] = str(keys)
    assert not sc.eng.is_card_root(env.card) and sc.eng.is_card_root(env.card, keys)
    for fn in (lambda c: env.ctl.install(c, env.files), env.ctl.restore, env.ctl.empty_trash):
        job = fn(env.card)
        assert env.idle() and job.state == sc.DONE
    assert all(cmd[cmd.index('--keys') + 1] == str(keys) for cmd in calls(env.log))
    (keys / 'prod.keys').unlink()
    assert not sc.eng.is_card_root(env.card, keys)


@pytest.mark.parametrize('mode, step', [('probe', '3 emuMMC NAND'), ('switchfs', 'switchfs_error')])
def test_probe_errors_are_not_empty_successes(env, monkeypatch, mode, step):
    monkeypatch.setenv('FAKE_NXSD_FAIL', mode)
    job = env.ctl.read_card(env.card)
    assert env.idle() and job.state == sc.FAILED and step in job.message
    assert job.result['steps'] and not env.ctl.last_probe


def test_invalid_probe_location_cannot_touch_card(env):
    env.ctl.probe_out = Path(env.card)
    sentinel = env.ctl.probe_out / 'probe.json'
    sentinel.write_text('keep')
    job = env.ctl.read_card(env.card)
    assert env.idle() and job.state == sc.FAILED
    assert sentinel.read_text() == 'keep' and not env.verbs()


def test_stage_cancel_and_unmarked_folder(env, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.3')
    job = env.ctl.install(env.card, env.files)
    assert wait_until(lambda: (job.work / '.nxsd-work').exists())
    assert env.ctl.abort() and env.idle() and not job.work.exists()
    job.work.mkdir()
    sc.eng.clean_work(env.card, job.work)
    assert job.work.exists()


def test_no_early_eject_or_hint_on_probe_failure(env, monkeypatch):
    def track(job):
        if job.kind == 'install' and job.state == sc.DONE:
            assert not env.hints
            monkeypatch.setenv('FAKE_NXSD_FAIL', 'probe')
    env.ctl.job_changed.connect(track)
    job = env.ctl.install(env.card, env.files)
    assert env.idle() and job.state == sc.DONE
    assert not env.hints and 'safely remove' not in str(job.to_dict()).lower()


def test_interrupted_restore_blocks_discard_even_on_finished_apply(env, monkeypatch):
    job = env.ctl.install(env.card, env.files)
    assert env.idle()
    monkeypatch.setenv('FAKE_NXSD_FAIL', 'restore-partial')
    failed = env.ctl.restore(env.card)
    assert env.idle() and failed.state == sc.FAILED
    assert sc.eng.rollback(job.work)['restoring']
    with pytest.raises(SdError, match='Restore'):
        env.ctl.install(env.card, env.files)
    monkeypatch.delenv('FAKE_NXSD_FAIL')
    retry = env.ctl.restore(env.card)
    assert env.idle() and retry.state == sc.DONE and not job.work.exists()


def test_discard_requires_fresh_answer_and_same_manifest(env):
    import json
    job = env.ctl.install(env.card, env.files)
    assert env.idle()
    answers = []
    env.ctl.confirm = lambda title, text, cb: answers.append(cb)
    again = env.ctl.install(env.card, env.files, via='mcp')      # MCP keeps its question
    assert wait_until(lambda: len(answers) == 1) and again.state == sc.WAITING
    path = next(job.work.glob('apply-manifest-*.json'))
    path.write_text(json.dumps({'started': True, 'target_root': env.card}))   # another rollback than the one asked about
    answers[0](True)
    answers[0](True)                                       # a second answer changes nothing
    assert env.idle() and again.state == sc.FAILED and path.exists()
    assert 'Card or rollback changed' in again.message and env.verbs().count('stage') == 2   # the first install only


def test_reuse_and_non_ascii_paths(env, monkeypatch):
    import json
    files = make_nsps(env.root / 'games', ['\u30c6\u30b9\u30c8.nsp'])
    files[0].write_text(json.dumps({'metas': [{'name': 'shared', 'title_id': '1000000000000000'}]}))
    first = env.ctl.install(env.card, files)
    assert env.idle() and first.state == sc.DONE
    files[0].write_text(json.dumps({'metas': [{'name': 'shared', 'title_id': '2000000000000000'}]}))
    lists = env.root / 'lists.jsonl'
    monkeypatch.setenv('FAKE_NXSD_LISTS', str(lists))
    second = env.ctl.install(env.card, files)
    assert env.idle() and second.state == sc.DONE
    assert any('present and valid, reused:' in line for line in second.log)
    # the package path (with non-ASCII letters) reaches the engine through the list file
    assert any(str(files[0]) in json.loads(line) for line in lists.read_text(encoding='utf-8').splitlines())


# ---------------------------------------------------------------- queue of many applications

def pkg(folder, name, tid, app=None, **extra):
    """A synthetic package for the fake engine: one content meta (title id, application id)."""
    import json
    folder.mkdir(parents=True, exist_ok=True)
    meta = {'name': name, 'title_id': tid, **({'application_id': app} if app else {}), **extra.pop('meta', {})}
    path = folder / f'{name}.nsp'
    path.write_text(json.dumps({'metas': [meta], **extra}))
    return path


def lists_of(path):
    import json
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]


def test_packages_of_one_application_are_one_group_in_queue_order(env, monkeypatch):
    lists = env.root / 'lists.jsonl'
    monkeypatch.setenv('FAKE_NXSD_LISTS', str(lists))
    a, b = '0100aaaa00000000', '0100bbbb00000000'
    games = env.root / 'q'
    files = [pkg(games, 'a-base', a, a), pkg(games, 'b-base', b, b),
             pkg(games, 'a-update', '0100aaaa00000800', a, meta={'type': 'Patch', 'version': 65536})]
    job = env.ctl.install(env.card, files)
    assert env.idle() and job.state == sc.DONE and job.units == 2
    inspected, first, second = [[Path(p).name for p in l] for l in lists_of(lists)]
    assert inspected == ['a-base.nsp', 'b-base.nsp', 'a-update.nsp']
    assert first == ['a-base.nsp', 'a-update.nsp'] and second == ['b-base.nsp']   # update joins its base
    assert env.verbs() == ['inspect', 'stage', 'apply', 'stage', 'apply', 'probe']
    assert env.questions == []                                      # the click is the consent


def test_unreadable_file_is_failed_with_the_reason_and_the_rest_goes_on(env):
    games = env.root / 'q'
    bad = games / 'bad.nsp'
    games.mkdir()
    bad.write_text('{"error": "No title key for this rights id"}')
    notes = []
    env.ctl.file_note.connect(lambda n, why: notes.append((n, why)))
    good = pkg(games, 'good', '0100cccc00000000')
    job = env.ctl.install(env.card, [bad, good])
    assert env.idle() and job.state == sc.DONE
    assert job.failed == {'bad.nsp': 'No title key for this rights id'} and notes == list(job.failed.items())
    assert ('bad.nsp', 'failed') in env.events and ('good.nsp', 'done') in env.events
    assert env.questions == []
    assert env.verbs().count('apply') == 1


def test_a_group_that_fails_in_stage_is_skipped_and_one_that_fails_in_apply_ends_the_queue(env):
    games = env.root / 'q'
    f = [pkg(games, 'one', '0100000100000000', fail_stage=True), pkg(games, 'two', '0100000200000000'),
         pkg(games, 'three', '0100000300000000', meta={'fail_apply': True}), pkg(games, 'four', '0100000400000000')]
    job = env.ctl.install(env.card, f)
    assert env.idle() and job.state == sc.FAILED
    assert env.verbs()[1:] == ['stage', 'stage', 'apply', 'stage', 'apply']   # one, two (ok), three (fails), stop
    assert job.installed == ['two.nsp'] and set(job.failed) == {'one.nsp', 'three.nsp'}
    assert 'four.nsp' not in job.failed and ('four.nsp', 'process') not in env.events
    assert job.result['apply_started'] is True and sc.eng.rollback(job.work)    # the rollback stays for Restore
    assert 'disk full' in job.message


def test_stop_finishes_the_application_and_a_restart_continues(env, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.03')
    games = env.root / 'q'
    f = [pkg(games, f'g{i}', f'0100000{i}00000000') for i in range(1, 4)]
    job = env.ctl.install(env.card, f)
    assert wait_until(lambda: job.unit == 1)
    assert env.ctl.request_stop() and job.stopping and not env.ctl.request_stop()
    assert env.idle(30) and job.state == sc.DONE and job.result['stopped'] is True
    assert job.installed == ['g1.nsp'] and 'Stopped after 1 of 3' in job.message
    assert (job.work / '.nxsd-work').exists() and sc.eng.rollback(job.work)['finished']   # the finished write is kept
    again = env.ctl.install(env.card, f)                                   # same queue, nothing is lost
    assert env.idle(30) and again.state == sc.DONE
    assert again.already == ['g1.nsp'] and again.installed == ['g2.nsp', 'g3.nsp']
    assert env.questions == []                                              # a finished rollback is replaced without a question


@pytest.mark.parametrize('extra, fits', [(4096, False), (8192, True)])
def test_space_is_checked_with_rounded_up_sizes_and_a_reserve(env, monkeypatch, extra, fits):
    free = (1 << 30) + extra - 4096        # a unit of 4 KiB needs 4 KiB and the reserve: checked before each write
    monkeypatch.setattr(sc.shutil, 'disk_usage', lambda p: type('U', (), {'free': free, 'total': 1 << 40, 'used': 0})())
    job = env.ctl.install(env.card, env.files)
    assert env.idle()
    if fits:
        assert job.state == sc.DONE
    else:
        assert job.state == sc.FAILED and 'Not enough space on the card' in job.message
        assert env.verbs() == ['inspect']                                       # no unit was written
        assert len(env.questions) == 1 and 'larger than the free space' in env.questions[0][1]   # the early warning


def test_progress_moves_inside_one_file_and_never_goes_back(env, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_STEPS', '20')
    monkeypatch.setattr('src.sd_progress.MIN_SECONDS', 0.0)       # the run is short: allow an ETA at once
    snaps = []
    env.ctl.queue_progress.connect(lambda job, snap: snaps.append(snap))
    job = env.ctl.install(env.card, env.files[:1])
    assert env.idle() and job.state == sc.DONE
    overall = [s.overall_done for s in snaps]
    assert overall == sorted(overall) and overall[-1] == snaps[-1].overall_total
    inside = [s.file_done for s in snaps if s.phase == 'write']
    assert len(set(inside)) >= 10                                              # the current bar moves inside the file
    assert {s.phase for s in snaps} >= {'stage', 'write', 'verify'}
    assert any(s.speed > 0 for s in snaps) and any(s.eta is not None for s in snaps)
    assert {s.file for s in snaps if s.phase and s.file} == {env.files[0].name}


def test_full_check_setting_selects_the_verify_mode(env):
    env.settings['sd_full_check'] = True
    logs = []
    env.ctl.log.connect(lambda level, text: logs.append(text))
    env.ctl.install(env.card, env.files[:1])
    assert env.idle()
    apply = next(c for c in calls(env.log) if c[0] == 'apply')
    assert apply[apply.index('--verify') + 1] == 'full'
    assert any('full check' in t for t in logs)      # the facts of the install are one line of the log


def test_work_folder_setting_moves_the_work_data_and_refuses_the_card(env):
    big = env.root / 'big disk'
    env.settings['sd_work_dir'] = str(big)
    job = env.ctl.install(env.card, env.files)
    assert env.idle() and job.state == sc.DONE and job.work.is_relative_to(big)
    stage = next(c for c in calls(env.log) if c[0] == 'stage')
    assert Path(stage[stage.index('--work') + 1]).is_relative_to(big)
    env.settings['sd_work_dir'] = str(Path(env.card) / 'work here')
    with pytest.raises(SdError, match='outside the SD card'):
        env.ctl.install(env.card, env.files)


def test_a_running_server_blocks_the_card_job(env):
    env.ctl.external_block = lambda: 'Stop the USB server first.'
    with pytest.raises(SdError, match='USB server'):
        env.ctl.install(env.card, env.files)
    with pytest.raises(SdError, match='USB server'):
        env.ctl.read_card(env.card)
    assert env.verbs() == []


def test_unsupported_bundles_are_left_out_and_said_in_the_confirmation(env):
    from src.release_bundle import BundlePath
    save = BundlePath(env.root / 'q' / 'Game - Save 0100000100000000.kefir-save.tar', members=[])
    job = env.ctl.install(env.card, [*env.files, save])
    assert env.idle() and job.state == sc.DONE
    assert job.failed == {save.name: 'Not supported for the SD card in this PC'}
    assert env.questions == [] and (save.name, 'unsupported') in env.events
    with pytest.raises(SdError, match='Not supported'):
        env.ctl.install(env.card, [save])


# ---------------------------------------------------------------- prestage (a stock of prepared applications)

def events(env):
    path = env.root / 'events.jsonl'
    return [json.loads(l) for l in path.read_text(encoding='utf-8').splitlines()] if path.exists() else []


@pytest.fixture
def pre(env, monkeypatch):
    """The engine knows `prestage`. Spies keep every process that was started and every `ahead` report."""
    from src import sd_prestage
    monkeypatch.setenv('FAKE_NXSD_PRESTAGE', 'ok')
    monkeypatch.setenv('FAKE_NXSD_EVENTS', str(env.root / 'events.jsonl'))
    made, ahead = [], []
    init = sd_prestage.Prestage.__init__
    monkeypatch.setattr(sd_prestage.Prestage, '__init__', lambda self, *a, **k: (init(self, *a, **k), made.append(self))[0])
    original = sc.SdController._on_ahead

    def spy(self, job, count, size, name, pct):
        ahead.append((count, size, name, pct))
        original(self, job, count, size, name, pct)
    monkeypatch.setattr(sc.SdController, '_on_ahead', spy)
    env.made, env.ahead = made, ahead
    env.pre_root = env.ctl.work_for(env.card).parent / 'prestage'

    def units(sizes, folder='q'):
        return [pkg(env.root / folder, f'u{i}', f'0100000{i:x}00000000', meta={'size': n}) for i, n in enumerate(sizes)]
    env.units = units
    return env


def stage_calls(env):
    return [c for c in calls(env.log) if c[0] == 'stage']


def all_prestaged(env):
    return all('--prestaged' in c for c in stage_calls(env))


def none_prestaged(env):
    return all('--prestaged' not in c for c in stage_calls(env))


def clean(env):
    return all(not p.thread.is_alive() for p in env.made) and not env.pre_root.exists()


def test_one_process_prepares_every_application_and_the_write_waits_for_ready(pre, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_READY_DELAY', '0.4')
    job = pre.ctl.install(pre.card, pre.units([100, 100, 100]))
    assert pre.idle(30) and job.state == sc.DONE and len(job.installed) == 3
    assert pre.verbs() == ['inspect', 'prestage', 'stage', 'apply', 'stage', 'apply', 'stage', 'apply', 'probe']
    evs = events(pre)
    names = [e['ev'] for e in evs]
    assert names[0] == 'prestage-ready' and names.index('prestage-ready') < names.index('apply-start')
    assert [e['id'] for e in evs if e['ev'] == 'prestage-job'] == ['0', '1', '2']
    assert all_prestaged(pre) and len(pre.made) == 1 and clean(pre)


def test_the_background_lines_never_reach_the_bar_and_the_stock_is_shown(pre, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.01')
    snaps = []
    pre.ctl.queue_progress.connect(lambda job, snap: snaps.append(snap))
    job = pre.ctl.install(pre.card, pre.units([100, 100, 100]))
    assert pre.idle(30) and job.state == sc.DONE
    assert snaps and all(s.content != 'PRESTAGE' for s in snaps)
    overall = [s.overall_done for s in snaps]
    assert overall == sorted(overall)
    assert any(h.startswith('Preparing u') or ('Ready ahead: ' in h and 'preparing u' in h) for h in pre.hints)
    assert set(job.to_dict()['ahead']) == {'count', 'bytes', 'name', 'percent'}


def test_a_small_unit_then_a_big_one_the_big_one_is_prepared_while_the_small_one_is_written(pre, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.02')
    job = pre.ctl.install(pre.card, pre.units([100, 10 ** 9]))
    assert pre.idle(30) and job.state == sc.DONE and len(job.installed) == 2
    evs = events(pre)
    big = next(e['t'] for e in evs if e['ev'] == 'prestage-job' and e['id'] == '1')
    assert big < next(e['t'] for e in evs if e['ev'] == 'apply-end')       # before the first write has ended
    assert all_prestaged(pre)


@pytest.mark.parametrize('sizes, limit, top', [([1000] * 5, 2500, 2000), ([5000] * 3, 2500, 5000)])
def test_the_stock_limit_is_respected_and_one_unit_is_always_allowed(pre, monkeypatch, sizes, limit, top):
    monkeypatch.setattr(sc, 'STOCK_LIMIT', limit)
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.03')
    job = pre.ctl.install(pre.card, pre.units(sizes))
    assert pre.idle(60) and job.state == sc.DONE and len(job.installed) == len(sizes)
    assert max(size for _, size, _, _ in pre.ahead) == top and all_prestaged(pre)


def test_a_bundle_between_two_applications_needs_no_preparation(pre):
    from src.release_bundle import BundlePath
    src = pre.root / 'nro.bin'
    src.write_bytes(b'data')
    first = pre.units([100], 'qa')[0]
    last = pkg(pre.root / 'qb', 'last', '0100000f00000000', meta={'size': 100})
    bundle = BundlePath(first.parent / 'Pack.kefir-sd.tar', members=[('switch/a.nro', str(src), 4)])
    job = pre.ctl.install(pre.card, [first, bundle, last])
    assert pre.idle(30) and job.state == sc.DONE, job.message
    assert pre.verbs() == ['inspect', 'prestage', 'stage', 'apply', 'stage', 'apply', 'probe']
    assert (Path(pre.card) / 'switch' / 'a.nro').read_bytes() == b'data' and all_prestaged(pre) and clean(pre)


def test_files_for_the_card_are_written_while_a_game_is_prepared(pre):
    """The card must not stand idle: a file set needs no preparation, so it does not wait for its turn."""
    from src.release_bundle import BundlePath
    src = pre.root / 'nro.bin'
    src.write_bytes(b'data')
    slow = pkg(pre.root / 'q', 'slow', '0100000100000000', meta={'size': 100}, prestage_delay=1)
    bundle = BundlePath(pre.root / 'q' / 'Pack.kefir-sd.tar', members=[('switch/a.nro', str(src), 4)])
    job = pre.ctl.install(pre.card, [slow, bundle])
    assert pre.idle(30) and job.state == sc.DONE, job.message
    assert job.installed == ['Pack.kefir-sd.tar', 'slow.nsp'] and all_prestaged(pre) and clean(pre)


def test_files_for_the_card_wait_when_they_would_take_the_room_of_a_game(pre, monkeypatch):
    from src.release_bundle import BundlePath
    src = pre.root / 'nro.bin'
    src.write_bytes(b'data')
    monkeypatch.setattr(sc.shutil, 'disk_usage', lambda p: type('U', (), {
        'free': sc.eng.RESERVE + (1 << 20) if str(p).startswith(pre.card) else 1 << 40, 'total': 1, 'used': 0})())
    slow = pkg(pre.root / 'q', 'slow', '0100000100000000', meta={'size': 1 << 20}, prestage_delay=0.5)
    bundle = BundlePath(pre.root / 'q' / 'Pack.kefir-sd.tar', members=[('switch/a.nro', str(src), 4)])
    job = pre.ctl.install(pre.card, [slow, bundle])
    assert pre.idle(30) and job.installed == ['slow.nsp', 'Pack.kefir-sd.tar'], job.message


def test_a_slow_source_disk_does_not_hold_the_games_of_another_disk(pre, monkeypatch):
    monkeypatch.setattr(sc, 'source_disk', lambda p: Path(p).parent.name)
    slow = pkg(pre.root / 'hdd', 'slow', '0100000100000000', meta={'size': 100}, prestage_delay=6)
    fast = [pkg(pre.root / 'ssd', f'fast{i}', f'010000020000{i}000', meta={'size': 100}) for i in range(2)]
    job = pre.ctl.install(pre.card, [slow, *fast])
    assert pre.idle(30) and job.state == sc.DONE, job.message
    assert job.installed == ['fast0.nsp', 'fast1.nsp', 'slow.nsp']
    assert pre.verbs().count('prestage') == 2 and all_prestaged(pre) and clean(pre)
    evs = events(pre)
    ready = [e['t'] for e in evs if e['ev'] == 'prestage-ready']
    assert len(ready) == 2 and max(ready) < min(e['t'] for e in evs if e['ev'] == 'apply-start')   # both let go of the card


def test_a_later_update_never_goes_before_its_game(pre, monkeypatch):
    monkeypatch.setattr(sc, 'source_disk', lambda p: Path(p).parent.name)
    base = pkg(pre.root / 'hdd', 'base', '0100000100000000', meta={'size': 100}, prestage_delay=1)
    other = pkg(pre.root / 'ssd', 'other', '0100000200000000', meta={'size': 100})
    update = pkg(pre.root / 'ssd', 'update', '0100000100000800', app='0100000100000000',
                 meta={'size': 100, 'type': 'Patch', 'version': 65536})
    job = pre.ctl.install(pre.card, [base, other, update])
    assert pre.idle(30) and job.state == sc.DONE, job.message
    assert job.installed == ['other.nsp', 'base.nsp', 'update.nsp']


def test_the_prestage_dies_and_is_started_once_more_between_two_units(pre, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_DIE_FILE', str(pre.root / 'died'))
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.02')
    job = pre.ctl.install(pre.card, pre.units([100] * 5))
    assert pre.idle(60) and job.state == sc.DONE and len(job.installed) == 5 and not job.failed
    assert pre.verbs().count('prestage') == 2 and any('starting it again' in l or 'Prestage stopped' in l for l in job.log)
    stages = stage_calls(pre)
    # only the lost one is staged from the originals, and after the prepared ones: the card does not wait for it
    assert ['--prestaged' in c for c in stages] == [True] * 4 + [False]
    evs = events(pre)
    ready = [e['t'] for e in evs if e['ev'] == 'prestage-ready']
    runs = list(zip([e['t'] for e in evs if e['ev'] == 'apply-start'], [e['t'] for e in evs if e['ev'] == 'apply-end']))
    assert len(ready) == 2 and not any(a <= r <= b for r in ready for a, b in runs)    # never while a write runs
    assert clean(pre)


def test_a_prestage_that_dies_again_is_not_started_a_third_time(pre, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_DIE_FILE', str(pre.root / 'died'))
    monkeypatch.setenv('FAKE_NXSD_DIE_ALWAYS', '1')
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.02')
    job = pre.ctl.install(pre.card, pre.units([100] * 6))
    assert pre.idle(60) and job.state == sc.DONE and len(job.installed) == 6
    assert pre.verbs().count('prestage') == 2 and clean(pre)


def test_the_engine_does_not_say_ready_in_time_the_process_is_killed(pre, monkeypatch):
    monkeypatch.setattr(sc, 'PRESTAGE_READY_TIMEOUT', 0.5)
    monkeypatch.setenv('FAKE_NXSD_READY_DELAY', '5')
    job = pre.ctl.install(pre.card, pre.units([100, 100]))
    assert pre.idle(30) and job.state == sc.DONE and len(job.installed) == 2
    assert any('not ready in time' in line for line in job.log) and none_prestaged(pre)
    assert 'prestage-ready' not in [e['ev'] for e in events(pre)] and clean(pre)


@pytest.mark.parametrize('mode, text', [('fail', 'Prestage failed'), ('early', 'Prestage is not available'),
                                         ('old', 'Prestage is not available')])
def test_a_prestage_that_fails_never_fails_a_unit(pre, monkeypatch, mode, text):
    monkeypatch.setenv('FAKE_NXSD_PRESTAGE', mode)
    job = pre.ctl.install(pre.card, pre.units([100, 100, 100]))
    assert pre.idle(30) and job.state == sc.DONE and len(job.installed) == 3 and not job.failed
    assert any(text in line for line in job.log) and none_prestaged(pre) and clean(pre)


def test_stop_kills_the_prestage_and_removes_its_folders(pre, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.05')
    job = pre.ctl.install(pre.card, pre.units([100] * 4))
    assert wait_until(lambda: job.unit == 1 and pre.made)
    pre.ctl.request_stop()
    assert pre.idle(30) and job.result['stopped'] and clean(pre)
    assert all(p.exists() for p in (pre.root / 'q').glob('*.nsp'))


def test_a_stage_with_damaged_prepared_files_is_repeated_plainly_and_only_that_decides(pre, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_BAD_PRESTAGED', '1')
    job = pre.ctl.install(pre.card, pre.units([100, 100]))
    assert pre.idle(30) and job.state == sc.DONE and len(job.installed) == 2 and not job.failed
    assert sum('staging again from the original packages' in line for line in job.log) == 2
    stages = stage_calls(pre)
    assert len(stages) == 4 and ['--prestaged' in c for c in stages] == [True, False, True, False]
    assert clean(pre)


def test_a_failed_apply_kills_the_prestage_and_removes_its_folders(pre, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.02')
    files = pre.units([100, 100, 100, 100])
    files[1] = pkg(pre.root / 'q', 'bad', '0100000b00000000', meta={'fail_apply': True, 'size': 100})
    job = pre.ctl.install(pre.card, files)
    assert pre.idle(30) and job.state == sc.FAILED and pre.made and clean(pre)


def test_abort_while_waiting_for_ready_kills_the_prestage(pre, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_READY_DELAY', '5')
    pre.ctl.install(pre.card, pre.units([100, 100]))
    assert wait_until(lambda: pre.made)
    assert pre.ctl.abort()
    assert clean(pre) and 'apply' not in pre.verbs()                       # no write started without `ready`


def test_no_room_no_preparation_and_a_prepared_unit_is_not_counted_twice(pre, monkeypatch):
    free = [500 << 20]
    monkeypatch.setattr(sc.shutil, 'disk_usage', lambda p: type('U', (), {
        'free': (1 << 40) if str(p).startswith(pre.card) else free[0], 'total': 1, 'used': 0})())
    job = pre.ctl.install(pre.card, pre.units([1000, 10 ** 9]))
    assert pre.idle(30)
    assert [e['id'] for e in events(pre) if e['ev'] == 'prestage-job'] == ['0']      # the big one does not fit
    assert 'u1.nsp' in job.failed and 'work disk' in job.failed['u1.nsp']
    # room for the copy first; when it is ready the disk looks full, but the prepared unit needs no more room
    free[0] = 5 << 30
    pre.ahead.clear()
    original = sc.SdController._on_ahead

    def shrink(self, j, count, size, name, pct):
        if size >= 10 ** 9:
            free[0] = 100 << 20
        original(self, j, count, size, name, pct)
    monkeypatch.setattr(sc.SdController, '_on_ahead', shrink)
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.02')
    both = pre.ctl.install(pre.card, [pkg(pre.root / 'r', 'v0', '0100000c00000000', meta={'size': 1000}),
                                       pkg(pre.root / 'r', 'v1', '0100000d00000000', meta={'size': 10 ** 9})])
    assert pre.idle(30) and both.state == sc.DONE and both.installed == ['v0.nsp', 'v1.nsp'], both.message


def test_the_eta_gets_the_full_file_name_and_the_hint_the_short_one(pre, monkeypatch):
    from src import sd_progress
    sizes = []
    original = sd_progress.QueueProgress.set_ahead

    def spy(self, count, name, pct):
        if name:
            sizes.append(self._size_of(name))       # 0: the preparation is never measured
        original(self, count, name, pct)
    monkeypatch.setattr(sd_progress.QueueProgress, 'set_ahead', spy)
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.01')
    job = pre.ctl.install(pre.card, pre.units([100, 100, 100]))
    assert pre.idle(30) and job.state == sc.DONE
    assert sizes and all(s > 0 for s in sizes)
    shown = [h for h in pre.hints if 'reparing' in h]
    assert shown and not any('.nsp' in h for h in shown)


def test_paths_with_any_letters_go_over_stdin(pre):
    name = 'Ñandú – Ünïcode ゲーム.nsp'
    odd = pkg(pre.root / 'q ü', name[:-4], '0100000e00000000')
    job = pre.ctl.install(pre.card, [odd])
    assert pre.idle(30) and job.state == sc.DONE and job.installed == [name]
    sent = next(e for e in events(pre) if e['ev'] == 'prestage-job')['nsp']
    assert sent == [str(odd.absolute())]
    assert next(e for e in events(pre) if e['ev'] == 'stage-prestaged')['used'] == 1   # the file with that name was made


def test_a_card_job_keeps_the_pc_awake_from_its_worker_thread(env, monkeypatch):
    import threading
    from src import sd_prefetch
    seen = []
    monkeypatch.setattr(sd_prefetch, 'keep_awake', lambda on: seen.append((on, threading.get_ident())))
    env.ctl.install(env.card, env.files[:1])
    assert env.idle()
    assert [on for on, _ in seen].count(True) >= 2                                      # inspect and queue
    assert [on for on, _ in seen].count(False) == [on for on, _ in seen].count(True)
    assert all(tid != threading.get_ident() for _, tid in seen)


def test_the_card_check_during_a_queue_never_blocks_the_window(qapp, monkeypatch, tmp_path):
    """A stat on a busy card can hang: during a job check_cards hands it to a thread and returns at once."""
    import threading
    from types import SimpleNamespace
    from src import sd_panel
    from src.main_window import MainWindow
    win = MainWindow()
    sd = win.sd
    release, seen = threading.Event(), []

    def slow_card(card, keys=None):
        seen.append(threading.current_thread() is threading.main_thread())
        release.wait(10)
        return False                                  # the card is gone
    monkeypatch.setattr(sd_panel.eng, 'is_card_root', slow_card)
    sd.ctl.current = SimpleNamespace(card=str(tmp_path), state='running', work=None, message='')
    sd._last_job_check = 0.0
    sd.check_cards()                                  # returns although the card does not answer
    assert wait_until(lambda: seen) and seen == [False]
    sd.check_cards()                                  # still waiting: nothing happens, no second thread
    assert seen == [False] and sd.ctl.current.message == ''
    release.set()
    sd._job_probe[2].join(5)
    sd.check_cards()
    assert sd.ctl.current.message.startswith('Card disconnected.')
    sd.ctl.current = None
    win.close()


def test_an_application_that_the_card_holds_is_not_prepared(pre):
    """The stage skips it in seconds; a prestage would convert all of it for nothing."""
    pre.ctl.last_probe[pre.card] = sc.eng.ProbeResult(titles={'0100000100000000': 10 ** 9})
    job = pre.ctl.install(pre.card, pre.units([100, 100, 100]))
    assert pre.idle(30) and job.state == sc.DONE
    assert [e['id'] for e in events(pre) if e['ev'] == 'prestage-job'] == ['0', '2']
    assert clean(pre)


def test_the_probe_keeps_the_highest_version_of_each_title():
    res = sc.eng.parse_probe({'titles': {'emuMMC': {'titles': [
        {'id': '0100ABC000000800', 'version_raw': 65536, 'type': 'Patch'},
        {'id': '0100abc000000800', 'version_raw': 131072, 'type': 'Patch'},
        {'id': '0100abc000000000', 'version_raw': 0, 'type': 'Application'}]}}})
    assert res.titles == {'0100abc000000800': 131072, '0100abc000000000': 0}


def test_byte_counts_above_2_gib_cross_the_signals_whole(qapp):
    """A C int signal argument wraps above 2 GiB: a 2.6 GB unit arrived with a negative total."""
    w = sc._Worker(lambda worker: None)
    got = []
    w.progress.connect(lambda *a: got.append(a))
    w.ahead.connect(lambda *a: got.append(a))
    w.emit_line('progress stage 3000000000 7000000000 abc')
    w.ahead.emit(1, 5 << 30, 'Game', 40)
    assert got == [('stage', 3000000000, 7000000000, 'abc'), (1, 5 << 30, 'Game', 40)]


def test_the_card_lock_is_kept_from_the_write_through_the_read_after_it(env, monkeypatch):
    """Another window could write the card between the install and its final read if the lock were let go."""
    from src import instances
    seen = []
    acquire0, release0 = instances.ExclusiveLock.acquire, instances.ExclusiveLock.release
    monkeypatch.setattr(instances.ExclusiveLock, 'acquire',
                        lambda self: (seen.append(('acquire', self.path.name)), acquire0(self))[1])
    monkeypatch.setattr(instances.ExclusiveLock, 'release',
                        lambda self: (seen.append(('release', self.path.name)), release0(self))[1])
    job = env.ctl.install(env.card, env.files[:1])
    assert env.idle(30) and job.state == sc.DONE
    assert env.verbs()[-1] == 'probe'                                    # the final read ran
    card = [s for s in seen if s[1].startswith(('volume-', 'folder-', 'path-'))]
    assert card == [('acquire', card[0][1]), ('release', card[0][1])]


def three_games(env):
    games = env.root / 'q'
    return [pkg(games, f'g{i}', f'0100000{i}00000000') for i in range(1, 4)]


def wait_writing(job):
    return wait_until(lambda: job.unit == 1 and job.phase in sc.SdController.PAUSABLE)


def test_pause_holds_the_second_file_and_resume_continues(env, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.1')
    job = env.ctl.install(env.card, three_games(env))
    assert not env.ctl.pause()                                   # preflight / inspecting: nothing to pause yet
    assert wait_writing(job)
    assert env.ctl.pause() and not env.ctl.pause()
    assert job.to_dict()['pausing'] is True or job.paused         # the file that is written is finished first
    assert wait_until(lambda: job.paused)
    d = job.to_dict()
    assert d['paused'] is True and d['pausing'] is False and job.eta is None
    applies = env.verbs().count('apply')
    assert applies == 1 and job.installed == ['g1.nsp']
    time.sleep(0.5)                                              # the second file stays held
    assert env.verbs().count('apply') == 1 and job.unit == 1 and job.state == sc.RUNNING
    assert env.ctl.resume() and not env.ctl.resume()
    assert env.idle(30) and job.state == sc.DONE and job.installed == ['g1.nsp', 'g2.nsp', 'g3.nsp']
    assert job.paused is False and not job.to_dict()['pausing']


def test_stop_while_paused_ends_cleanly(env, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.1')
    job = env.ctl.install(env.card, three_games(env))
    assert wait_writing(job) and env.ctl.pause()
    assert wait_until(lambda: job.paused)
    assert env.ctl.request_stop()
    assert env.idle(30) and job.state == sc.DONE and job.result['stopped'] is True
    assert job.installed == ['g1.nsp'] and job.paused is False


def test_pause_on_the_last_file_ends_the_job_normally(env, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.1')
    job = env.ctl.install(env.card, three_games(env)[:1])
    assert wait_writing(job) and env.ctl.pause()
    assert env.idle(30) and job.state == sc.DONE and not job.result.get('stopped')
    assert job.installed == ['g1.nsp'] and not job.to_dict()['pausing'] and not job.paused
    assert not env.ctl.pause() and not env.ctl.resume()          # no job: nothing to do


# ---------------------------------------------------------------- the order of the preparation, and a pause

def prepared_ids(env):
    return [e['id'] for e in events(env) if e['ev'] == 'prestage-job']


def test_the_first_preparation_waits_for_a_small_game_then_grows(pre, monkeypatch):
    """Only the big game is known when the preparer is ready: it must not start with it."""
    monkeypatch.setattr(sc, 'FIRST_PICK_SMALL', 100)
    monkeypatch.setenv('FAKE_NXSD_STREAM', 'ok')
    monkeypatch.setenv('FAKE_NXSD_INSPECT_DELAY', '0.4')
    job = pre.ctl.install(pre.card, pre.units([9000, 1000, 5000, 2000]))
    assert pre.idle(60) and job.state == sc.DONE and len(job.installed) == 4
    assert prepared_ids(pre)[0] == '1' and prepared_ids(pre)[-1] == '0'
    assert all_prestaged(pre) and clean(pre)


def test_the_wait_for_a_small_game_is_limited(pre, monkeypatch):
    monkeypatch.setattr(sc, 'FIRST_PICK_SMALL', 100)
    monkeypatch.setattr(sc, 'FIRST_PICK_WAIT', 0.2)
    monkeypatch.setenv('FAKE_NXSD_STREAM', 'ok')
    monkeypatch.setenv('FAKE_NXSD_INSPECT_DELAY', '1')
    job = pre.ctl.install(pre.card, pre.units([9000, 8000, 5000, 10]))          # the small one is known only at the end
    assert pre.idle(60) and job.state == sc.DONE and prepared_ids(pre)[0] != '3' and all_prestaged(pre)


def test_a_small_update_is_not_prepared_before_its_big_game(pre, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_STREAM', 'ok')
    q = pre.root / 'q'
    base = pkg(q, 'a', '0100000100000000', meta={'size': 9000})
    other = pkg(q, 'b', '0100000200000000', meta={'size': 5000})
    update = pkg(q, 'c', '0100000100000800', meta={'size': 10, 'type': 'Patch', 'version': 65536,
                                                   'application_id': '0100000100000000'})
    job = pre.ctl.install(pre.card, [base, other, update])
    assert pre.idle(60) and job.state == sc.DONE and len(job.installed) == 3
    ids = prepared_ids(pre)
    assert ids.index('0') < ids.index('2') and all_prestaged(pre)


def test_a_pause_starts_no_new_preparation_and_resume_does(pre, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_SLEEP', '0.1')
    q = pre.root / 'q'
    files = [pkg(q, f'p{i}', f'0100000{i}00000000', meta={'size': 100}, prestage_delay=0.5) for i in range(1, 6)]
    job = pre.ctl.install(pre.card, files)
    assert wait_writing(job) and wait_until(lambda: len(prepared_ids(pre)) == 2)
    assert pre.ctl.pause()
    before = len(prepared_ids(pre))
    assert wait_until(lambda: job.paused and not any(p.busy for p in pre.made))   # the running one is finished
    time.sleep(0.8)
    assert len(prepared_ids(pre)) == before < 5
    assert pre.ctl.resume()
    assert pre.idle(60) and job.state == sc.DONE and len(job.installed) == 5 and all_prestaged(pre)
