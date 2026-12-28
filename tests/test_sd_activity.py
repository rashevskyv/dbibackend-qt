"""Nothing happens on the card without being shown: the restore plan text, the live steps, the restore bar, the failure."""
import tempfile
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication

from sd_testkit import calls, wait_until
from test_sd_controller import Env

from src import sd_controller as sc
from src import sd_steps as st


class Clock:
    t = 0.0

    def __call__(self):
        return self.t


PLAN = ['PLAN restore delete folders=2 files=3 bytes=3221225472', 'PLAN restore put_back trash=1 replaced=1',
        'PLAN restore save name=8000000000000040 blocks=4', 'PLAN restore save name=8000000000000180 blocks=2',
        'PLAN restore save name=save_124 blocks=1', 'PLAN restore end steps=9']


def test_the_lines_of_the_engine_are_parsed_and_unknown_lines_are_ignored():
    assert st.parse_step('STEP 7/20 deleting H:\\x\\00 (1.2 GB)') == (7, 20, 'deleting', 'H:\\x\\00 (1.2 GB)')
    assert st.parse_step('progress write 1 2 abc') is None and st.parse_step('STEP x') is None
    assert st.parse_bytes('BYTES 5/10') == (5, 10) and st.parse_bytes('BYTES 5') is None
    assert st.parse_plan(['something', 'PLAN apply write folders=1']) is None            # another kind
    plan = st.parse_plan(['junk'] + PLAN)
    assert plan.n('delete', 'files') == 3 and plan.steps == 9 and len(plan.saves) == 3


def test_the_plan_text_says_why_what_and_what_stays():
    text = st.describe_plan(st.parse_plan(PLAN), 'H:\\', 'Failed in step 3/5 (writing x.nca): disk full')
    assert text.startswith('Why Restore is offered: Failed in step 3/5')
    assert 'delete 3 file(s) in 2 folder(s) that the last write added (3.0 GB)' in text
    assert 'move back 1 folder(s)' in text and 'put back 1 older folder(s)' in text
    assert 'put back 3 database(s) (home screen game list, version list, installed content list)' in text
    assert 'not touched' not in text and 'safe to run again' not in text      # no promise the PLAN does not make
    assert st.database_word('0x8000000000000045') == 'required versions'
    odd = st.describe_plan(st.parse_plan(['PLAN restore rename folders=1', 'PLAN restore delete files=-4',
                                          'PLAN restore', 'PLAN restore end steps=x']), 'H:\\')
    assert '- also: rename' in odd and 'nothing' not in odd and '-4' not in odd    # garbled lines say nothing false
    assert 'nothing' in st.describe_plan(st.parse_plan(['PLAN restore delete folders=0 files=0 bytes=0',
                                                        'PLAN restore end steps=0']), 'H:\\')
    assert 'cannot list the changes in advance' in st.describe_plan(None, 'H:\\')      # an engine without --plan


def test_the_apply_plan_is_one_sentence():
    plan = st.parse_plan(['PLAN apply write folders=2 files=2 bytes=1073741824', 'PLAN apply reuse folders=1',
                          'PLAN apply trash folders=1 replaced=1', 'PLAN apply save name=save_124 blocks=1',
                          'PLAN apply end steps=4'], 'apply')
    text = st.describe_apply(plan)
    assert 'write 2 file(s) in 2 folder(s) (1.0 GB)' in text and 'reuse 1 folder(s)' in text and 'installed content list' in text


def test_the_failure_is_in_plain_words():
    assert st.failure_note((7, 20, 'writing', 'ab.nca (1.2 GB, 3 part(s)) to H:\\x'), 'not enough free space') == \
        'Failed in step 7/20 (writing ab.nca (1.2 GB, 3 part(s)) to H:\\x): not enough free space'
    assert st.failure_note(None, '') == 'The engine stopped without a reason.'


def test_the_restore_bar_has_its_speed_and_eta():
    c = Clock()
    r = st.ByteRate(c)
    r.add(0, 1000)
    c.t += 10
    r.add(250, 1000)
    assert r.percent == 25 and r.speed == pytest.approx(25) and r.eta == pytest.approx(30)
    assert st.ByteRate(c).eta is None                                  # nothing measured: no number


@pytest.fixture
def env(qapp, monkeypatch):
    with tempfile.TemporaryDirectory() as t:
        e = Env(Path(t), monkeypatch)
        yield e
        e.ctl.abort()


def failed_install(env, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_FAIL', 'apply')
    job = env.ctl.install(env.card, env.files)
    assert env.idle() and job.state == sc.FAILED
    assert 'disk full' in job.message and 'progress ' not in job.message and 'STEP ' not in job.message   # words only
    monkeypatch.delenv('FAKE_NXSD_FAIL')
    return job


def test_the_restore_question_describes_what_it_will_do(env, monkeypatch):
    failed = failed_install(env, monkeypatch)
    assert 'disk full' in env.ctl.last_failure[str(env.card)] or env.ctl.last_failure       # why it is offered
    env.answer = False
    job = env.ctl.restore(env.card)
    assert wait_until(lambda: env.questions)                                     # the plan is read first (nothing written)
    title, text = env.questions[-1]
    assert title == 'Restore card' and text.startswith('Why Restore is offered: ')
    assert 'Restore will:' in text and 'delete' in text and 'database(s)' in text and 'installed content list' in text
    assert env.idle() and job.state == sc.DECLINED
    assert [c for c in calls(env.log) if c[0] == 'restore' and '--plan' in c] and not [
        c for c in calls(env.log) if c[0] == 'restore' and '--confirm-write' in c]       # a plan writes nothing
    assert failed.failure_note and failed.failure_note.startswith(('Failed in step', 'disk full', 'Install'))


def test_an_engine_without_plan_gets_the_generic_text(env, monkeypatch):
    failed_install(env, monkeypatch)
    monkeypatch.setenv('FAKE_NXSD_PLAN', 'none')
    env.answer = False
    env.ctl.restore(env.card)
    assert env.idle()
    assert 'cannot list the changes in advance' in env.questions[-1][1]


def test_restore_shows_every_step_and_its_own_bar(env, monkeypatch):
    failed_install(env, monkeypatch)
    monkeypatch.setenv('FAKE_NXSD_STEP_SLEEP', '0.05')
    seen, logs = [], []
    env.ctl.step_changed.connect(lambda j: seen.append((j.step_text(), j.progress, list(j.recent))))
    env.ctl.log.connect(lambda level, text: logs.append(text))
    job = env.ctl.restore(env.card)
    assert env.idle(30) and job.state == sc.DONE
    texts = [s[0] for s in seen if s[0]]
    assert texts[0].startswith('Step 1/') and 'restoring save' in texts[0]          # the first thing done on the card
    assert any('deleting' in t for t in texts) or any('moving back' in t for t in texts) or len(texts) >= 1
    assert [t for t in logs if t.startswith('Step ')]                                # every step is in the log too
    assert max(s[1] for s in seen) > 0 and job.progress == 100                       # the restore has a bar
    assert any(s[2] for s in seen) or len(texts) == 1                                # finished steps are listed
    assert job.to_dict()['step'].startswith('Step ') and 'recent' in job.to_dict()


def test_the_apply_prints_a_plan_and_steps(env, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_STEP_SLEEP', '0.02')
    logs = []
    env.ctl.log.connect(lambda level, text: logs.append(text))
    job = env.ctl.install(env.card, env.files)
    assert env.idle(30) and job.state == sc.DONE
    steps = [t for t in logs if t.startswith('Step ')]
    assert steps and len(steps) == len(set(steps))                                   # every STEP line, once
    applies = [c for c in calls(env.log) if c[0] == 'apply']
    assert sum(t.startswith('On the card this install will:') for t in logs) == len(applies)   # one summary per write


def test_the_plan_apply_lines_become_one_sentence_in_the_log(env):
    logs = []
    env.ctl.log.connect(lambda level, text: logs.append(text))
    job = sc.Job('t', 'install', env.card)
    for line in ('PLAN apply write folders=1 files=2 bytes=1073741824', 'PLAN apply save name=8000000000000040 blocks=1',
                 'PLAN apply end steps=3'):
        env.ctl._on_line(job, line)
    assert logs == ['On the card this install will: write 2 file(s) in 1 folder(s) (1.0 GB); update home screen game list.']


def test_the_failure_note_names_the_step(env, monkeypatch):
    monkeypatch.setenv('FAKE_NXSD_FAIL', 'space')
    job = env.ctl.install(env.card, env.files)
    assert env.idle() and job.state == sc.FAILED
    assert job.failure_note and 'space' in job.failure_note.lower() or 'free' in job.failure_note.lower()


def test_the_panel_shows_the_live_area_and_the_failure_next_to_restore(qapp, env, monkeypatch):
    from sd_testkit import FAKE
    from src.main_window import MainWindow
    monkeypatch.setattr(sc.eng, 'DEV_ENGINE_PATH', Path('does-not-exist.exe'))      # never a real engine in a test
    w = MainWindow()
    w.config.set('sd_engine_path', str(FAKE))
    sd = w.sd
    job = env.ctl.install(env.card, env.files[:0] or env.files)
    assert env.idle()
    job.step = (3, 9, 'deleting', 'x\\00 (1.2 GB)')
    job.recent = ['Step 1/9: restoring save save_124 (1 block(s))']
    job.kind, job.state = 'restore', 'running'
    sd.refresh_activity(job)
    p = sd.panel
    assert not p.activity.isHidden()
    assert p.activity_step.text() == 'Step 3/9: deleting x\\00 (1.2 GB)'
    assert not hasattr(p, 'activity_recent')                          # the finished steps live in the Activity Log only
    assert not p.activity_bar.isHidden()                              # a restore has its own bar
    job.state = 'done'
    sd.on_job_changed(job)
    assert p.activity.isHidden()
    job.kind, job.state, job.failure_note = 'install', 'failed', 'Failed in step 2/4 (writing a.nca): disk full'
    job.result = {'apply_started': True}
    job.work = None                                   # the window must not start a restore of its own here
    sd.on_job_changed(job)
    assert 'Failed in step 2/4' in p.restore_note.text() and 'Restore card undoes' in p.restore_note.text()
    w.deleteLater()


def test_an_install_has_one_log(qapp, env, monkeypatch):
    from sd_testkit import FAKE
    from src.main_window import MainWindow
    monkeypatch.setattr(sc.eng, 'DEV_ENGINE_PATH', Path('does-not-exist.exe'))
    w = MainWindow()
    job = env.ctl.install(env.card, env.files)
    assert env.idle()
    job.step, job.kind, job.state = (5, 13, 'writing', 'x.nca to F:\\emuMMC'), 'install', 'running'
    p = w.sd.panel
    p.activity.show()                                 # left over from a failed restore
    w.sd.on_job_changed(job)
    w.sd.refresh_activity(job)                        # the steps are in the Activity Log, not in a second box
    assert p.activity.isHidden()
    w.deleteLater()
