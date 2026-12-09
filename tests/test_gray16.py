"""Gray16 (unsigned 16-bit little-endian grayscale) PTIL v1 tests.

Covers round trips, the odd-stride / chunk-boundary invariance, fault
category/offset stability across feed chunkings, checksums-recomputed
structural contradictions, local tile reads with the 5 KiB read budget on the
fixed 257x193 payload, corruption isolation, CLI behaviour and publication
restart semantics.
"""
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
import unittest
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parent))

import predictive_tile_container as ptil
import test_codec as tc

COMMAND = [sys.executable or shutil.which('python3', path=os.defpath + ':/usr/local/bin'),
           '-B', '-m', 'predictive_tile_container']
WIDTH, HEIGHT = 257, 193
SEEDS = (314159, 314259)
BUDGETS = (18000, 57000, 104000)
READ_LIMIT = 5120


def gray_samples(width, height, seed=0):
    """Deterministic 16-bit samples with every byte plane well represented."""
    rng = random.Random(seed)
    return [rng.randrange(1 << 16) for _ in range(width*height)]


def tight_gray16(samples, width):
    return b''.join(struct.pack('<H', s) for s in samples)


def capacity_image(kind, seed):
    """The exact capacity-regression generators (scan-row order, per-image
    fresh Random initialised with the worker seed)."""
    out = bytearray()
    if kind == 1:
        for y in range(HEIGHT):
            for x in range(WIDTH):
                high = 100 + x//8 + y//8
                low = (x + 3*y) % 256
                out += bytes((low, high))
    elif kind == 2:
        rng = random.Random(seed)
        for y in range(HEIGHT):
            for x in range(WIDTH):
                out += bytes((rng.randrange(256), 100 + x//8 + y//8))
    else:
        rng = random.Random(seed)
        for _ in range(WIDTH*HEIGHT):
            out += struct.pack('<H', rng.randrange(65536))
    return bytes(out)


def encode_gray16(data, width, height, stride=None, chunk=65536, limits=None):
    source = (data[i:i+chunk] for i in range(0, len(data), chunk))
    out = io.BytesIO()
    result = ptil.encode(source, out, width, height, 'gray16', stride,
                         limits=limits or ptil.DEFAULT)
    return out.getvalue(), result


def build_gray16_container(width, height, records, pixel=2):
    """Assemble a gray16 (or arbitrary pixel-code) PTIL v1 container.

    records: iterable of (tx, ty, mode, payload, recovered_raw).
    """
    cols = (width+31)//32
    rows = (height+31)//32
    count = cols*rows
    header = b'PTIL\x01' + bytes([pixel]) + struct.pack('<HIII', 0, width, height, count)
    body = bytearray()
    directory = bytearray()
    for y in range(rows):
        group_entries = bytearray()
        for x in range(cols):
            tx, ty, mode, payload, raw = records[y*cols+x]
            offset = len(header) + len(body)
            record = struct.pack('<IIBI', tx, ty, mode, len(payload)) + payload
            record += struct.pack('<I', zlib.crc32(
                raw, zlib.crc32(payload, zlib.crc32(record[:13]))))
            span = len(record)
            group_entries += struct.pack('<IQI', x, offset, span)
            body += record
        directory += struct.pack('<III', y, cols, cols*16) + group_entries
    directory = bytes(directory)
    d = len(header) + len(body)
    tail = struct.pack('<QI', d, len(directory)) + bytes(64)
    frame = bytearray(header + bytes(body) + directory + tail)
    return tc.resign(frame)


def independent_read_gray16(frame):
    """A from-scratch reader for the documented wire layout (modes 0 and 5)."""
    assert frame[:4] == b'PTIL' and frame[4] == 1
    pixel = frame[5]
    assert pixel == 2
    width, height, count = struct.unpack_from('<III', frame, 8)
    cols, rows = (width+31)//32, (height+31)//32
    assert count == cols*rows
    tail_at = len(frame)-76
    d, n = struct.unpack_from('<QI', frame, tail_at)
    assert n == 12*rows + 16*count and d+n+76 == len(frame)
    index_hash = hashlib.sha256(frame[:20] + frame[d:d+n] + frame[tail_at:tail_at+12]).digest()
    assert index_hash == frame[tail_at+12:tail_at+44]
    assert hashlib.sha256(frame[:tail_at+44]).digest() == frame[-32:]
    out = bytearray(width*height*2)
    pos = 20
    dir_pos = d
    for y in range(rows):
        grow, gcount, gsize = struct.unpack_from('<III', frame, dir_pos)
        assert (grow, gcount, gsize) == (y, cols, cols*16)
        dir_pos += 12
        for x in range(cols):
            cx, offset, span = struct.unpack_from('<IQI', frame, dir_pos)
            dir_pos += 16
            assert cx == x and offset == pos and span >= 17
            tx, ty, mode, length = struct.unpack_from('<IIBI', frame, pos)
            assert (tx, ty) == (x, y)
            payload = frame[pos+13:pos+13+length]
            crc_stored = struct.unpack_from('<I', frame, pos+13+length)[0]
            w = min(32, width-32*x)
            h = min(32, height-32*y)
            tile = bytearray(w*h*2)
            if mode == 0:
                assert length == w*h*2
                tile[:] = payload
            elif mode == 5:
                assert length >= 2
                choices = payload[0], payload[1]
                assert all(c <= 4 for c in choices)
                planes = []
                p = 2
                for choice in choices:
                    target = w*h
                    if choice == 0:
                        plane = payload[p:p+target]
                        p += target
                    else:
                        plane = bytearray(target)
                        o = 0
                        while o < target:
                            tag, cnt = payload[p], payload[p+1]
                            p += 2
                            if tag:
                                plane[o:o+cnt] = payload[p:p+cnt]
                                p += cnt
                            o += cnt
                        if choice != 1:
                            for i in range(target):
                                plane[i] = (plane[i] + ptil.prediction(
                                    choice, plane, i, w, 1)) & 255
                    planes.append(bytes(plane))
                assert p == length
                tile[0::2] = planes[0]
                tile[1::2] = planes[1]
            else:
                raise AssertionError(f'unexpected mode {mode}')
            assert zlib.crc32(bytes(tile), zlib.crc32(
                payload, zlib.crc32(frame[pos:pos+13]))) == crc_stored
            for iy in range(h):
                at = (32*y+iy)*width*2 + 32*x*2
                out[at:at+w*2] = tile[iy*w*2:(iy+1)*w*2]
            pos += span
    assert pos == d
    return bytes(out)


class CountingReader:
    def __init__(self, path):
        self.file = open(path, 'rb', buffering=0)
        self.read_bytes = 0
        self.ranges = []

    def fileno(self):
        return self.file.fileno()

    def seekable(self):
        return True

    def seek(self, offset):
        return self.file.seek(offset)

    def read(self, length):
        start = self.file.tell()
        data = self.file.read(length)
        self.read_bytes += len(data)
        self.ranges.append((start, self.file.tell()))
        return data

    def close(self):
        self.file.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class Gray16CodecTests(unittest.TestCase):
    def test_roundtrip_preserves_both_bytes_and_mode(self):
        samples = [0, 1, 255, 256, 257, 0x7fff, 0x8000, 0xffff, 0x1234, 0xcafe]
        width = len(samples)
        data = tight_gray16(samples, width)
        frame, result = encode_gray16(data, width, 1, chunk=3)
        self.assertEqual(frame[5], 2)
        self.assertEqual(result['mode'], 'gray16')
        self.assertEqual(result['bytes'], len(data))
        decoded = ptil.decode(io.BytesIO(frame))
        self.assertEqual(decoded['mode'], 'gray16')
        self.assertEqual(decoded['sha256'], hashlib.sha256(data).hexdigest())
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'c.ptil'
            path.write_bytes(frame)
            with open(path, 'rb', buffering=0) as stream:
                raw, summary = ptil.read_tile(stream, 0, 0)
            self.assertEqual(raw, data)
            self.assertEqual(summary['mode'], 'gray16')
            self.assertEqual(summary['verification'], 'index-and-tile')
            self.assertEqual((summary['width'], summary['height']), (width, 1))
            self.assertGreater(summary['read_bytes'], 0)

    def test_multitile_roundtrip_with_predictable_and_random_planes(self):
        for width, height, seed in [(33, 33, 1), (35, 2, 2), (64, 65, 3), (1, 1, 4), (32, 32, 5)]:
            with self.subTest(width=width, height=height):
                samples = gray_samples(width, height, seed)
                data = tight_gray16(samples, width)
                frame, _ = encode_gray16(data, width, height, chunk=1)
                out = io.BytesIO()
                summary = ptil.decode(io.BytesIO(frame), out)
                self.assertEqual(out.getvalue(), data)
                self.assertEqual(summary['sha256'], hashlib.sha256(data).hexdigest())
                self.assertEqual(summary['tiles'],
                                 ((width+31)//32)*((height+31)//32))

    def test_odd_stride_padding_and_chunking_do_not_change_container(self):
        width, height = 5, 2
        row = width*2
        samples = gray_samples(width, height, 11)
        tight = tight_gray16(samples, width)
        reference, _ = encode_gray16(tight, width, height)
        for stride in (row+1, row+3, row+7):  # odd strides with odd padding
            for pad in (b'\x00', b'\xa5', b'\xff\x13\x7e\x9c\x04\xd2\x61'):
                need = stride-row
                padding = (pad * (need//len(pad)+1))[:need]
                padded = b''.join(tight[y*row:(y+1)*row] + padding
                                   for y in range(height))
                self.assertEqual(len(padded), stride*height)
                for chunk in (1, 2, 3, 7, 64, len(padded)):
                    frame, result = encode_gray16(padded, width, height, stride, chunk)
                    self.assertEqual(frame, reference,
                                     (stride, pad, chunk))
                    decoded = ptil.decode(io.BytesIO(frame))
                    self.assertEqual(decoded['sha256'],
                                     hashlib.sha256(tight).hexdigest())
        with self.assertRaises(ptil.CodecError) as err:
            ptil.encode([b'\x00'*row], io.BytesIO(), width, height, 'gray16', row-1)
        self.assertEqual((err.exception.category, err.exception.offset), ('stride', None))

    def test_raw_input_half_sample_and_trailing_rejected(self):
        with self.assertRaises(ptil.CodecError) as err:
            ptil.encode([b'\x01'], io.BytesIO(), 1, 1, 'gray16')
        self.assertEqual((err.exception.category, err.exception.offset),
                         ('raw-truncated', 1))
        with self.assertRaises(ptil.CodecError) as err:
            ptil.encode([b'\x01\x02\x03'], io.BytesIO(), 1, 1, 'gray16')
        self.assertEqual((err.exception.category, err.exception.offset),
                         ('raw-trailing', 2))
        with self.assertRaises(ptil.CodecError) as err:
            ptil.encode([b'\x01\x02'], io.BytesIO(), 1, 1, 'gray16',
                         limits=ptil.Limits(raw=1))
        self.assertEqual(err.exception.category, 'raw-limit')

    def test_every_container_cut_and_byte_at_a_time(self):
        data = capacity_image(1, 314159)[:257*2*7]  # first block row slice-ish small
        width, height = 257, 7
        frame, _ = encode_gray16(data, width, height)
        for cut in range(len(frame)+1):
            decoder = ptil.Decoder()
            decoder.feed(frame[:cut])
            if cut < len(frame):
                with self.assertRaises(ptil.CodecError) as err:
                    decoder.finish()
                self.assertEqual((err.exception.category, err.exception.offset),
                                 ('truncated', cut))
                decoder.reset()
                decoder.feed(frame[:cut])
            decoder.feed(frame[cut:])
            result = decoder.finish()
            self.assertEqual(result['bytes'], len(data))
        decoder = ptil.Decoder()
        for byte in frame:
            decoder.feed(bytes([byte]))
        self.assertEqual(decoder.finish()['sha256'], hashlib.sha256(data).hexdigest())

    def assert_fault_stable(self, frame, category, offset, mutate=None):
        if mutate is not None:
            frame = mutate(bytearray(frame))
        for step in (1, 7, 65536):
            decoder = ptil.Decoder()
            with self.assertRaises(ptil.CodecError) as err:
                for pos in range(0, len(frame), step):
                    decoder.feed(bytes(frame[pos:pos+step]))
                decoder.finish()
            self.assertEqual((err.exception.category, err.exception.offset),
                             (category, offset), (step,))
            with self.assertRaisesRegex(ptil.CodecError, 'session-state'):
                decoder.feed(b'')
            decoder.reset()
            valid, _ = encode_gray16(b'\x2a\x1b', 1, 1)
            decoder.feed(valid)
            decoder.finish()

    def test_header_and_footer_faults_stable_across_chunking(self):
        frame, _ = encode_gray16(tight_gray16(gray_samples(35, 2, 7), 35), 35, 2)
        self.assert_fault_stable(frame, 'pixel-mode', 5,
                                 lambda b: (struct.pack_into('<B', b, 5, 4), tc.resign(b))[1])
        self.assert_fault_stable(frame, 'magic', 0,
                                 lambda b: (b.__setitem__(0, 0), tc.resign(b))[1])
        self.assert_fault_stable(frame, 'version', 4,
                                 lambda b: (b.__setitem__(4, 2), tc.resign(b))[1])
        self.assert_fault_stable(frame, 'reserved', 6,
                                 lambda b: (b.__setitem__(6, 1), tc.resign(b))[1])
        self.assert_fault_stable(frame, 'tile-count', 16,
                                 lambda b: (struct.pack_into('<I', b, 16, 99), tc.resign(b))[1])
        self.assert_fault_stable(frame, 'index-sha256', len(frame)-64,
                                 lambda b: (b.__setitem__(len(b)-64, b[len(b)-64] ^ 1), b)[1])
        self.assert_fault_stable(frame, 'frame-sha256', len(frame)-32,
                                 lambda b: (b.__setitem__(len(b)-32, b[-32] ^ 1), b)[1])
        self.assert_fault_stable(frame + b'!', 'trailing', len(frame))
        self.assert_fault_stable(frame[:-1], 'truncated', len(frame)-1)

    def test_directory_overlap_rejected_even_after_resign(self):
        frame, _ = encode_gray16(tight_gray16(gray_samples(33, 33, 9), 33), 33, 33)
        tail = len(frame)-76
        d, n = struct.unpack_from('<QI', frame, tail)
        # Second entry of the first directory group starts at d+28; its offset
        # field is at d+28+4.  Point it at the first record (overlap).
        bad = bytearray(frame)
        struct.pack_into('<Q', bad, d+28+4, 20)
        tc.resign(bad)
        self.assert_fault_stable(bytes(bad), 'directory-offset', d+32)
        # A gap (offset far ahead) breaks sequential coverage.
        bad = bytearray(frame)
        struct.pack_into('<Q', bad, d+28+4, 100000)
        tc.resign(bad)
        self.assert_fault_stable(bytes(bad), 'directory-offset', d+32)

    def test_recomputed_checksums_cannot_hide_dimension_contradiction(self):
        # One 1x1 gray16 tile declared as mode 0 with L=1 although the tile
        # needs two sample bytes.  Record CRC and both container digests are
        # recomputed, yet the structural length check must fire first.
        bad = build_gray16_container(1, 1, [(0, 0, 0, b'\x01', b'\x01')])
        self.assertEqual(bad[5], 2)
        self.assert_fault_stable(bad, 'raw-length', 29)

        # Header width change on a real multi-tile frame with re-signed digests
        # produces a structural contradiction before any CRC judgement.
        frame, _ = encode_gray16(tight_gray16(gray_samples(33, 33, 13), 33), 33, 33)
        bad = bytearray(frame)
        struct.pack_into('<I', bad, 8, 34)  # width 33 -> 34
        tc.resign(bad)
        with self.assertRaises(ptil.CodecError) as err:
            ptil.decode(io.BytesIO(bytes(bad)))
        self.assertIn(err.exception.category,
                      ('raw-length', 'packet-length', 'tile-incomplete', 'packet-truncated'))

    def test_mode5_structural_faults_and_offsets(self):
        # Bad plane selector.
        frame = build_gray16_container(1, 1, [(0, 0, 5, bytes([9, 0]), b'\x00\x00')])
        self.assert_fault_stable(frame, 'predictor', 33)
        # Packet count exceeds the one-byte plane target.
        payload = bytes([1, 0, 0, 5])
        frame = build_gray16_container(1, 1, [(0, 0, 5, payload, b'\x00\x00')])
        self.assert_fault_stable(frame, 'packet-length', 36)
        # Missing count byte at payload end.
        frame = build_gray16_container(1, 1, [(0, 0, 5, bytes([1, 1, 0]), b'\x00\x00')])
        self.assert_fault_stable(frame, 'packet-truncated', 36)
        # Extra byte after both planes exhausted.
        frame = build_gray16_container(1, 1, [(0, 0, 5, bytes([0, 0, 0x2a, 0x1b, 0]),
                                              b'\x2a\x1b')])
        self.assert_fault_stable(frame, 'payload-trailing', 37)

    def test_payload_byte_corruption_reports_crc_offset(self):
        frame, _ = encode_gray16(tight_gray16(gray_samples(33, 33, 17), 33), 33, 33)
        # First record starts at 20; its length field is at 29 and its CRC
        # field at 20 + 13 + L.  Corrupt the first payload byte at 33.
        length = struct.unpack_from('<I', frame, 29)[0]
        crc_at = 20 + 13 + length
        bad = bytearray(frame)
        bad[33] ^= 0x01
        self.assert_fault_stable(bytes(bad), 'crc', crc_at)

    def test_receiver_never_gets_failed_block(self):
        data = tight_gray16(gray_samples(33, 33, 21), 33)
        frame, _ = encode_gray16(data, 33, 33)
        delivered = []
        decoder = ptil.Decoder(lambda *args: delivered.append(args))
        for byte in frame:
            decoder.feed(bytes([byte]))
        summary = decoder.finish()
        self.assertEqual(len(delivered), 4)
        self.assertEqual(sum(args[2]*args[3]*2 for args in delivered), len(data))
        self.assertEqual(summary['sha256'], hashlib.sha256(data).hexdigest())

        delivered = []
        decoder = ptil.Decoder(lambda *args: delivered.append(args))
        bad = bytearray(frame)
        bad[33] ^= 0x01  # corrupt the first record's payload
        with self.assertRaises(ptil.CodecError) as err:
            decoder.feed(bytes(bad))
        self.assertEqual(err.exception.category, 'crc')
        self.assertEqual(delivered, [])
        decoder.reset()
        decoder.feed(frame)
        self.assertEqual(decoder.finish()['mode'], 'gray16')

    def test_limits_apply_to_gray16_declarations(self):
        frame, _ = encode_gray16(b'\x01\x02', 1, 1)
        with self.assertRaisesRegex(ptil.CodecError, 'expanded-limit'):
            ptil.Decoder(limits=ptil.Limits(expanded=1)).feed(frame)
        with self.assertRaisesRegex(ptil.CodecError, 'payload-length'):
            ptil.Decoder(limits=ptil.Limits(payload=1)).feed(frame)
        with self.assertRaisesRegex(ptil.CodecError, 'chunk-limit'):
            ptil.Decoder(limits=ptil.Limits(chunk=4)).feed(frame)
        with self.assertRaisesRegex(ptil.CodecError, 'raw-limit'):
            ptil.encode(iter([b'\x01\x02']), io.BytesIO(), 1, 1, 'gray16',
                        limits=ptil.Limits(raw=1))

    def test_independent_reader_matches_library(self):
        data = tight_gray16(gray_samples(40, 40, 33), 40)
        frame, _ = encode_gray16(data, 40, 40)
        self.assertEqual(independent_read_gray16(frame), data)
        decoded = ptil.decode(io.BytesIO(frame))
        self.assertEqual(decoded['sha256'], hashlib.sha256(data).hexdigest())
        # And the independent parser accepts the capacity-style structured frame.
        cap = capacity_image(1, 314159)
        cap_frame, _ = encode_gray16(cap, WIDTH, HEIGHT)
        self.assertEqual(independent_read_gray16(cap_frame), cap)

    def test_independent_mode0_container_decodes(self):
        width, height = 35, 17
        samples = gray_samples(width, height, 31)
        data = tight_gray16(samples, width)
        cols, rows = (width+31)//32, (height+31)//32
        records = []
        for y in range(rows):
            h = min(32, height-32*y)
            for x in range(cols):
                w = min(32, width-32*x)
                tile = b''.join(
                    data[(32*y+iy)*width*2 + 32*x*2:(32*y+iy)*width*2 + (32*x+w)*2]
                    for iy in range(h))
                self.assertEqual(len(tile), w*h*2)
                records.append((x, y, 0, tile, tile))
        frame = build_gray16_container(width, height, records)
        self.assertEqual(ptil.decode(io.BytesIO(frame))['sha256'],
                         hashlib.sha256(data).hexdigest())
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'m0.ptil'
            path.write_bytes(frame)
            with CountingReader(path) as reader:
                raw, summary = ptil.read_tile(reader, 1, 0)
            w, h = min(32, width-32), height
            expected = b''.join(
                data[y*width*2+32*2:y*width*2+width*2] for y in range(h))
            self.assertEqual(raw, expected)
            self.assertEqual(summary['mode'], 'gray16')
            self.assertLessEqual(reader.read_bytes, READ_LIMIT)

    def test_fixed_payload_read_budget_and_other_block_corruption(self):
        image = capacity_image(3, 314159)
        frame, _ = encode_gray16(image, WIDTH, HEIGHT)
        with tempfile.TemporaryDirectory() as temp:
            good = Path(temp)/'good.ptil'
            good.write_bytes(frame)
            expected_tl = b''.join(image[y*WIDTH*2:y*WIDTH*2+64] for y in range(32))
            px, py = 256, 192
            expected_br = image[py*WIDTH*2+px*2:py*WIDTH*2+px*2+2]
            with CountingReader(good) as reader:
                tl, s_tl = ptil.read_tile(reader, 0, 0)
                tl_reads = reader.read_bytes
                tl_ranges = list(reader.ranges)
            self.assertEqual(tl, expected_tl)
            self.assertEqual((s_tl['width'], s_tl['height']), (32, 32))
            self.assertEqual(s_tl['mode'], 'gray16')
            self.assertEqual(s_tl['verification'], 'index-and-tile')
            self.assertEqual(tl_reads, s_tl['read_bytes'])
            self.assertLessEqual(tl_reads, READ_LIMIT)
            self.assertEqual(tl_reads, 3253)  # header+tail+whole index+record+raw body

            with CountingReader(good) as reader:
                br, s_br = ptil.read_tile(reader, 8, 6)
                br_reads = reader.read_bytes
            self.assertEqual(br, expected_br)
            self.assertEqual((s_br['width'], s_br['height']), (1, 1))
            self.assertLessEqual(br_reads, READ_LIMIT)
            self.assertEqual(br_reads, 1207)

            # Corrupt only the first record's pixel payload; the last tile read
            # (bottom-right single sample) must still succeed and never touch
            # the corrupted range.
            damaged = bytearray(frame)
            damaged[33] ^= 0x01
            bad_path = Path(temp)/'damaged.ptil'
            bad_path.write_bytes(damaged)
            with CountingReader(bad_path) as reader:
                raw, summary = ptil.read_tile(reader, 8, 6)
                ranges = list(reader.ranges)
            self.assertEqual(raw, expected_br)
            self.assertEqual(summary['verification'], 'index-and-tile')
            self.assertFalse(any(start <= 33 < stop for start, stop in ranges))
            with self.assertRaises(ptil.CodecError) as err:
                ptil.decode(io.BytesIO(bytes(damaged)))
            self.assertEqual(err.exception.category, 'crc')

            # Corrupting the target block itself must fail the local read.
            tail = len(frame)-76
            directory_start, directory_n = struct.unpack_from('<QI', frame, tail)
            cursor = directory_start
            target_offset = None
            for ty in range((HEIGHT+31)//32):
                group_row, group_count, _ = struct.unpack_from('<III', frame, cursor)
                self.assertEqual(group_row, ty)
                cursor += 12
                for tx in range(group_count):
                    column, record_offset, _span = struct.unpack_from('<IQI', frame, cursor)
                    cursor += 16
                    if (column, ty) == (8, 6):
                        target_offset = record_offset
            self.assertIsNotNone(target_offset)
            damaged_target = bytearray(frame)
            damaged_target[target_offset+13] ^= 0x01
            bad_target = Path(temp)/'bad-target.ptil'
            bad_target.write_bytes(damaged_target)
            with open(bad_target, 'rb', buffering=0) as stream:
                with self.assertRaises(ptil.CodecError) as err:
                    ptil.read_tile(stream, 8, 6)
            self.assertEqual(err.exception.category, 'crc')

    def test_short_writer_progress_preserves_gray16_bytes(self):
        data = tight_gray16(gray_samples(37, 5, 41), 37)
        writer = tc.ShortWriter()  # accepts only 3 bytes per write but advances
        result = ptil.encode((data[i:i+13] for i in range(0, len(data), 13)),
                             writer, 37, 5, 'gray16')
        frame = writer.getvalue()
        self.assertEqual(result['bytes'], len(data))
        self.assertEqual(ptil.decode(io.BytesIO(frame))['sha256'],
                         hashlib.sha256(data).hexdigest())
        reference, _ = encode_gray16(data, 37, 5)
        self.assertEqual(frame, reference)

    def test_tile_coordinate_bounds(self):
        frame, _ = encode_gray16(tight_gray16(gray_samples(33, 33, 5), 33), 33, 33)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'c.ptil'
            path.write_bytes(frame)
            for x, y in [(-1, 0), (2, 0), (0, -1), (0, 2), (99, 99)]:
                with open(path, 'rb', buffering=0) as stream:
                    with self.assertRaises(ptil.CodecError) as err:
                        ptil.read_tile(stream, x, y)
                self.assertEqual(err.exception.category, 'tile-coordinate')


class Gray16CLITests(unittest.TestCase):
    def invoke(self, args, **kwargs):
        return subprocess.run(COMMAND + list(map(str, args)), capture_output=True,
                              timeout=30, **kwargs)

    def test_cli_gray16_publish_decode_tile(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            width, height = 35, 33
            samples = gray_samples(width, height, 77)
            raw = root/'pixels.raw'
            raw.write_bytes(tight_gray16(samples, width))
            container = root/'image.ptil'
            proc = self.invoke(['encode', raw, '--width', width, '--height', height,
                                '--mode', 'gray16', '--output', container])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            info = json.loads(proc.stdout)
            self.assertEqual(info['mode'], 'gray16')
            self.assertEqual(info['bytes'], width*height*2)
            self.assertTrue(container.exists() and container.stat().st_size > 0)

            decoded = root/'copy.raw'
            proc = self.invoke(['decode', container, '--output', decoded])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(decoded.read_bytes(), raw.read_bytes())
            self.assertEqual(json.loads(proc.stdout)['verification'], 'full')

            proc = self.invoke(['verify', container])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)['mode'], 'gray16')

            tl = root/'tl.raw'
            proc = self.invoke(['tile', container, '--x', 0, '--y', 0, '--output', tl])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            tile_info = json.loads(proc.stdout)
            self.assertEqual((tile_info['x'], tile_info['y'],
                              tile_info['width'], tile_info['height']), (0, 0, 32, 32))
            self.assertEqual(tile_info['mode'], 'gray16')
            self.assertEqual(tile_info['verification'], 'index-and-tile')
            self.assertLessEqual(tile_info['read_bytes'], READ_LIMIT)
            expected_tl = b''.join(raw.read_bytes()[y*width*2:y*width*2+64]
                                   for y in range(32))
            self.assertEqual(tl.read_bytes(), expected_tl)

            br = root/'br.raw'
            proc = self.invoke(['tile', container, '--x', 1, '--y', 1, '--output', br])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            br_info = json.loads(proc.stdout)
            self.assertEqual((br_info['width'], br_info['height']), (3, 1))
            self.assertLessEqual(br_info['read_bytes'], READ_LIMIT)
            expected_br = b''.join(
                raw.read_bytes()[(32+y)*width*2+64:(32+y)*width*2+64+6] for y in range(1))
            self.assertEqual(br.read_bytes(), expected_br)

    def test_cli_fixed_payload_read_budget_in_separate_process(self):
        image = capacity_image(3, 314259)
        frame, _ = encode_gray16(image, WIDTH, HEIGHT)
        with tempfile.TemporaryDirectory() as temp:
            container = Path(temp)/'fixed.ptil'
            container.write_bytes(frame)
            for x, y, size in [(0, 0, 2048), (8, 6, 2)]:
                out = Path(temp)/f't{x}-{y}.raw'
                proc = self.invoke(['tile', container, '--x', x, '--y', y, '--output', out])
                self.assertEqual(proc.returncode, 0, proc.stderr)
                info = json.loads(proc.stdout)
                self.assertEqual(info['mode'], 'gray16')
                self.assertEqual(info['bytes'], size)
                self.assertLessEqual(info['read_bytes'], READ_LIMIT, info)
                self.assertEqual(out.stat().st_size, size)
            expected_br = image[192*WIDTH*2+256*2:192*WIDTH*2+256*2+2]
            self.assertEqual((Path(temp)/'t8-6.raw').read_bytes(), expected_br)

    def test_cli_gray16_stdin_eof_withhold_keeps_old_target(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp)/'out'
            target.write_bytes(b'old-gray16')
            args = ['encode', '-', '--width', '1', '--height', '1', '--mode', 'gray16',
                    '--timeout', '0.3', '--output', str(target)]
            with subprocess.Popen(COMMAND+args, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                try:
                    proc.stdin.write(b'\x2a')  # only the low byte of a 2-byte sample
                    proc.stdin.flush()
                    self.assertEqual(proc.wait(timeout=5), 1)
                    self.assertEqual(json.loads(proc.stderr.read()),
                                     {'error': 'deadline', 'offset': 1})
                finally:
                    if proc.poll() is None:
                        proc.kill()
            self.assertEqual(target.read_bytes(), b'old-gray16')

    def test_cli_gray16_barrier_kill_conflict_and_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            width, height = 17, 13
            raw_path = root/'pixels.raw'
            raw = tight_gray16(gray_samples(width, height, 91), width)
            raw_path.write_bytes(raw)
            output = root/'out.ptil'
            output.write_bytes(b'old published gray16')
            reference, _ = encode_gray16(raw, width, height)
            command = COMMAND + list(map(str, ['encode', raw_path, '--width', width,
                                               '--height', height, '--mode', 'gray16',
                                               '--output', output]))
            rr, rw = os.pipe()
            gr, gw = os.pipe()
            env = dict(os.environ, PTIL_TEST_BARRIER='1', PTIL_TEST_READY_FD=str(rw),
                       PTIL_TEST_RELEASE_FD=str(gr))
            try:
                with subprocess.Popen(command, env=env, pass_fds=(rw, gr),
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                    try:
                        self.assertTrue(select.select([rr], [], [], 10)[0])
                        self.assertEqual(os.read(rr, 1), b'R')
                        other = self.invoke(['encode', raw_path, '--width', width,
                                             '--height', height, '--mode', 'gray16',
                                             '--output', output])
                        self.assertEqual(json.loads(other.stderr)['error'], 'output-busy')
                        os.kill(proc.pid, signal.SIGKILL)
                        stdout, stderr = proc.communicate(timeout=5)
                        self.assertEqual(proc.returncode, -signal.SIGKILL, (stdout, stderr))
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                self.assertEqual(output.read_bytes(), b'old published gray16')
                self.assertEqual(len(list(root.glob('*.stage/unpublished'))), 1)
                retry = self.invoke(['encode', raw_path, '--width', width, '--height',
                                     height, '--mode', 'gray16', '--output', output])
                self.assertEqual(retry.returncode, 0, retry.stderr)
                self.assertEqual(output.read_bytes(), reference)
                self.assertFalse(list(root.glob('*.stage')))
                info = json.loads(retry.stdout)
                self.assertEqual(info['mode'], 'gray16')
            finally:
                for fd in (rr, rw, gr, gw):
                    os.close(fd)


if __name__ == '__main__':
    unittest.main()
