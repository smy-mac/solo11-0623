import hashlib
import io
import json
import os
from pathlib import Path
import select
import signal
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest

import predictive_tile_container as ptil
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


RECT = (246, 190, 11, 3)
PATCH = bytes((11+17*k) % 256 for k in range(99))
RECT2 = (240, 188, 11, 3)
PATCH2 = bytes((3+29*k) % 256 for k in range(99))


def tight_overlay(tight, rect, patch, width, channels):
    x, y, w, h = rect
    result = bytearray(tight)
    row = w*channels
    for r in range(h):
        at = ((y+r)*width+x)*channels
        result[at:at+row] = patch[r*row:(r+1)*row]
    return bytes(result)


def tile_of(tight, tx, ty, width, height, channels):
    w = min(32, width-32*tx)
    h = min(32, height-32*ty)
    row = width*channels
    return b''.join(tight[(32*ty+r)*row+32*tx*channels:(32*ty+r)*row+(32*tx+w)*channels]
                    for r in range(h))


def tile_indices(rect, columns=9):
    x, y, w, h = rect
    return {ty*columns+tx for ty in range(y//32, (y+h-1)//32+1)
            for tx in range(x//32, (x+w-1)//32+1)}


def small_sample():
    """257x193 all-zero RGB container with a third-party raw record at (2, 0)."""
    tight = bytes(257*193*3)
    out = io.BytesIO()
    ptil.encode((tight[i:i+65536] for i in range(0, len(tight), 65536)), out, 257, 193, 'rgb8')
    header, records = oracle.split(out.getvalue())
    records[2] = oracle.raw_record(2, 0, bytes(32*32*3))
    return oracle.assemble(header, records), tight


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


class UpdateTests(unittest.TestCase):
    def test_library_update_and_record_preservation(self):
        container, tight = small_sample()
        expected = tight_overlay(tight, RECT, PATCH, 257, 3)
        out = io.BytesIO()
        result = ptil.update(io.BytesIO(container), out, RECT, io.BytesIO(PATCH))
        product = out.getvalue()
        self.assertEqual(result['sha256'], hashlib.sha256(expected).hexdigest())
        self.assertEqual(result['frame_bytes'], len(product))
        self.assertLessEqual(len(product), 8192)
        self.assertEqual((result['tiles_updated'], result['tiles_copied']), (4, 59))
        self.assertEqual(ptil.decode(io.BytesIO(product))['sha256'], result['sha256'])
        sink = io.BytesIO()
        ptil.decode(io.BytesIO(product), sink)
        self.assertEqual(sink.getvalue(), expected)
        _, before = oracle.split(container)
        _, after = oracle.split(product)
        self.assertEqual(len(before[2]), 13+32*32*3+4)  # third-party raw record
        self.assertEqual({i for i in range(63) if before[i] != after[i]}, tile_indices(RECT))
        self.assertEqual(after[2], before[2])
        # second, partially overlapping update on the published product
        expected2 = tight_overlay(expected, RECT2, PATCH2, 257, 3)
        out2 = io.BytesIO()
        result2 = ptil.update(io.BytesIO(product), out2, RECT2, io.BytesIO(PATCH2))
        product2 = out2.getvalue()
        self.assertLessEqual(len(product2), 8192)
        self.assertEqual(result2['sha256'], hashlib.sha256(expected2).hexdigest())
        sink2 = io.BytesIO()
        ptil.decode(io.BytesIO(product2), sink2)
        self.assertEqual(sink2.getvalue(), expected2)
        _, third = oracle.split(product2)
        self.assertEqual({i for i in range(63) if after[i] != third[i]}, tile_indices(RECT2))

    def test_update_rejects_like_verify(self):
        container, tight = small_sample()
        variants = []
        bad_tail = bytearray(container)
        bad_tail[-32] ^= 1
        variants.append(bytes(bad_tail))  # whole-container digest
        bad_crc = bytearray(container)
        bad_crc[59] ^= 1
        variants.append(bytes(bad_crc))  # CRC of a tile the patch would fully cover
        overlap = bytearray(container)  # directory with overlapping intervals, resigned
        start = 20+sum(len(record) for record in oracle.split(container)[1])
        struct.pack_into('<Q', overlap, start+12+16+4, 20)
        variants.append(bytes(resign(overlap)))
        for index, variant in enumerate(variants):
            with self.subTest(variant=index):
                with self.assertRaises(ptil.CodecError) as reference:
                    ptil.decode(io.BytesIO(variant))
                with self.assertRaises(ptil.CodecError) as err:
                    ptil.update(io.BytesIO(variant), io.BytesIO(), (0, 0, 32, 32),
                                io.BytesIO(bytes(32*32*3)))
                self.assertEqual((err.exception.category, err.exception.offset),
                                 (reference.exception.category, reference.exception.offset))

    def test_update_rectangle_and_patch_errors(self):
        container, tight = small_sample()
        for rect in [(-1, 0, 1, 1), (0, -1, 1, 1), (0, 0, 0, 1), (0, 0, 1, 0),
                     (0, 0, 258, 1), (0, 0, 1, 194), (250, 190, 11, 3), (246, 191, 11, 3),
                     '12', (0, 0, 1), (0, 0, 1, '1')]:
            with self.subTest(rect=rect):
                with self.assertRaises(ptil.CodecError) as err:
                    ptil.update(io.BytesIO(container), io.BytesIO(), rect, io.BytesIO(PATCH))
                self.assertEqual(err.exception.category, 'rectangle')
        with self.assertRaises(ptil.CodecError) as err:
            ptil.update(io.BytesIO(container), io.BytesIO(), RECT, io.BytesIO(PATCH[:-1]))
        self.assertEqual((err.exception.category, err.exception.offset), ('patch-truncated', 98))
        with self.assertRaises(ptil.CodecError) as err:
            ptil.update(io.BytesIO(container), io.BytesIO(), RECT, io.BytesIO(PATCH+b'!'))
        self.assertEqual((err.exception.category, err.exception.offset), ('patch-trailing', 99))

    def test_update_frame_limit(self):
        container, tight = small_sample()
        out = io.BytesIO()
        ptil.update(io.BytesIO(container), out, RECT, io.BytesIO(PATCH))
        limits = ptil.Limits(frame=len(out.getvalue())-1)
        self.assertLessEqual(len(container), limits.frame)
        with self.assertRaises(ptil.CodecError) as err:
            ptil.update(io.BytesIO(container), io.BytesIO(), RECT, io.BytesIO(PATCH),
                        limits=limits)
        self.assertEqual(err.exception.category, 'frame-limit')

    def test_update_mixed_content_image(self):
        image = matrix(70, 50, 3)
        container = encode(image)
        rect = (30, 20, 25, 18)
        patch = bytes((i*37+11) % 256 for i in range(rect[2]*rect[3]*3))
        expected = tight_overlay(pixels(image), rect, patch, 70, 3)
        out = io.BytesIO()
        result = ptil.update(io.BytesIO(container), out, rect, io.BytesIO(patch))
        product = out.getvalue()
        self.assertEqual(result['sha256'], hashlib.sha256(expected).hexdigest())
        self.assertGreater(len(product), len(container))  # records grew
        sink = io.BytesIO()
        self.assertEqual(ptil.decode(io.BytesIO(product), sink)['sha256'], result['sha256'])
        self.assertEqual(sink.getvalue(), expected)
        _, before = oracle.split(container)
        _, after = oracle.split(product)
        self.assertEqual({i for i in range(6) if before[i] != after[i]},
                         tile_indices(rect, columns=3))
        with tempfile.TemporaryFile() as file:
            file.write(product)
            file.flush()
            raw, summary = ptil.read_tile(file, 1, 1)
            self.assertEqual(raw, tile_of(expected, 1, 1, 70, 50, 3))
            file.seek(0)
            raw, _ = ptil.read_tile(file, 2, 1)  # unmodified tile after grown records
            self.assertEqual(raw, tile_of(expected, 2, 1, 70, 50, 3))
        # overlapping second update on the published product
        rect2 = (40, 30, 20, 12)
        patch2 = bytes((i*53+7) % 256 for i in range(rect2[2]*rect2[3]*3))
        expected2 = tight_overlay(expected, rect2, patch2, 70, 3)
        out2 = io.BytesIO()
        result2 = ptil.update(io.BytesIO(product), out2, rect2, io.BytesIO(patch2))
        self.assertEqual(result2['sha256'], hashlib.sha256(expected2).hexdigest())
        _, third = oracle.split(out2.getvalue())
        self.assertEqual({i for i in range(6) if after[i] != third[i]},
                         tile_indices(rect2, columns=3))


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

    def test_update_publish_kill_and_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            container, tight = small_sample()
            expected = tight_overlay(tight, RECT, PATCH, 257, 3)
            original, patch_file, output = root/'original.ptil', root/'patch.bin', root/'out.ptil'
            original.write_bytes(container)
            patch_file.write_bytes(PATCH)
            output.write_bytes(b'old published data')
            args = ['update', original, '--x', 246, '--y', 190, '--width', 11, '--height', 3,
                    '--patch', patch_file, '--output', output]
            rr, rw = os.pipe()
            gr, gw = os.pipe()
            env = dict(os.environ, PTIL_TEST_BARRIER='1', PTIL_TEST_READY_FD=str(rw),
                       PTIL_TEST_RELEASE_FD=str(gr))
            try:
                with subprocess.Popen(COMMAND+list(map(str, args)), env=env, pass_fds=(rw, gr),
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                    try:
                        self.assertTrue(select.select([rr], [], [], 10)[0])
                        self.assertEqual(os.read(rr, 1), b'R')
                        other = self.invoke(args)
                        self.assertEqual(json.loads(other.stderr)['error'], 'output-busy')
                        staged = list(root.glob('*.stage/unpublished'))
                        self.assertEqual(len(staged), 1)
                        peak = staged[0].stat().st_size
                        self.assertLessEqual(peak, 8192)
                        others = [p for p in root.rglob('*') if p.is_file()
                                  and p not in (original, patch_file, output, staged[0])
                                  and not p.name.endswith('.lock')]
                        self.assertEqual(others, [])
                        if os.path.isdir('/proc'):
                            links = [os.readlink(f'/proc/{proc.pid}/fd/{fd}')
                                     for fd in os.listdir(f'/proc/{proc.pid}/fd')]
                            self.assertFalse(any('(deleted)' in link and str(root) in link
                                                 for link in links))
                        os.kill(proc.pid, signal.SIGKILL)
                        stdout, stderr = proc.communicate(timeout=5)
                        self.assertEqual(proc.returncode, -signal.SIGKILL, (stdout, stderr))
                        print(json.dumps(dict(command=list(map(str, args)), pid=proc.pid,
                                              exit=proc.returncode, staged_peak=peak,
                                              competing_stderr=other.stderr.decode())))
                    finally:
                        if proc.poll() is None:
                            proc.kill()
            finally:
                for fd in (rr, rw, gr, gw):
                    os.close(fd)
            self.assertEqual(output.read_bytes(), b'old published data')
            self.assertEqual(len(list(root.glob('*.stage/unpublished'))), 1)
            retry = self.invoke(args)
            self.assertEqual(retry.returncode, 0, retry.stderr)
            summary = json.loads(retry.stdout)
            print(json.dumps(dict(command=list(map(str, args)), exit=retry.returncode,
                                  stdout=retry.stdout.decode(), stderr=retry.stderr.decode())))
            self.assertEqual(summary['staged_bytes'], peak)
            self.assertEqual(summary['sha256'], hashlib.sha256(expected).hexdigest())
            self.assertEqual((summary['tiles_updated'], summary['tiles_copied']), (4, 59))
            self.assertFalse(list(root.glob('*.stage')))
            self.assertEqual(self.invoke(['verify', output]).returncode, 0)
            raw = root/'raw'
            self.assertEqual(self.invoke(['decode', output, '--output', raw]).returncode, 0)
            self.assertEqual(raw.read_bytes(), expected)
            for tx, ty in [(7, 5), (8, 5), (7, 6), (8, 6), (5, 6)]:
                tile_out = root/f'tile-{tx}-{ty}'
                result = self.invoke(['tile', output, '--x', tx, '--y', ty, '--output', tile_out])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(tile_out.read_bytes(), tile_of(expected, tx, ty, 257, 193, 3))
            original_tile = root/'tile-original'
            self.assertEqual(self.invoke(['tile', original, '--x', 5, '--y', 6,
                                          '--output', original_tile]).returncode, 0)
            self.assertEqual((root/'tile-5-6').read_bytes(), original_tile.read_bytes())
            _, before = oracle.split(container)
            _, after = oracle.split(output.read_bytes())
            self.assertEqual({i for i in range(63) if before[i] != after[i]}, tile_indices(RECT))
            patch2 = root/'patch2.bin'
            patch2.write_bytes(PATCH2)
            output2 = root/'out2.ptil'
            again = self.invoke(['update', output, '--x', 240, '--y', 188, '--width', 11,
                                 '--height', 3, '--patch', patch2, '--output', output2])
            self.assertEqual(again.returncode, 0, again.stderr)
            expected2 = tight_overlay(expected, RECT2, PATCH2, 257, 3)
            raw2 = root/'raw2'
            self.assertEqual(self.invoke(['decode', output2, '--output', raw2]).returncode, 0)
            self.assertEqual(raw2.read_bytes(), expected2)
            _, third = oracle.split(output2.read_bytes())
            self.assertEqual({i for i in range(63) if after[i] != third[i]}, tile_indices(RECT2))

    def test_update_rejections(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            container, tight = small_sample()
            original, patch_file, output = root/'original.ptil', root/'patch.bin', root/'out.ptil'
            original.write_bytes(container)
            patch_file.write_bytes(PATCH)
            variants = []
            bad_tail = bytearray(container)
            bad_tail[-32] ^= 1
            variants.append(bytes(bad_tail))
            bad_crc = bytearray(container)
            bad_crc[59] ^= 1
            variants.append(bytes(bad_crc))
            overlap = bytearray(container)
            start = 20+sum(len(record) for record in oracle.split(container)[1])
            struct.pack_into('<Q', overlap, start+12+16+4, 20)
            variants.append(bytes(resign(overlap)))
            for index, variant in enumerate(variants):
                with self.subTest(variant=index):
                    corrupted = root/f'corrupt{index}'
                    corrupted.write_bytes(variant)
                    reference = self.invoke(['verify', corrupted])
                    self.assertEqual(reference.returncode, 1)
                    rejected = self.invoke(['update', corrupted, '--x', 246, '--y', 190,
                                            '--width', 11, '--height', 3, '--patch', patch_file,
                                            '--output', output])
                    self.assertEqual(rejected.returncode, 1)
                    self.assertEqual(json.loads(rejected.stderr), json.loads(reference.stderr))
                    self.assertFalse(output.exists())
            covered = root/'covered'
            covered.write_bytes(bytes(bad_crc))
            full_patch = root/'patch32.bin'
            full_patch.write_bytes(bytes(32*32*3))
            rejected = self.invoke(['update', covered, '--x', 0, '--y', 0, '--width', 32,
                                    '--height', 32, '--patch', full_patch, '--output', output])
            self.assertEqual(json.loads(rejected.stderr)['error'], 'crc')
            self.assertFalse(output.exists())
            short = root/'short.bin'
            short.write_bytes(PATCH[:-1])
            err = json.loads(self.invoke(['update', original, '--x', 246, '--y', 190, '--width',
                                          11, '--height', 3, '--patch', short,
                                          '--output', output]).stderr)
            self.assertEqual(err, {'error': 'patch-truncated', 'offset': 98})
            long = root/'long.bin'
            long.write_bytes(PATCH+b'!')
            err = json.loads(self.invoke(['update', original, '--x', 246, '--y', 190, '--width',
                                          11, '--height', 3, '--patch', long,
                                          '--output', output]).stderr)
            self.assertEqual(err, {'error': 'patch-trailing', 'offset': 99})
            for x, y, w, h in [(-1, 0, 1, 1), (0, 0, 0, 1), (250, 190, 11, 3), (246, 191, 11, 3)]:
                with self.subTest(rect=(x, y, w, h)):
                    err = json.loads(self.invoke(['update', original, '--x', x, '--y', y,
                                                  '--width', w, '--height', h, '--patch',
                                                  patch_file, '--output', output]).stderr)
                    self.assertEqual(err['error'], 'rectangle')
            err = json.loads(self.invoke(['update', original, '--x', 246, '--y', 190, '--width',
                                          11, '--height', 3, '--patch', root,
                                          '--output', output]).stderr)
            self.assertEqual(err['error'], 'patch-file')
            err = json.loads(self.invoke(['update', original, '--x', 246, '--y', 190, '--width',
                                          11, '--height', 3, '--patch', patch_file,
                                          '--output', original]).stderr)
            self.assertEqual(err['error'], 'same-file')
            err = json.loads(self.invoke(['update', original, '--x', 246, '--y', 190, '--width',
                                          11, '--height', 3, '--patch', patch_file,
                                          '--output', patch_file]).stderr)
            self.assertEqual(err['error'], 'same-file')
            self.assertFalse(output.exists())


if __name__ == '__main__':
    unittest.main()
