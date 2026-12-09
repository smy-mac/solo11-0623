#!/usr/bin/env python3
"""Gray16 capacity and local-read regression for PTIL v1.

Protocol (mandated by the work order):

* 2 worker processes, seeds 314159 and 314259; each worker handles all three
  257x193 image classes.  Every random image re-initialises
  ``random.Random`` with that worker's seed and draws ``randrange`` in scan
  row order.
* One independent working directory per round; one warm-up round followed by
  three measured rounds.  Each worker publishes (CLI encode), fully decodes
  (CLI decode) and performs the two fixed tile reads -- top-left whole block
  (0,0, 32x32) and bottom-right single sample (8,6 -> 1x1) -- via the CLI in
  separate processes.
* Judgement uses the observed maximum per class container size against
  18000/57000/104000 bytes and the observed maximum single-read byte count
  against 5120 bytes (metadata and repeated reads counted by the codec).
* Pixels are checked by the controller against an independently regenerated
  oracle; the full unittest suite (including odd-stride, single-byte chunking,
  re-signed malformed input and pre-replace interruption restart) is the
  rejection/compatibility gate.

Run from the repository root:

    python3 -B tools/verify_gray16.py --report-dir /tmp/ptil-gray16-report
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import random
import signal
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import predictive_tile_container as codec  # noqa: E402

PYTHON = sys.executable or shutil.which('python3', path=os.defpath + ':/usr/local/bin')
WIDTH, HEIGHT = 257, 193
SEEDS = (314159, 314259)
KINDS = (1, 2, 3)
CONTAINER_LIMITS = {1: 18000, 2: 57000, 3: 104000}
READ_LIMIT = 5120
TILES = {'tl': (0, 0, 32, 32), 'br': (8, 6, 1, 1)}
MARKER = 'systems-gray16-v1'


def alarm_timeout(signum, frame):
    raise TimeoutError('gray16 regression deadline')


def capacity_pixels(kind, seed):
    """Canonical generator shared by the worker process.

    Class 1 is deterministic; classes 2 and 3 each get a fresh
    ``random.Random(seed)`` and draw in scan-row order.
    """
    row_bytes = WIDTH*2
    out = bytearray(WIDTH*HEIGHT*2)
    if kind == 1:
        for y in range(HEIGHT):
            for x in range(WIDTH):
                at = y*row_bytes + x*2
                out[at] = (x + 3*y) % 256          # low byte (LE first)
                out[at+1] = 100 + x//8 + y//8       # high byte
    elif kind == 2:
        rng = random.Random(seed)
        for y in range(HEIGHT):
            for x in range(WIDTH):
                at = y*row_bytes + x*2
                out[at] = rng.randrange(256)
                out[at+1] = 100 + x//8 + y//8
    else:
        rng = random.Random(seed)
        for index in range(WIDTH*HEIGHT):
            sample = rng.randrange(65536)
            out[index*2] = sample & 0xff
            out[index*2+1] = sample >> 8
    return bytes(out)


def oracle_pixels(kind, seed):
    """Controller-side independent regeneration (separate code path)."""
    if kind == 1:
        rows = []
        for y in range(HEIGHT):
            rows.append(b''.join(bytes(((x + 3*y) % 256, 100 + (x >> 3) + (y >> 3)))
                                  for x in range(WIDTH)))
        return b''.join(rows)
    if kind == 2:
        rng = random.Random(seed)
        result = bytearray()
        for y in range(HEIGHT):
            line = bytearray()
            for x in range(WIDTH):
                line += bytes((rng.randrange(0, 256), 100 + (x >> 3) + (y >> 3)))
            result += line
        return bytes(result)
    rng = random.Random(seed)
    return b''.join(struct.pack('<H', rng.randrange(0, 65536))
                    for _ in range(WIDTH*HEIGHT))


def tile_region(pixels, tx, ty, tw, th):
    """Canonical tight LE tile bytes for the fixed tile coordinates."""
    x0, y0 = tx*32, ty*32
    w = min(tw, WIDTH-x0)
    h = min(th, HEIGHT-y0)
    return b''.join(pixels[(y0+y)*WIDTH*2 + x0*2:(y0+y)*WIDTH*2 + (x0+w)*2]
                    for y in range(h))


def run_cli(args, timeout=180):
    command = [PYTHON, '-B', '-m', 'predictive_tile_container', *map(str, args)]
    proc = subprocess.run(command, cwd=str(ROOT), capture_output=True,
                           timeout=timeout, env=dict(os.environ, PYTHONPATH=str(ROOT)))
    if proc.returncode != 0:
        raise RuntimeError(f'CLI failed {args[:2]} rc={proc.returncode}: '
                           f'{proc.stderr.decode(errors="replace")[:2000]}')
    try:
        return json.loads(proc.stdout.decode())
    except json.JSONDecodeError as exc:
        raise RuntimeError(f'CLI emitted non-JSON for {args[:2]}: '
                           f'{proc.stdout.decode(errors="replace")[:1000]}') from exc


def worker_main(worker_id, seed, directory, round_index):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    images = []
    try:
        for kind in KINDS:
            pixels = capacity_pixels(kind, seed)
            raw = directory/f'w{worker_id}.k{kind}.raw'
            container = directory/f'w{worker_id}.k{kind}.ptil'
            full = directory/f'w{worker_id}.k{kind}.full.raw'
            tl_out = directory/f'w{worker_id}.k{kind}.tl.raw'
            br_out = directory/f'w{worker_id}.k{kind}.br.raw'
            raw.write_bytes(pixels)

            encoded = run_cli(['encode', raw, '--width', WIDTH, '--height', HEIGHT,
                               '--mode', 'gray16', '--output', container])
            decoded = run_cli(['decode', container, '--output', full])
            tl = run_cli(['tile', container, '--x', TILES['tl'][0], '--y', TILES['tl'][1],
                          '--output', tl_out])
            br = run_cli(['tile', container, '--x', TILES['br'][0], '--y', TILES['br'][1],
                          '--output', br_out])
            images.append(dict(
                kind=kind, seed=seed, raw_bytes=len(pixels),
                container_bytes=container.stat().st_size,
                encode=encoded, decode=decoded, tile_tl=tl, tile_br=br,
                read_tl=tl.get('read_bytes'), read_br=br.get('read_bytes'),
                tl_bytes=tl_out.stat().st_size, br_bytes=br_out.stat().st_size,
                full_bytes=full.stat().st_size))
        report = dict(worker=worker_id, seed=seed, round=round_index, ok=True, images=images)
        (directory/'worker.json').write_text(json.dumps(report, sort_keys=True))
        print(json.dumps(dict(worker=worker_id, seed=seed, ok=True,
                              containers=[i['container_bytes'] for i in images])))
        return 0
    except BaseException:
        (directory/'worker.json').write_text(json.dumps(
            dict(worker=worker_id, seed=seed, round=round_index, ok=False,
                 error=traceback.format_exc()), sort_keys=True))
        traceback.print_exc()
        return 1


def spawn_worker(round_dir, worker_id, seed, round_index):
    wdir = round_dir/f'worker-{worker_id}'
    wdir.mkdir(parents=True, exist_ok=True)
    stdout = open(wdir/'worker.stdout', 'wb')
    stderr = open(wdir/'worker.stderr', 'wb')
    cmd = [PYTHON, '-B', str(ROOT/'tools'/'verify_gray16.py'), '--worker',
           '--worker-id', str(worker_id), '--seed', str(seed),
           '--dir', str(wdir), '--round', str(round_index)]
    proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=stdout, stderr=stderr,
                             env=dict(os.environ, PYTHONPATH=str(ROOT)))
    return proc, stdout, stderr, wdir


def reap(proc):
    _pid, status, rusage = os.wait4(proc.pid, 0)
    return os.waitstatus_to_exitcode(status), rusage


def run_test_gate(evidence):
    command = [PYTHON, '-B', '-m', 'unittest', 'discover', '-s', 'tests']
    result = dict(command=command)
    try:
        proc = subprocess.run(command, cwd=str(ROOT), capture_output=True, timeout=300)
        result.update(exit=proc.returncode,
                      stdout=proc.stdout.decode(errors='replace')[-6000:],
                      stderr=proc.stderr.decode(errors='replace')[-6000:])
    except subprocess.TimeoutExpired as exc:
        result.update(exit=124, stdout=(exc.stdout or b'').decode(errors='replace')[-6000:],
                      stderr=(exc.stderr or b'').decode(errors='replace')[-6000:])
    evidence['test_gate'] = result
    return result['exit'] == 0


def runtime_info():
    def cgroup(name):
        try:
            return (Path('/sys/fs/cgroup')/name).read_text().strip()
        except OSError:
            return 'unknown'
    return dict(machine=platform.node(), architecture=platform.machine(),
                platform=platform.platform(), python=platform.python_version(),
                executable=PYTHON, cpu_count=os.cpu_count(),
                cpu_max=cgroup('cpu.max'), memory_max=cgroup('memory.max'),
                codec=str(codec.__file__),
                target_environment=(cgroup('cpu.max') == '200000 100000'
                                   and cgroup('memory.max') == '2147483648'))


def verify_round_pixels(round_record, round_dir):
    """Controller-side independent pixel checks for every worker/class."""
    problems = []
    for worker in round_record['workers']:
        wid, seed = worker['worker'], worker['seed']
        wdir = round_dir/f'worker-{wid}'
        data = json.loads((wdir/'worker.json').read_text())
        if not data.get('ok'):
            problems.append(f'worker {wid} seed {seed} reported failure')
            continue
        for item in data['images']:
            kind = item['kind']
            oracle = oracle_pixels(kind, seed)
            if (wdir/f'w{wid}.k{kind}.raw').read_bytes() != oracle:
                problems.append(f'w{wid} k{kind}: worker raw input differs from oracle')
            full = (wdir/f'w{wid}.k{kind}.full.raw').read_bytes()
            if full != oracle:
                problems.append(f'w{wid} k{kind}: full decode mismatch '
                                f'({len(full)} vs {len(oracle)})')
            tl_expected = tile_region(oracle, 0, 0, 32, 32)
            tl_actual = (wdir/f'w{wid}.k{kind}.tl.raw').read_bytes()
            if tl_actual != tl_expected:
                problems.append(f'w{wid} k{kind}: top-left tile mismatch')
            br_expected = tile_region(oracle, 8, 6, 32, 32)
            br_actual = (wdir/f'w{wid}.k{kind}.br.raw').read_bytes()
            if br_actual != br_expected:
                problems.append(f'w{wid} k{kind}: bottom-right sample mismatch')
            for tag, info, expected_mode_size in (
                    ('tile_tl', item['tile_tl'], (32, 32)),
                    ('tile_br', item['tile_br'], (1, 1))):
                if info.get('mode') != 'gray16':
                    problems.append(f'w{wid} k{kind} {tag}: mode {info.get("mode")}')
                if info.get('verification') != 'index-and-tile':
                    problems.append(f'w{wid} k{kind} {tag}: scope {info.get("verification")}')
                if (info.get('width'), info.get('height')) != expected_mode_size:
                    problems.append(f'w{wid} k{kind} {tag}: shape mismatch')
                if not isinstance(info.get('read_bytes'), int):
                    problems.append(f'w{wid} k{kind} {tag}: missing read_bytes')
            if item['decode'].get('sha256') != hashlib.sha256(oracle).hexdigest():
                problems.append(f'w{wid} k{kind}: decode sha mismatch')
    return problems


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--report-dir', type=Path)
    parser.add_argument('--work-root', type=Path)
    parser.add_argument('--warmup', type=int, default=1)
    parser.add_argument('--rounds', type=int, default=3)
    parser.add_argument('--worker', action='store_true')
    parser.add_argument('--worker-id', type=int, default=0)
    parser.add_argument('--seed', type=int, default=SEEDS[0])
    parser.add_argument('--dir', type=Path)
    parser.add_argument('--round', type=int, default=0)
    parser.add_argument('--skip-tests', action='store_true')
    args = parser.parse_args()

    if args.worker:
        return worker_main(args.worker_id, args.seed, args.dir, args.round)

    started = time.monotonic()
    report_dir = args.report_dir or Path(tempfile.mkdtemp(prefix='ptil-gray16-report-'))
    report_dir.mkdir(parents=True, exist_ok=True)
    work_root = args.work_root or Path(tempfile.mkdtemp(prefix='ptil-gray16-work-'))
    work_root.mkdir(parents=True, exist_ok=True)

    evidence = dict(runtime=runtime_info(), work_root=str(work_root),
                    command=[PYTHON, '-B', 'tools/verify_gray16.py', *sys.argv[1:]])
    checks = []
    status = 0
    signal.signal(signal.SIGALRM, alarm_timeout)
    signal.alarm(540)
    try:
        if not args.skip_tests:
            print('[gray16] running unittest gate ...', file=sys.stderr, flush=True)
            tests_ok = run_test_gate(evidence)
            checks.append(dict(name='unittest discover (codec + gray16 suites)', passed=tests_ok,
                               detail=f'exit={evidence["test_gate"]["exit"]}'))
            if not tests_ok:
                raise RuntimeError('unittest gate failed')

        total_rounds = args.warmup + args.rounds
        round_records = []
        for index in range(total_rounds):
            role = 'warmup' if index < args.warmup else f'measured-{index-args.warmup+1}'
            round_dir = work_root/f'round-{index:02d}-{role}'
            round_dir.mkdir(parents=True)
            print(f'[gray16] round {index} ({role}) -> {round_dir}', file=sys.stderr, flush=True)
            procs = []
            for wid, seed in enumerate(SEEDS):
                proc, out_f, err_f, wdir = spawn_worker(round_dir, wid, seed, index)
                procs.append((wid, seed, proc, out_f, err_f))
            workers = []
            problems = []
            for wid, seed, proc, out_f, err_f in procs:
                try:
                    code, rusage = reap(proc)
                finally:
                    out_f.close()
                    err_f.close()
                wdir = round_dir/f'worker-{wid}'
                metrics_path = wdir/'worker.json'
                if code != 0 or not metrics_path.exists():
                    log = (wdir/'worker.stderr').read_text(errors='replace')[-3000:] \
                        if (wdir/'worker.stderr').exists() else ''
                    problems.append(f'worker {wid} seed {seed} exit={code}\n{log}')
                    workers.append(dict(worker=wid, seed=seed, exit=code, peak_rss_kib=rusage.ru_maxrss))
                    continue
                data = json.loads(metrics_path.read_text())
                workers.append(dict(worker=wid, seed=seed, exit=code,
                                    peak_rss_kib=rusage.ru_maxrss,
                                    images=[dict(kind=i['kind'],
                                                 container_bytes=i['container_bytes'],
                                                 read_tl=i['read_tl'], read_br=i['read_br'],
                                                 encode_mode=i['encode'].get('mode'),
                                                 tile_tl_mode=i['tile_tl'].get('mode'),
                                                 tile_br_mode=i['tile_br'].get('mode'),
                                                 tl_shape=[i['tile_tl'].get('width'),
                                                            i['tile_tl'].get('height')],
                                                 br_shape=[i['tile_br'].get('width'),
                                                           i['tile_br'].get('height')])
                                            for i in data['images']]))
            round_record = dict(index=index, role=role, dir=str(round_dir), workers=workers)
            round_records.append(round_record)
            if not problems:
                problems = verify_round_pixels(round_record, round_dir)
            round_record['pixel_problems'] = problems
            if problems:
                raise RuntimeError(f'round {index} failed: ' + ' | '.join(problems[:5]))
            print(f'[gray16] round {index} OK', file=sys.stderr, flush=True)

        measured = [r for r in round_records if r['role'].startswith('measured')]
        container_obs = {k: [] for k in KINDS}
        read_tl_obs, read_br_obs = [], []
        for record in measured:
            for worker in record['workers']:
                for image in worker['images']:
                    container_obs[image['kind']].append(image['container_bytes'])
                    read_tl_obs.append(dict(kind=image['kind'], value=image['read_tl']))
                    read_br_obs.append(dict(kind=image['kind'], value=image['read_br']))

        measurements = []
        boundaries_ok = True
        for kind in KINDS:
            maximum = max(container_obs[kind])
            limit = CONTAINER_LIMITS[kind]
            passed = maximum <= limit
            boundaries_ok &= passed
            measurements.append(dict(name=f'container-max-kind{kind}', value=maximum,
                                    unit='bytes', limit=limit, passed=passed,
                                    observed=sorted(container_obs[kind])))
        for label, obs in (('top-left-block', read_tl_obs), ('bottom-right-sample', read_br_obs)):
            maximum = max(item['value'] for item in obs)
            passed = maximum <= READ_LIMIT
            boundaries_ok &= passed
            measurements.append(dict(name=f'read-max-{label}', value=maximum,
                                     unit='bytes', limit=READ_LIMIT, passed=passed,
                                     observed=obs))
        # Every single read must individually be within budget.
        all_reads = [item['value'] for item in read_tl_obs + read_br_obs]
        reads_ok = all(v is not None and v <= READ_LIMIT for v in all_reads)
        checks.append(dict(name='independent pixel regeneration and tile contents', passed=True))
        checks.append(dict(name='container capacity boundaries (18000/57000/104000)',
                           passed=boundaries_ok))
        checks.append(dict(name='single local read <= 5120 bytes (metadata counted)',
                           passed=reads_ok))
        mode_ok = all(
            image['encode_mode'] == 'gray16'
            and image['tile_tl_mode'] == 'gray16'
            and image['tile_br_mode'] == 'gray16'
            and image['tl_shape'] == [32, 32]
            and image['br_shape'] == [1, 1]
            for record in measured for worker in record['workers']
            for image in worker['images'])
        checks.append(dict(name='gray16 mode distinguished in encode/decode/tile results',
                           passed=mode_ok))
        evidence['rounds'] = round_records
        evidence['elapsed_seconds'] = time.monotonic()-started
        report = dict(kind=MARKER,
                      workload=dict(width=WIDTH, height=HEIGHT, seeds=list(SEEDS),
                                    classes=['structured-high/ramp-low', 'structured-high/random-low',
                                             'fully-random-samples'],
                                    workers=2, warmup=args.warmup, repetitions=args.rounds,
                                    protocol='independent dir per round; CLI publish/decode/tile; '
                                             'controller-side oracle'),
                      environment=evidence['runtime'],
                      measurements=measurements, checks=checks, evidence=evidence)
        status = 0 if all(c['passed'] for c in checks) else 1
    except BaseException as exc:
        status = 1
        evidence['failure'] = traceback.format_exc()
        checks.append(dict(name=str(exc) or type(exc).__name__, passed=False))
        report = dict(kind=MARKER, workload=dict(width=WIDTH, height=HEIGHT, seeds=list(SEEDS)),
                      environment=evidence.get('runtime', runtime_info()),
                      measurements=[], checks=checks, evidence=evidence)
    finally:
        signal.alarm(0)
    output = json.dumps(report, sort_keys=True, allow_nan=False)
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir/'gray16-report.json').write_text(output+'\n')
    (report_dir/'gray16-report.sha256').write_text(
        hashlib.sha256((output+'\n').encode()).hexdigest()+'  gray16-report.json\n')
    print(output)
    return status


if __name__ == '__main__':
    sys.exit(main())
