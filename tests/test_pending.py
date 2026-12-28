"""The card decides: the leftover record in the work folder is judged per card by `nxsd pending`."""
import json
from pathlib import Path

import pytest

from sd_testkit import wait_until
from test_mcp_and_sd_mode import app  # noqa: F401  (the fixture of the window with a fake card)

from src import sd_engine as eng


def fail_apply(app, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_FAIL', 'apply')
    app.mode_switch.setMode('sd')
    job = app.sd.ctl.install(app.card, app.files)
    assert wait_until(lambda: job.state == 'failed')
    monkeypatch.delenv('FAKE_NXSD_FAIL')
    assert wait_until(lambda: not app.sd.ctl.busy)
    return job


def test_the_lines_of_pending_are_parsed():
    assert eng.parse_pending(['x', 'PENDING stale no emummc.ini']) == ('stale', 'no emummc.ini')
    assert eng.parse_pending(['PENDING none']) == ('none', '')
    assert eng.parse_pending(['PENDING needs-restore a, b']) == ('needs-restore', 'a, b')
    assert eng.parse_pending(["Unknown command 'pending'"]) is None and eng.parse_pending(['PENDING weird']) is None


def test_none_for_an_unfinished_record_is_unknown_and_never_forgets_it(app, monkeypatch):
    # the engine says none only for a finished manifest: for this unfinished one it read another file
    fail_apply(app, monkeypatch)
    monkeypatch.setenv('FAKE_NXSD_PENDING', 'none')
    ctl, card = app.sd.ctl, app.card
    assert ctl.judge_pending(card) == ('unknown', '')
    assert ctl.card_state(card)[1] is not None and not (ctl.work_for(card) / 'acknowledged.json').exists()


@pytest.mark.parametrize('kind', ['clean', 'stale'])
def test_a_harmless_record_is_forgotten_silently(app, monkeypatch, kind):
    fail_apply(app, monkeypatch)
    app.questions.clear()
    monkeypatch.setenv('FAKE_NXSD_PENDING', kind)
    ctl, card = app.sd.ctl, app.card
    work = ctl.work_for(card)
    before = sorted(p.name for p in work.glob('apply-manifest-*.json'))
    state = ctl.card_state(card)[1]
    assert state and eng.unfinished(state)
    assert ctl.judge_pending(card)[0] == kind
    assert ctl.card_state(card)[1] is None                              # never raised again
    assert before == sorted(p.name for p in work.glob('apply-manifest-*.json'))      # the manifest stays
    assert json.loads((work / 'acknowledged.json').read_text()) == [state['run_id']]
    assert not app.questions


def test_the_selected_card_with_a_harmless_record_shows_nothing(app, monkeypatch):
    fail_apply(app, monkeypatch)
    app.questions.clear()
    monkeypatch.setenv('FAKE_NXSD_PENDING', 'stale')
    logs = []
    app.sd.ctl.log.connect(lambda level, text: logs.append(text))
    app.sd.pending[app.sd.ctl.work_for(app.card)] = (app.card, 'x')
    app.sd.check_cards()
    assert wait_until(lambda: any('was ignored' in t for t in logs))
    assert wait_until(lambda: app.sd.ctl.card_state(app.card)[1] is None and not app.sd.pending)
    panel = app.sd_panel
    assert not app.questions and not panel.can_restore and not panel.recovery_only
    assert 'Reconnect' not in panel.hint_label.text() and not app.statusBar.currentMessage()
    assert sum('was ignored' in t for t in logs) == 1                   # said once


def test_needs_restore_offers_the_restore_with_the_plan(app, monkeypatch):
    fail_apply(app, monkeypatch)
    app.questions.clear()
    monkeypatch.setenv('FAKE_NXSD_PENDING', 'needs-restore')
    app.sd.pending[app.sd.ctl.work_for(app.card)] = (app.card, 'An earlier card write did not finish.')
    app.sd.check_cards()
    assert wait_until(lambda: app.questions)
    assert 'Restore the card now?' in app.questions[-1] and 'Restore will:' in app.questions[-1]


def test_an_engine_error_is_unknown_never_a_restore(app, monkeypatch):
    fail_apply(app, monkeypatch)
    app.questions.clear()
    monkeypatch.setenv('FAKE_NXSD_PENDING', 'error')
    logs = []
    app.sd.ctl.log.connect(lambda level, text: logs.append(text))
    app.sd.pending[app.sd.ctl.work_for(app.card)] = (app.card, 'x')
    app.sd.check_cards()
    assert wait_until(lambda: any('Could not tell' in t for t in logs))
    app.sd.check_cards()
    assert wait_until(lambda: not app.sd._looking)
    panel = app.sd_panel
    assert not app.questions                                            # no question is raised on an unknown
    # the record is kept: Install and Empty trash stay off, the person can still restore by hand
    assert wait_until(lambda: panel.recovery_only and panel.can_restore)
    assert not app.start_server_btn.isEnabled() and not panel.trash_btn.isEnabled()
    assert 'Cannot check whether this card needs a restore' in panel.hint_label.text()
    assert sum('Could not tell' in t for t in logs) == 1


def test_an_old_engine_keeps_the_record_as_before(app, monkeypatch):
    fail_apply(app, monkeypatch)
    app.questions.clear()
    monkeypatch.setenv('FAKE_NXSD_PENDING', 'old')
    assert app.sd.ctl.judge_pending(app.card) is None
    assert app.sd.ctl.card_state(app.card)[1] is not None
    app.sd.pending[app.sd.ctl.work_for(app.card)] = (app.card, 'An earlier card write did not finish.')
    app.sd.check_cards()
    assert wait_until(lambda: app.questions)


def test_two_cards_two_work_folders_and_an_absent_letter(app, monkeypatch, tmp_path):
    fail_apply(app, monkeypatch)
    app.questions.clear()
    ctl = app.sd.ctl
    other = tmp_path / 'other-card'
    (other / 'emuMMC' / 'SD00').mkdir(parents=True)
    # A record of ANOTHER card (and of a drive that is not connected) never blocks or warns on the selected one.
    app.sd.pending[tmp_path / 'nxsd' / 'folder-x' / 'work'] = (str(other), 'An earlier card write did not finish.')
    app.sd.pending[tmp_path / 'nxsd' / 'folder-y' / 'work'] = ('Z:\\', 'An earlier card write did not finish.')
    monkeypatch.setenv('FAKE_NXSD_PENDING', 'clean')
    assert ctl.work_for(app.card) != ctl.work_for(str(other)) if other.exists() and (other / 'switch').exists() else True
    app.sd.check_cards()
    assert wait_until(lambda: not app.sd._looking and ctl.card_state(app.card)[1] is None)
    assert not app.questions and not app.statusBar.currentMessage()
    assert 'Reconnect' not in app.sd_panel.hint_label.text()
    assert len(app.sd.pending) == 2                                     # kept silently for when those cards appear


def test_an_absent_drive_is_neutral(app):
    app.mode_switch.setMode('sd')
    app.sd._apply_actions('Z:\\', {'state': {'started': True, 'run_id': 'a' * 32}, 'connected': False,
                                   'problems': []})
    text = app.sd_panel.hint_label.text()
    assert 'Reconnect the same card' not in text and 'Z:' in text


# ---- dismiss: a harmless record is closed on the card, only as the first step of a job the person started

def verbs(app):
    from sd_testkit import calls
    return [c[0] for c in calls(app.log_file)]


def harmless(app, monkeypatch, kind='stale'):
    fail_apply(app, monkeypatch)
    app.questions.clear()
    monkeypatch.setenv('FAKE_NXSD_PENDING', kind)
    assert app.sd.ctl.judge_pending(app.card)[0] == kind
    assert app.sd.ctl.card_state(app.card)[1] is None                  # acknowledged: Install is not blocked by it


@pytest.mark.parametrize('kind', ['stale', 'clean'])
def test_install_closes_the_record_first_and_proceeds(app, monkeypatch, kind):
    harmless(app, monkeypatch, kind)
    monkeypatch.setenv('FAKE_NXSD_DISMISS', kind)
    ctl, work = app.sd.ctl, app.sd.ctl.work_for(app.card)
    app.config.set('mcp_allow_card_write', True)
    job = ctl.install(app.card, app.files, via='mcp')
    assert wait_until(lambda: job.state in ('done', 'failed'), 30), job.message
    assert job.state == 'done', job.message
    v = verbs(app)
    assert v.count('dismiss') == 1 and 'stage' in v[v.index('dismiss'):]       # closed first, then the install ran
    assert v.index('dismiss') < len(v) - 1 and v[:v.index('dismiss')].count('stage') == 1
    left = ctl.card_state(app.card)[1]
    assert left is None or not eng.unfinished(left)          # the install itself finished: nothing is open


def test_a_refused_dismiss_stops_the_job_and_offers_restore(app, monkeypatch):
    harmless(app, monkeypatch)
    monkeypatch.setenv('FAKE_NXSD_DISMISS', 'refused')
    app.config.set('mcp_allow_card_write', True)
    job = app.sd.ctl.install(app.card, app.files, via='mcp')
    assert wait_until(lambda: job.state == 'failed', 30)
    assert 'Restore this card first' in job.message and 'stage' not in verbs(app)[verbs(app).index('dismiss'):]
    monkeypatch.setenv('FAKE_NXSD_PENDING', 'needs-restore')
    app.questions.clear()
    assert wait_until(lambda: app.questions and 'Restore the card now?' in app.questions[-1], 15)


def test_an_old_engine_without_dismiss_keeps_todays_behavior(app, monkeypatch):
    harmless(app, monkeypatch)
    monkeypatch.setenv('FAKE_NXSD_DISMISS', 'old')
    app.config.set('mcp_allow_card_write', True)
    job = app.sd.ctl.install(app.card, app.files, via='mcp')
    assert wait_until(lambda: job.state in ('done', 'failed'), 30)
    assert verbs(app).count('dismiss') == 1                             # tried once, nothing else changed by it
    # never on over the unfinished record: the job stops before any stage or apply
    assert job.state == 'failed' and 'cannot close the old unfinished-write record' in job.message
    after = verbs(app)[verbs(app).index('dismiss'):]                    # the failed install of harmless() came before
    assert 'stage' not in after and 'apply' not in after


def test_dismiss_that_leaves_the_record_open_stops_the_job(app, monkeypatch):
    harmless(app, monkeypatch)
    from src import sd_engine as e
    monkeypatch.setattr(e, 'parse_dismiss', lambda lines: ('none', ''))      # "none": the engine read another file
    monkeypatch.setattr(e, 'dismiss_cmd', e.pending_cmd)                    # read-only, exit 0: nothing is closed
    app.config.set('mcp_allow_card_write', True)
    before = len(verbs(app))
    job = app.sd.ctl.install(app.card, app.files, via='mcp')
    assert wait_until(lambda: job.state in ('done', 'failed'), 30)
    assert job.state == 'failed' and 'was not closed' in job.message
    assert 'stage' not in verbs(app)[before:] and 'apply' not in verbs(app)[before:]


def test_empty_trash_closes_the_record_first(app, monkeypatch):
    harmless(app, monkeypatch, 'clean')
    monkeypatch.setenv('FAKE_NXSD_DISMISS', 'clean')
    app.config.set('mcp_allow_card_write', True)
    job = app.sd.ctl.empty_trash(app.card, via='mcp')
    assert wait_until(lambda: job.state in ('done', 'failed'), 30)
    v = verbs(app)
    assert 'dismiss' in v and v.index('dismiss') < v.index('purge-trash')


def test_no_dismiss_on_selection_or_startup(app, monkeypatch):
    harmless(app, monkeypatch)
    app.sd.recover_startup()
    app.sd.check_cards()
    app.sd.update_actions()
    assert wait_until(lambda: not app.sd._looking)
    assert 'dismiss' not in verbs(app)


def test_staged_and_card_state_share_one_notion(app, monkeypatch):
    harmless(app, monkeypatch)
    ctl = app.sd.ctl
    work = ctl.work_for(app.card)
    assert ctl.open_record(work) is None and ctl.card_state(app.card)[1] is None
    ctl._forget_ack(work, eng.rollback(work))
    assert ctl.open_record(work) is not None                           # no acknowledgement: blocked again


def test_the_parser_of_dismiss():
    assert eng.parse_dismiss(['DISMISS clean before']) == ('clean', 'before')
    assert eng.parse_dismiss(['x', 'DISMISS refused needs-restore a, b']) == ('refused', 'needs-restore a, b')
    assert eng.parse_dismiss(['DISMISS stale']) == ('stale', '') and eng.parse_dismiss(["Unknown command 'dismiss'"]) is None


def test_a_dismissed_manifest_is_not_rollback_data(app, monkeypatch):
    harmless(app, monkeypatch)
    monkeypatch.setenv('FAKE_NXSD_DISMISS', 'clean')
    ctl, work = app.sd.ctl, app.sd.ctl.work_for(app.card)
    app.config.set('mcp_allow_card_write', True)
    job = ctl.install(app.card, app.files, via='mcp')
    assert wait_until(lambda: job.state in ('done', 'failed'), 30)
    assert job.state == 'done'            # the dismissed file is not rollback data: stage was not refused by it
    assert eng.rollback(work) is None or not eng.unfinished(eng.rollback(work))


@pytest.mark.parametrize('first', ['install', 'trash'])
def test_a_dismiss_error_stops_the_job_with_the_reason(app, monkeypatch, first):
    harmless(app, monkeypatch)
    monkeypatch.setenv('FAKE_NXSD_DISMISS', 'error')
    app.config.set('mcp_allow_card_write', True)
    job = (app.sd.ctl.install(app.card, app.files, via='mcp') if first == 'install'
           else app.sd.ctl.empty_trash(app.card, via='mcp'))
    assert wait_until(lambda: job.state == 'failed', 30)
    assert 'Cannot close the old unfinished-write record: error: the card is read-only' in job.message
    after = verbs(app)[verbs(app).index('dismiss'):]
    assert after == ['dismiss']                                       # nothing else ran on the card
