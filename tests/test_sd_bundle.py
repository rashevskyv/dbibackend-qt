"""Path safety of the bundle writer (no engine, no Qt)."""
import os
import pytest

from src import sd_bundle as sb


@pytest.mark.parametrize('rel', [
    '../x', 'a/../../x', '/abs', 'C:/x', 'a:b', 'a\\b', 'dir./x', 'dir /x', 'x.', 'x ', './x',
    'emuMMC/a', 'EMUMMC/a', 'Nintendo/a', 'nintendo/a', 'switch/prod.keys', 'Switch/TITLE.KEYS',
    'a/b?c', 'a/b*c', 'a/b|c', 'a\x01b', '',
])
def test_unsafe_paths_are_refused(rel):
    with pytest.raises(sb.BundleError):
        sb.safe_rel(rel)


@pytest.mark.parametrize('rel', ['atmosphere/contents/x.bin', 'switch/app/app.nro', 'bootloader/a.ini'])
def test_normal_paths_are_accepted(rel):
    assert sb.safe_rel(rel) == rel


def test_target_stays_inside_the_card(tmp_path):
    root = tmp_path / 'card'
    root.mkdir()
    assert sb.target_path(root, 'switch/a.nro').parent == root / 'switch'
    outside = tmp_path / 'outside'
    outside.mkdir()
    link = root / 'link'
    try:
        os.symlink(outside, link, target_is_directory=True)
    except OSError:
        pytest.skip('no symlink right')
    with pytest.raises(sb.BundleError):
        sb.target_path(root, 'link/x.bin')


# ---- real files in a temp folder used as the card

import types
import zipfile
from src.release_analyzer import find_7zip


def bundle(name, members, **kw):
    return types.SimpleNamespace(name=name, members=members, **kw)


def loose(tmp_path, files):
    out = []
    for rel, data in files.items():
        src = tmp_path / 'src' / rel.replace('/', '_')
        src.parent.mkdir(exist_ok=True)
        src.write_bytes(data)
        out.append((rel, str(src), len(data)))
    return out


def tmps(root):
    return [p for p in root.rglob('*.tmp')]


@pytest.fixture
def card(tmp_path):
    root = tmp_path / 'card'
    root.mkdir()
    return root


def test_loose_members_are_written_and_an_existing_file_is_replaced(tmp_path, card):
    (card / 'switch').mkdir()
    (card / 'switch' / 'app.nro').write_bytes(b'old')
    s = sb.scan(bundle('b.kefir-sd.tar', loose(tmp_path, {'switch/app.nro': b'new!', 'bootloader/a.ini': b'x' * 10})), card)
    assert not s.error and [i.replaces for i in s.items] == [True, False]
    seen = []
    sb.write(s, card, lambda d, t, r: seen.append((d, t)), tmp_path)
    assert (card / 'switch' / 'app.nro').read_bytes() == b'new!' and (card / 'bootloader' / 'a.ini').read_bytes() == b'x' * 10
    assert seen[-1] == (14, 14) and not tmps(card)


def test_an_unsafe_member_is_an_error_of_the_scan_and_nothing_is_written(tmp_path, card):
    s = sb.scan(bundle('b.kefir-sd.tar', loose(tmp_path, {'ok.bin': b'1', 'emuMMC/x.bin': b'2'})), card)
    assert 'emummc' in s.error.lower()
    assert list(card.iterdir()) == []


def test_a_write_error_in_the_middle_leaves_no_tmp(tmp_path, card, monkeypatch):
    monkeypatch.setattr(sb, 'CHUNK', 4)
    s = sb.scan(bundle('b.kefir-sd.tar', loose(tmp_path, {'a.bin': b'12345678', 'b.bin': b'abcdefghij'})), card)

    def progress(done, total, rel):
        if rel == 'b.bin' and done > 10:
            raise OSError('disk gone')
    with pytest.raises(OSError):
        sb.write(s, card, progress, tmp_path)
    assert (card / 'a.bin').read_bytes() == b'12345678' and not (card / 'b.bin').exists() and not tmps(card)


def test_stop_in_the_middle_of_a_file_keeps_the_finished_files_and_removes_the_open_one(tmp_path, card, monkeypatch):
    monkeypatch.setattr(sb, 'CHUNK', 4)
    s = sb.scan(bundle('b.kefir-sd.tar', loose(tmp_path, {'a.bin': b'12345678', 'b.bin': b'abcdefghij', 'c.bin': b'c'})), card)
    seen = []
    with pytest.raises(sb.BundleStopped):
        sb.write(s, card, lambda d, t, r: seen.append((d, r)), tmp_path, lambda: (12, 'b.bin') in seen)
    assert seen[-1] == (12, 'b.bin')                 # not one more block
    assert [p.name for p in card.iterdir()] == ['a.bin'] and (card / 'a.bin').read_bytes() == b'12345678'


@pytest.mark.skipif(not find_7zip(), reason='7-Zip is not installed')
def test_stop_while_an_archive_is_extracted_writes_nothing(tmp_path, card):
    z = tmp_path / 'pack.zip'
    with zipfile.ZipFile(z, 'w') as f:
        f.writestr('pack/a.bin', b'A')
    rules = b'pack/\tswitch/\n'
    s = sb.scan(bundle('b.kefir-sd.tar', [('.kefir/rules', rules, len(rules)), ('.kefir/pack.zip', str(z), 1)]), card)
    with pytest.raises(sb.BundleStopped):
        sb.write(s, card, lambda *a: None, tmp_path, lambda: True)
    assert list(card.iterdir()) == []


def test_the_label_is_the_folder_on_the_card_and_never_a_tar(tmp_path):
    from src.release_bundle import BundlePath
    def label(name, *rels):
        return BundlePath(tmp_path / name, members=[(r, b'', 0) for r in rels]).label
    assert label('G - x.kefir-sd.tar', 'atmosphere/contents/01/romfs/a', 'atmosphere/contents/01/exefs/b') == 'atmosphere/contents/01'
    assert label('G - x.kefir-sd.tar', 'atmosphere/a', 'switch/b') == 'G - x'            # no common folder
    assert label('G - x.kefir-sd.tar', '.kefir/rules', '.kefir/p.zip') == 'G - x'
    assert label('G - s 01.kefir-save.tar', 'a/b') == 'G - s 01'


def test_a_size_mismatch_leaves_no_tmp(tmp_path, card):
    members = loose(tmp_path, {'a.bin': b'1234'})
    s = sb.scan(bundle('b.kefir-sd.tar', [(members[0][0], members[0][1], 99)]), card)
    with pytest.raises(sb.BundleError, match='Size mismatch'):
        sb.write(s, card, lambda *a: None, tmp_path)
    assert not tmps(card) and not (card / 'a.bin').exists()


def test_not_enough_free_space_is_refused_before_anything_is_written(tmp_path, card, monkeypatch):
    s = sb.scan(bundle('b.kefir-sd.tar', loose(tmp_path, {'a.bin': b'1234'})), card)
    monkeypatch.setattr(sb.shutil, 'disk_usage', lambda p: types.SimpleNamespace(total=10, used=10, free=3))
    with pytest.raises(sb.BundleError, match='Not enough free space'):
        sb.write(s, card, lambda *a: None, tmp_path)
    assert list(card.iterdir()) == []


@pytest.mark.skipif(not find_7zip(), reason='7-Zip is not installed')
def test_rules_and_a_real_archive_are_extracted_by_the_rules(tmp_path, card):
    z = tmp_path / 'pack.zip'
    with zipfile.ZipFile(z, 'w') as f:
        f.writestr('pack/atmosphere/a.bin', b'AAAA')
        f.writestr('pack/other/skip.bin', b'no')
    rules = b'pack/atmosphere/\tatmosphere/\n'
    s = sb.scan(bundle('b.kefir-sd.tar', [('.kefir/rules', rules, len(rules)), ('.kefir/pack.zip', str(z), z.stat().st_size)]), card)
    assert not s.error and [i.rel for i in s.items] == ['atmosphere/a.bin']
    sb.write(s, card, lambda *a: None, tmp_path)
    assert (card / 'atmosphere' / 'a.bin').read_bytes() == b'AAAA' and not (card / 'other').exists() and not tmps(card)


@pytest.mark.skipif(not find_7zip(), reason='7-Zip is not installed')
def test_a_rule_that_maps_outside_the_card_is_refused(tmp_path, card):
    z = tmp_path / 'pack.zip'
    with zipfile.ZipFile(z, 'w') as f:
        f.writestr('pack/a.bin', b'A')
    rules = b'pack/\t../outside/\n'
    s = sb.scan(bundle('b.kefir-sd.tar', [('.kefir/rules', rules, len(rules)), ('.kefir/pack.zip', str(z), 1)]), card)
    assert s.error and not (tmp_path / 'outside').exists()
