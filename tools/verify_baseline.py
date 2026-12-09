#!/usr/bin/env python3
"""Offline build, integration tests and directly supervised codec workloads."""
import argparse
from hashlib import sha256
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
import struct
import subprocess
import sys
import tempfile
import time
import traceback
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import predictive_tile_container as codec
from predictive_tile_container.__main__ import execute

SEED = 314159
WIDTH, HEIGHT = 257, 193
CATEGORIES = ('flat', 'flat', 'gradient', 'gradient', 'random', 'random')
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
            stdout, stderr = proc.communicate(timeout=120)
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


def fixtures(folder, worker):
    folder.mkdir()
    result = []
    for index, category in enumerate(CATEGORIES):
        seed = SEED + 100*worker + index
        channels = 1 if category == 'flat' else 3
        size = WIDTH*HEIGHT*channels
        if category == 'flat':
            tight = bytes([37, 201][index:index+1])*size
        elif category == 'gradient':
            tight = bytes(((3+index)*x+(5+index)*y+83*c) % 256
                          for y in range(HEIGHT) for x in range(WIDTH) for c in range(3))
        else:
            tight = random.Random(seed).randbytes(size)
        row = WIDTH*channels
        pad = b'\xc7\x91\xfe' if index % 2 else b''
        raw = b''.join(tight[i:i+row]+pad for i in range(0, size, row)) if pad else tight
        path = folder/f'{index}.input'
        path.write_bytes(raw)
        tile = b''.join(tight[y*row+256*channels:(y+1)*row] for y in range(192, HEIGHT))
        details = dict(category=category, seed=seed, tight_bytes=size, input_bytes=len(raw),
                       input_sha256=sha256(raw).hexdigest(), tight_sha256=sha256(tight).hexdigest(),
                       stride=row+len(pad), mode='gray8' if channels == 1 else 'rgb8',
                       io_chunk=random.Random(seed+1000).randint(4096, 16384))
        result.append((path, tight, tile, details))
    return result


def job(worker, inputs):
    results = []
    for path, _, _, details in inputs:
        frame = path.with_suffix('.ptil')
        full = path.with_suffix('.full')
        tile = path.with_suffix('.tile')
        limits = codec.Limits(chunk=details['io_chunk'])
        encoded = execute(SimpleNamespace(action='encode', input=str(path), output=frame,
                                         width=WIDTH, height=HEIGHT, mode=details['mode'],
                                         stride=details['stride']), limits)
        decoded = execute(SimpleNamespace(action='decode', input=str(frame), output=full), limits)
        local = execute(SimpleNamespace(action='tile', input=str(frame), output=tile, x=8, y=6), limits)
        results.append(dict(encode=encoded, decode=decoded, tile=local))
    return dict(worker=worker, completed=time.monotonic(), images=results)


def child(worker, inputs, descriptors, folder):
    gate_read, gate_write, ready_read, ready_write = descriptors
    os.close(gate_write)
    os.close(ready_read)
    with (folder/f'{worker}.stdout').open('w') as out, (folder/f'{worker}.stderr').open('w') as err:
        sys.stdout, sys.stderr = out, err
        try:
            os.write(ready_write, b'R')
            os.close(ready_write)
            check(bool(select.select([gate_read], [], [], 120)[0]), 'start barrier deadline')
            check(os.read(gate_read, 1) == b'G', 'start barrier closed')
            os.close(gate_read)
            print(json.dumps(job(worker, inputs)), flush=True)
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
    end = time.monotonic()+120
    inputs = [fixtures(folder/str(worker), worker) for worker in range(2)]
    evidence['inputs'] = [[item[3] for item in group] for group in inputs]
    gate_read, gate_write = os.pipe()
    ready_read, ready_write = os.pipe()
    descriptors = (gate_read, gate_write, ready_read, ready_write)
    live = {}
    workloads = evidence['workers'] = []
    try:
        for worker, group in enumerate(inputs):
            pid = os.fork()
            if pid == 0:
                try:
                    child(worker, group, descriptors, folder)
                finally:
                    os._exit(1)
            status = dict(pid=pid, worker=worker, entry='tools/verify_baseline.py:job')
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
                    status.update(exit=os.waitstatus_to_exitcode(exit_status), peak_rss_kib=rss_kib(usage))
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
    categories = {name: dict(tight_bytes=0, payload_bytes=0, container_bytes=0, raw_tiles=0)
                  for name in set(CATEGORIES)}
    for status, group in zip(workloads, inputs):
        result = json.loads(status['stdout'])
        check(len(result['images']) == len(group), 'incomplete worker result')
        completed.append(result['completed'])
        for (path, tight, tile, details), output in zip(group, result['images']):
            check(path.with_suffix('.full').read_bytes() == tight, 'full pixel mismatch')
            check(path.with_suffix('.tile').read_bytes() == tile, 'local pixel mismatch')
            check(output['decode']['sha256'] == details['tight_sha256'], 'canonical summary mismatch')
            check(output['tile']['verification'] == 'index-and-tile', 'local scope mismatch')
            container = path.with_suffix('.ptil').read_bytes()
            totals = categories[details['category']]
            offset = 20
            for _ in range(((WIDTH+31)//32)*((HEIGHT+31)//32)):
                mode, size = struct.unpack_from('<BI', container, offset+8)
                totals['payload_bytes'] += size
                totals['raw_tiles'] += int(mode == 0)
                offset += 17+size
            totals['container_bytes'] += len(container)
            totals['tight_bytes'] += len(tight)
    for totals in categories.values():
        totals['payload_ratio'] = totals['payload_bytes']/totals['tight_bytes']
        totals['container_ratio'] = totals['container_bytes']/totals['tight_bytes']
    check(categories['flat']['container_ratio'] < 1, 'flat images did not compress')
    check(categories['random']['raw_tiles'] > 0, 'random raw path missing')
    elapsed = max(completed)-start
    check(0 < elapsed <= 120 and time.monotonic() < end, 'round budget')
    evidence.update(seconds=elapsed, throughput=12/elapsed, categories=categories)


class CountingReader:
    """Unbuffered-reader wrapper counting bytes actually returned by the archive."""
    def __init__(self, stream):
        self.stream = stream
        self.bytes = 0
        self.requests = 0

    def seekable(self):
        return self.stream.seekable()

    def seek(self, offset):
        return self.stream.seek(offset)

    def fileno(self):
        return self.stream.fileno()

    def read(self, amount):
        data = self.stream.read(amount)
        self.bytes += len(data)
        self.requests += 1
        return data


def tile_region(tight, x, y):
    width, height = min(32, WIDTH-32*x), min(32, HEIGHT-32*y)
    row, left = WIDTH*3, 32*x*3
    return b''.join(tight[(32*y+line)*row+left:(32*y+line)*row+left+width*3]
                    for line in range(height))


def resign_container(data):
    tail = len(data)-76
    start, size = struct.unpack_from('<QI', data, tail)
    data[tail+12:tail+44] = sha256(data[:20]+data[start:start+size]+data[tail:tail+12]).digest()
    data[-32:] = sha256(data[:-32]).digest()
    return data


def expect_codec_error(action):
    try:
        action()
    except codec.CodecError as exc:
        return exc.category, exc.offset
    raise RuntimeError('damaged container accepted')


def archive_probe(folder, evidence):
    """Reusable-archive checks: read budget, malformed continuation, version swap."""
    folder.mkdir()
    probe = evidence['archive_probe'] = dict(budget=350000, pixel_seed=314263,
                                             shuffle_seed=SEED, width=WIDTH, height=HEIGHT)
    columns, rows = (WIDTH+31)//32, (HEIGHT+31)//32
    first = random.Random(314263).randbytes(WIDTH*HEIGHT*3)
    second = random.Random(314264).randbytes(WIDTH*HEIGHT*3)
    raw_path = folder/'archive.input'
    frame_path = folder/'archive.ptil'

    def publish(tight):
        raw_path.write_bytes(tight)
        return execute(SimpleNamespace(action='encode', input=str(raw_path), output=str(frame_path),
                                       width=WIDTH, height=HEIGHT, mode='rgb8', stride=None))

    publish(first)
    probe['container_bytes'] = frame_path.stat().st_size
    order = [(x, y) for y in range(rows) for x in range(columns)]
    random.Random(SEED).shuffle(order)
    queries = order+[(0, 0)]*64
    probe['queries_per_round'] = len(queries)
    rounds = []
    for index in range(4):
        with open(frame_path, 'rb', buffering=0) as stream:
            counter = CountingReader(stream)
            with codec.Archive(counter) as archive:
                for x, y in queries:
                    raw, summary = archive.read_tile(x, y)
                    check(raw == tile_region(first, x, y), 'archive pixel mismatch')
                    check((summary['width'], summary['height']) ==
                          (min(32, WIDTH-32*x), min(32, HEIGHT-32*y)), 'archive edge mismatch')
                    check(summary['verification'] == 'index-and-tile', 'archive scope mismatch')
        rounds.append(dict(warmup=index == 0, bytes=counter.bytes, requests=counter.requests))
    probe['rounds'] = rounds
    timed = [item['bytes'] for item in rounds[1:]]
    check(len(timed) == 3 and max(timed) <= probe['budget'], 'archive read budget exceeded')

    pristine = frame_path.read_bytes()
    start, = struct.unpack_from('<Q', pristine, len(pristine)-76)
    tail_at = len(pristine)-76
    group = 12+columns*16

    def entry_at(x, y):
        at = start+y*group+12+x*16
        column, offset, span = struct.unpack_from('<IQI', pristine, at)
        check(column == x, 'directory layout mismatch')
        return offset, span

    damaged = bytearray(pristine)
    offset, _ = entry_at(5, 3)
    damaged[offset+17] ^= 1
    damaged_path = folder/'damaged.ptil'
    damaged_path.write_bytes(bytes(damaged))
    with open(damaged_path, 'rb', buffering=0) as stream:
        expected = expect_codec_error(lambda: codec.read_tile(stream, 5, 3))
    check(expected[0] == 'crc', 'damaged payload did not fail CRC')
    with open(damaged_path, 'rb', buffering=0) as stream:
        with codec.Archive(stream) as archive:
            check(expect_codec_error(lambda: archive.read_tile(5, 3)) == expected,
                  'archive tile error mismatch')
            check(archive.read_tile(0, 0)[0] == tile_region(first, 0, 0),
                  'archive did not recover after tile error')
    probe['tile_error'] = dict(category=expected[0], offset=expected[1])

    at = start+3*group+12+5*16
    for category, field_at, form, value in [('directory-column', at, '<I', 6),
                                            ('directory-offset', at+4, '<Q', 0),
                                            ('directory-span', at+12, '<I', 2**32-1),
                                            ('footer-offset', tail_at, '<Q', 2**40)]:
        bad = bytearray(pristine)
        struct.pack_into(form, bad, field_at, value)
        path = folder/f'{category}.ptil'
        path.write_bytes(bytes(resign_container(bad)))
        with open(path, 'rb', buffering=0) as stream:
            check(expect_codec_error(lambda: codec.Archive(stream))[0] == category,
                  f'{category} not rejected at open')
    probe['resigned_index_cases'] = 4

    with open(frame_path, 'rb', buffering=0) as old_stream:
        old = codec.Archive(old_stream)
        check(old.read_tile(0, 0)[0] == tile_region(first, 0, 0), 'pre-swap pixel mismatch')
        publish(second)
        check(frame_path.stat().st_size == probe['container_bytes'], 'version lengths differ')
        swapped = 0
        with open(frame_path, 'rb', buffering=0) as new_stream:
            new = codec.Archive(new_stream)
            for x, y in queries:
                check(old.read_tile(x, y)[0] == tile_region(first, x, y),
                      'old handle crossed version')
                check(new.read_tile(x, y)[0] == tile_region(second, x, y),
                      'new handle missed version')
                swapped += 2
            new.close()
        old.close()
    probe['version_swap_queries'] = swapped
    return max(timed)


def timeout(*_):
    raise TimeoutError('600-second baseline deadline')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--report-dir', type=Path)
    args = parser.parse_args()
    evidence = dict(command=['python3', '-B', 'tools/verify_baseline.py', *sys.argv[1:]],
                    runtime=runtime(), rounds=[])
    report = dict(kind='systems-baseline-v1', workload=dict(records=12, concurrency=2,
                  warmup=1, repetitions=3, seed=SEED, width=WIDTH, height=HEIGHT),
                  checks=[], measurements=[], evidence=evidence)
    status = 0
    report_dir = args.report_dir or Path(tempfile.mkdtemp(prefix='ptil-evidence-'))
    signal.signal(signal.SIGALRM, timeout)
    signal.alarm(600)
    try:
        check(PYTHON and Path(codec.__file__).resolve().is_relative_to(ROOT), 'codec import path')
        evidence['compiled'] = compile_sources()
        test_suite(evidence)
        report['checks'].extend(dict(name=name, passed=True) for name in
                                ('independent wire and pixel vectors', 'malformed input and session recovery',
                                 'same-target contention and SIGKILL restart for encode decode tile'))
        with tempfile.TemporaryDirectory(prefix='ptil-work-') as temp:
            for index in range(4):
                folder = Path(temp)/str(index)
                folder.mkdir()
                round_result = dict(warmup=index == 0)
                evidence['rounds'].append(round_result)
                run_round(folder, round_result)
            archive_bytes = archive_probe(Path(temp)/'archive-probe', evidence)
        report['workload']['inputs'] = evidence['rounds'][0]['inputs']
        report['checks'].append(dict(name='concurrent mixed workload and independently checked pixels', passed=True))
        report['checks'].extend(dict(name=name, passed=True) for name in
                                ('archive requery reads stay within 350000-byte budget',
                                 'archive continues after malformed tile and rejects resigned bad index',
                                 'archive handles stay on their published version'))
        timed = evidence['rounds'][1:]
        rss = [worker['peak_rss_kib'] for item in timed for worker in item['workers']]
        check(len(rss) == 6 and all(math.isfinite(v) and v > 0 for v in rss), 'invalid worker RSS')
        evidence['rss_scope'] = 'wait4 ru_maxrss, maximum of six timed worker lifetimes, normalized KiB'
        measurements = [('throughput', statistics.median(item['throughput'] for item in timed), 'images/s'),
                        ('peak_rss', max(rss), 'KiB'),
                        ('archive_read_bytes', archive_bytes, 'bytes')]
        check(all(math.isfinite(v) and v > 0 for _, v, _ in measurements), 'invalid measurement')
        report['measurements'] = [dict(name=name, value=value, unit=unit) for name, value, unit in measurements]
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
    (report_dir/'report.sha256').write_text(sha256((output+'\n').encode()).hexdigest()+'  report.json\n')
    print(output)
    return status


if __name__ == '__main__':
    sys.exit(main())
