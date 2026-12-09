"""Regression tests for the PTIL v1 rectangle crop entry point."""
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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import predictive_tile_container as ptil
import oracle

COMMAND = [sys.executable or shutil.which('python3', path=os.defpath + ':/usr/local/bin'),
           '-B', '-m', 'predictive_tile_container']

SEED = 314159
WIDTH, HEIGHT = 257, 193
CROP = (190, 61, 67, 132)  # x, y, width, height -> reaches (257, 193)
BUDGET = 48447


def matrix(w, h, channels):
    return [[tuple((x * 3 + y * 7 + c * 90) % 256 for c in range(channels))
             for x in range(w)] for y in range(h)]


def matrix_pixels(image):
    return bytes(value for row in image for pixel in row for value in pixel)


def independent_crop(tight, width, channels, rect):
    x, y, w, h = rect
    row = width * channels
    return b''.join(tight[(y + iy) * row + x * channels:
                          (y + iy) * row + (x + w) * channels] for iy in range(h))


def crop_tile_expected(crop_pixels, crop_w, crop_h, channels, tx, ty):
    bx, by = tx * 32, ty * 32
    bw, bh = min(32, crop_w - bx), min(32, crop_h - by)
    row = crop_w * channels
    return b''.join(crop_pixels[(by + iy) * row + bx * channels:
                                (by + iy) * row + (bx + bw) * channels]
                    for iy in range(bh))


def resign_index(data):
    """Re-sign only the index digest; leave the full-container hash stale."""
    tail = len(data) - 76
    start, size = struct.unpack_from('<QI', data, tail)
    digest = hashlib.sha256(data[:20] + data[start:start + size] + data[tail:tail + 12]).digest()
    data[tail + 12:tail + 44] = digest
    return data


def parse_layout(data):
    w, h, channels, count = struct.unpack_from('<IIII', data, 8)
    tail_at = len(data) - 76
    d, n = struct.unpack_from('<QI', data, tail_at)
    directory = data[d:d + n]
    entries = []
    pos = 0
    for ty in range((h + 31) // 32):
        _row, columns, _size = struct.unpack_from('<III', directory, pos)
        pos += 12
        for tx in range(columns):
            column, offset, span = struct.unpack_from('<IQI', directory, pos)
            pos += 16
            entries.append((tx, ty, column, offset, span))
    return dict(width=w, height=h, channels=channels, d=d, n=n, tail_at=tail_at,
                entries=entries)


def allowed_intervals(data, rect):
    layout = parse_layout(data)
    x, y, w, h = rect
    intervals = [(0, 20), (layout['tail_at'], len(data)),
                 (layout['d'], layout['d'] + layout['n'])]
    for tx, ty, _column, offset, span in layout['entries']:
        bw = min(32, layout['width'] - 32 * tx)
        bh = min(32, layout['height'] - 32 * ty)
        bx, by = 32 * tx, 32 * ty
        if x < bx + bw and x + w > bx and y < by + bh and y + h > by:
            intervals.append((offset, offset + span))
    return merge_intervals(intervals)


def merge_intervals(intervals):
    ordered = sorted((int(a), int(b)) for a, b in intervals if b > a)
    merged = []
    for start, stop in ordered:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], stop))
        else:
            merged.append((start, stop))
    return merged


class TrackingReader:
    """Real file reader recording every returned byte range and request size."""

    def __init__(self, path, short=0):
        self._fh = open(path, 'rb', buffering=0)
        self.short = short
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
        if self.short:
            amount = min(amount, self.short)
        start = self._fh.tell()
        data = self._fh.read(amount)
        self.ranges.append((start, start + len(data)))
        self.returned += len(data)
        return data

    def merged_ranges(self):
        return merge_intervals(self.ranges)

    def close(self):
        self._fh.close()


def encode_raw_frame(tight, width, height, channels, path, chunk=13):
    mode = 'gray8' if channels == 1 else 'rgb8'
    with open(path, 'wb') as out:
        ptil.encode((tight[i:i + chunk] for i in range(0, len(tight), chunk)),
                    out, width, height, mode, width * channels)


def run_crop_api(frame_path, rect, limits=ptil.DEFAULT, short=0, tracker=None):
    reader = tracker or TrackingReader(frame_path, short=short)
    output = io.BytesIO()
    try:
        summary, report = ptil.export_crop(reader, output, *rect, limits=limits)
    except BaseException:
        if tracker is None:
            reader.close()
        raise
    if tracker is None:
        reader.close()
    return output.getvalue(), summary, report


def crop_error(frame_path, rect, tile=None, limits=None, short=0):
    """Return (category, offset) for a crop, or for read_tile when tile given."""
    reader = TrackingReader(frame_path, short=short)
    try:
        if tile is None:
            try:
                ptil.export_crop(reader, io.BytesIO(), *rect,
                                 limits=limits or ptil.DEFAULT)
            except ptil.CodecError as exc:
                return exc.category, exc.offset
            self.fail('crop unexpectedly succeeded')
        tx, ty = tile
        try:
            ptil.read_tile(reader, tx, ty, limits=limits or ptil.DEFAULT)
        except ptil.CodecError as exc:
            return exc.category, exc.offset
        self.fail('tile unexpectedly succeeded')
    finally:
        reader.close()


class CropPixelTests(unittest.TestCase):
    def test_crop_matches_independent_slice_and_new_tile_grid(self):
        cases = [
            (1, 1, 1, [(0, 0, 1, 1)]),
            (37, 19, 1, [(0, 0, 37, 19), (5, 3, 10, 7), (30, 16, 7, 3),
                          (1, 1, 35, 17), (35, 17, 2, 2)]),
            (33, 33, 3, [(0, 0, 33, 33), (2, 3, 30, 28), (31, 31, 2, 2),
                          (4, 5, 20, 24)]),
            (65, 40, 1, [(10, 5, 55, 35), (0, 0, 1, 40), (64, 0, 1, 40)]),
            (35, 2, 3, [(2, 0, 33, 2), (0, 1, 35, 1)]),
        ]
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            for width, height, channels, rects in cases:
                image = matrix(width, height, channels)
                tight = matrix_pixels(image)
                frame = oracle.frame(image)
                source = temp / f'f-{width}-{height}-{channels}.ptil'
                source.write_bytes(frame)
                layout = parse_layout(frame)
                for rect in rects:
                    with self.subTest(w=width, h=height, c=channels, rect=rect):
                        x, y, cw, ch = rect
                        expected = independent_crop(tight, width, channels, rect)
                        tracker = TrackingReader(source)
                        crop_bytes, summary, report = run_crop_api(
                            source, rect, tracker=tracker)
                        tracker.close()
                        self.assertEqual(summary['width'], cw)
                        self.assertEqual(summary['height'], ch)
                        self.assertEqual(summary['mode'],
                                         {1: 'gray8', 3: 'rgb8'}[channels])
                        self.assertEqual(summary['bytes'], len(expected))
                        self.assertEqual(summary['sha256'],
                                         hashlib.sha256(expected).hexdigest())
                        decoded = ptil.decode(io.BytesIO(crop_bytes))
                        self.assertEqual(decoded['sha256'], summary['sha256'])
                        # The published container is a standalone PTIL image.
                        crop_path = temp / 'crop.ptil'
                        crop_path.write_bytes(crop_bytes)
                        with open(crop_path, 'rb', buffering=0) as cf:
                            pixel_out = io.BytesIO()
                            full = ptil.decode(cf, pixel_out)
                            self.assertEqual(pixel_out.getvalue(), expected)
                            self.assertEqual(full['sha256'], summary['sha256'])
                            columns = (cw + 31) // 32
                            rows = (ch + 31) // 32
                            self.assertEqual(summary['tiles'], columns * rows)
                            for ty in range(rows):
                                for tx in range(columns):
                                    raw, info = ptil.read_tile(cf, tx, ty)
                                    self.assertEqual(
                                        raw, crop_tile_expected(
                                            expected, cw, ch, channels, tx, ty))
                                    self.assertEqual((info['width'], info['height']),
                                                     (min(32, cw - 32 * tx),
                                                      min(32, ch - 32 * ty)))
                        # Source scope report: exactly the intersecting blocks.
                        want_tiles = sum(
                            1 for tx, ty, _c, off, span in layout['entries']
                            if x < 32 * tx + min(32, width - 32 * tx)
                            and x + cw > 32 * tx
                            and y < 32 * ty + min(32, height - 32 * ty)
                            and y + ch > 32 * ty)
                        self.assertEqual(report['intersecting_tiles'], want_tiles)
                        self.assertEqual(report['checked_tiles'], want_tiles)
                        self.assertEqual(report['verification'],
                                         'index-and-intersecting-tiles')
                        # Actual reader ranges are exactly the allowed ranges.
                        tracker2 = TrackingReader(source)
                        _b, _s, rep2 = run_crop_api(source, rect, tracker=tracker2)
                        self.assertEqual(tracker2.merged_ranges(),
                                         allowed_intervals(frame, rect))
                        self.assertEqual(tracker2.returned, rep2['read_bytes'])
                        tracker2.close()

    def test_seed_workload_budget_and_bottom_right_tile(self):
        channels = 3
        tight = random.Random(SEED + 4).randbytes(WIDTH * HEIGHT * channels)
        expected = independent_crop(tight, WIDTH, channels, CROP)
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'random.ptil'
            encode_raw_frame(tight, WIDTH, HEIGHT, channels, source)
            frame = source.read_bytes()
            self.assertEqual(len(expected), 67 * 132 * 3)
            for chunk in (1, 4096, 65536):
                with self.subTest(chunk=chunk):
                    limits = ptil.Limits(chunk=chunk)
                    tracker = TrackingReader(source)
                    crop_bytes, summary, report = run_crop_api(
                        source, CROP, limits=limits, tracker=tracker)
                    self.assertLessEqual(tracker.max_request, chunk)
                    self.assertLessEqual(tracker.max_request, 65536)
                    self.assertEqual(tracker.returned, BUDGET)
                    self.assertEqual(report['read_bytes'], BUDGET)
                    self.assertLessEqual(report['read_bytes'], BUDGET)
                    self.assertEqual(tracker.merged_ranges(),
                                     allowed_intervals(frame, CROP))
                    self.assertEqual(summary['sha256'],
                                     hashlib.sha256(expected).hexdigest())
                    crop_path = Path(temp) / f'crop-{chunk}.ptil'
                    crop_path.write_bytes(crop_bytes)
                    with open(crop_path, 'rb', buffering=0) as cf:
                        raw, info = ptil.read_tile(cf, 2, 4)  # bottom-right partial
                        self.assertEqual((info['width'], info['height']), (3, 4))
                        self.assertEqual(
                            raw, crop_tile_expected(expected, 67, 132, 3, 2, 4))
                    tracker.close()

    def test_flat_gray_seed_crop(self):
        channels = 1
        tight = bytes([37]) * (WIDTH * HEIGHT)
        expected = independent_crop(tight, WIDTH, channels, CROP)
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'flat.ptil'
            encode_raw_frame(tight, WIDTH, HEIGHT, channels, source)
            tracker = TrackingReader(source)
            crop_bytes, summary, report = run_crop_api(source, CROP, tracker=tracker)
            tracker.close()
            self.assertEqual(summary['mode'], 'gray8')
            self.assertEqual(summary['sha256'], hashlib.sha256(expected).hexdigest())
            self.assertEqual(report['intersecting_tiles'], 24)
            self.assertLess(report['read_bytes'], BUDGET)
            crop_path = Path(temp) / 'flat-crop.ptil'
            crop_path.write_bytes(crop_bytes)
            with open(crop_path, 'rb', buffering=0) as cf:
                raw, info = ptil.read_tile(cf, 2, 4)
                self.assertEqual((info['width'], info['height']), (3, 4))
                self.assertEqual(raw, crop_tile_expected(expected, 67, 132, 1, 2, 4))

    def test_golden_full_crop_is_golden(self):
        golden = bytes.fromhex(
            '5054494c01010000010000000100000001000000'
            '0000000000000000000100000025'
            'e2d478bf0000000001000000100000000000000014000000000000001200000026000000000000001c000000e87a4ce392c5f1e5f01dc5e3801fd0a99e54713558eec1bf82ef098aa4cab96535e1a4977dffb686dd435908c1171e2c8242ce777c9a892d93238fd5b096f781')
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'golden.ptil'
            source.write_bytes(golden)
            crop_bytes, summary, report = run_crop_api(source, (0, 0, 1, 1))
            self.assertEqual(crop_bytes, golden)
            self.assertEqual(summary['sha256'],
                             hashlib.sha256(b'%').hexdigest())
            # header 20 + tail 76 + directory 28 + one record span 18
            self.assertEqual(report['read_bytes'], 20 + 76 + 28 + 18)


class CropCliTests(unittest.TestCase):
    def invoke(self, args, **kwargs):
        return subprocess.run(COMMAND + list(map(str, args)), cwd=ROOT,
                              capture_output=True, timeout=20, **kwargs)

    def test_cli_crop_verify_decode_tile_and_summary(self):
        image = matrix(33, 33, 1)
        frame = oracle.frame(image)
        expected = independent_crop(matrix_pixels(image), 33, 1, (4, 5, 20, 24))
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / 'image.ptil'
            source.write_bytes(frame)
            output = root / 'crop.ptil'
            proc = self.invoke(['crop', source, '--x', 4, '--y', 5,
                                '--width', 20, '--height', 24, '--output', output])
            self.assertEqual(proc.returncode, 0, proc.stderr.decode())
            result = json.loads(proc.stdout)
            self.assertEqual((result['width'], result['height'], result['mode'],
                              result['tiles']), (20, 24, 'gray8', 1))
            self.assertEqual(result['crop_verification'], 'full')
            sv = result['source_verification']
            self.assertEqual(sv['verification'], 'index-and-intersecting-tiles')
            self.assertEqual(sv['scope'], 'source-local')
            self.assertEqual(sv['intersecting_tiles'], 1)
            self.assertEqual(sv['checked_tiles'], 1)
            self.assertGreater(sv['read_bytes'], 0)
            # The published crop passes the existing verifier.
            verified = self.invoke(['verify', output])
            self.assertEqual(verified.returncode, 0, verified.stderr.decode())
            self.assertEqual(json.loads(verified.stdout)['verification'], 'full')
            raw_out = root / 'crop.raw'
            decoded = self.invoke(['decode', output, '--output', raw_out])
            self.assertEqual(decoded.returncode, 0, decoded.stderr.decode())
            self.assertEqual(raw_out.read_bytes(), expected)
            # Existing tile reads work in the new crop coordinates.
            tile_out = root / 'tile.raw'
            tiled = self.invoke(['tile', output, '--x', 0, '--y', 0, '--output', tile_out])
            self.assertEqual(tiled.returncode, 0, tiled.stderr.decode())
            info = json.loads(tiled.stdout)
            self.assertEqual((info['width'], info['height']), (20, 24))
            self.assertEqual(tile_out.read_bytes(), expected)
            # Alias entry point behaves identically.
            alias_out = root / 'alias.ptil'
            alias = self.invoke(['extract', source, '--x', 4, '--y', 5,
                                  '--width', 20, '--height', 24, '--output', alias_out])
            self.assertEqual(alias.returncode, 0, alias.stderr.decode())
            self.assertEqual(alias_out.read_bytes(), output.read_bytes())

    def test_cli_rectangle_rejection_keeps_absence(self):
        frame = oracle.frame(matrix(8, 8, 1))
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / 'image.ptil'
            source.write_bytes(frame)
            cases = [
                (['--x', '0', '--y', '0', '--width', '0', '--height', '1'], 'crop-size'),
                (['--x', '0', '--y', '0', '--width', '1', '--height', '0'], 'crop-size'),
                (['--x', '0', '--y', '0', '--width=-1', '--height', '1'], 'crop-size'),
                (['--x=-1', '--y', '0', '--width', '1', '--height', '1'], 'crop-origin'),
                (['--x', '7', '--y', '0', '--width', '2', '--height', '1'], 'crop-bounds'),
                (['--x', '0', '--y', '7', '--width', '1', '--height', '2'], 'crop-bounds'),
                (['--x', '0', '--y', '0', '--width', '9', '--height', '1'], 'crop-bounds'),
            ]
            for extra, category in cases:
                output = root / 'bad.ptil'
                args = ['crop', source, '--output', output, *extra]
                proc = self.invoke(args)
                self.assertEqual(proc.returncode, 1, (extra, proc.stderr.decode()))
                error = json.loads(proc.stderr)
                self.assertEqual(error['error'], category, (extra, error))
                self.assertIsNone(error['offset'])
                self.assertFalse(output.exists())
                self.assertFalse(list(root.glob('*.stage')))


class CropDamageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix='ptil-crop-damage-')
        cls.root = Path(cls.temp.name)
        # Seed-scale random RGB source (all intersecting records are mode 0).
        cls.random_tight = random.Random(SEED + 4).randbytes(WIDTH * HEIGHT * 3)
        cls.random_source = cls.root / 'random.ptil'
        encode_raw_frame(cls.random_tight, WIDTH, HEIGHT, 3, cls.random_source)
        cls.random_frame = cls.random_source.read_bytes()
        cls.expected_seed = independent_crop(cls.random_tight, WIDTH, 3, CROP)
        # Constant gray source with compressed intersecting records.
        cls.flat_tight = bytes([37]) * (WIDTH * HEIGHT)
        cls.flat_source = cls.root / 'flat.ptil'
        encode_raw_frame(cls.flat_tight, WIDTH, HEIGHT, 1, cls.flat_source)
        cls.flat_frame = cls.flat_source.read_bytes()
        # Small two-column gray frame for directory mutation parity.
        cls.small_frame = oracle.frame(matrix(33, 1, 1))
        cls.small_source = cls.root / 'small.ptil'
        cls.small_source.write_bytes(cls.small_frame)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_corrupt_nonintersecting_payload_is_irrelevant(self):
        layout = parse_layout(self.random_frame)
        target = next(e for e in layout['entries'] if (e[1], e[0]) == (0, 0))
        _tx, _ty, _col, offset, span = target
        bad = bytearray(self.random_frame)
        bad[offset + 13] ^= 0xFF  # first payload byte of tile (0,0), outside crop
        bad_path = self.root / 'other-payload.ptil'
        bad_path.write_bytes(bad)
        # The corruption is real for a full verification.
        with self.assertRaises(ptil.CodecError):
            ptil.decode(io.BytesIO(bytes(bad)))
        tracker = TrackingReader(bad_path)
        crop_bytes, summary, report = run_crop_api(bad_path, CROP, tracker=tracker)
        tracker.close()
        self.assertEqual(summary['sha256'],
                         hashlib.sha256(self.expected_seed).hexdigest())
        self.assertEqual(report['checked_tiles'], 24)
        # The damaged record is never read.
        self.assertFalse(any(a < offset + span and b > offset
                             for a, b in tracker.merged_ranges()))
        self.assertEqual(tracker.merged_ranges(), allowed_intervals(bytes(bad), CROP))

    def test_corrupt_full_container_hash_tolerated(self):
        bad = bytearray(self.random_frame)
        bad[-1] ^= 0x01  # last byte of the full-container SHA-256 field
        bad_path = self.root / 'frame-hash.ptil'
        bad_path.write_bytes(bad)
        tracker = TrackingReader(bad_path)
        crop_bytes, summary, report = run_crop_api(bad_path, CROP, tracker=tracker)
        tracker.close()
        self.assertEqual(summary['sha256'],
                         hashlib.sha256(self.expected_seed).hexdigest())
        self.assertEqual(report['read_bytes'], BUDGET)

    def test_index_valid_but_directory_overlap_or_bounds_rejected(self):
        data = self.small_frame
        layout = parse_layout(data)
        d = layout['d']
        # Crop (32,0,1,1) intersects only tile column 1.
        rect = (32, 0, 1, 1)
        mutations = [
            ('entry0-offset-out', d + 16, '<Q', d, 'directory-offset', d + 16),
            ('entry0-span-huge', d + 24, '<I', 0xFFFFFFFF, 'directory-span', d + 24),
            ('entry1-offset-overlap', d + 32, '<Q', 20, 'directory-offset', d + 32),
            ('group-length', d + 8, '<I', 31, 'directory-group-length', d + 8),
        ]
        for name, at, form, value, category, offset in mutations:
            with self.subTest(mutation=name):
                bad = bytearray(data)
                struct.pack_into(form, bad, at, value)
                resign_index(bad)
                path = self.root / f'dir-{name}.ptil'
                path.write_bytes(bad)
                crop_result = crop_error(path, rect)
                tile_result = crop_error(path, rect, tile=(1, 0))
                self.assertEqual(crop_result, (category, offset), crop_result)
                self.assertEqual(tile_result, (category, offset), tile_result)
                chunked = crop_error(path, rect, limits=ptil.Limits(chunk=1))
                self.assertEqual(chunked, (category, offset), chunked)

    def test_intersecting_record_errors_match_tile_and_chunking(self):
        layout = parse_layout(self.random_frame)
        tx, ty = 5, 1
        entry = next(e for e in layout['entries'] if (e[0], e[1]) == (tx, ty))
        offset, span = entry[3], entry[4]
        cases = [
            ('bad-mode', offset + 8, '<B', 9, 'predictor', offset + 8, self.random_source),
            ('crc-payload', offset + 13, '<B', None, 'crc', offset + span - 4,
             self.random_source),
        ]
        for name, at, form, value, category, expected_offset, source in cases:
            with self.subTest(mutation=name):
                bad = bytearray(source.read_bytes())
                if value is None:
                    bad[at] ^= 0x01
                else:
                    struct.pack_into(form, bad, at, value)
                path = self.root / f'rec-{name}.ptil'
                path.write_bytes(bad)
                self.assertEqual(crop_error(path, CROP), (category, expected_offset))
                self.assertEqual(crop_error(path, CROP, tile=(tx, ty)),
                                 (category, expected_offset))
                self.assertEqual(crop_error(path, CROP, limits=ptil.Limits(chunk=7)),
                                 (category, expected_offset))
                short_reader = TrackingReader(path, short=2)
                try:
                    with self.assertRaises(ptil.CodecError) as err:
                        ptil.export_crop(short_reader, io.BytesIO(), *CROP)
                    self.assertEqual((err.exception.category, err.exception.offset),
                                     (category, expected_offset))
                finally:
                    short_reader.close()

    def test_compressed_intersecting_span_and_packet_errors(self):
        layout = parse_layout(self.flat_frame)
        # Find a full 32x32 mode-4 intersecting tile.
        chosen = None
        for e in layout['entries']:
            tx, ty, _col, offset, span = e
            if not (5 <= tx <= 7 and 1 <= ty <= 5):
                continue
            mode, length = struct.unpack_from('<BI', self.flat_frame, offset + 8)
            if mode == 4 and length >= 2:
                chosen = (tx, ty, offset, span, length)
                break
        self.assertIsNotNone(chosen)
        tx, ty, offset, span, length = chosen
        # Length field disagrees with the directory span -> record-span.
        bad = bytearray(self.flat_frame)
        struct.pack_into('<I', bad, offset + 9, length + 1)
        path = self.root / 'span-mismatch.ptil'
        path.write_bytes(bad)
        expected = ('record-span', offset + 9)
        self.assertEqual(crop_error(path, CROP), expected)
        self.assertEqual(crop_error(path, CROP, tile=(tx, ty)), expected)
        self.assertEqual(crop_error(path, CROP, limits=ptil.Limits(chunk=3)), expected)
        # Invalid packet tag at the payload start.
        bad = bytearray(self.flat_frame)
        bad[offset + 13] = 2
        path = self.root / 'bad-tag.ptil'
        path.write_bytes(bad)
        expected = ('packet-tag', offset + 13)
        self.assertEqual(crop_error(path, CROP), expected)
        self.assertEqual(crop_error(path, CROP, tile=(tx, ty)), expected)
        # Zero packet count at the count field.
        bad = bytearray(self.flat_frame)
        bad[offset + 14] = 0
        path = self.root / 'bad-count.ptil'
        path.write_bytes(bad)
        expected = ('packet-length', offset + 14)
        self.assertEqual(crop_error(path, CROP), expected)
        self.assertEqual(crop_error(path, CROP, tile=(tx, ty)), expected)

    def test_truncated_source_rejected(self):
        for cut in (20, 76, 1000, len(self.random_frame) - 1):
            path = self.root / f'trunc-{cut}.ptil'
            path.write_bytes(self.random_frame[:cut])
            reader = TrackingReader(path)
            try:
                with self.assertRaises(ptil.CodecError):
                    ptil.export_crop(reader, io.BytesIO(), *CROP)
            finally:
                reader.close()

    def test_short_reads_keep_pixels_and_diagnostics(self):
        tracker = TrackingReader(self.random_source, short=1)
        crop_bytes, summary, report = run_crop_api(self.random_source, CROP,
                                                    tracker=tracker)
        tracker.close()
        self.assertEqual(summary['sha256'],
                         hashlib.sha256(self.expected_seed).hexdigest())
        self.assertEqual(tracker.returned, BUDGET)
        # Same corrupted record under pathological short reads.
        layout = parse_layout(self.random_frame)
        e = next(e for e in layout['entries'] if (e[0], e[1]) == (5, 1))
        offset, span = e[3], e[4]
        bad = bytearray(self.random_frame)
        bad[offset + 13] ^= 1
        path = self.root / 'short-crc.ptil'
        path.write_bytes(bad)
        reader = TrackingReader(path, short=1)
        try:
            with self.assertRaises(ptil.CodecError) as err:
                ptil.export_crop(reader, io.BytesIO(), *CROP)
            self.assertEqual((err.exception.category, err.exception.offset),
                             ('crc', offset + span - 4))
        finally:
            reader.close()


class CropPublicationTests(unittest.TestCase):
    def invoke(self, args, **kwargs):
        return subprocess.run(COMMAND + list(map(str, args)), cwd=ROOT,
                              capture_output=True, timeout=20, **kwargs)

    def crop_args(self, source, output):
        return ['crop', str(source), '--x', '4', '--y', '5',
                '--width', '20', '--height', '24', '--output', str(output)]

    def test_kill_before_replace_conflict_and_restart(self):
        image = matrix(33, 33, 1)
        frame = oracle.frame(image)
        expected = independent_crop(matrix_pixels(image), 33, 1, (4, 5, 20, 24))
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / 'frame.ptil'
            source.write_bytes(frame)
            output = root / 'crop.ptil'
            output.write_bytes(b'old published crop')
            rr, rw = os.pipe()
            gr, gw = os.pipe()
            env = dict(os.environ, PTIL_TEST_BARRIER='1', PTIL_TEST_READY_FD=str(rw),
                       PTIL_TEST_RELEASE_FD=str(gr))
            try:
                with subprocess.Popen(COMMAND + self.crop_args(source, output),
                                      cwd=ROOT, env=env, pass_fds=(rw, gr),
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                    try:
                        self.assertTrue(select.select([rr], [], [], 10)[0])
                        self.assertEqual(os.read(rr, 1), b'R')
                        busy = self.invoke(self.crop_args(source, output))
                        self.assertEqual(json.loads(busy.stderr)['error'], 'output-busy')
                        os.kill(proc.pid, signal.SIGKILL)
                        stdout, stderr = proc.communicate(timeout=5)
                        self.assertEqual(proc.returncode, -signal.SIGKILL,
                                         (stdout, stderr))
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                self.assertEqual(output.read_bytes(), b'old published crop')
                self.assertEqual(len(list(root.glob('*.stage/unpublished'))), 1)
                retry = self.invoke(self.crop_args(source, output))
                self.assertEqual(retry.returncode, 0, retry.stderr.decode())
                self.assertFalse(list(root.glob('*.stage')))
                crop_bytes = output.read_bytes()
                decoded = self.invoke(['decode', output, '--output', root / 'out.raw'])
                self.assertEqual(decoded.returncode, 0, decoded.stderr.decode())
                self.assertEqual((root / 'out.raw').read_bytes(), expected)
                verified = self.invoke(['verify', output])
                self.assertEqual(verified.returncode, 0, verified.stderr.decode())
            finally:
                for fd in (rr, rw, gr, gw):
                    os.close(fd)

    def test_alias_rejection_and_failed_validation_preserves_target(self):
        image = matrix(33, 33, 1)
        frame = oracle.frame(image)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / 'frame.ptil'
            source.write_bytes(frame)
            output = root / 'crop.ptil'
            output.write_bytes(b'old bytes')
            link = root / 'link.ptil'
            link.symlink_to(output)
            proc = self.invoke(self.crop_args(source, link))
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(json.loads(proc.stderr)['error'], 'output-type')
            os.link(source, root / 'alias.ptil')
            proc = self.invoke(self.crop_args(source, root / 'alias.ptil'))
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(json.loads(proc.stderr)['error'], 'same-file')
            # Corrupt the CRC field of the sole intersecting tile of rect (2,2,10,10).
            layout = parse_layout(frame)
            e = next(e for e in layout['entries'] if (e[0], e[1]) == (0, 0))
            bad = bytearray(frame)
            bad[e[3] + e[4] - 1] ^= 0x01
            damaged = root / 'damaged.ptil'
            damaged.write_bytes(bad)
            args = ['crop', damaged, '--x', '2', '--y', '2',
                    '--width', '10', '--height', '10', '--output', output]
            proc = self.invoke(args)
            self.assertEqual(proc.returncode, 1)
            error = json.loads(proc.stderr)
            self.assertEqual(error['error'], 'crc')
            self.assertEqual(output.read_bytes(), b'old bytes')
            self.assertFalse(list(root.glob('*.stage')))


if __name__ == '__main__':
    unittest.main()
