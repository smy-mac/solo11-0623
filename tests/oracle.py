"""Independent matrix model for the documented wire format."""
import hashlib
import itertools
import struct
import zlib


def residual(matrix, channel, x, y, mode):
    def sample(i, j):
        return matrix[j][i][channel] if i >= 0 and j >= 0 else 0
    a, b, c = sample(x-1, y), sample(x, y-1), sample(x-1, y-1)
    predictors = [0, a, b, sorted([0, a+b-c, 255])[1]]
    return (sample(x, y)-predictors[mode-1]) % 256


def pack(values):
    result = []
    for literal, run in itertools.groupby(values, bool):
        sequence = bytes(run)
        for start in range(0, len(sequence), 255):
            piece = sequence[start:start+255]
            result.append(bytes([int(literal), len(piece)]) + (piece if literal else b''))
    return b''.join(result)


def frame(matrix):
    height, width, channels = len(matrix), len(matrix[0]), len(matrix[0][0])
    x_starts, y_starts = range(0, width, 32), range(0, height, 32)
    header = b'PTIL\x01' + bytes([channels]) + struct.pack('<HIII', 0, width, height,
                                                            len(x_starts)*len(y_starts))
    body, directory = [], []
    offset = len(header)
    for y, top in enumerate(y_starts):
        entries = []
        for x, left in enumerate(x_starts):
            tile = [line[left:left+32] for line in matrix[top:top+32]]
            coordinates = list(itertools.product(range(len(tile)), range(len(tile[0])), range(channels)))
            raw = bytes(tile[j][i][c] for j, i, c in coordinates)
            choices = [raw] + [pack(residual(tile, c, i, j, m) for j, i, c in coordinates)
                               for m in range(1, 5)]
            mode = min(range(5), key=lambda m: len(choices[m]))
            payload = choices[mode]
            record = struct.pack('<IIBI', x, y, mode, len(payload)) + payload
            record += struct.pack('<I', zlib.crc32(record+raw))
            entries.append(struct.pack('<IQI', x, offset, len(record)))
            body.append(record)
            offset += len(record)
        directory.append(struct.pack('<III', y, len(entries), 16*len(entries)) + b''.join(entries))
    directory = b''.join(directory)
    position = struct.pack('<QI', offset, len(directory))
    index = hashlib.sha256(header+directory+position).digest()
    prefix = header+b''.join(body)+directory+position+index
    return prefix+hashlib.sha256(prefix).digest()
