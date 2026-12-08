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
        report['workload']['inputs'] = evidence['rounds'][0]['inputs']
        report['checks'].append(dict(name='concurrent mixed workload and independently checked pixels', passed=True))
        timed = evidence['rounds'][1:]
        rss = [worker['peak_rss_kib'] for item in timed for worker in item['workers']]
        check(len(rss) == 6 and all(math.isfinite(v) and v > 0 for v in rss), 'invalid worker RSS')
        evidence['rss_scope'] = 'wait4 ru_maxrss, maximum of six timed worker lifetimes, normalized KiB'
        measurements = [('throughput', statistics.median(item['throughput'] for item in timed), 'images/s'),
                        ('peak_rss', max(rss), 'KiB')]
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
