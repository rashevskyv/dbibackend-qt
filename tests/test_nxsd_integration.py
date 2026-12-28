"""Opt-in round trip on an expendable folder copy of a card, never a drive."""
import hashlib
import os
from pathlib import Path

import pytest

from sd_testkit import wait_until
from src import sd_engine as eng
from src.sd_controller import SdController, DONE


def hashes(root):
    result = {}
    for path in root.rglob('*'):
        if path.is_symlink() or getattr(path, 'is_junction', lambda: False)():
            pytest.fail('The test card must not contain links.')
        if path.is_file():
            digest = hashlib.sha256()
            with path.open('rb') as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(chunk)
            result[path.relative_to(root)] = digest.digest()
    return result


@pytest.mark.skipif(not all(os.getenv(name) for name in ('NXSD_EXE', 'NXSD_TEST_CARD', 'NXSD_TEST_KEYS')),
                    reason='Requires nxsd, a disposable folder target and a keys folder')
def test_real_nxsd_round_trip(qapp):
    target = Path(os.environ['NXSD_TEST_CARD'])
    if not target.is_absolute() or target.parent == target:
        pytest.fail('NXSD_TEST_CARD must be an absolute folder, never a drive root.')
    card = target.resolve(strict=True)
    if card.parent == card or card.is_mount() or not card.is_dir():
        pytest.fail('Refusing a drive root or mount point as NXSD_TEST_CARD.')
    if not os.getenv('NXSD_TEST_NSP'):
        pytest.fail('Set NXSD_TEST_NSP to one new installable NSP.')
    settings = {'sd_engine_path': os.environ['NXSD_EXE'], 'sd_keys_dir': os.environ['NXSD_TEST_KEYS']}
    ctl = SdController(settings.get)
    work = eng.work_dir(card)
    if work.exists():
        pytest.fail('Use a test folder without existing work or rollback data.')
    ctl.probe_out = work.parent / 'integration-probe'
    ctl.confirm = lambda title, text, callback: callback(title in ('Install to card', 'Restore card'))

    def finish(job):
        while ctl.busy:
            wait_until(lambda: not ctl.busy)
        if job.state != DONE:
            pytest.fail(f'{job.kind} failed. Check the test target and retained work folder.')

    before = hashes(card)
    finish(ctl.read_card(card))
    try:
        finish(ctl.install(card, [Path(os.environ['NXSD_TEST_NSP'])]))
        # The controller automatically launches the final probe after apply.
        probe = list(ctl.jobs.values())[-1]
        if probe.kind != 'read' or probe.state != DONE or not eng.rollback(work):
            pytest.fail('Expected a successful re-read and a new rollback manifest.')
    finally:
        if eng.rollback(work):
            finish(ctl.restore(card))
    after = hashes(card)
    if before != after:
        pytest.fail('Target file set or contents changed after restore.')
