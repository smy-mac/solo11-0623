"""Command-line I/O and verified publication for PTIL v1."""
import argparse
from contextlib import contextmanager
import errno
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import select
import stat
import sys
from unicodedata import normalize
from time import monotonic

from . import (CodecError, DEFAULT, Limits, chunks, deadline, decode, encode,
               read_tile, require, tick, update, write_all)


def identity(info):
    return info.st_dev, info.st_ino


def inspect_target(target, sources):
    try:
        info = target.lstat()
    except FileNotFoundError:
        return
    require(stat.S_ISREG(info.st_mode), 'output-type')
    for source in sources:
        require(identity(info) != identity(os.fstat(source.fileno())), 'same-file')


def private(info, kind):
    return (kind(info.st_mode) and info.st_uid == os.geteuid() and
            stat.S_IMODE(info.st_mode) == (0o700 if kind is stat.S_ISDIR else 0o600))


def recover(stage):
    try:
        stage.mkdir(mode=0o700)
    except FileExistsError:
        require(private(stage.lstat(), stat.S_ISDIR), 'stage-type')
    require(all(entry.name == 'unpublished' for entry in stage.iterdir()), 'stage-type')
    temp = stage/'unpublished'
    try:
        info = temp.lstat()
    except FileNotFoundError:
        return temp
    require(private(info, stat.S_ISREG) and info.st_nlink == 1, 'stage-type')
    temp.unlink()
    return temp


def test_barrier(end):
    if os.environ.get('PTIL_TEST_BARRIER') != '1':
        return
    ready = int(os.environ['PTIL_TEST_READY_FD'])
    release = int(os.environ['PTIL_TEST_RELEASE_FD'])
    os.set_blocking(ready, False)
    os.set_blocking(release, False)
    require(os.write(ready, b'R') == 1, 'test-barrier')
    readable, _, _ = select.select([release], [], [], max(0, min(15, end-monotonic())))
    require(readable and os.read(release, 1) == b'G', 'test-barrier')


def publish(target, sources, produce, validate, limits, end):
    target = Path(target)
    parent = target.parent.resolve(strict=True)
    target = parent/target.name
    lock_name = normalize('NFD', target.name.casefold())
    require(lock_name and not lock_name.startswith('.ptil-v1-'), 'output-name')
    lock_key = sha256(os.fsencode(lock_name)).hexdigest()
    stage_key = sha256(os.fsencode(target.name)).hexdigest()
    dir_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        lock_fd = os.open(parent/f'.ptil-v1-{lock_key}.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW |
                          os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(lock_fd)
            require(private(info, stat.S_ISREG) and info.st_nlink == 1, 'lock-type')
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CodecError('output-busy') from None
            inspect_target(target, sources)
            stage = parent/f'.ptil-v1-{stage_key}.stage'
            temp = recover(stage)
            try:
                fd = os.open(temp, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, 'w+b', buffering=0) as stream:
                    result = produce(stream)
                    stream.seek(0)
                    validate(stream, result)
                    tick(end)
                    os.fsync(stream.fileno())
                test_barrier(end)
                tick(end)
                inspect_target(target, sources)
                os.replace(temp, target)
            except BaseException:
                temp.unlink(missing_ok=True)
                stage.rmdir()
                raise
            try:
                stage.rmdir()
            finally:
                try:
                    os.fsync(dir_fd)
                except OSError as exc:
                    raise CodecError('commit-unconfirmed') from exc
            return result
        finally:
            os.close(lock_fd)
    finally:
        os.close(dir_fd)


class DeadlineReader:
    def __init__(self, stream, end):
        self.stream = stream
        self.end = end
        self.offset = 0

    def fileno(self):
        return self.stream.fileno()

    def read(self, amount):
        while True:
            tick(self.end, self.offset)
            ready, _, _ = select.select([self.fileno()], [], [], max(0, self.end-monotonic()))
            require(ready, 'deadline', self.offset)
            try:
                data = os.read(self.fileno(), amount)
            except BlockingIOError:
                continue
            self.offset += len(data)
            return data


@contextmanager
def input_stream(path, end, regular=False):
    if path == '-':
        require(not regular, 'tile-file')
        yield DeadlineReader(sys.stdin, end)
        return
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), 'rb', buffering=0) as stream:
        if stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            yield stream
        else:
            require(not regular, 'tile-file')
            yield DeadlineReader(stream, end)


@contextmanager
def patch_stream(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        require(stat.S_ISREG(os.fstat(fd).st_mode), 'patch-file')
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, 'rb', buffering=0) as stream:
        yield stream


def execute_update(args, limits, end):
    with input_stream(args.input, end) as source, patch_stream(args.patch) as patch:
        def produce(output):
            result = update(source, output, (args.x, args.y, args.width, args.height),
                            patch, limits=limits, end=end)
            result['staged_bytes'] = os.fstat(output.fileno()).st_size
            return result

        def validate(output, result):
            decoded = decode(output, limits=limits, end=end)
            require(all(result[key] == value for key, value in decoded.items()), 'staged-frame')

        return publish(args.output, (source, patch), produce, validate, limits, end)


def execute(args, limits=DEFAULT):
    end = deadline(limits, None)
    if args.action == 'update':
        return execute_update(args, limits, end)
    with input_stream(args.input, end, args.action == 'tile') as source:
        if args.action == 'verify':
            return dict(**decode(source, limits=limits, end=end), verification='full')

        def produce(output):
            if args.action == 'encode':
                return encode(chunks(source, limits, end), output, args.width, args.height,
                              args.mode, args.stride, limits=limits, end=end)
            if args.action == 'decode':
                return dict(**decode(source, output, limits=limits, end=end), verification='full')
            raw, result = read_tile(source, args.x, args.y, limits=limits, end=end)
            write_all(output, raw, limits, end)
            return result

        def validate(output, result):
            if args.action == 'encode':
                decoded = decode(output, limits=limits, end=end)
                require(all(result[key] == value for key, value in decoded.items()), 'staged-frame')
                return
            digest = sha256()
            length = 0
            for chunk in chunks(output, limits, end):
                length += len(chunk)
                require(length <= result['bytes'], 'staged-pixels')
                digest.update(chunk)
            require(length == result['bytes'] and digest.hexdigest() == result['sha256'], 'staged-pixels')

        return publish(args.output, (source,), produce, validate, limits, end)


def main():
    parser = argparse.ArgumentParser(prog='python3 -B -m predictive_tile_container')
    actions = parser.add_subparsers(dest='action', required=True)
    for action in ('encode', 'decode', 'verify', 'tile', 'update'):
        command = actions.add_parser(action)
        command.add_argument('input')
        command.add_argument('--timeout', type=float, default=DEFAULT.seconds)
        if action != 'verify':
            command.add_argument('--output', required=True)
        if action == 'encode':
            command.add_argument('--width', type=int, required=True)
            command.add_argument('--height', type=int, required=True)
            command.add_argument('--mode', choices=('gray8', 'rgb8'), required=True)
            command.add_argument('--stride', type=int)
        if action == 'tile':
            command.add_argument('--x', type=int, required=True)
            command.add_argument('--y', type=int, required=True)
        if action == 'update':
            command.add_argument('--x', type=int, required=True)
            command.add_argument('--y', type=int, required=True)
            command.add_argument('--width', type=int, required=True)
            command.add_argument('--height', type=int, required=True)
            command.add_argument('--patch', required=True)
    args = parser.parse_args()
    try:
        result = execute(args, Limits(seconds=args.timeout))
    except CodecError as exc:
        print(json.dumps(dict(error=exc.category, offset=exc.offset)), file=sys.stderr)
        return 1
    except OSError as exc:
        category = 'output-type' if exc.errno == errno.ELOOP else 'io'
        print(json.dumps(dict(error=category, errno=exc.errno, offset=None)), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
