"""Predictive tile container v1 streaming codec."""
from dataclasses import dataclass, fields
from hashlib import sha256
import io
import os
import stat
from struct import Struct
from time import monotonic
from zlib import crc32

HEADER = Struct('<4sBBHIII')
RECORD = Struct('<IIBI')
GROUP = Struct('<III')
ENTRY = Struct('<IQI')
POSITION = Struct('<QI')
CRC = Struct('<I')
TAIL = POSITION.size + 64


class CodecError(ValueError):
    def __init__(self, category, offset=None):
        self.category = category
        self.offset = offset
        super().__init__(category if offset is None else f'{category} at byte {offset}')


def require(condition, category, offset=None):
    if not condition:
        raise CodecError(category, offset)


@dataclass(frozen=True)
class Limits:
    width: int = 4096
    height: int = 4096
    raw: int = 16 << 20
    expanded: int = 16 << 20
    stride: int = 16 << 10
    tiles: int = 16384
    frame: int = 20 << 20
    directory: int = 1 << 20
    payload: int = 9 << 10
    chunk: int = 64 << 10
    seconds: float = 60

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            allowed = (int, float) if field.name == 'seconds' else (int,)
            require(type(value) in allowed and 0 < value <= field.default, 'limits')


DEFAULT = Limits()


@dataclass(frozen=True)
class Image:
    width: int
    height: int
    channels: int

    @property
    def columns(self):
        return (self.width + 31) // 32

    @property
    def rows(self):
        return (self.height + 31) // 32

    @property
    def count(self):
        return self.columns * self.rows

    @property
    def directory_size(self):
        return self.rows * GROUP.size + self.count * ENTRY.size

    def shape(self, x, y):
        return min(32, self.width - 32*x), min(32, self.height - 32*y)

    def summary(self):
        return dict(width=self.width, height=self.height,
                    mode={1: 'gray8', 3: 'rgb8'}[self.channels], tiles=self.count)


def deadline(limits, end):
    maximum = monotonic() + limits.seconds
    return maximum if end is None else min(end, maximum)


def tick(end, offset=None):
    require(monotonic() < end, 'deadline', offset)


def geometry(w, h, c, limits, offset=None):
    require(type(c) is int and c in (1, 3), 'pixel-mode', None if offset is None else 5)
    require(type(w) is int and 0 < w <= limits.width, 'width', offset)
    require(type(h) is int and 0 < h <= limits.height, 'height', None if offset is None else 12)
    require(w*h*c <= limits.expanded, 'expanded-limit', offset)
    image = Image(w, h, c)
    require(image.count <= limits.tiles, 'tile-limit', offset)
    require(image.directory_size <= limits.directory, 'directory-limit', offset)
    require(HEADER.size + image.count*(RECORD.size + CRC.size + 1) +
            image.directory_size + TAIL <= limits.frame, 'frame-limit', offset)
    return image


def parse_header(data, limits):
    magic, version, channels, reserve, w, h, count = HEADER.unpack(data)
    require(magic == b'PTIL', 'magic', 0)
    require(version == 1, 'version', 4)
    require(reserve == 0, 'reserved', 6)
    image = geometry(w, h, channels, limits, 8)
    require(count == image.count, 'tile-count', 16)
    return image


def prediction(mode, values, i, row, channels):
    left = values[i-channels] if i % row >= channels else 0
    if mode == 2:
        return left
    up = values[i-row] if i >= row else 0
    if mode == 3:
        return up
    upper_left = values[i-row-channels] if i >= row and i % row >= channels else 0
    return min(255, max(0, left + up - upper_left))


def packets(residual):
    result = bytearray()
    start = 0
    while start < len(residual):
        literal = residual[start] != 0
        stop = start + 1
        while stop < min(len(residual), start + 255) and (residual[stop] != 0) == literal:
            stop += 1
        result.extend((literal, stop-start))
        if literal:
            result.extend(residual[start:stop])
        start = stop
    return result


def compress(raw, row, channels, end):
    best = (0, raw)
    for mode in range(1, 5):
        tick(end)
        residual = raw if mode == 1 else bytes(
            (v-prediction(mode, raw, i, row, channels)) & 255 for i, v in enumerate(raw))
        payload = packets(residual)
        if len(payload) < len(best[1]):
            best = (mode, payload)
    return best


def record_header(data, image, x, y, offset, limits):
    tx, ty, mode, length = RECORD.unpack(data)
    require(tx == x, 'tile-x', offset)
    require(ty == y, 'tile-y', offset+4)
    require(mode <= 4, 'predictor', offset+8)
    w, h = image.shape(x, y)
    size = w*h*image.channels
    require(0 < length <= min(limits.payload, 3*size), 'payload-length', offset+9)
    require(mode != 0 or length == size, 'raw-length', offset+9)
    return mode, length, w, h


def decode_record(header, body, spec, channels, offset):
    mode, length, w, h = spec
    payload = body[:length]
    base = offset + RECORD.size
    if mode == 0:
        raw = payload
    else:
        size = w*h*channels
        raw = bytearray(size)
        p = out = previous_length = 0
        previous_tag = None
        while p < length:
            require(out < size, 'payload-trailing', base+p)
            tag = payload[p]
            require(tag in (0, 1), 'packet-tag', base+p)
            require(p+1 < length, 'packet-truncated', base+length)
            count = payload[p+1]
            require(0 < count <= size-out, 'packet-length', base+p+1)
            require(tag != previous_tag or previous_length == 255, 'packet-split', base+p)
            previous_tag, previous_length = tag, count
            p += 2
            if tag:
                require(p+count <= length, 'packet-truncated', base+length)
                for j in range(count):
                    require(payload[p+j] != 0, 'literal-zero', base+p+j)
                raw[out:out+count] = payload[p:p+count]
                p += count
            out += count
        require(out == size, 'tile-incomplete', base+length)
        if mode != 1:
            for i in range(size):
                raw[i] = (raw[i]+prediction(mode, raw, i, w*channels, channels)) & 255
        raw = bytes(raw)
    require(crc32(raw, crc32(payload, crc32(header))) == CRC.unpack_from(body, length)[0],
            'crc', base+length)
    return raw


def directory_bytes(image, positions, end):
    result = bytearray()
    for y in range(image.rows):
        tick(end)
        result += GROUP.pack(y, image.columns, image.columns*ENTRY.size)
        for x in range(image.columns):
            result += ENTRY.pack(x, *positions[y*image.columns+x])
    return result


def check_directory(data, image, start, limits, end, observed=None, target=None):
    pos = 0
    next_offset = HEADER.size
    selected = None
    for y in range(image.rows):
        tick(end, start+pos)
        row, count, size = GROUP.unpack_from(data, pos)
        require(row == y, 'directory-row', start+pos)
        require(count == image.columns, 'directory-count', start+pos+4)
        require(size == count*ENTRY.size, 'directory-group-length', start+pos+8)
        pos += GROUP.size
        for x in range(count):
            column, offset, span = ENTRY.unpack_from(data, pos)
            require(column == x, 'directory-column', start+pos)
            require(offset == next_offset, 'directory-offset', start+pos+4)
            w, h = image.shape(x, y)
            overhead = RECORD.size+CRC.size
            require(overhead < span <= overhead + min(limits.payload, 3*w*h*image.channels)
                    and span <= start-offset, 'directory-span', start+pos+12)
            if observed is not None:
                require((offset, span) == observed[y*image.columns+x],
                        'directory-record', start+pos+12)
            if target == (x, y):
                selected = offset, span
            next_offset += span
            pos += ENTRY.size
    require(next_offset == start, 'directory-coverage', start)
    return selected


class Strip:
    """Reassemble canonical scanlines from row-major verified tiles."""
    def __init__(self, image, write):
        self.image = image
        self.write = write
        self.digest = sha256()
        self.length = 0
        self.data = None

    def accept(self, x, y, w, h, raw):
        channels = self.image.channels
        row = self.image.width*channels
        if x == 0:
            self.data = bytearray(row*h)
        tile_row = w*channels
        left = x*32*channels
        for iy in range(h):
            at = iy*row+left
            self.data[at:at+tile_row] = raw[iy*tile_row:(iy+1)*tile_row]
        if x+1 == self.image.columns:
            self.digest.update(self.data)
            self.length += len(self.data)
            if self.write is not None:
                self.write(self.data)
            self.data = None

    def summary(self):
        return dict(**self.image.summary(), bytes=self.length, sha256=self.digest.hexdigest())


class Decoder:
    def __init__(self, receiver=None, *, limits=DEFAULT, end=None, writer=None):
        self.limits = limits
        self.busy = False
        self.reset(receiver, end=end, writer=writer)

    def reset(self, receiver=None, *, end=None, writer=None):
        require(not self.busy, 'reentry')
        self._release()
        self.receiver = receiver
        self.writer = writer
        self.end = deadline(self.limits, end)
        self.offset = 0
        self.buffer = bytearray()
        self.state = 'active'
        self.parser = self._parse()
        self.expected = next(self.parser)

    def _release(self):
        parser = getattr(self, 'parser', None)
        if parser is not None:
            parser.close()
        self.parser = self.buffer = self.receiver = self.writer = self.result = None

    def _parse(self):
        header = yield HEADER.size
        image = parse_header(header, self.limits)
        strip = Strip(image, self.writer)
        frame = sha256(header)
        positions = []
        for i in range(image.count):
            x, y = i % image.columns, i // image.columns
            offset = self.offset
            record = yield RECORD.size
            spec = record_header(record, image, x, y, offset, self.limits)
            length = spec[1]+CRC.size
            remaining = image.count-i-1
            require(self.offset + length + remaining*(RECORD.size+CRC.size+1) +
                    image.directory_size+TAIL <= self.limits.frame, 'frame-limit', offset+9)
            body = yield length
            raw = decode_record(record, body, spec, image.channels, offset)
            frame.update(record)
            frame.update(body)
            positions.append((offset, RECORD.size+length))
            tick(self.end, self.offset)
            if self.receiver is not None:
                self.receiver(x, y, *spec[2:], raw)
            strip.accept(x, y, *spec[2:], raw)
        start = self.offset
        directory = yield image.directory_size
        check_directory(directory, image, start, self.limits, self.end, positions)
        position = yield POSITION.size
        directory_offset, directory_size = POSITION.unpack(position)
        require(directory_offset == start, 'footer-offset', start+len(directory))
        require(directory_size == len(directory), 'footer-length', start+len(directory)+8)
        at = self.offset
        index_hash = yield 32
        digest = sha256(header)
        digest.update(directory)
        digest.update(position)
        require(digest.digest() == index_hash, 'index-sha256', at)
        for part in (directory, position, index_hash):
            frame.update(part)
        at = self.offset
        frame_hash = yield 32
        require(frame.digest() == frame_hash, 'frame-sha256', at)
        self.result = strip.summary()
        yield 0

    def feed(self, chunk):
        require(not self.busy, 'reentry')
        require(self.state == 'active', 'session-state')
        self.busy = True
        try:
            tick(self.end, self.offset)
            require(isinstance(chunk, (bytes, bytearray, memoryview)), 'input-type', self.offset)
            view = memoryview(chunk).cast('B')
            require(len(view) <= self.limits.chunk, 'chunk-limit', self.offset)
            pos = 0
            while pos < len(view):
                tick(self.end, self.offset)
                require(self.expected != 0, 'trailing', self.offset)
                size = min(self.expected-len(self.buffer), len(view)-pos)
                require(self.offset+size <= self.limits.frame, 'frame-limit', self.limits.frame)
                self.buffer.extend(view[pos:pos+size])
                pos += size
                self.offset += size
                if len(self.buffer) == self.expected:
                    data = bytes(self.buffer)
                    self.buffer.clear()
                    self.expected = self.parser.send(data)
            tick(self.end, self.offset)
        except BaseException:
            self.state = 'failed'
            self._release()
            raise
        finally:
            self.busy = False

    def finish(self):
        require(not self.busy, 'reentry')
        require(self.state == 'active', 'session-state')
        try:
            tick(self.end, self.offset)
            require(self.expected == 0, 'truncated', self.offset)
            result = self.result
        except BaseException:
            self.state = 'failed'
            raise
        else:
            self.state = 'finished'
            return result
        finally:
            self._release()


def write_all(writer, data, limits, end):
    view = memoryview(data)
    while view:
        tick(end)
        part = view[:limits.chunk]
        count = writer.write(part)
        require(type(count) is int and 0 < count <= len(part), 'write-progress')
        view = view[count:]
    tick(end)


def chunks(reader, limits, end):
    while True:
        tick(end)
        data = reader.read(limits.chunk)
        tick(end)
        require(isinstance(data, bytes) and len(data) <= limits.chunk, 'read-progress')
        if not data:
            return
        yield data


class ChunkSource:
    def __init__(self, source, limits, end):
        self.source = iter(source)
        self.limits = limits
        self.end = end
        self.offset = 0
        self.pending = memoryview(b'')

    def refill(self):
        for chunk in self.source:
            tick(self.end, self.offset)
            require(isinstance(chunk, (bytes, bytearray, memoryview)), 'input-type', self.offset)
            view = memoryview(chunk).cast('B')
            require(len(view) <= self.limits.chunk, 'chunk-limit', self.offset)
            if view:
                self.pending = view
                return True
        tick(self.end, self.offset)
        return False

    def take(self, size):
        data = bytearray()
        while len(data) < size:
            require(self.pending or self.refill(), 'raw-truncated', self.offset)
            count = min(size-len(data), len(self.pending))
            data += self.pending[:count]
            self.pending = self.pending[count:]
            self.offset += count
        return data


def encode(source, writer, width, height, mode, stride=None, *, limits=DEFAULT, end=None):
    end = deadline(limits, end)
    channels = {'gray8': 1, 'rgb8': 3}.get(mode)
    image = geometry(width, height, channels, limits)
    row = width*channels
    stride = row if stride is None else stride
    require(type(stride) is int and row <= stride <= limits.stride, 'stride')
    require(stride*height <= limits.raw, 'raw-limit')
    inp = ChunkSource(source, limits, end)
    frame = sha256()
    pixels = sha256()
    offset = 0

    def emit(data):
        nonlocal offset
        require(offset+len(data) <= limits.frame, 'frame-limit', offset)
        write_all(writer, data, limits, end)
        offset += len(data)
        frame.update(data)

    header = HEADER.pack(b'PTIL', 1, channels, 0, width, height, image.count)
    emit(header)
    positions = []
    for y in range(image.rows):
        h = image.shape(0, y)[1]
        strip = bytearray(row*h)
        for iy in range(h):
            tick(end, inp.offset)
            strip[iy*row:(iy+1)*row] = inp.take(row)
            inp.take(stride-row)
        pixels.update(strip)
        for x in range(image.columns):
            w = image.shape(x, y)[0]
            left = x*32*channels
            raw = b''.join(strip[i*row+left:i*row+left+w*channels] for i in range(h))
            tag, payload = compress(raw, w*channels, channels, end)
            require(len(payload) <= limits.payload, 'payload-limit', offset+9)
            record = RECORD.pack(x, y, tag, len(payload))
            check = CRC.pack(crc32(raw, crc32(payload, crc32(record))))
            span = len(record)+len(payload)+len(check)
            remaining = image.count-len(positions)-1
            require(offset+span+remaining*(RECORD.size+CRC.size+1)+image.directory_size+TAIL
                    <= limits.frame, 'frame-limit', offset+9)
            positions.append((offset, span))
            for data in (record, payload, check):
                emit(data)
        del strip
    require(not inp.pending and not inp.refill(), 'raw-trailing', inp.offset)
    directory = directory_bytes(image, positions, end)
    position = POSITION.pack(offset, len(directory))
    index = sha256(header)
    index.update(directory)
    index.update(position)
    for data in (directory, position, index.digest()):
        emit(data)
    emit(frame.digest())
    return dict(**image.summary(), bytes=row*height, sha256=pixels.hexdigest(), frame_bytes=offset)


def decode(reader, writer=None, *, limits=DEFAULT, end=None):
    end = deadline(limits, end)
    session = Decoder(limits=limits, end=end, writer=None if writer is None else
                      lambda data: write_all(writer, data, limits, end))
    try:
        for chunk in chunks(reader, limits, end):
            session.feed(chunk)
        return session.finish()
    finally:
        session._release()


def read_tile(reader, x, y, *, limits=DEFAULT, end=None):
    end = deadline(limits, end)
    info = os.fstat(reader.fileno())
    require(stat.S_ISREG(info.st_mode) and reader.seekable(), 'tile-file')
    size = info.st_size
    require(size <= limits.frame, 'frame-limit', limits.frame)
    require(size >= HEADER.size+TAIL, 'truncated', size)

    def at(offset, length):
        tick(end, offset)
        reader.seek(offset)
        data = bytearray()
        while len(data) < length:
            requested = min(length-len(data), limits.chunk)
            chunk = reader.read(requested)
            tick(end, offset+len(data))
            require(isinstance(chunk, bytes) and len(chunk) <= requested,
                    'read-progress', offset+len(data))
            require(chunk, 'truncated', offset+len(data))
            data += chunk
        return bytes(data)

    header = at(0, HEADER.size)
    image = parse_header(header, limits)
    require(type(x) is int and type(y) is int and 0 <= x < image.columns and
            0 <= y < image.rows, 'tile-coordinate')
    tail_at = size-TAIL
    tail = at(tail_at, TAIL)
    start, length = POSITION.unpack_from(tail)
    require(HEADER.size <= start <= tail_at, 'footer-offset', tail_at)
    require(length == image.directory_size and length == tail_at-start, 'footer-length', tail_at+8)
    directory = at(start, length)
    digest = sha256(header)
    digest.update(directory)
    digest.update(tail[:POSITION.size])
    require(digest.digest() == tail[POSITION.size:POSITION.size+32],
            'index-sha256', tail_at+POSITION.size)
    offset, span = check_directory(directory, image, start, limits, end, target=(x, y))
    record = at(offset, RECORD.size)
    spec = record_header(record, image, x, y, offset, limits)
    require(RECORD.size+spec[1]+CRC.size == span, 'record-span', offset+9)
    raw = decode_record(record, at(offset+RECORD.size, span-RECORD.size), spec, image.channels, offset)
    tick(end, offset+span)
    return raw, dict(x=x, y=y, width=spec[2], height=spec[3], mode=image.summary()['mode'],
                     verification='index-and-tile', bytes=len(raw), sha256=sha256(raw).hexdigest())


def update(reader, writer, rectangle, patch, *, limits=DEFAULT, end=None):
    """Apply a pixel patch to a fully verified container and write a new one.

    The original container from `reader` must pass the same full
    verification as `decode`; any failure propagates with the same category
    and offset. `rectangle` is (x, y, width, height) in zero-based pixels
    with positive width and height, fully inside the image. `patch` is a
    binary reader holding exactly width*height*channels bytes in tight
    top-to-bottom row order. Records of tiles outside the rectangle are
    copied byte for byte; records intersecting it are decoded, overlaid and
    re-encoded. Single read and write requests stay within limits.chunk.
    Returns the new canonical summary plus frame_bytes and tile counts.
    """
    end = deadline(limits, end)
    data = bytearray()
    for chunk in chunks(reader, limits, end):
        data += chunk
        if len(data) > limits.frame:
            break
    sink = io.BytesIO()
    decode(io.BytesIO(data), sink, limits=limits, end=end)
    image = parse_header(bytes(data[:HEADER.size]), limits)
    require(type(rectangle) in (tuple, list) and len(rectangle) == 4, 'rectangle')
    x, y, width, height = rectangle
    require(all(type(value) is int for value in (x, y, width, height)) and
            0 <= x and 0 <= y and 0 < width and 0 < height and
            x+width <= image.width and y+height <= image.height, 'rectangle')
    channels = image.channels
    need = width*height*channels
    content = bytearray()
    while len(content) < need:
        tick(end, len(content))
        request = min(limits.chunk, need-len(content))
        part = patch.read(request)
        require(isinstance(part, bytes) and len(part) <= request, 'read-progress', len(content))
        require(part, 'patch-truncated', len(content))
        content += part
    extra = patch.read(1)
    require(isinstance(extra, bytes), 'read-progress', need)
    require(not extra, 'patch-trailing', need)
    pixels = bytearray(sink.getvalue())
    for line in range(height):
        tick(end)
        at = ((y+line)*image.width+x)*channels
        pixels[at:at+width*channels] = content[line*width*channels:(line+1)*width*channels]
    header = bytes(data[:HEADER.size])
    tx0, tx1 = x//32, (x+width-1)//32
    ty0, ty1 = y//32, (y+height-1)//32
    frame = sha256()
    written = 0

    def emit(part):
        nonlocal written
        require(written+len(part) <= limits.frame, 'frame-limit', written)
        write_all(writer, part, limits, end)
        written += len(part)
        frame.update(part)

    emit(header)
    positions = []
    updated = 0
    source = HEADER.size
    for ty in range(image.rows):
        for tx in range(image.columns):
            tick(end)
            record = bytes(data[source:source+RECORD.size])
            length = RECORD.unpack(record)[3]
            span = RECORD.size+length+CRC.size
            if tx0 <= tx <= tx1 and ty0 <= ty <= ty1:
                spec = record_header(record, image, tx, ty, source, limits)
                raw = bytearray(decode_record(record, bytes(data[source+RECORD.size:source+span]),
                                              spec, channels, source))
                tw, th = spec[2], spec[3]
                left, top = tx*32, ty*32
                ix0, iy0 = max(x, left), max(y, top)
                ix1, iy1 = min(x+width, left+tw), min(y+height, top+th)
                for line in range(iy0, iy1):
                    at = ((line-top)*tw+(ix0-left))*channels
                    start = ((line-y)*width+(ix0-x))*channels
                    raw[at:at+(ix1-ix0)*channels] = content[start:start+(ix1-ix0)*channels]
                raw = bytes(raw)
                tag, payload = compress(raw, tw*channels, channels, end)
                require(len(payload) <= limits.payload, 'payload-limit', written+9)
                record = RECORD.pack(tx, ty, tag, len(payload))
                part = record+payload+CRC.pack(crc32(raw, crc32(payload, crc32(record))))
                updated += 1
            else:
                part = bytes(data[source:source+span])
            remaining = image.count-len(positions)-1
            require(written+len(part)+remaining*(RECORD.size+CRC.size+1) +
                    image.directory_size+TAIL <= limits.frame, 'frame-limit', written+9)
            positions.append((written, len(part)))
            emit(part)
            source += span
    directory = directory_bytes(image, positions, end)
    position = POSITION.pack(written, len(directory))
    index = sha256(header)
    index.update(directory)
    index.update(position)
    for part in (directory, position, index.digest()):
        emit(part)
    emit(frame.digest())
    return dict(**image.summary(), bytes=len(pixels), sha256=sha256(pixels).hexdigest(),
                frame_bytes=written, tiles_updated=updated, tiles_copied=image.count-updated)
