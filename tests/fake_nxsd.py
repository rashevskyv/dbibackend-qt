"""Filesystem double for the five GUI verbs. Synthetic JSON NAND and packages only."""
import contextlib
import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path

FAIL = os.environ.get('FAKE_NXSD_FAIL', '')
PAUSE = float(os.environ.get('FAKE_NXSD_SLEEP', '0.002'))


@contextlib.contextmanager
def appending(path):
    """Two preparers write one log: on Windows a plain append loses the line of one of them."""
    lock = path + '.lock'
    while True:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL))
            break
        except (FileExistsError, PermissionError):
            time.sleep(0.005)
    try:
        with open(path, 'a', encoding='utf8') as log:
            yield log
    finally:
        os.remove(lock)


def event(name, **fields):
    """A timed line for tests that check the order of the processes (FAKE_NXSD_EVENTS)."""
    if os.getenv('FAKE_NXSD_EVENTS'):
        with appending(os.environ['FAKE_NXSD_EVENTS']) as log:
            log.write(json.dumps(dict(ev=name, t=time.time(), **fields)) + '\n')


def prestage(a):
    """One process for the queue: `ready`, then one JSON job per stdin line. FAKE_NXSD_PRESTAGE: ok (default) |
    fail (every job fails) | early (exit before ready) | old (an engine that does not know the command).
    FAKE_NXSD_READY_DELAY / FAKE_NXSD_JOB_DELAY: seconds. FAKE_NXSD_DIE_FILE: the process dies at its 2nd job,
    once (the file is created), or every time with FAKE_NXSD_DIE_ALWAYS."""
    mode = os.getenv('FAKE_NXSD_PRESTAGE', 'ok')
    if mode == 'early':
        say('prestage: cannot start')
        return 1
    time.sleep(float(os.getenv('FAKE_NXSD_READY_DELAY', '0')))
    event('prestage-ready')
    say('prestage ready')
    die = os.getenv('FAKE_NXSD_DIE_FILE')
    for number, raw in enumerate(sys.stdin.buffer, 1):
        job = json.loads(raw.decode('utf-8'))
        say(f"prestage start {job['id']}")
        event('prestage-job', id=job['id'], nsp=job['nsp'])
        if die and number == 2 and (os.getenv('FAKE_NXSD_DIE_ALWAYS') or not Path(die).exists()):
            Path(die).write_text('died')
            return 3
        time.sleep(float(os.getenv('FAKE_NXSD_JOB_DELAY', '0')) + sum(read(Path(p)).get('prestage_delay', 0) for p in job['nsp']))
        out = Path(job['out'])
        out.mkdir(parents=True, exist_ok=True)
        progress('stage', [dict(Size=len(Path(p).name) * 100, path='PRESTAGE') for p in job['nsp']])   # not for the bar
        if mode == 'fail':
            say(f"prestage failed {job['id']} conversion failed")
            continue
        for p in job['nsp']:
            (out / Path(p).name).write_text('ready')
        event('prestage-done', id=job['id'])
        say(f"prestage done {job['id']}")
    return 0


def say(line):
    print(line, flush=True)
    time.sleep(PAUSE)


def read(path):
    return json.loads(path.read_text(encoding='utf8'))


def write(path, obj):
    path.write_text(json.dumps(obj), encoding='utf8')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def arguments():
    p = argparse.ArgumentParser(allow_abbrev=False)
    p.add_argument('cmd', choices=['probe', 'inspect', 'stage', 'apply', 'restore', 'purge-trash', 'prestage', 'preflight', 'pending', 'dismiss'])
    p.add_argument('--nsp-list', type=Path)
    p.add_argument('--prestaged', type=Path)
    p.add_argument('--sd', required=True, type=Path)
    p.add_argument('--work', type=Path)
    p.add_argument('--out', type=Path, default=Path('out'))
    p.add_argument('--keys', type=Path)
    p.add_argument('--nsp', action='extend', nargs='+', default=[], type=Path)
    p.add_argument('--remove', action='append', default=[])
    p.add_argument('--move', action='append', default=[])
    p.add_argument('--verify', choices=['full', 'quick'], default='full')
    for flag in ('--discard-rollback', '--force', '--confirm-write', '--stream', '--plan'):
        p.add_argument(flag, action='store_true')
    a = p.parse_args()
    if a.nsp_list:
        a.nsp = [Path(s) for s in a.nsp_list.read_text(encoding='utf8').splitlines()]
        if os.getenv('FAKE_NXSD_LISTS'):
            with appending(os.environ['FAKE_NXSD_LISTS']) as log:
                log.write(json.dumps(list(map(str, a.nsp))) + '\n')
    if a.cmd in ('stage', 'apply', 'restore') and not a.work:
        p.error('--work required')
    if a.cmd == 'stage' and not (a.nsp or a.remove or a.move):
        p.error('provide --nsp, --remove or --move')
    if a.move and (a.nsp or a.remove):
        p.error('--move cannot be combined with --nsp or --remove')
    if any(not re.fullmatch('[a-fA-F0-9]{1,16}', v) for v in a.remove):
        p.error('invalid --remove')
    a.remove = [f'{int(v, 16):016x}' for v in a.remove]
    if a.cmd in ('apply', 'restore') and not a.confirm_write and not a.plan:
        p.error('refusing to write: --confirm-write is required')
    if a.cmd not in ('purge-trash', 'prestage', 'preflight'):
        folder = a.out if a.cmd in ('probe', 'inspect') else a.work
        dest, root = folder.resolve(), a.sd.resolve()
        if dest.is_relative_to(root) or root.is_relative_to(dest) or folder.is_symlink() or getattr(folder, 'is_junction', lambda: False)():
            p.error('output folder must be outside the SD root and cannot use links')
    if a.cmd == 'stage':
        if a.work.name.lower() != 'work' or any(n.resolve().is_relative_to(dest) or
                                                n.suffix.lower() not in {'.nsp', '.nsz', '.xci', '.xcz'} for n in a.nsp):
            p.error("expected a folder named 'work' and game packages outside it")
        if a.work.exists():
            if not (a.work / '.nxsd-work').is_file():
                p.error('missing .nxsd-work marker')
            for path in a.work.glob('apply-manifest-*.json'):
                state = read(path)
                if not a.discard_rollback and not state.get('restored') and (state.get('started') or state.get('finished')):
                    p.error('work contains rollback data; run restore or pass --discard-rollback')
            shutil.rmtree(a.work)
        a.work.mkdir(parents=True)
        (a.work / '.nxsd-work').write_text('created by nxsd stage\n')
    return a


def report(path, data, steps, failure):
    data['steps'] = []
    failed = False
    for step in steps:
        status, note = ('not run', 'an earlier step did not succeed') if failed else ('ok', '')
        if failure and step == failure[0]:
            status, note, failed = 'failed', failure[1], True
            data[step + '_error'] = note
        data['steps'].append(dict(step=step, status=status, note=note))
        say(f'[{status}] {step}: {note}')
    if path.name == 'stage-report.json':
        data['all_ok'] = not failed
    write(path, data)
    return int(failed)


def setup(a, nand, reg):
    keys = a.keys or a.sd / 'switch'
    if not (keys / 'prod.keys').is_file():
        return '1 keys', 'missing prod.keys'
    ini = a.sd / 'emuMMC' / 'emummc.ini'
    if not ini.is_file() or not reg.is_dir() or 'path=emuMMC/SD00' not in ini.read_text(errors='replace').splitlines():
        return '2 targets', 'no emuMMC Nintendo folder'
    if not nand.is_file() or FAIL == 'probe':
        return '3 emuMMC NAND', 'cannot mount'
    try:
        if nand.stat().st_size > 1024 * 1024 or not isinstance(read(nand).get('applications'), list):
            return '3 emuMMC NAND', 'invalid fixture'
    except (ValueError, OSError, AttributeError):
        return '3 emuMMC NAND', 'cannot mount'


def inspect_packages(a):
    rows = []
    stream = a.stream
    if stream:        # `inspect ready` (the card is let go), then one `inspected <json>` per file, in order
        time.sleep(float(os.getenv('FAKE_NXSD_READY_DELAY', '0')))
        event('inspect-ready')
        say('inspect ready')
    for index, path in enumerate(a.nsp, 1):
        if not stream:
            say(f'inspect {index} {len(a.nsp)} {path.name}')
        else:
            time.sleep(float(os.getenv('FAKE_NXSD_INSPECT_DELAY', '0')))
        row = dict(file=str(path), ok=False, error='', titles=[])
        rows.append(row)
        try:
            package = read(path)
            if package.get('error') or not package['metas']:
                raise ValueError(package.get('error') or 'missing CNMT')
            for meta in package['metas']:
                content = meta['name'].encode()
                tid = meta.get('title_id', digest(content)[:16])
                size = len(content) + len(json.dumps(meta, sort_keys=True).encode())
                row['titles'].append(dict(title_id=tid, application_id=meta.get('application_id', tid),
                                          type={'Application': '0x80', 'Patch': '0x81', 'AddOnContent': '0x82'}.get(meta.get('type', 'Application'), '0x80'), version=meta.get('version', 0),
                                          size=meta.get('size', size)))
            row['ok'] = True
        except (OSError, ValueError, KeyError, TypeError) as error:
            row['error'] = 'File not found' if not path.exists() else str(error)
        if stream:
            event('inspected', file=path.name)
            say('inspected ' + json.dumps(row))
    if stream:
        return int(any(not row['ok'] for row in rows))
    write(a.out, dict(files=rows, allocation_unit=int(os.getenv('FAKE_NXSD_UNIT', '4096')),
                      card_free_bytes=int(os.getenv('FAKE_NXSD_FREE', str(1 << 42)))))
    return int(any(not row['ok'] for row in rows))


def progress(phase, items):
    """One line per content id, or FAKE_NXSD_STEPS lines inside every id (a big file moves all the time)."""
    steps = max(1, int(os.getenv('FAKE_NXSD_STEPS', '1')))
    total = sum(item['Size'] for item in items)
    done = 0
    for item in items:
        for k in range(1, steps + 1):
            say(f"progress {phase} {done + item['Size'] * k // steps} {total} {Path(item['path']).stem}")
        done += item['Size']


def stage(a, nand, failure):
    steps = ['S0 card setup', 'S1 snapshot', 'S2 parse NSP', 'S3 NCA files', 'S4 meta conversion',
             'S5 content meta db', 'S6 app records', 'S6b version stores', 'S7 tickets', 'S8 verify']
    skipped, written, apps, trash = [], [], [], []
    data = dict(nsp=[], plan=dict(skipped=skipped, apps=apps), ncas=dict(written=written),
                remove=dict(apps=[], trash=trash))
    step = steps[0]
    try:
        if failure:
            raise ValueError(failure[1])
        before = read(nand)
        write(a.work / 'before', before)
        step = steps[2]
        if FAIL == 'stage':
            raise ValueError('bad header')
        live = {x['title_id']: x for x in before['applications']}
        for tid in a.remove:
            if tid not in live:
                raise ValueError(f'--remove {tid}: no application record with this id')
            data['remove']['apps'].append(dict(app=tid, keys_removed=1, no_db_entry=[], kept_shared=[]))
            trash.extend(dict(id=i, dir=i[:2]) for i in live.pop(tid).get('ids', []))
        for tid in a.move:
            if tid not in live:
                raise ValueError(f'--move {tid}: no application record with this id')
        if a.move:
            data['move'] = dict(apps=a.move, ncas=[])
        titles = [t for t in before['titles'] if t['id'] not in a.remove]
        seen = set()
        for n in a.nsp:
            if read(n).get('fail_stage'):
                raise ValueError('bad header')
            if FAIL == 'refuse-file':
                say(f'{n.name}: invalid package header')
                return 2
            metas = read(n)['metas']
            if not metas:
                raise ValueError('missing CNMT')
            for meta in metas:
                content = meta['name'].encode()
                tid = meta.get('title_id', digest(content)[:16])
                version = meta.get('version', 0)
                if (tid, version) in seen:
                    raise ValueError('the same content meta is given twice')
                seen.add((tid, version))
                payloads = [content, json.dumps(meta, sort_keys=True).encode()]
                ids = [digest(b)[:32] for b in payloads]
                entries = [dict(Name=i + ext, Size=len(b), Role=role, ContentType=role, standard_crypto=True)
                           for i, b, ext, role in zip(ids, payloads, ['.nca', '.cnmt.nca'], ['content', 'meta'])]
                data['nsp'].append(dict(file=n.name, meta=entries[1]['Name'], title_id=tid, version=version,
                                        fail_apply=bool(meta.get('fail_apply')),
                                        type='0x80', ncas=entries, contents=[dict(id=ids[0], Size=len(content), type=1)]))
                if tid in live and live[tid].get('version_raw', 0) >= version:
                    skipped.append(f'{tid} v{version} already installed')
                    continue
                apps.append(dict(app=tid, existing=tid in live, V=version, records=1, added=1))
                live[tid] = dict(title_id=tid, name=meta['name'], version_raw=version, ids=ids)
                titles = [t for t in titles if t['id'] != tid]
                titles.append(dict(id=tid, version_raw=version, type='Application', total_size=sum(map(len, payloads))))
                for i, payload in zip(ids, payloads):
                    (a.work / i).write_bytes(payload)
                    written.append(dict(path=f'/registered/{i[:2]}/{i}.nca', Size=len(payload), parts=1))
        step = steps[3]
        if FAIL == 'stage-notok':
            raise ValueError('not enough free space')
        if not written and not a.remove and not a.move:
            data['nothing_to_do'] = True
        progress('stage', written)
        write(a.work / 'after', dict(before, applications=list(live.values()), titles=titles))
        failure = None
    except (OSError, ValueError, KeyError, TypeError) as error:
        failure = step, str(error)
    return report(a.work / 'stage-report.json', data, steps, failure)


def nca(reg, key):
    if not re.fullmatch('[0-9a-f]{32}', key):
        raise ValueError('invalid NCA id')
    return reg / key[:2] / (key + '.nca')


def change(a, nand, reg, trash):
    work = a.work
    root = str(a.sd.absolute())
    path = work / ('apply-manifest-' + re.sub('[^a-z0-9]+', '_', root.lower()).strip('_') + '.json')
    state = read(path) if path.is_file() else {}
    identity = str(nand.stat().st_ino)
    if state and (state['target_root'] != root or state['target_identity'] != identity):
        raise ValueError('manifest target identity does not match this card')
    if a.cmd == 'restore' and not state:
        say('no manifest for this target: ' + str(path))
        return 2
    if a.cmd == 'apply':
        report_data = read(work / 'stage-report.json')
        if report_data.get('all_ok') is not True:
            say('stage-report.json does not say all_ok: true; run stage again')
            return 2
        if report_data.get('nothing_to_do'):
            say('nothing to apply: every title was already installed')
            return 0
    before, after = work / 'before', work / 'after'
    current = nand.read_bytes()
    if a.cmd == 'restore' and a.plan:               # what a restore would do; nothing is touched
        if os.getenv('FAKE_NXSD_PLAN') == 'none':
            say("Unknown option '--plan'")
            return 2
        sizes = [(Path(f) / '00').stat().st_size if (Path(f) / '00').is_file() else 0 for f in state['created_nca_dirs']]
        say(f"PLAN restore delete folders={len(sizes)} files={len(sizes)} bytes={sum(sizes)}")
        say(f"PLAN restore put_back trash={len(state['trash_moves'])} replaced={len(state['replaced'])}")
        for name in state['changed_blocks']:
            say(f'PLAN restore save name={name} blocks=1')
        say(f"PLAN restore end steps={len(sizes) + len(state['trash_moves'] + state['replaced']) + 1}")
        return 0
    if a.cmd == 'restore':
        if state.get('restored'):
            say('already restored')
            return 0
        if state['save_hashes'] != {p.name: digest(p.read_bytes()) for p in (before, after)}:
            raise ValueError('staged images differ from the manifest')
        if not a.force and (FAIL == 'restore' or current not in (before.read_bytes(), after.read_bytes())):
            raise ValueError('a listed block matches neither before nor after; use --force to overwrite it')
        if not re.fullmatch('[0-9a-f]{32}', state['run_id']):
            raise ValueError('invalid manifest run ID')
        state['restoring'] = True
        write(path, state)
        run = trash / state['run_id']
        run.mkdir(parents=True, exist_ok=True)
        pending = run / 'PENDING'
        pending.touch()
        if FAIL == 'restore-partial':
            raise ValueError('restore interrupted')
        steps = len(state['created_nca_dirs']) + len(state['trash_moves'] + state['replaced']) + 1
        done_steps = 0

        deleted = 0
        total_bytes = sum((Path(f) / '00').stat().st_size for f in state['created_nca_dirs'] if (Path(f) / '00').is_file())

        def step(text, size=0):
            nonlocal done_steps, deleted
            done_steps += 1
            say(f'STEP {done_steps}/{steps} {text}')
            deleted += size
            if total_bytes:
                say(f'BYTES {deleted}/{total_bytes}')
            time.sleep(float(os.getenv('FAKE_NXSD_STEP_SLEEP', '0')))
        nand.write_bytes(before.read_bytes())
        step('restoring save save_124 (1 block(s))')
        for folder in state['created_nca_dirs']:
            step(f'deleting {folder} (0.0 GB)', (Path(folder) / '00').stat().st_size if (Path(folder) / '00').is_file() else 0)
            dest = nca(reg, Path(folder).stem)
            if dest.exists():
                shutil.rmtree(dest)
        for move in state['trash_moves'] + state['replaced']:
            key = Path(move['from']).stem
            saved, dest = nca(run / 'registered', key), nca(reg, key)
            step(f'moving back from trash {dest}')
            if saved.exists():
                if dest.exists():
                    shutil.rmtree(dest)
                saved.rename(dest)
                say('moved back from trash: ' + str(dest))
        del state['restoring']
        state['restored'] = True
        write(path, state)
        pending.unlink()
        for d in sorted(run.rglob('*'), reverse=True):
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()
        if not any(run.iterdir()):
            run.rmdir()
        if not any(trash.iterdir()):
            trash.rmdir()
    else:
        if state and not state.get('restored'):
            if state.get('restoring') or not state.get('finished') or current != after.read_bytes():
                raise ValueError('an earlier apply did not finish; run restore first')
            say(r'already applied: the target equals work\after and the manifest is complete')
            return 0
        if current != before.read_bytes():
            raise ValueError('target saves differ from work\\before')
        items = {Path(x['path']).stem for x in report_data['ncas']['written']}
        progress('check', report_data['ncas']['written'])
        if FAIL == 'space' or shutil.disk_usage(a.sd).free < sum((work / k).stat().st_size for k in items):
            raise ValueError('not enough free space')
        state = dict(started=True, run_id=uuid.uuid4().hex, target_root=root, target_identity=identity,
                     nintendo_dir=str(reg.parent.parent), created_nca_dirs=[], reused_nca_dirs=[],
                     trash_moves=[], replaced=[], changed_blocks={'save_124': [0]},
                     save_hashes={p.name: digest(p.read_bytes()) for p in (before, after)})
        run = trash / state['run_id']
        pending = run / 'PENDING'
        write(path, state)
        progress('write', report_data['ncas']['written'])
        keys_sorted = sorted(items | {x['id'] for x in report_data['remove']['trash']})
        say(f'PLAN apply write folders={len(items)} files={len(items)} bytes=0')
        say(f'PLAN apply end steps={len(keys_sorted)}')
        for n, key in enumerate(keys_sorted, 1):
            dest = nca(reg, key)
            say(f'STEP {n}/{len(keys_sorted)} {"writing" if key in items else "moving to trash"} {key}.nca to {dest}')
            time.sleep(float(os.getenv('FAKE_NXSD_STEP_SLEEP', '0')))
            if dest.exists():
                if key in items and (dest / '00').is_file() and digest((dest / '00').read_bytes())[:32] == key:
                    state['reused_nca_dirs'].append(str(dest))
                    say('present and valid, reused: ' + str(dest))
                    continue
                saved = nca(run / 'registered', key)
                saved.parent.mkdir(parents=True, exist_ok=True)
                pending.touch()
                if key in items:
                    say(f'replacing {dest}: SHA-256 does not match the content ID')
                state['replaced' if key in items else 'trash_moves'].append({'from': str(dest), 'to': str(saved)})
                write(path, state)
                dest.rename(saved)
                say('moved to trash: ' + str(dest))
            elif key in items:
                state['created_nca_dirs'].append(str(dest))
                write(path, state)
            if key in items:
                dest.mkdir(parents=True)
                shutil.copyfile(work / key, dest / '00')
                say('copied ' + str(dest))
                if digest((dest / '00').read_bytes())[:32] != key:
                    raise ValueError('NCA read-back did not match its content ID')
            if FAIL == 'apply' or any(n.get('fail_apply') for n in report_data['nsp']):
                raise ValueError('write failed (disk full)')
        # quick: sizes and the two ends of every file; full: everything is read back
        progress('verify', [dict(x, Size=min(x['Size'], 8)) for x in report_data['ncas']['written']]
                 if a.verify == 'quick' else report_data['ncas']['written'])
        nand.write_bytes(after.read_bytes())
        if nand.read_bytes() != after.read_bytes():
            raise ValueError('verification failed')
        state['finished'] = True
        write(path, state)
        pending.unlink(missing_ok=True)
    event('apply-end') if a.cmd == 'apply' else None
    say('Done. Use Safely remove to eject the card.')
    return 0


def main():
    if sys.argv[1] == 'prestage' and os.getenv('FAKE_NXSD_PRESTAGE') == 'old':   # an old build: not even logged
        say("Unknown command 'prestage'")
        return 2
    if len(sys.argv) > 1 and sys.argv[1] == 'preflight':      # FAKE_NXSD_PREFLIGHT: ok | fail | (unset: an old engine)
        mode = os.getenv('FAKE_NXSD_PREFLIGHT', '')
        if not mode:
            say("Unknown command 'preflight'")
            return 2
        if os.environ.get('FAKE_NXSD_LOG'):
            with appending(os.environ['FAKE_NXSD_LOG']) as log:
                log.write(json.dumps(sys.argv[1:]) + '\n')
        event('preflight')
        time.sleep(float(os.getenv('FAKE_NXSD_PREFLIGHT_DELAY', '0')))
        if mode == 'crash':                  # no PREFLIGHT line: a failure, never "an old engine"
            say('Unhandled exception. System.IO.IOException: the device is not ready')
            return 3
        if mode == 'fail':
            say('PREFLIGHT FAILED: prod.keys do not match this card (the NAND does not decrypt)')
            return 1
        say('PREFLIGHT OK')
        return 0
    if '--stream' in sys.argv and os.getenv('FAKE_NXSD_STREAM', 'ok') == 'old':     # an engine without --stream
        say('error: unrecognized arguments: --stream')
        return 2
    if os.environ.get('FAKE_NXSD_LOG'):
        with appending(os.environ['FAKE_NXSD_LOG']) as log:
            log.write(json.dumps(sys.argv[1:]) + '\n')
    if sys.argv[1] == 'dismiss':        # FAKE_NXSD_DISMISS: old | none | stale | clean | refused (default: close any open record)
        mode = os.getenv('FAKE_NXSD_DISMISS', '')
        if mode == 'old':
            say("Unknown command 'dismiss'")
            return 2
        if '--confirm-write' not in sys.argv:
            say('refusing to write: --confirm-write is required')
            return 2
        if mode == 'error':                # a lock held by another process, a read-only card, a corrupt manifest
            say('error: the card is read-only')
            return 1
        a = arguments()
        paths = list(a.work.glob('apply-manifest-*.json')) if a.work.is_dir() else []
        if mode == 'refused':
            say('DISMISS refused needs-restore 2 items differ from the saved state')
            return 3
        for path in paths:
            data = read(path)
            if not data.get('restored'):       # the engine moves it to a name that is NOT rollback data any more
                path.rename(path.with_name(f"dismissed-{path.stem}-{data.get('run_id', 'x')}.json"))
        say('DISMISS ' + (mode or ('clean before' if paths else 'none')))
        return 0
    if sys.argv[1] == 'pending':        # read-only: does THIS card need a restore? FAKE_NXSD_PENDING: old | none | stale | clean | needs-restore
        mode = os.getenv('FAKE_NXSD_PENDING', '')
        if mode == 'old':
            say("Unknown command 'pending'")
            return 2
        if mode == 'error':
            say('error: cannot read the manifest')
            return 1
        a = arguments()
        if not mode:
            open_ = [read(p) for p in a.work.glob('apply-manifest-*.json')] if a.work.is_dir() else []
            mode = 'needs-restore' if any(not s.get('restored') for s in open_) else 'none'
        say(f'PENDING {mode}' + ('' if mode == 'none' else f' {mode} reason from the card'))
        return 0
    if FAIL == 'refuse' and sys.argv[1] != 'inspect':
        say('refused: the card is in use')
        return 2
    a = arguments()
    if a.cmd == 'apply':
        event('apply-start')
    emu = a.sd / 'emuMMC' / 'SD00'
    nand, reg, trash = emu / 'eMMC' / '00', emu / 'Nintendo' / 'Contents' / 'registered', emu / 'nxsd-trash'
    failure = setup(a, nand, reg)
    if a.cmd == 'inspect':
        return inspect_packages(a)
    if a.cmd == 'probe':
        a.out.mkdir(parents=True, exist_ok=True)
        titles = {} if failure else read(nand)
        if FAIL == 'switchfs':
            titles = {'switchfs_error': 'SwitchFs needs a missing key'}
        steps = ['1 keys', '2 targets', '3 emuMMC NAND', '4 SD seed from emuMMC', '5 seed validation',
                 '6 titles', '7 SD content meta db', '8 ns app record db']
        data = {'titles': {'emuMMC': titles}}
        nand = os.environ.get('FAKE_NXSD_NAND', '')       # '' = an old engine without the field, 'null', or 'free,total'
        if nand:
            data['nand_user'] = None if nand == 'null' else dict(zip(('free', 'total'), map(int, nand.split(','))))
        return report(a.out / 'probe.json', data, steps, failure)
    if a.cmd == 'prestage':
        return prestage(a)
    if a.cmd == 'stage':
        if a.prestaged and os.getenv('FAKE_NXSD_BAD_PRESTAGED'):     # a prepared file was damaged on disk
            say('[failed] S9 prestaged parts: a prepared file does not match')
            return 1
        if a.prestaged:                       # the ready files are used by rename and the folder is removed
            ready = list(a.prestaged.glob('*')) if a.prestaged.is_dir() else []
            say(f'prestaged: {len(ready)} of {len(ready)} NCA files used' if ready else 'prestaged: not used (missing)')
            event('stage-prestaged', used=len(ready))
            shutil.rmtree(a.prestaged, ignore_errors=True)
        return stage(a, nand, failure)
    if failure:
        raise ValueError(failure[1])
    if a.cmd == 'purge-trash':
        if not trash.exists():
            say('no trash folder: ' + str(trash))
            return 0
        if any(trash.glob('*/PENDING')):
            raise ValueError('trash run is pending; restore or finish first')
        if not a.confirm_write:
            say('refusing to delete: --confirm-write is required')
            return 2
        shutil.rmtree(trash)
        say('deleted ' + str(trash))
        return 0
    return change(a, nand, reg, trash)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, OSError, KeyError) as error:
        say('InvalidDataException: ' + str(error))
        sys.exit(1)
