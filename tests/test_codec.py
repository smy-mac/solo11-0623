import hashlib
import io
import json
import os
from pathlib import Path
import random
import select
import signal
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest

import predictive_tile_container as ptil
from predictive_tile_container.__main__ import execute
import oracle

COMMAND = [sys.executable or shutil.which('python3', path=os.defpath + ':/usr/local/bin'), '-B', '-m', 'predictive_tile_container']
GOLDEN = bytes.fromhex(
    '5054494c01010000010000000100000001000000'
    '0000000000000000000100000025'
    'e2d478bf0000000001000000100000000000000014000000000000001200000026000000000000001c000000e87a4ce392c5f1e5f01dc5e3801fd0a99e54713558eec1bf82ef098aa4cab96535e1a4977dffb686dd435908c1171e2c8242ce777c9a892d93238fd5b096f781')


def matrix(w, h, channels):
    return [[tuple((x*3+y*7+c*90) % 256 for c in range(channels)) for x in range(w)] for y in range(h)]


def pixels(image):
    return bytes(value for row in image for pixel in row for value in pixel)


def encode(image, padding=b'', chunk=13, out=None):
    data = b''.join(pixels([row])+padding for row in image)
    out = io.BytesIO() if out is None else out
    mode = 'gray8' if len(image[0][0]) == 1 else 'rgb8'
    ptil.encode((data[i:i+chunk] for i in range(0, len(data), chunk)), out,
                len(image[0]), len(image), mode, len(pixels([image[0]]))+len(padding))
    return out.getvalue()


def resign(data):
    tail = len(data)-76
    start, size = struct.unpack_from('<QI', data, tail)
    data[tail+12:tail+44] = hashlib.sha256(data[:20]+data[start:start+size]+data[tail:tail+12]).digest()
    data[-32:] = hashlib.sha256(data[:-32]).digest()
    return data


def single_record(mode, payload, raw):
    import zlib
    header = b'PTIL\x01\x01\0\0'+struct.pack('<III', len(raw), 1, 1)
    record = struct.pack('<IIBI', 0, 0, mode, len(payload))+payload
    record += struct.pack('<I', zlib.crc32(record+raw))
    directory = struct.pack('<IIIIQI', 0, 1, 16, 0, 20, len(record))
    tail = struct.pack('<QI', 20+len(record), len(directory))+bytes(64)
    return resign(bytearray(header+record+directory+tail))


class ShortWriter(io.BytesIO):
    def write(self, data):
        return super().write(data[:3])


def tile_pixels(tight, width, height, x, y, channels=3):
    w, h = min(32, width-32*x), min(32, height-32*y)
    row = width*channels
    left = x*32*channels
    return b''.join(tight[(32*y+i)*row+left:(32*y+i)*row+left+w*channels] for i in range(h))


def positions_of(frame):
    width, height = struct.unpack_from('<II', frame, 8)
    columns, rows = (width+31)//32, (height+31)//32
    start, _ = struct.unpack_from('<QI', frame, len(frame)-76)
    result = {}
    at = start
    for y in range(rows):
        at += 12
        for x in range(columns):
            _, offset, span = struct.unpack_from('<IQI', frame, at)
            result[(x, y)] = (offset, span)
            at += 16
    return result


class CountingReader:
    """Reader wrapper recording sizes, ranges and totals; can short-read or hole a range."""
    def __init__(self, stream, max_read=None, hole=None):
        self.stream = stream
        self.max_read = max_read
        self.hole = hole
        self.bytes = 0
        self.sizes = []
        self.ranges = []

    def seekable(self):
        return self.stream.seekable()

    def seek(self, offset):
        return self.stream.seek(offset)

    def fileno(self):
        return self.stream.fileno()

    def read(self, amount):
        if self.max_read is not None:
            amount = min(amount, self.max_read)
        pos = self.stream.tell()
        if self.hole is not None and self.hole[0] <= pos < self.hole[1]:
            data = b''
        else:
            data = self.stream.read(amount)
        self.sizes.append(len(data))
        self.ranges.append((pos, pos+len(data)))
        self.bytes += len(data)
        return data


class ArchiveTests(unittest.TestCase):
    def written(self, data):
        file = tempfile.TemporaryFile()
        file.write(data)
        file.flush()
        return file

    def test_repeated_queries_match_single_reads(self):
        with self.written(GOLDEN) as file:
            with ptil.Archive(file) as archive:
                self.assertEqual(archive.read_tile(0, 0), ptil.read_tile(file, 0, 0))
                self.assertEqual(archive.read_tile(0, 0)[0], b'%')
        image = matrix(35, 37, 3)
        frame = oracle.frame(image)
        with self.written(frame) as file:
            with ptil.Archive(file) as archive:
                self.assertEqual((archive.image.width, archive.image.height), (35, 37))
                for y in range(2):
                    for x in range(2):
                        expected = ptil.read_tile(file, x, y)
                        self.assertEqual(archive.read_tile(x, y), expected)
                        self.assertEqual(archive.read_tile(x, y), expected)
                        self.assertEqual(expected[0], tile_pixels(pixels(image), 35, 37, x, y))
                for x, y in [(-1, 0), (0, -1), (2, 0), (0, 2), (0.5, 0), (0, None), (True, 0)]:
                    with self.assertRaises(ptil.CodecError) as err:
                        archive.read_tile(x, y)
                    self.assertEqual((err.exception.category, err.exception.offset),
                                     ('tile-coordinate', None))
            with self.assertRaises(ptil.CodecError) as err:
                archive.read_tile(0, 0)
            self.assertEqual(err.exception.category, 'session-state')

    def test_tile_errors_match_and_archive_recovers(self):
        image = matrix(34, 3, 1)
        frame = oracle.frame(image)
        second = 20+17+struct.unpack_from('<I', frame, 29)[0]
        cases = []
        bad = bytearray(frame)
        bad[second+13] ^= 1
        cases.append((bytes(bad), (1, 0)))  # crc
        bad = bytearray(frame)
        bad[second+8] = 9
        cases.append((bytes(bad), (1, 0)))  # predictor
        bad = bytearray(frame)
        struct.pack_into('<I', bad, second+9, 0)
        cases.append((bytes(bad), (1, 0)))  # payload-length
        bad = bytearray(frame)
        bad[33] = 2
        cases.append((bytes(bad), (0, 0)))  # packet-tag (tile (0,0) is mode 4)
        for data, tile in cases:
            with self.subTest(tile=tile), self.written(data) as file:
                with self.assertRaises(ptil.CodecError) as err:
                    ptil.read_tile(file, *tile)
                expected = (err.exception.category, err.exception.offset)
                with ptil.Archive(file) as archive:
                    with self.assertRaises(ptil.CodecError) as err:
                        archive.read_tile(*tile)
                    self.assertEqual((err.exception.category, err.exception.offset), expected)
                    other = (0, 0) if tile == (1, 0) else (1, 0)
                    self.assertEqual(archive.read_tile(*other), ptil.read_tile(file, *other))
                    with self.assertRaises(ptil.CodecError) as err:
                        archive.read_tile(*tile)
                    self.assertEqual((err.exception.category, err.exception.offset), expected)
        for payload, category in [(b'\x02\x01', 'packet-tag'), (b'\1\1\0', 'literal-zero'),
                                  (b'\0\1', 'tile-incomplete')]:
            data = single_record(1, payload, bytes(4))
            with self.subTest(category=category), self.written(data) as file:
                with self.assertRaises(ptil.CodecError) as err:
                    ptil.read_tile(file, 0, 0)
                expected = (err.exception.category, err.exception.offset)
                self.assertEqual(expected[0], category)
                with self.assertRaises(ptil.CodecError) as err:
                    ptil.Archive(file).read_tile(0, 0)
                self.assertEqual((err.exception.category, err.exception.offset), expected)

    def test_resigned_bad_index_delivers_nothing(self):
        frame = bytearray(oracle.frame(matrix(33, 1, 1)))
        start, _ = struct.unpack_from('<QI', frame, len(frame)-76)
        cases = []
        for offset, form, value in [(start+8, '<I', 31), (start+4, '<I', 1),
                (start+12, '<I', 1), (start+16, '<Q', 24), (start+16, '<Q', 2**64-1),
                (start+24, '<I', 2**32-1), (len(frame)-76, '<Q', 2**40)]:
            bad = bytearray(frame)
            struct.pack_into(form, bad, offset, value)
            cases.append(bytes(bad))
        for index, bad in enumerate(cases):
            data = resign(bytearray(bad))
            with self.subTest(case=index), self.written(data) as file:
                with self.assertRaises(ptil.CodecError) as err:
                    ptil.read_tile(file, 0, 0)
                expected = (err.exception.category, err.exception.offset)
                with self.assertRaises(ptil.CodecError) as err:
                    ptil.Archive(file)
                self.assertEqual((err.exception.category, err.exception.offset), expected)
        bad = bytearray(frame)
        bad[start+20] ^= 1
        with self.written(bytes(bad)) as file:
            with self.assertRaises(ptil.CodecError) as err:
                ptil.Archive(file)
            self.assertEqual(err.exception.category, 'index-sha256')

    def test_reads_confined_to_index_and_requested_records(self):
        image = matrix(33, 33, 3)
        frame = bytearray(oracle.frame(image))
        frame[33] ^= 1
        positions = positions_of(frame)
        with self.written(bytes(frame)) as file:
            counter = CountingReader(file)
            with ptil.Archive(counter) as archive:
                self.assertEqual(counter.bytes, 20+76+(2*12+4*16))
                counter.ranges.clear()
                self.assertEqual(archive.read_tile(1, 1)[0], bytes(image[-1][-1]))
                offset, span = positions[(1, 1)]
                self.assertTrue(counter.ranges)
                self.assertTrue(all(offset <= at and stop <= offset+span
                                    for at, stop in counter.ranges))
                with self.assertRaises(ptil.CodecError) as err:
                    ptil.read_tile(file, 0, 0)
                expected = (err.exception.category, err.exception.offset)
                with self.assertRaises(ptil.CodecError) as err:
                    archive.read_tile(0, 0)
                self.assertEqual((err.exception.category, err.exception.offset), expected)
                counter.ranges.clear()
                self.assertEqual(archive.read_tile(1, 0)[0],
                                 tile_pixels(pixels(image), 33, 33, 1, 0))
                offset, span = positions[(1, 0)]
                self.assertTrue(all(offset <= at and stop <= offset+span
                                    for at, stop in counter.ranges))

    def test_limits_chunk_deadline_and_short_reads(self):
        tight = random.Random(5).randbytes(35*2*3)
        out = io.BytesIO()
        ptil.encode([tight[i:i+4096] for i in range(0, len(tight), 4096)], out, 35, 2, 'rgb8')
        frame = out.getvalue()
        with self.written(frame) as file:
            with ptil.Archive(CountingReader(file, max_read=7)) as archive:
                for x, y in [(0, 0), (1, 0), (0, 0)]:
                    self.assertEqual(archive.read_tile(x, y)[0], tile_pixels(tight, 35, 2, x, y))
        with self.written(frame) as file:
            counter = CountingReader(file)
            with ptil.Archive(counter, limits=ptil.Limits(chunk=16)) as archive:
                self.assertEqual(archive.read_tile(0, 0)[0], tile_pixels(tight, 35, 2, 0, 0))
            self.assertTrue(all(size <= 16 for size in counter.sizes))
        with self.written(frame) as file:
            with ptil.Archive(file) as archive:
                archive.read_tile(0, 0)
                with self.assertRaises(ptil.CodecError) as err:
                    archive.read_tile(0, 0, end=time.monotonic()-1)
                self.assertEqual(err.exception.category, 'deadline')
                self.assertEqual(archive.read_tile(0, 0)[0], tile_pixels(tight, 35, 2, 0, 0))
        with self.written(frame) as file:
            with self.assertRaises(ptil.CodecError) as err:
                ptil.Archive(file, end=time.monotonic()-1)
            self.assertEqual(err.exception.category, 'deadline')
        offset, span = positions_of(frame)[(1, 0)]
        hole = (offset+13, offset+span)
        with self.written(frame) as file:
            with self.assertRaises(ptil.CodecError) as err:
                ptil.read_tile(CountingReader(file, hole=hole), 1, 0)
            expected = (err.exception.category, err.exception.offset)
            self.assertEqual(expected, ('truncated', offset+13))
        with self.written(frame) as file:
            with ptil.Archive(CountingReader(file, hole=hole)) as archive:
                with self.assertRaises(ptil.CodecError) as err:
                    archive.read_tile(1, 0)
                self.assertEqual((err.exception.category, err.exception.offset), expected)
                self.assertEqual(archive.read_tile(0, 0)[0], tile_pixels(tight, 35, 2, 0, 0))
        with self.written(frame) as file:
            limits = ptil.Limits(payload=100)
            with self.assertRaises(ptil.CodecError) as err:
                ptil.read_tile(file, 0, 0, limits=limits)
            expected = (err.exception.category, err.exception.offset)
            with self.assertRaises(ptil.CodecError) as err:
                ptil.Archive(file, limits=limits)
            self.assertEqual((err.exception.category, err.exception.offset), expected)

    def test_version_swap_isolation(self):
        width, height = 40, 70
        first = random.Random(2026120901).randbytes(width*height*3)
        second = random.Random(2026120902).randbytes(width*height*3)
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp)/'image.ptil'
            source = Path(temp)/'pixels.raw'

            def publish(tight):
                source.write_bytes(tight)
                execute(SimpleNamespace(action='encode', input=str(source), output=str(target),
                                        width=width, height=height, mode='rgb8', stride=None))

            publish(first)
            length = target.stat().st_size
            with open(target, 'rb', buffering=0) as old_stream:
                old = ptil.Archive(old_stream)
                self.assertEqual(old.read_tile(0, 0)[0], tile_pixels(first, width, height, 0, 0))
                publish(second)
                self.assertEqual(target.stat().st_size, length)
                with open(target, 'rb', buffering=0) as new_stream:
                    new = ptil.Archive(new_stream)
                    coords = [(x, y) for y in range(3) for x in range(2)]
                    random.Random(99).shuffle(coords)
                    for _ in range(2):
                        for x, y in coords:
                            self.assertEqual(old.read_tile(x, y)[0],
                                             tile_pixels(first, width, height, x, y))
                            self.assertEqual(new.read_tile(x, y)[0],
                                             tile_pixels(second, width, height, x, y))
                    new.close()
                old.close()

    def test_probe_read_budget(self):
        tight = random.Random(314263).randbytes(148803)
        out = io.BytesIO()
        ptil.encode([tight[i:i+65536] for i in range(0, len(tight), 65536)], out, 257, 193, 'rgb8')
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'probe.ptil'
            path.write_bytes(out.getvalue())
            order = [(x, y) for y in range(7) for x in range(9)]
            random.Random(314159).shuffle(order)
            with open(path, 'rb', buffering=0) as stream:
                counter = CountingReader(stream)
                with ptil.Archive(counter) as archive:
                    for x, y in order+[(0, 0)]*64:
                        raw, summary = archive.read_tile(x, y)
                        self.assertEqual(raw, tile_pixels(tight, 257, 193, x, y))
                        self.assertEqual((summary['width'], summary['height']),
                                         (min(32, 257-32*x), min(32, 193-32*y)))
                        self.assertEqual(summary['verification'], 'index-and-tile')
            self.assertLessEqual(counter.bytes, 350000)


class CodecTests(unittest.TestCase):
    def test_matrix_oracle_and_golden(self):
        self.assertEqual(encode([[(37,)]]), GOLDEN)
        self.assertEqual(oracle.frame([[(37,)]]), GOLDEN)
        m = [[(250,), (10,)], [(20,), (255,)]]
        coords = [(0, 0), (1, 0), (0, 1), (1, 1)]
        self.assertEqual([[oracle.residual(m, 0, x, y, mode) for x, y in coords]
                          for mode in range(1, 5)],
                         [[250, 10, 20, 255], [250, 16, 20, 235],
                          [250, 10, 26, 245], [250, 16, 26, 255]])
        self.assertEqual(oracle.pack([0]*256+[7, 8]+[0]), b'\0\xff\0\1\1\2\7\10\0\1')
        self.assertEqual(encode([[(0,), (0,)]])[28], 0)  # raw tie
        self.assertEqual(encode([[(0,), (0,), (0,)]])[28], 1)  # predictor tie
        for w, h, c in [(1, 1, 1), (34, 3, 1), (3, 34, 1), (35, 37, 3), (32, 32, 1)]:
            with self.subTest(w=w, h=h, channels=c):
                image = matrix(w, h, c)
                reference = oracle.frame(image)
                self.assertEqual(encode(image, b'\x88\x55', out=ShortWriter()), reference)
                out = ShortWriter()
                self.assertEqual(ptil.decode(io.BytesIO(reference), out)['sha256'],
                                 hashlib.sha256(pixels(image)).hexdigest())
                self.assertEqual(out.getvalue(), pixels(image))

    def test_all_cuts_and_eof(self):
        frame = oracle.frame(matrix(35, 2, 3))
        for cut in range(len(frame)+1):
            decoder = ptil.Decoder()
            decoder.feed(frame[:cut])
            if cut < len(frame):
                with self.assertRaises(ptil.CodecError) as err:
                    decoder.finish()
                self.assertEqual((err.exception.category, err.exception.offset), ('truncated', cut))
                decoder.reset()
                decoder.feed(frame[:cut])
            decoder.feed(frame[cut:])
            self.assertEqual(decoder.finish()['bytes'], 210)
        decoder.reset()
        for byte in frame:
            decoder.feed(bytes([byte]))
        decoder.finish()

    def error(self, frame, category, offset):
        for step in (1, 7, 65536):
            decoder = ptil.Decoder()
            with self.assertRaises(ptil.CodecError) as err:
                for pos in range(0, len(frame), step):
                    decoder.feed(frame[pos:pos+step])
                decoder.finish()
            self.assertEqual((err.exception.category, err.exception.offset), (category, offset))
            with self.assertRaisesRegex(ptil.CodecError, 'session-state'):
                decoder.feed(b'')
            decoder.reset()
            decoder.feed(GOLDEN)
            decoder.finish()

    def test_bad_header_and_integrity(self):
        for at, value, kind, error_at in [(0, 0, 'magic', 0), (4, 2, 'version', 4),
                (5, 2, 'pixel-mode', 5), (6, 1, 'reserved', 6), (11, 255, 'width', 8),
                (15, 255, 'height', 12), (16, 2, 'tile-count', 16), (28, 255, 'predictor', 28),
                (29, 255, 'payload-length', 29), (33, 255, 'crc', 34)]:
            bad = bytearray(GOLDEN)
            bad[at] = value
            self.error(resign(bad), kind, error_at)
        for at, category in [(len(GOLDEN)-64, 'index-sha256'), (len(GOLDEN)-32, 'frame-sha256')]:
            bad = bytearray(GOLDEN)
            bad[at] ^= 1
            self.error(bad, category, at)
        self.error(GOLDEN+b'!', 'trailing', len(GOLDEN))

    def test_nested_directory_and_packet_preflight(self):
        frame = oracle.frame(matrix(33, 1, 1))
        start, _ = struct.unpack_from('<QI', frame, len(frame)-76)
        for offset, form, value, category in [(start+8, '<I', 31, 'directory-group-length'),
                (start+4, '<I', 1, 'directory-count'), (start+28, '<I', 0, 'directory-column'),
                (start+32, '<Q', 20, 'directory-offset'), (start+32, '<Q', 2**64-1, 'directory-offset'),
                (start+40, '<I', 2**32-1, 'directory-span'),
                (start+24, '<I', 18, 'directory-record')]:
            bad = bytearray(frame)
            struct.pack_into(form, bad, offset, value)
            self.error(resign(bad), category, offset)
        for payload, category, at in [(b'\0\5', 'packet-length', 34),
                (b'\0\0', 'packet-length', 34), (b'\1\2\4', 'packet-truncated', 36),
                (b'\0', 'packet-truncated', 34), (b'\1\1\0', 'literal-zero', 35),
                (b'\0\1\0\3', 'packet-split', 35), (b'\0\4\0\1', 'payload-trailing', 35),
                (b'\0\1', 'tile-incomplete', 35), (b'\x02\x01', 'packet-tag', 33)]:
            self.error(single_record(1, payload, bytes(4)), category, at)
        self.assertEqual(ptil.decode(io.BytesIO(single_record(4, b'\0\4', bytes(4))))['bytes'], 4)

    def test_limits_and_instance_lifecycle(self):
        delivered = []
        first = ptil.Decoder(lambda *args: delivered.append(args))
        second = ptil.Decoder()
        for byte in GOLDEN:
            first.feed(bytes([byte]))
            second.feed(bytes([byte]))
        self.assertEqual(first.finish(), second.finish())
        self.assertEqual(delivered, [(0, 0, 1, 1, b'%')])
        first.reset(lambda *_: first.reset())
        with self.assertRaisesRegex(ptil.CodecError, 'reentry'):
            first.feed(GOLDEN)
        self.assertIsNone(first.parser)
        first.reset(lambda *_: self.fail('corrupt tile delivered'))
        bad = bytearray(GOLDEN)
        bad[34] ^= 1
        with self.assertRaisesRegex(ptil.CodecError, 'crc'):
            first.feed(bad)
        first.reset(end=time.monotonic()-1)
        with self.assertRaisesRegex(ptil.CodecError, 'deadline'):
            first.finish()
        first.reset()
        first.feed(GOLDEN)
        first.finish()
        for limits, kind in [(ptil.Limits(chunk=4), 'chunk-limit'),
                             (ptil.Limits(frame=100), 'frame-limit'),
                             (ptil.Limits(directory=27), 'directory-limit')]:
            with self.assertRaisesRegex(ptil.CodecError, kind):
                ptil.Decoder(limits=limits).feed(GOLDEN)
        for data, stride, kind in [(b'', 1, 'raw-truncated'), (b'12', 1, 'raw-trailing'),
                                   (b'1', 0, 'stride'), (b'1', 99, 'raw-limit')]:
            with self.assertRaisesRegex(ptil.CodecError, kind):
                ptil.encode([data], io.BytesIO(), 1, 1, 'gray8', stride, limits=ptil.Limits(raw=50))

    def test_local_does_not_read_other_records(self):
        image = matrix(33, 33, 3)
        frame = bytearray(oracle.frame(image))
        frame[33] ^= 1
        with tempfile.TemporaryFile() as file:
            file.write(frame)
            file.flush()
            class TrackingReader:
                seekable = file.seekable
                seek = file.seek
                fileno = file.fileno

                def read(self, length):
                    self_ranges.append((file.tell(), file.tell()+length))
                    return file.read(length)
            self_ranges = []
            raw, summary = ptil.read_tile(TrackingReader(), 1, 1)
            self.assertEqual(raw, bytes(image[-1][-1]))
            self.assertEqual(summary['verification'], 'index-and-tile')
            self.assertFalse(any(start <= 33 < stop for start, stop in self_ranges))
        with self.assertRaises(ptil.CodecError):
            ptil.decode(io.BytesIO(frame))


class CLITests(unittest.TestCase):
    def invoke(self, args, **kwargs):
        return subprocess.run(COMMAND+list(map(str, args)), capture_output=True, timeout=15, **kwargs)

    def test_real_short_stdin(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'image'
            args = ['encode', '-', '--width', '2', '--height', '1', '--mode', 'gray8', '--output', str(path)]
            with subprocess.Popen(COMMAND+args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, bufsize=0) as proc:
                try:
                    proc.stdin.write(b'%')
                    time.sleep(0.05)
                    self.assertIsNone(proc.poll())
                    stdout, stderr = proc.communicate(b'&', timeout=10)
                finally:
                    if proc.poll() is None:
                        proc.kill()
            self.assertEqual(proc.returncode, 0, (stdout, stderr))
            self.assertEqual(path.read_bytes(), oracle.frame([[(37,), (38,)]]))
            out = Path(temp)/'raw'
            self.assertEqual(self.invoke(['decode', '-', '--output', out], input=path.read_bytes()).returncode, 0)
            self.assertEqual(out.read_bytes(), b'%&')
            self.assertEqual(self.invoke(['verify', '-'], input=path.read_bytes()).returncode, 0)
            self.assertEqual(self.invoke(['verify', '-'], input=path.read_bytes()[:-1]).returncode, 1)

    def test_stdin_withholds_eof(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp)/'out'
            target.write_bytes(b'old')
            args = ['encode', '-', '--width', '1', '--height', '1', '--mode', 'gray8',
                    '--timeout', '0.3', '--output', str(target)]
            with subprocess.Popen(COMMAND+args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as proc:
                try:
                    proc.stdin.write(b'%')
                    proc.stdin.flush()
                    self.assertEqual(proc.wait(timeout=5), 1)
                    self.assertEqual(json.loads(proc.stderr.read()), {'error': 'deadline', 'offset': 1})
                finally:
                    if proc.poll() is None:
                        proc.kill()
            self.assertEqual(target.read_bytes(), b'old')

    def test_publication_kill_conflict_and_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            image = matrix(33, 33, 1)
            raw, frame, output = root/'raw', root/'frame', root/'out'
            raw.write_bytes(pixels(image))
            frame.write_bytes(oracle.frame(image))
            operations = [(['encode', raw, '--width', 33, '--height', 33, '--mode', 'gray8'], frame.read_bytes()),
                          (['decode', frame], raw.read_bytes()),
                          (['tile', frame, '--x', 1, '--y', 1], bytes(image[-1][-1]))]
            for args, expected in operations:
                with self.subTest(action=args[0]):
                    output.write_bytes(b'old published data')
                    command = COMMAND+list(map(str, [*args, '--output', output]))
                    rr, rw = os.pipe()
                    gr, gw = os.pipe()
                    env = dict(os.environ, PTIL_TEST_BARRIER='1', PTIL_TEST_READY_FD=str(rw),
                               PTIL_TEST_RELEASE_FD=str(gr))
                    try:
                        with subprocess.Popen(command, env=env, pass_fds=(rw, gr), stdout=subprocess.PIPE,
                                              stderr=subprocess.PIPE) as proc:
                            try:
                                self.assertTrue(select.select([rr], [], [], 10)[0])
                                self.assertEqual(os.read(rr, 1), b'R')
                                other = self.invoke([*args, '--output', output])
                                self.assertEqual(json.loads(other.stderr)['error'], 'output-busy')
                                os.kill(proc.pid, signal.SIGKILL)
                                stdout, stderr = proc.communicate(timeout=5)
                                self.assertEqual(proc.returncode, -signal.SIGKILL, (stdout, stderr))
                                print(json.dumps(dict(command=command, pid=proc.pid, exit=proc.returncode,
                                                      stdout=stdout.decode(), stderr=stderr.decode(),
                                                      competing_exit=other.returncode,
                                                      competing_stdout=other.stdout.decode(),
                                                      competing_stderr=other.stderr.decode())))
                            finally:
                                if proc.poll() is None:
                                    proc.kill()
                    finally:
                        for fd in (rr, rw, gr, gw):
                            os.close(fd)
                    self.assertEqual(output.read_bytes(), b'old published data')
                    self.assertEqual(len(list(root.glob('*.stage/unpublished'))), 1)
                    retry = self.invoke([*args, '--output', output])
                    self.assertEqual(retry.returncode, 0, retry.stderr)
                    self.assertEqual(output.read_bytes(), expected)
                    self.assertFalse(list(root.glob('*.stage')))
                    print(json.dumps(dict(command=command, exit=retry.returncode,
                                          stdout=retry.stdout.decode(), stderr=retry.stderr.decode())))
            link = root/'link'
            link.symlink_to(output)
            self.assertEqual(json.loads(self.invoke(['decode', frame, '--output', link]).stderr)['error'], 'output-type')
            os.link(frame, root/'alias')
            self.assertEqual(json.loads(self.invoke(['decode', frame, '--output', root/'alias']).stderr)['error'], 'same-file')
            damaged = root/'damaged'
            damaged.write_bytes(frame.read_bytes()[:-1])
            old = output.read_bytes()
            self.assertEqual(self.invoke(['decode', damaged, '--output', output]).returncode, 1)
            self.assertEqual(output.read_bytes(), old)


if __name__ == '__main__':
    unittest.main()
