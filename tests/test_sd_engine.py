"""Adapter tests: probe / stage-report parsing, command lines, output lines, card detection."""
import json
import tempfile
from pathlib import Path

from sd_testkit import FAKE, GAME_NAMES, calls, make_card, make_nsps

from src import sd_engine as eng

SAMPLE = json.loads((Path(__file__).parent / 'data' / 'probe_sample.json').read_text(encoding='utf-8'))


def test_parse_probe_groups_titles_by_application():
    res = eng.parse_probe(SAMPLE)
    assert res.ok and len(res.steps) == 8
    assert len(res.apps) == 16
    emu = SAMPLE['titles']['emuMMC']
    assert sum(a.base + a.updates + a.dlc for a in res.apps) == len(emu['titles']) == 29
    assert sum(a.size for a in res.apps) == sum(t['total_size'] for t in emu['titles'])
    arms = next(a for a in res.apps if a.name == 'ARMS')
    assert (arms.title_id, arms.version, arms.base) == ('01009b500007c000', '1.0.0', 1)
    assert [a.name.lower() for a in res.apps] == sorted(a.name.lower() for a in res.apps)
    assert any(a.updates or a.dlc for a in res.apps)
    assert eng.CardApp('x', 'n', base=1, updates=2, dlc=3).installed_text() == 'base, 2 updates, 3 DLC'


def test_parse_probe_update_and_dlc_join_their_base_and_orphans_are_kept():
    data = {'steps': [{'step': '1', 'status': 'fail', 'note': 'x'}], 'titles': {'emuMMC': {
        'applications': [{'title_id': '0100aaaa00004000', 'name': 'G', 'display_version': '1.2'}],
        'titles': [
            {'id': '0100aaaa00004000', 'type': 'Application', 'total_size': 10},
            {'id': '0100aaaa00004800', 'type': 'Patch', 'total_size': 5},
            {'id': '0100aaaa00005001', 'type': 'AddOnContent', 'total_size': 2},
            {'id': '0100aaaa00005000', 'type': 'Application', 'total_size': 20, 'version': 0},
            {'id': '0100aaaa00005800', 'type': 'Patch', 'total_size': 10},
            {'id': '0100aaaa00006001', 'type': 'AddOnContent', 'total_size': 4},
            {'id': '0100bbbb00008800', 'type': 'Patch', 'total_size': 1}]}}}
    res = eng.parse_probe(data)
    assert not res.ok
    g = next(a for a in res.apps if a.name == 'G')
    assert (g.base, g.updates, g.dlc, g.size) == (1, 1, 1, 17)
    adjacent = next(a for a in res.apps if a.title_id == '0100aaaa00005000')
    assert (adjacent.base, adjacent.updates, adjacent.dlc, adjacent.size, adjacent.version) == (1, 1, 1, 34, '0')
    assert any(a.name.startswith('(') and a.updates == 1 for a in res.apps)


def test_parse_stage_report():
    rep = {'all_ok': False, 'steps': [{'step': 'S0', 'status': 'ok', 'note': ''},
                                      {'step': 'S3 NCA files', 'status': 'fail', 'note': 'no space'}],
           'ncas': {'written': [{'path': '/registered/00/' + x * 16 + '.nca'} for x in ('cd', 'ef')]},
           'nsp': [{'file': 'a.nsp', 'contents': [{'id': 'AB' * 16}],
                    'ncas': [{'Name': 'cd' * 16 + '.nca'}, {'Name': 'ef' * 16 + '.cnmt.nca'}]}]}
    r = eng.parse_stage_report(rep)
    assert not r.all_ok and r.failed == ['S3 NCA files: no space']
    assert r.nsp_ncas == {'a.nsp': sorted(['cd' * 16, 'ef' * 16])}
    assert eng.parse_stage_report({'all_ok': True, 'steps': []}).all_ok
    assert not eng.parse_stage_report({'all_ok': 'false'}).all_ok


def test_command_lines_keep_each_path_as_one_argument():
    odd = r'C:\My Games\Super Game [0100ABCD12345000][v0] (US).nsp'
    cmd = eng.stage_cmd(Path('nxsd.exe'), 'E:\\', r'C:\data\work', [odd, 'b.nsp'], ['0100abcd12345000'], 'C:\\k k')
    assert cmd == ['nxsd.exe', 'stage', '--sd', 'E:\\', '--work', r'C:\data\work', '--keys', 'C:\\k k',
                   '--nsp', odd, '--nsp', 'b.nsp', '--remove', '0100abcd12345000']
    assert eng.apply_cmd(Path('n.exe'), 'w', 'E:\\')[-1] == '--confirm-write'
    assert eng.restore_cmd(Path('n.exe'), 'w', 'E:\\')[1] == 'restore'
    assert eng.purge_cmd(Path('n.exe'), 'E:\\')[1:] == ['purge-trash', '--sd', 'E:\\', '--confirm-write']
    assert '--keys' not in eng.probe_cmd(Path('n.exe'), 'E:\\', 'out')
    assert eng.engine_prefix(FAKE)[1] == str(FAKE)            # .py engines run through this Python


def test_odd_file_names_survive_a_real_process_start(monkeypatch):
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        card, log = make_card(t / 'card folder'), t / 'log.jsonl'
        monkeypatch.setenv('FAKE_NXSD_LOG', str(log))
        names = list(map(str, make_nsps(t / 'my games')))
        run = eng.EngineRun(eng.stage_cmd(FAKE, card, t / 'work', names, ['01009b500007c000']))
        assert run.run() == 0
        argv = calls(log)[0]
        assert argv[argv.index('--sd') + 1] == str(card)
        assert [argv[i + 1] for i, a in enumerate(argv) if a == '--nsp'] == names
        assert eng.read_stage_report(t / 'work').nsp_ncas.keys() == {n for n in GAME_NAMES}


def test_engine_run_reports_refusal_and_last_lines(monkeypatch):
    with tempfile.TemporaryDirectory() as t:
        card = make_card(Path(t) / 'c')
        monkeypatch.setenv('FAKE_NXSD_FAIL', 'refuse')
        run = eng.EngineRun(eng.probe_cmd(FAKE, card, Path(t) / 'out'))
        seen = []
        assert run.run(seen.append) == eng.EXIT_REFUSED
        assert 'the card is in use' in run.message() and seen == run.lines


def test_progress_lines():
    nca = 'ab' * 16
    assert eng.line_nca_id(f'copied E:\\Nintendo\\Contents\\registered\\{nca}.nca') == nca
    assert eng.line_nca_id(f'present and valid, reused: E:\\x\\{nca.upper()}.nca') == nca
    assert eng.line_nca_id(f'moved to trash: E:\\x\\{nca}') is None
    assert eng.line_nca_id('copied something without an id') is None


def test_card_detection_and_engine_lookup(monkeypatch):
    monkeypatch.setattr(eng, 'candidate_roots', lambda: [])
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        card = make_card(t / 'card')
        (t / 'plain').mkdir()
        assert eng.is_card_root(card) and not eng.is_card_root(t / 'plain') and not eng.is_card_root(t / 'nope')
        found = eng.find_cards([str(card), str(t / 'plain'), '', str(card)])
        assert [str(p) for p in found if str(p).startswith(str(t))] == [str(card)]     # no duplicates, no plain dirs
        assert eng.resolve_engine(str(FAKE)) == FAKE
        assert eng.resolve_engine(str(t / 'missing.exe')) != t / 'missing.exe'
        assert all(eng.is_supported(f) for f in ('a.NSP', 'a.XCI', 'a.nsz', 'a.xcz'))
        assert not eng.is_supported('a.zip')
        assert eng.work_dir(card).name == 'work'


def test_multimeta_no_delta_or_skipped_content():
    ids = [c * 32 for c in 'abcde']
    report = {'nsp': [{'file': 'pack.nsp', 'ncas': [{'Name': i + '.nca'}],
                       'contents': [{'id': ids[4], 'type': 6}]} for i in ids[:4]],
              'ncas': {'written': [{'path': '/registered/00/' + i + '.nca'} for i in ids[:3]]}}
    assert eng.parse_stage_report(report).nsp_ncas == {'pack.nsp': ids[:3]}


def test_fake_cli_contract(tmp_path):
    from sd_testkit import make_nsps
    card = make_card(tmp_path / 'card')
    files = make_nsps(tmp_path / 'nsps')
    work = tmp_path / 'WORK'
    stage = [*eng.engine_prefix(FAKE), 'stage', '--sd', str(card), '--work', str(work), '--nsp', *map(str, files)]
    assert eng.EngineRun(stage + ['--remove', 'bad-id']).run() == 2
    assert eng.EngineRun(stage).run() == 0
    assert eng.EngineRun(eng.apply_cmd(FAKE, work, card)).run() == 0
    assert eng.EngineRun(stage).run() == 2
    again = eng.EngineRun(eng.apply_cmd(FAKE, work, card))
    assert again.run() == 0 and 'already applied' in again.message()
    for _ in range(2):
        assert eng.EngineRun(eng.restore_cmd(FAKE, work, card)).run() == 0
    run = card / 'emuMMC' / 'SD00' / 'nxsd-trash' / 'run'
    run.mkdir(parents=True)
    (run / 'PENDING').touch()
    assert eng.EngineRun(eng.purge_cmd(FAKE, card)).run() == 1
    (run / 'PENDING').unlink()
    assert eng.EngineRun(eng.purge_cmd(FAKE, card)).run() == 0 and not run.exists()


def test_preflight_result_follows_the_contract():
    from src import sd_engine as eng

    def runner(lines, rc):
        def run(cmd):
            r = eng.EngineRun(cmd)
            r._lines.extend(lines)
            r.rc = rc
            return r
        return run
    check = lambda lines, rc: eng.run_preflight(runner(lines, rc), 'nxsd.exe', 'X:\\')
    assert check(['[ok] keys', 'PREFLIGHT OK'], 0) == (True, '')
    assert check(['[failed] nand', 'PREFLIGHT FAILED: nand: wrong BIS key'], 1) == (False, 'nand: wrong BIS key')
    assert check(['PREFLIGHT OK'], 1)[0] is False                                  # OK text, bad exit
    assert check(['Unhandled exception. System.IO.IOException: gone'], -532462766)[0] is False   # a crash
    assert check([], -1)[0] is False                                                # killed (Stop): no output
    assert check(['ArgumentException: --sd is required'], 2)[0] is False            # exit 2, no usage text
    assert check(['usage: nxsd probe --sd H:\\ [--keys DIR] [--out DIR]'], 2)[0] is None   # an old engine
    assert check(["Unknown command 'preflight'"], 2)[0] is None


def test_a_hung_preflight_is_ended_and_fails():
    import sys
    from types import SimpleNamespace
    from src import sd_engine as eng
    holder = {}

    def run(cmd):
        holder['cmd'] = cmd                             # the timer kills only the run of this command
        r = holder['r'] = eng.EngineRun([sys.executable, '-c', 'import time; time.sleep(30)'])
        r.rc = r.run()
        return r
    current = lambda: SimpleNamespace(cmd=holder['cmd'], kill=holder['r'].kill) if 'r' in holder else None
    status, why = eng.run_preflight(run, 'nxsd.exe', 'X:\\', current=current, timeout=0.5)
    assert status is False and 'did not end' in why
