#!/usr/bin/env python3
"""Offline build, integration tests and directly supervised update workloads."""
import argparse
from hashlib import sha256
import io
import json
import math
import os
from pathlib import Path
import platform
import random
import select
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import traceback
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT/'tests'))
import predictive_tile_container as codec
from predictive_tile_container.__main__ import execute
import oracle

SEED = 314159
WIDTH, HEIGHT = 257, 193
COLUMNS, ROWS = (WIDTH+31)//32, (HEIGHT+31)//32
STAGING_CAP = 8192
RECT = (246, 190, 11, 3)
PATCH = bytes((11+17*k) % 256 for k in range(99))
RECT2 = (240, 188, 11, 3)
PATCH2 = bytes((3+29*k) % 256 for k in range(99))
PYTHON = sys.executable or shutil.which('python3', path=os.defpath + ':/usr/local/bin')


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def file_text(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return 'unknown'


def runtime():
    return dict(machine=platform.node(), architecture=platform.machine(),
                execution_platform=platform.platform(), kernel=platform.system(),
                host_platform=os.environ.get('BASELINE_HOST_PLATFORM', 'unknown'),
                image=os.environ.get('BASELINE_IMAGE', 'unknown'),
                image_digest=os.environ.get('BASELINE_IMAGE_DIGEST', 'unknown'),
                python=platform.python_version(), executable=PYTHON,
                network_disabled=os.environ.get('CODEX_SANDBOX_NETWORK_DISABLED', 'unknown'),
                limits={name: file_text('/sys/fs/cgroup/'+name) for name in
                        ('cpu.max', 'memory.max', 'pids.max')},
                module=str(Path(codec.__file__).resolve()))


def compile_sources():
    compiled = []
    for folder in ('predictive_tile_container', 'tests', 'tools'):
        for path in sorted((ROOT/folder).glob('*.py')):
            compile(path.read_bytes(), str(path), 'exec')
            compiled.append(str(path.relative_to(ROOT)))
    return compiled


def test_suite(evidence):
    command = [PYTHON, '-B', '-m', 'unittest', 'discover', '-s', 'tests']
    result = dict(command=command)
    evidence['tests'] = result
    stdout = stderr = b''
    with subprocess.Popen(command, cwd=ROOT, start_new_session=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=180)
        except BaseException:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout, stderr = proc.communicate(timeout=5)
            raise
        finally:
            result.update(exit=proc.returncode, stdout=stdout.decode(errors='replace'),
                          stderr=stderr.decode(errors='replace'))
    check(proc.returncode == 0, 'full test suite failed')


def overlay(tight, rect, patch, channels):
    x, y, w, h = rect
    result = bytearray(tight)
    row = w*channels
    for r in range(h):
        at = ((y+r)*WIDTH+x)*channels
        result[at:at+row] = patch[r*row:(r+1)*row]
    return bytes(result)


def tile_indices(rect):
    x, y, w, h = rect
    return {ty*COLUMNS+tx for ty in range(y//32, (y+h-1)//32+1)
            for tx in range(x//32, (x+w-1)//32+1)}


def tile_bytes(tight, tx, ty, channels):
    w = min(32, WIDTH-32*tx)
    h = min(32, HEIGHT-32*ty)
    row = WIDTH*channels
    return b''.join(tight[(32*ty+r)*row+32*tx*channels:(32*ty+r)*row+(32*tx+w)*channels]
                    for r in range(h))


def plans(worker):
    """Deterministic seed-314159 mixed rasters with two overlapping update plans.

    Patterns keep best-mode residuals mostly zero so every operation stays
    within the staging cap: flat fields, sparse speckles and one constant
    block, patched by constant rectangles in gray8 and rgb8.
    """
    rng = random.Random(SEED+100*worker)
    result = []
    for index in range(6):
        channels = 1 if index % 2 == 0 else 3
        category = ('flat', 'speckle', 'block')[index//2]
        base_color = bytes(rng.randrange(256) for _ in range(channels))
        tight = bytearray(base_color*(WIDTH*HEIGHT))
        if category == 'speckle':
            for _ in range(25):
                sx = rng.randrange(WIDTH)
                sy = rng.randrange(HEIGHT)
                for c in range(channels):
                    tight[(sy*WIDTH+sx)*channels+c] = rng.randrange(256)
        elif category == 'block':
            bw = rng.randrange(40, 65)
            bh = rng.randrange(40, 65)
            bx = rng.randrange(WIDTH-bw+1)
            by = rng.randrange(HEIGHT-bh+1)
            color = bytes(rng.randrange(256) for _ in range(channels))
            for r in range(bh):
                at = ((by+r)*WIDTH+bx)*channels
                tight[at:at+bw*channels] = color*bw
        w = rng.randrange(33, 71)
        h = rng.randrange(33, 71)
        x = rng.randrange(WIDTH-w+1)
        y = rng.randrange(HEIGHT-h+1)
        patch = bytes(rng.randrange(256) for _ in range(channels))*(w*h)
        dx = 17 if x+17+w <= WIDTH else -17
        dy = 11 if y+11+h <= HEIGHT else -11
        patch2 = bytes(rng.randrange(256) for _ in range(channels))*(w*h)
        result.append(dict(index=index, channels=channels, category=category,
                           mode='gray8' if channels == 1 else 'rgb8', tight=bytes(tight),
                           rect=(x, y, w, h), patch=patch,
                           rect2=(x+dx, y+dy, w, h), patch2=patch2))
    return result


def small_sample():
    """257x193 all-zero RGB container with a third-party raw record at (2, 0)."""
    tight = bytes(WIDTH*HEIGHT*3)
    buffer = io.BytesIO()
    codec.encode((tight[i:i+65536] for i in range(0, len(tight), 65536)), buffer,
                 WIDTH, HEIGHT, 'rgb8')
    header, records = oracle.split(buffer.getvalue())
    records[2] = oracle.raw_record(2, 0, bytes(32*32*3))
    return oracle.assemble(header, records), tight


def update_args(original, rect, patch, output):
    x, y, w, h = rect
    return SimpleNamespace(action='update', input=str(original), x=x, y=y, width=w,
                           height=h, patch=str(patch), output=str(output))


def verify_product(container, original, rect, expected, tag):
    summary = codec.decode(io.BytesIO(container))
    check(summary['sha256'] == sha256(expected).hexdigest(), f'{tag} pixel digest')
    before = oracle.split(original)[1]
    after = oracle.split(container)[1]
    check(len(before) == len(after), f'{tag} tile count')
    changed = {i for i in range(len(before)) if before[i] != after[i]}
    check(changed == tile_indices(rect), f'{tag} untouched records')


def job(worker, folder):
    staged = []
    details = []
    sample = folder/'sample'
    sample.mkdir()
    original_bytes, tight0 = small_sample()
    original = sample/'original.ptil'
    original.write_bytes(original_bytes)
    patch = sample/'patch.bin'
    patch.write_bytes(PATCH)
    updated = sample/'updated.ptil'
    first = execute(update_args(original, RECT, patch, updated))
    staged.append(first['staged_bytes'])
    expected1 = overlay(tight0, RECT, PATCH, 3)
    check(first['staged_bytes'] <= STAGING_CAP, 'sample staging cap')
    verify_product(updated.read_bytes(), original_bytes, RECT, expected1, 'sample')
    corrupted = bytearray(original_bytes)
    corrupted[-32] ^= 1
    bad = sample/'bad-tail.ptil'
    bad.write_bytes(corrupted)
    rejected = sample/'rejected.ptil'
    try:
        execute(update_args(bad, RECT, patch, rejected))
        check(False, 'corrupt original accepted')
    except codec.CodecError as exc:
        check((exc.category, exc.offset) == ('frame-sha256', len(corrupted)-32),
              'bad-tail rejection')
    check(not rejected.exists(), 'rejected target exists')
    patch2 = sample/'patch2.bin'
    patch2.write_bytes(PATCH2)
    updated2 = sample/'updated2.ptil'
    second = execute(update_args(updated, RECT2, patch2, updated2))
    staged.append(second['staged_bytes'])
    expected2 = overlay(expected1, RECT2, PATCH2, 3)
    check(second['staged_bytes'] <= STAGING_CAP, 'sample overlap staging cap')
    verify_product(updated2.read_bytes(), updated.read_bytes(), RECT2, expected2,
                   'sample-overlap')
    details.append(dict(sample='zero-rgb', mode='rgb8',
                        staged=[first['staged_bytes'], second['staged_bytes']]))
    for plan in plans(worker):
        item = folder/f"mixed{plan['index']}"
        item.mkdir()
        raw = item/'input.raw'
        raw.write_bytes(plan['tight'])
        source = item/'original.ptil'
        execute(SimpleNamespace(action='encode', input=str(raw), output=str(source),
                                width=WIDTH, height=HEIGHT, mode=plan['mode'], stride=None))
        patch = item/'patch.bin'
        patch.write_bytes(plan['patch'])
        updated = item/'updated.ptil'
        first = execute(update_args(source, plan['rect'], patch, updated))
        staged.append(first['staged_bytes'])
        expected1 = overlay(plan['tight'], plan['rect'], plan['patch'], plan['channels'])
        check(first['staged_bytes'] <= STAGING_CAP, 'mixed staging cap')
        verify_product(updated.read_bytes(), source.read_bytes(), plan['rect'], expected1,
                       'mixed')
        decoded = item/'decoded.raw'
        execute(SimpleNamespace(action='decode', input=str(updated), output=str(decoded)))
        check(decoded.read_bytes() == expected1, 'mixed decoded pixels')
        touched = tile_indices(plan['rect'])
        cx = (plan['rect'][0]+plan['rect'][2]//2)//32
        cy = (plan['rect'][1]+plan['rect'][3]//2)//32
        check(cy*COLUMNS+cx in touched, 'touched tile pick')
        picks = [(cx, cy)]
        later = [i for i in range(COLUMNS*ROWS) if i not in touched and i > min(touched)]
        if later:
            picks.append((max(later) % COLUMNS, max(later) // COLUMNS))
        for tx, ty in picks:
            out = item/f'tile-{tx}-{ty}.raw'
            execute(SimpleNamespace(action='tile', input=str(updated), output=str(out),
                                    x=tx, y=ty))
            check(out.read_bytes() == tile_bytes(expected1, tx, ty, plan['channels']),
                  'mixed tile pixels')
        patch2 = item/'patch2.bin'
        patch2.write_bytes(plan['patch2'])
        updated2 = item/'updated2.ptil'
        second = execute(update_args(updated, plan['rect2'], patch2, updated2))
        staged.append(second['staged_bytes'])
        expected2 = overlay(expected1, plan['rect2'], plan['patch2'], plan['channels'])
        check(second['staged_bytes'] <= STAGING_CAP, 'mixed overlap staging cap')
        verify_product(updated2.read_bytes(), updated.read_bytes(), plan['rect2'], expected2,
                       'mixed-overlap')
        details.append(dict(sample=f"mixed{plan['index']}", category=plan['category'],
                            mode=plan['mode'],
                            staged=[first['staged_bytes'], second['staged_bytes']]))
    return dict(worker=worker, completed=time.monotonic(), staged_max=max(staged),
                images=details)


def child(worker, folder, descriptors, logs):
    gate_read, gate_write, ready_read, ready_write = descriptors
    os.close(gate_write)
    os.close(ready_read)
    with (logs/f'{worker}.stdout').open('w') as out, (logs/f'{worker}.stderr').open('w') as err:
        sys.stdout, sys.stderr = out, err
        try:
            os.write(ready_write, b'R')
            os.close(ready_write)
            check(bool(select.select([gate_read], [], [], 120)[0]), 'start barrier deadline')
            check(os.read(gate_read, 1) == b'G', 'start barrier closed')
            os.close(gate_read)
            print(json.dumps(job(worker, folder)), flush=True)
            code = 0
        except BaseException:
            traceback.print_exc()
            code = 1
        finally:
            out.flush()
            err.flush()
    os._exit(code)


def rss_kib(usage):
    system = platform.system()
    check(system in ('Linux', 'Darwin'), 'unknown ru_maxrss unit')
    return usage.ru_maxrss / (1024 if system == 'Darwin' else 1)


def run_round(folder, evidence):
    end = time.monotonic()+240
    for worker in range(2):
        (folder/str(worker)).mkdir()
    gate_read, gate_write = os.pipe()
    ready_read, ready_write = os.pipe()
    descriptors = (gate_read, gate_write, ready_read, ready_write)
    live = {}
    workloads = evidence['workers'] = []
    try:
        for worker in range(2):
            pid = os.fork()
            if pid == 0:
                try:
                    child(worker, folder/str(worker), descriptors, folder)
                finally:
                    os._exit(1)
            status = dict(pid=pid, worker=worker, entry='tools/verify_update.py:job')
            workloads.append(status)
            live[pid] = status
        ready = b''
        while len(ready) < 2:
            check(bool(select.select([ready_read], [], [], max(0, end-time.monotonic()))[0]),
                  'worker readiness deadline')
            ready += os.read(ready_read, 2-len(ready))
        check(ready == b'RR', 'worker readiness protocol')
        start = time.monotonic()
        os.write(gate_write, b'GG')
        while live:
            check(time.monotonic() < end, 'round deadline')
            for pid, status in list(live.items()):
                seen, exit_status, usage = os.wait4(pid, os.WNOHANG)
                if seen:
                    del live[pid]
                    status.update(exit=os.waitstatus_to_exitcode(exit_status),
                                  peak_rss_kib=rss_kib(usage))
                    check(status['exit'] == 0, f'worker {pid} failed')
            if live:
                time.sleep(0.01)
    finally:
        for fd in descriptors:
            os.close(fd)
        for pid in live:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for pid, status in live.items():
            _, exit_status, _ = os.wait4(pid, 0)
            status['exit'] = os.waitstatus_to_exitcode(exit_status)
        for status in workloads:
            for stream in ('stdout', 'stderr'):
                log = folder/f"{status['worker']}.{stream}"
                status[stream] = log.read_text(errors='replace') if log.exists() else ''
    completed = []
    staged_values = []
    for worker, status in enumerate(workloads):
        result = json.loads(status['stdout'])
        check(result['worker'] == worker and len(result['images']) == 7, 'worker result')
        completed.append(result['completed'])
        staged_values.append(result['staged_max'])
        wdir = folder/str(worker)
        check(not list(wdir.rglob('*.stage')), 'stage leftovers')
        sample = wdir/'sample'
        check(not (sample/'rejected.ptil').exists(), 'rejected target exists')
        tight0 = bytes(WIDTH*HEIGHT*3)
        expected1 = overlay(tight0, RECT, PATCH, 3)
        expected2 = overlay(expected1, RECT2, PATCH2, 3)
        original_bytes = (sample/'original.ptil').read_bytes()
        product = (sample/'updated.ptil').read_bytes()
        verify_product(product, original_bytes, RECT, expected1, 'controller-sample')
        verify_product((sample/'updated2.ptil').read_bytes(), product, RECT2, expected2,
                       'controller-sample-overlap')
        with open(sample/'updated.ptil', 'rb') as stream:
            raw, local = codec.read_tile(stream, 8, 6)
        check(raw == tile_bytes(expected1, 8, 6, 3), 'controller sample tile')
        check(local['verification'] == 'index-and-tile', 'controller sample tile scope')
        for plan in plans(worker):
            item = wdir/f"mixed{plan['index']}"
            expected1 = overlay(plan['tight'], plan['rect'], plan['patch'], plan['channels'])
            expected2 = overlay(expected1, plan['rect2'], plan['patch2'], plan['channels'])
            product = (item/'updated.ptil').read_bytes()
            verify_product(product, (item/'original.ptil').read_bytes(), plan['rect'],
                           expected1, 'controller-mixed')
            verify_product((item/'updated2.ptil').read_bytes(), product, plan['rect2'],
                           expected2, 'controller-mixed-overlap')
            check((item/'decoded.raw').read_bytes() == expected1, 'controller decoded pixels')
            touched = tile_indices(plan['rect'])
            later = [i for i in range(COLUMNS*ROWS) if i not in touched and i > min(touched)]
            if later:
                tx, ty = max(later) % COLUMNS, max(later) // COLUMNS
                with open(item/'updated.ptil', 'rb') as stream:
                    raw, local = codec.read_tile(stream, tx, ty)
                check(raw == tile_bytes(expected1, tx, ty, plan['channels']),
                      'controller local tile')
                check(local['verification'] == 'index-and-tile', 'controller local scope')
    elapsed = max(completed)-start
    check(0 < elapsed <= 240 and time.monotonic() < end, 'round budget')
    evidence.update(seconds=elapsed, updates=28, throughput=28/elapsed,
                    staged_max=max(staged_values))


def timeout(*_):
    raise TimeoutError('600-second update baseline deadline')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--report-dir', type=Path)
    args = parser.parse_args()
    evidence = dict(command=['python3', '-B', 'tools/verify_update.py', *sys.argv[1:]],
                    runtime=runtime(), rounds=[])
    report = dict(kind='systems-update-v1',
                  workload=dict(updates=28, concurrency=2, warmup=1, repetitions=3,
                                seed=SEED, width=WIDTH, height=HEIGHT,
                                staging_cap=STAGING_CAP),
                  checks=[], measurements=[], evidence=evidence)
    status = 0
    report_dir = args.report_dir or Path(tempfile.mkdtemp(prefix='ptil-update-evidence-'))
    signal.signal(signal.SIGALRM, timeout)
    signal.alarm(600)
    try:
        check(PYTHON and Path(codec.__file__).resolve().is_relative_to(ROOT),
              'codec import path')
        evidence['compiled'] = compile_sources()
        test_suite(evidence)
        report['checks'].append(dict(name='full test suite including update rejection, '
                                     'publication and SIGKILL restart', passed=True))
        with tempfile.TemporaryDirectory(prefix='ptil-update-work-') as temp:
            for index in range(4):
                folder = Path(temp)/str(index)
                folder.mkdir()
                round_result = dict(warmup=index == 0)
                evidence['rounds'].append(round_result)
                run_round(folder, round_result)
        report['checks'].append(dict(name='concurrent two-process update workload with '
                                     'independently checked pixels and untouched records',
                                     passed=True))
        timed = evidence['rounds'][1:]
        peak_staging = max(item['staged_max'] for item in timed)
        check(peak_staging <= STAGING_CAP, 'staging cap exceeded')
        report['checks'].append(dict(name='private staging within 8192 bytes on all '
                                     'measured rounds', passed=True))
        rss = [worker['peak_rss_kib'] for item in timed for worker in item['workers']]
        check(len(rss) == 6 and all(math.isfinite(v) and v > 0 for v in rss),
              'invalid worker RSS')
        evidence['rss_scope'] = 'wait4 ru_maxrss, maximum of six timed worker lifetimes, normalized KiB'
        evidence['staging_scope'] = ('per-operation private staging file logical length, '
                                     'maximum over three timed rounds and both workers')
        measurements = [('throughput', statistics.median(item['throughput'] for item in timed),
                         'updates/s'),
                        ('peak_staging', peak_staging, 'bytes'),
                        ('peak_rss', max(rss), 'KiB')]
        check(all(math.isfinite(v) and v > 0 for _, v, _ in measurements),
              'invalid measurement')
        report['measurements'] = [dict(name=name, value=value, unit=unit)
                                  for name, value, unit in measurements]
    except Exception as exc:
        status = 1
        report['checks'].append(dict(name=str(exc) or type(exc).__name__, passed=False))
        evidence['failure'] = traceback.format_exc()
    finally:
        signal.alarm(0)
    evidence['exit'] = status
    output = json.dumps(report, sort_keys=True, allow_nan=False)
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir/'report.json').write_text(output+'\n')
    (report_dir/'report.sha256').write_text(sha256((output+'\n').encode()).hexdigest() +
                                            '  report.json\n')
    print(output)
    return status


if __name__ == '__main__':
    sys.exit(main())
