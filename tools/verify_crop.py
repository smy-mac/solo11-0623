#!/usr/bin/env python3
"""Offline executable regression for PTIL v1 rectangle crop export.

Runs the full unittest suite (including tests/test_crop.py damage, short-read
and SIGKILL/restart coverage), then the seed-314159 mixed workload exactly as
described for the crop acceptance: two independent forked processes, six images
each (two flat gray, two gradient RGB, two random RGB), 257x193 sources, crop
(190, 61, 67, 132) reaching the bottom-right corner.  One warmup round and
three measured rounds run in fresh work directories.  Every operation is judged
by returned source bytes and actual read ranges (budget 48,447 bytes max),
independent pixel equality, full crop verification and new-grid tile reads.

The final stdout line is the ``systems-crop-v1`` JSON report.
"""
import argparse
from hashlib import sha256
import io
import json
import math
import os
import platform
import random
import select
import shutil
import signal
import statistics
import struct
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))

import predictive_tile_container as codec
from predictive_tile_container.__main__ import execute, publish
import verify_baseline as vb

SEED = vb.SEED
WIDTH, HEIGHT = vb.WIDTH, vb.HEIGHT
CROP_X, CROP_Y, CROP_W, CROP_H = 190, 61, 67, 132
CROP = (CROP_X, CROP_Y, CROP_W, CROP_H)
BUDGET_MAX = 48447
PYTHON = sys.executable or shutil.which('python3', path=os.defpath + ':/usr/local/bin')


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def runtime():
    return dict(machine=platform.node(), architecture=platform.machine(),
                execution_platform=platform.platform(), kernel=platform.system(),
                python=platform.python_version(), executable=PYTHON,
                cgroup_cpu_max=vb.file_text('/sys/fs/cgroup/cpu.max'),
                cgroup_memory_max=vb.file_text('/sys/fs/cgroup/memory.max'),
                module=str(Path(codec.__file__).resolve()))


def compile_sources(evidence):
    evidence['compiled'] = vb.compile_sources()


def test_suite(evidence):
    command = [PYTHON, '-B', '-m', 'unittest', 'discover', '-s', 'tests', '-v']
    result = dict(command=command)
    evidence['tests'] = result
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
            result.update(exit=proc.returncode,
                          stdout=stdout.decode(errors='replace'),
                          stderr=stderr.decode(errors='replace'))
    check(proc.returncode == 0, 'full test suite failed')
    for name in ('CropPixelTests', 'CropCliTests', 'CropDamageTests',
                 'CropPublicationTests'):
        check(name in result['stderr'] or name in result['stdout'],
              f'crop test class {name} missing from suite output')


class ReadTracker:
    """Wraps a regular file and records physical read ranges/requests."""

    def __init__(self, path):
        self._fh = open(path, 'rb', buffering=0)
        self.ranges = []
        self.returned = 0
        self.max_request = 0

    def fileno(self):
        return self._fh.fileno()

    def seekable(self):
        return True

    def seek(self, offset, whence=os.SEEK_SET):
        return self._fh.seek(offset, whence)

    def read(self, amount):
        self.max_request = max(self.max_request, amount)
        start = self._fh.tell()
        data = self._fh.read(amount)
        self.ranges.append((start, start + len(data)))
        self.returned += len(data)
        return data

    def merged_ranges(self):
        return merge_intervals(self.ranges)

    def close(self):
        self._fh.close()


def merge_intervals(intervals):
    ordered = sorted((int(a), int(b)) for a, b in intervals if b > a)
    merged = []
    for start, stop in ordered:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], stop))
        else:
            merged.append((start, stop))
    return merged


def crop_expected_pixels(tight, details):
    channels = 1 if details['mode'] == 'gray8' else 3
    row = WIDTH * channels
    return b''.join(tight[(CROP_Y + iy) * row + CROP_X * channels:
                          (CROP_Y + iy) * row + (CROP_X + CROP_W) * channels]
                    for iy in range(CROP_H))


def crop_tile_expected(crop_pixels, channels, tx, ty):
    bx, by = tx * 32, ty * 32
    bw, bh = min(32, CROP_W - bx), min(32, CROP_H - by)
    row = CROP_W * channels
    return b''.join(crop_pixels[(by + iy) * row + bx * channels:
                                (by + iy) * row + (bx + bw) * channels]
                    for iy in range(bh))


def allowed_read_ranges(frame):
    """Canonical allowed source ranges for the headline crop, from the spec."""
    channels = frame[5]
    w, h, count = struct.unpack_from('<III', frame, 8)
    check(channels in (1, 3) and (w, h) == (WIDTH, HEIGHT), 'unexpected seed geometry')
    tail_at = len(frame) - 76
    d, n = struct.unpack_from('<QI', frame, tail_at)
    check(n == 12 * ((h + 31) // 32) + 16 * count, 'bad directory size')
    directory = frame[d:d + n]
    intervals = [(0, 20), (tail_at, len(frame)), (d, d + n)]
    pos = 0
    for ty in range((h + 31) // 32):
        _row, columns, _size = struct.unpack_from('<III', directory, pos)
        pos += 12
        for tx in range(columns):
            _column, offset, span = struct.unpack_from('<IQI', directory, pos)
            pos += 16
            bw = min(32, w - 32 * tx)
            bh = min(32, h - 32 * ty)
            bx, by = 32 * tx, 32 * ty
            if CROP_X < bx + bw and CROP_X + CROP_W > bx and \
                    CROP_Y < by + bh and CROP_Y + CROP_H > by:
                intervals.append((offset, offset + span))
    return merge_intervals(intervals)


def run_one_crop(path, tight, details, worker, index):
    frame_path = path.with_suffix('.ptil')
    crop_path = path.with_name(f'{path.stem}.crop.ptil')
    limits = codec.Limits(chunk=details['io_chunk'])
    end = codec.deadline(limits, None)
    tracker = ReadTracker(frame_path)
    box = {}
    try:
        def produce(stream):
            encoded, report = codec.export_crop(
                tracker, stream, CROP_X, CROP_Y, CROP_W, CROP_H,
                limits=limits, end=end)
            box['report'] = report
            box['encoded'] = encoded
            return dict(**encoded, source_verification=report)

        def validate(stream, result):
            decoded = codec.decode(stream, limits=limits, end=end)
            for key in ('width', 'height', 'mode', 'tiles', 'bytes', 'sha256'):
                check(decoded[key] == result[key], f'staged crop {key} mismatch')
            result['crop_verification'] = 'full'

        publish(str(crop_path), tracker, produce, validate, limits, end)

        expected = crop_expected_pixels(tight, details)
        crop_bytes = crop_path.read_bytes()
        decoded = codec.decode(io.BytesIO(crop_bytes), limits=limits)
        pixels_ok = decoded['sha256'] == sha256(expected).hexdigest() and \
            decoded['bytes'] == len(expected)
        check(pixels_ok, f'crop pixel mismatch worker={worker} index={index}')

        tile_checks = []
        with open(crop_path, 'rb', buffering=0) as cf:
            for ty in range((CROP_H + 31) // 32):
                for tx in range((CROP_W + 31) // 32):
                    raw, info = codec.read_tile(cf, tx, ty, limits=limits)
                    want = crop_tile_expected(expected, 1 if details['mode'] == 'gray8' else 3,
                                              tx, ty)
                    ok = raw == want and (info['width'], info['height']) == (
                        min(32, CROP_W - 32 * tx), min(32, CROP_H - 32 * ty))
                    tile_checks.append(dict(tx=tx, ty=ty, ok=ok, bytes=len(raw)))
                    check(ok, f'crop tile mismatch {tx},{ty}')

        frame = frame_path.read_bytes()
        ranges_match = tracker.merged_ranges() == allowed_read_ranges(frame)
        check(ranges_match,
              f'read range mismatch worker={worker} index={index}: '
              f'{tracker.merged_ranges()} != {allowed_read_ranges(frame)}')
        request_cap_ok = tracker.max_request <= limits.chunk <= 65536
        check(request_cap_ok, 'read request exceeded chunk cap')
        read_bytes = tracker.returned
        report_bytes = box['report']['read_bytes']
        check(read_bytes == report_bytes, 'tracker/report byte accounting mismatch')
        budget_ok = read_bytes <= BUDGET_MAX
        check(budget_ok, f'read budget exceeded: {read_bytes} > {BUDGET_MAX}')
        if details['category'] == 'random':
            check(read_bytes == BUDGET_MAX,
                  f'random crop budget not exactly {BUDGET_MAX}: {read_bytes}')
        return dict(worker=worker, index=index, category=details['category'],
                    seed=details['seed'], mode=details['mode'],
                    source_bytes=len(frame), crop_bytes=len(crop_bytes),
                    intersecting_tiles=box['report']['intersecting_tiles'],
                    checked_tiles=box['report']['checked_tiles'],
                    read_bytes=read_bytes, report_read_bytes=report_bytes,
                    max_request=tracker.max_request, request_cap=limits.chunk,
                    ranges_match=ranges_match, request_cap_ok=request_cap_ok,
                    budget_ok=budget_ok, exact_budget=(read_bytes == BUDGET_MAX),
                    pixels_ok=pixels_ok, tile_checks=tile_checks,
                    crop_sha256=decoded['sha256'])
    finally:
        tracker.close()


def crop_job(worker, round_folder):
    inputs = vb.fixtures(round_folder / str(worker), worker)
    ops = []
    for index, (path, tight, _tile, details) in enumerate(inputs):
        frame_path = path.with_suffix('.ptil')
        limits = codec.Limits(chunk=details['io_chunk'])
        encoded = execute(SimpleNamespace(
            action='encode', input=str(path), output=frame_path,
            width=WIDTH, height=HEIGHT, mode=details['mode'],
            stride=details['stride']), limits)
        check(encoded['sha256'] == details['tight_sha256'], 'source encode summary mismatch')
        ops.append(run_one_crop(path, tight, details, worker, index))
    return dict(worker=worker, completed=time.monotonic(), ops=ops)


def crop_child(worker, round_folder, descriptors, log_path):
    gate_read, gate_write, ready_read, ready_write = descriptors
    os.close(gate_write)
    os.close(ready_read)
    with log_path.open('w') as out, (log_path.with_suffix('.err')).open('w') as err:
        sys.stdout, sys.stderr = out, err
        try:
            os.write(ready_write, b'R')
            os.close(ready_write)
            check(bool(select.select([gate_read], [], [], 120)[0]), 'start barrier deadline')
            check(os.read(gate_read, 1) == b'G', 'start barrier closed')
            os.close(gate_read)
            print(json.dumps(crop_job(worker, round_folder)), flush=True)
            code = 0
        except BaseException:
            traceback.print_exc()
            code = 1
        finally:
            out.flush()
            err.flush()
    os._exit(code)


def rss_kib(usage):
    return usage.ru_maxrss if platform.system() == 'Linux' else usage.ru_maxrss / 1024


def run_round(root, index, evidence):
    folder = root / f'round-{index}'
    folder.mkdir(parents=True, exist_ok=True)
    end = time.monotonic() + 180
    gate_read, gate_write = os.pipe()
    ready_read, ready_write = os.pipe()
    descriptors = (gate_read, gate_write, ready_read, ready_write)
    live = {}
    workloads = []
    try:
        for worker in range(2):
            log_path = folder / f'worker-{worker}.stdout'
            pid = os.fork()
            if pid == 0:
                try:
                    crop_child(worker, folder, descriptors, log_path)
                finally:
                    os._exit(1)
            status = dict(pid=pid, worker=worker, log=str(log_path))
            workloads.append(status)
            live[pid] = status
        ready = b''
        while len(ready) < 2:
            check(bool(select.select([ready_read], [], [], max(0, end - time.monotonic()))[0]),
                  'worker readiness deadline')
            ready += os.read(ready_read, 2 - len(ready))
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
                    check(status['exit'] == 0, f'crop worker {pid} failed')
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
    elapsed = time.monotonic() - start
    workers_result = []
    all_ops = []
    for status in workloads:
        log = Path(status['log'])
        result = json.loads(log.read_text())
        err_log = log.with_suffix('.err')
        status['stderr'] = err_log.read_text(errors='replace') if err_log.exists() else ''
        check(not status['stderr'].strip(), f"worker {status['worker']} stderr: {status['stderr'][-2000:]}")
        workers_result.append(status)
        all_ops.extend(result['ops'])
    check(len(all_ops) == 12, f'expected 12 crop ops, got {len(all_ops)}')
    max_read = max(op['read_bytes'] for op in all_ops)
    random_reads = [op['read_bytes'] for op in all_ops if op['category'] == 'random']
    round_record = dict(round=index, warmup=index == 0, seconds=elapsed,
                        workers=workers_result, operations=all_ops,
                        max_read_bytes=max_read,
                        random_read_bytes=[min(random_reads), max(random_reads)],
                        all_ranges_match=all(op['ranges_match'] for op in all_ops),
                        all_pixels_ok=all(op['pixels_ok'] and all(t['ok'] for t in op['tile_checks'])
                                           for op in all_ops),
                        all_request_caps_ok=all(op['request_cap_ok'] for op in all_ops))
    check(round_record['all_ranges_match'], 'range verification failed')
    check(round_record['all_pixels_ok'], 'pixel/tile verification failed')
    check(round_record['all_request_caps_ok'], 'request cap failed')
    check(max_read <= BUDGET_MAX, 'headline read budget exceeded')
    check(set(random_reads) == {BUDGET_MAX}, 'random crops must return exactly 48447 bytes')
    evidence['rounds'].append(round_record)
    return round_record


def damage_spot_checks(evidence):
    """Direct corruption-parity checks executed by the regression tool itself."""
    checks = []
    with tempfile.TemporaryDirectory(prefix='ptil-crop-damage-tool-') as temp:
        root = Path(temp)
        tight = random.Random(SEED + 4).randbytes(WIDTH * HEIGHT * 3)
        source = root / 'random.ptil'
        with open(source, 'wb') as encoder_out:
            codec.encode((tight[i:i + 13] for i in range(0, len(tight), 13)),
                          encoder_out, WIDTH, HEIGHT, 'rgb8', WIDTH * 3)
        frame = source.read_bytes()
        expected = crop_expected_pixels(tight, dict(mode='rgb8'))

        def crop_with(reader_path, rect=CROP):
            reader = ReadTracker(reader_path)
            out = io.BytesIO()
            try:
                summary, report = codec.export_crop(reader, out, *rect)
                return summary, report, reader
            finally:
                reader.close()

        # 1. Non-intersecting payload corruption is tolerated.
        layout = parse_layout_like(frame)['entries']
        off, span = next((o, s) for tx, ty, _c, o, s in layout if (tx, ty) == (0, 0))
        bad = bytearray(frame)
        bad[off + 13] ^= 0xFF
        bad_path = root / 'other.ptil'
        bad_path.write_bytes(bad)
        summary, _report, tracker = crop_with(bad_path)
        checks.append(dict(name='corrupt-nonintersecting-payload-tolerated',
                          passed=summary['sha256'] == sha256(expected).hexdigest(),
                          read_bytes=tracker.returned))

        # 2. Full-container hash corruption is tolerated.
        bad = bytearray(frame)
        bad[-1] ^= 1
        bad_path = root / 'framehash.ptil'
        bad_path.write_bytes(bad)
        summary, _report, tracker = crop_with(bad_path)
        checks.append(dict(name='corrupt-full-container-hash-tolerated',
                          passed=summary['sha256'] == sha256(expected).hexdigest(),
                          read_bytes=tracker.returned))

        # 3. Intersecting CRC error matches read_tile diagnostics.
        off51, span51 = next((o, s) for tx, ty, _c, o, s in layout if (tx, ty) == (5, 1))
        bad = bytearray(frame)
        bad[off51 + 13] ^= 1
        bad_path = root / 'crc.ptil'
        bad_path.write_bytes(bad)
        crop_err = tile_err = None
        reader = ReadTracker(bad_path)
        try:
            codec.export_crop(reader, io.BytesIO(), *CROP)
        except codec.CodecError as exc:
            crop_err = [exc.category, exc.offset]
        finally:
            reader.close()
        reader = ReadTracker(bad_path)
        try:
            codec.read_tile(reader, 5, 1)
        except codec.CodecError as exc:
            tile_err = [exc.category, exc.offset]
        finally:
            reader.close()
        checks.append(dict(name='intersecting-crc-diagnostic-parity',
                          passed=crop_err == tile_err == ['crc', off51 + span51 - 4],
                          crop_error=crop_err, tile_error=tile_err))

        # 4. A valid index over an overlapping directory is rejected by crop
        #    exactly as by tile, even though the mutated entry is non-intersecting.
        small = oracle_frame_matrix_33_1()
        small_path = root / 'small.ptil'
        small_path.write_bytes(small)
        small_layout = parse_layout_like(small)
        d = small_layout['d']
        bad = bytearray(small)
        struct.pack_into('<Q', bad, d + 16, d)  # entry 0 offset points at directory
        resign_index_only(bad)
        bad_small = root / 'dir-overlap.ptil'
        bad_small.write_bytes(bad)
        rect = (32, 0, 1, 1)  # intersects only tile column 1
        reader = ReadTracker(bad_small)
        try:
            try:
                codec.export_crop(reader, io.BytesIO(), *rect)
                crop_err = None
            except codec.CodecError as exc:
                crop_err = [exc.category, exc.offset]
        finally:
            reader.close()
        reader = ReadTracker(bad_small)
        try:
            try:
                codec.read_tile(reader, 1, 0)
                tile_err = None
            except codec.CodecError as exc:
                tile_err = [exc.category, exc.offset]
        finally:
            reader.close()
        checks.append(dict(name='directory-overlap-rejected-with-tile-parity',
                          passed=crop_err == tile_err == ['directory-offset', d + 16],
                          crop_error=crop_err, tile_error=tile_err))
    evidence['crop_checks'] = checks
    check(all(c['passed'] for c in checks), f"crop spot checks failed: {checks}")


def oracle_frame_matrix_33_1():
    """Independent oracle frame for a 33x1 gray matrix (same model as tests)."""
    sys.path.insert(0, str(ROOT / 'tests'))
    import oracle
    image = [[tuple((x * 3 + y * 7 + c * 90) % 256 for c in range(1))
              for x in range(33)] for y in range(1)]
    return oracle.frame(image)


def resign_index_only(data):
    tail = len(data) - 76
    start, size = struct.unpack_from('<QI', data, tail)
    data[tail + 12:tail + 44] = sha256(
        data[:20] + data[start:start + size] + data[tail:tail + 12]).digest()
    return data


def parse_layout_like(frame):
    tail_at = len(frame) - 76
    d, n = struct.unpack_from('<QI', frame, tail_at)
    h = struct.unpack_from('<I', frame, 12)[0]
    directory = frame[d:d + n]
    entries = []
    pos = 0
    for ty in range((h + 31) // 32):
        _row, columns, _size = struct.unpack_from('<III', directory, pos)
        pos += 12
        for tx in range(columns):
            column, offset, span = struct.unpack_from('<IQI', directory, pos)
            pos += 16
            entries.append((tx, ty, column, offset, span))
    return dict(d=d, n=n, tail_at=tail_at, entries=entries)


def timeout(*_):
    raise TimeoutError('600-second crop regression deadline')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--report-dir', type=Path)
    args = parser.parse_args()
    evidence = dict(command=[PYTHON, '-B', 'tools/verify_crop.py', *sys.argv[1:]],
                    runtime=runtime(), rounds=[], crop_checks=[])
    report = dict(kind='systems-crop-v1',
                  workload=dict(records=12, concurrency=2, warmup=1, repetitions=3,
                                seed=SEED, width=WIDTH, height=HEIGHT,
                                crop=dict(x=CROP_X, y=CROP_Y, width=CROP_W, height=CROP_H),
                                budget_max_bytes=BUDGET_MAX,
                                categories=list(vb.CATEGORIES)),
                  checks=[], measurements=[], evidence=evidence)
    status = 0
    report_dir = args.report_dir or Path(tempfile.mkdtemp(prefix='ptil-crop-report-'))
    signal.signal(signal.SIGALRM, timeout)
    signal.alarm(600)
    try:
        check(PYTHON and Path(codec.__file__).resolve().is_relative_to(ROOT), 'codec import path')
        compile_sources(evidence)
        test_suite(evidence)
        report['checks'].append(dict(name='full unittest suite (codec + crop regressions)', passed=True))
        damage_spot_checks(evidence)
        report['checks'].append(dict(name='corruption tolerance, scope and diagnostic parity', passed=True))
        with tempfile.TemporaryDirectory(prefix='ptil-crop-work-') as temp:
            root = Path(temp)
            for index in range(4):
                run_round(root, index, evidence)
        timed = evidence['rounds'][1:]
        check(len(timed) == 3, 'expected three measured rounds')
        max_reads = [r['max_read_bytes'] for r in timed]
        rss = [w['peak_rss_kib'] for r in timed for w in r['workers']]
        check(all(math.isfinite(v) and v > 0 for v in rss), 'invalid worker RSS')
        evidence['rss_scope'] = 'wait4 ru_maxrss, six timed worker lifetimes per round, KiB'
        report['measurements'] = [
            dict(name='max_source_read_bytes', value=max(max_reads), unit='bytes',
                 limit=BUDGET_MAX),
            dict(name='median_round_seconds', value=statistics.median(r['seconds'] for r in timed),
                 unit='s'),
            dict(name='peak_rss', value=max(rss), unit='KiB'),
        ]
        report['checks'].extend([
            dict(name='seed mixed workload pixels and new-grid tile reads', passed=True),
            dict(name='read ranges exactly header/tail/directory/intersecting records', passed=True),
            dict(name='read budget <= 48447 bytes per export (random RGB exactly 48447)', passed=True),
            dict(name='two independent processes, one warmup + three measured fresh rounds', passed=True),
        ])
    except Exception as exc:
        status = 1
        report['checks'].append(dict(name=str(exc) or type(exc).__name__, passed=False))
        evidence['failure'] = traceback.format_exc()
    finally:
        signal.alarm(0)
    evidence['exit'] = status
    output = json.dumps(report, sort_keys=True, allow_nan=False)
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir / 'crop-report.json').write_text(output + '\n')
    (report_dir / 'crop-report.sha256').write_text(
        sha256((output + '\n').encode()).hexdigest() + '  crop-report.json\n')
    print(output)
    return status


if __name__ == '__main__':
    sys.exit(main())
