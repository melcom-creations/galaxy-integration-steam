"""A small QR code encoder (ISO/IEC 18004) for short links: byte mode, error correction level M."""
from typing import List

# Indexed by version (1 to 10).
_ECC_PER_BLOCK = (0, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26)
_BLOCKS = (0, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5)
_TOTAL_CODEWORDS = (0, 26, 44, 70, 100, 134, 172, 196, 242, 292, 346)
_ALIGNMENT = ((), (), (6, 18), (6, 22), (6, 26), (6, 30), (6, 34), (6, 22, 38), (6, 24, 42), (6, 26, 46), (6, 28, 50))
_MAX_VERSION = 10
_LEVEL_M = 0b00
_QUIET_ZONE = 4

_MASKS = (
    lambda x, y: (x + y) % 2 == 0,
    lambda x, y: y % 2 == 0,
    lambda x, y: x % 3 == 0,
    lambda x, y: (x + y) % 3 == 0,
    lambda x, y: (x // 3 + y // 2) % 2 == 0,
    lambda x, y: x * y % 2 + x * y % 3 == 0,
    lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
    lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
)

Matrix = List[List[bool]]


def _multiply(a: int, b: int) -> int:
    """Multiply in GF(256) with the QR polynomial."""
    result = 0
    while b:
        if b & 1:
            result ^= a
        a <<= 1
        if a & 0x100:
            a ^= 0x11D
        b >>= 1
    return result


def _error_correction(data: bytes, length: int) -> bytes:
    """The Reed-Solomon remainder of a block."""
    generator, root = [1], 1
    for _ in range(length):
        generator = [a ^ _multiply(b, root) for a, b in zip(generator + [0], [0] + generator)]
        root = _multiply(root, 2)
    remainder = [0] * length
    for byte in data:
        factor = byte ^ remainder[0]
        remainder = [a ^ _multiply(b, factor) for a, b in zip(remainder[1:] + [0], generator[1:])]
    return bytes(remainder)


def _length_bits(version: int) -> int:
    return 8 if version < 10 else 16


def _choose_version(length: int) -> int:
    for version in range(1, _MAX_VERSION + 1):
        capacity = _TOTAL_CODEWORDS[version] - _ECC_PER_BLOCK[version] * _BLOCKS[version]
        if 4 + _length_bits(version) + 8 * length <= 8 * capacity:
            return version
    raise ValueError("Text is too long for a QR code")


def _codewords(data: bytes, version: int) -> bytes:
    capacity = _TOTAL_CODEWORDS[version] - _ECC_PER_BLOCK[version] * _BLOCKS[version]
    bits = "0100" + format(len(data), f"0{_length_bits(version)}b") + "".join(format(b, "08b") for b in data)
    bits += "0" * min(4, capacity * 8 - len(bits))
    bits += "0" * (-len(bits) % 8)
    content = bytearray(int(bits[i:i + 8], 2) for i in range(0, len(bits), 8))
    padding = (0xEC, 0x11)
    content.extend(padding[i % 2] for i in range(capacity - len(content)))

    # Later blocks take the bytes that don't divide evenly.
    count = _BLOCKS[version]
    blocks, start = [], 0
    for i in range(count):
        size = capacity // count + (i >= count - capacity % count)
        blocks.append(bytes(content[start:start + size]))
        start += size
    corrections = [_error_correction(block, _ECC_PER_BLOCK[version]) for block in blocks]

    result = bytearray()
    for group in (blocks, corrections):
        for i in range(max(map(len, group))):
            result.extend(block[i] for block in group if i < len(block))
    return bytes(result)


def _with_check_bits(value: int, polynomial: int, length: int) -> int:
    remainder = value << length
    while remainder.bit_length() > length:
        remainder ^= polynomial << (remainder.bit_length() - length - 1)
    return value << length | remainder


class _Drawing:
    def __init__(self, version: int):
        self.size = 17 + 4 * version
        self.modules: Matrix = [[False] * self.size for _ in range(self.size)]
        self.reserved: Matrix = [[False] * self.size for _ in range(self.size)]
        self._draw_patterns(version)

    def _set(self, x: int, y: int, dark: bool):
        self.modules[y][x] = bool(dark)
        self.reserved[y][x] = True

    def _draw_patterns(self, version: int):
        size = self.size
        for i in range(size):
            self._set(6, i, i % 2 == 0)
            self._set(i, 6, i % 2 == 0)
        for center_x, center_y in ((3, 3), (size - 4, 3), (3, size - 4)):
            for y in range(max(center_y - 4, 0), min(center_y + 5, size)):
                for x in range(max(center_x - 4, 0), min(center_x + 5, size)):
                    self._set(x, y, max(abs(x - center_x), abs(y - center_y)) not in (2, 4))
        positions = _ALIGNMENT[version]
        for center_x in positions:
            for center_y in positions:
                if (center_x, center_y) in ((6, 6), (6, size - 7), (size - 7, 6)):
                    continue  # occupied by the corner patterns
                for y in range(-2, 3):
                    for x in range(-2, 3):
                        self._set(center_x + x, center_y + y, max(abs(x), abs(y)) != 1)
        self.draw_format(0)
        if version >= 7:
            bits = _with_check_bits(version, 0x1F25, 12)
            for i in range(18):
                a, b = size - 11 + i % 3, i // 3
                self._set(a, b, bits >> i & 1)
                self._set(b, a, bits >> i & 1)

    def draw_format(self, mask: int):
        bits = _with_check_bits(_LEVEL_M << 3 | mask, 0x537, 10) ^ 0x5412
        size = self.size
        around_corner = [(8, i) for i in (0, 1, 2, 3, 4, 5, 7, 8)] + [(i, 8) for i in (7, 5, 4, 3, 2, 1, 0)]
        split = [(size - 1 - i, 8) for i in range(8)] + [(8, size - 7 + i) for i in range(7)]
        for i in range(15):
            self._set(*around_corner[i], bits >> i & 1)
            self._set(*split[i], bits >> i & 1)
        self._set(8, size - 8, True)

    def draw_data(self, codewords: bytes):
        bits = (byte >> shift & 1 for byte in codewords for shift in range(7, -1, -1))
        upwards = True
        for right in [*range(self.size - 1, 6, -2), 5, 3, 1]:
            for y in (range(self.size - 1, -1, -1) if upwards else range(self.size)):
                for x in (right, right - 1):
                    if not self.reserved[y][x]:
                        self.modules[y][x] = bool(next(bits, 0))
            upwards = not upwards

    def masked(self, mask: int) -> Matrix:
        self.draw_format(mask)
        invert = _MASKS[mask]
        return [
            [dark ^ (not fixed and invert(x, y)) for x, (dark, fixed) in enumerate(zip(row, fixed_row))]
            for y, (row, fixed_row) in enumerate(zip(self.modules, self.reserved))
        ]


def _penalty(matrix: Matrix) -> int:
    """Rate how hard a pattern is to scan, by the rules of the standard."""
    size, penalty = len(matrix), 0
    lines = ["".join("1" if dark else "0" for dark in line) for line in (*matrix, *zip(*matrix))]
    for line in lines:
        run = 0
        for i, module in enumerate(line):
            run = run + 1 if i and module == line[i - 1] else 1
            penalty += 3 if run == 5 else run > 5
        for look_alike in ("10111010000", "00001011101"):
            penalty += 40 * sum(line.startswith(look_alike, i) for i in range(size - 10))
    for y in range(size - 1):
        for x in range(size - 1):
            penalty += 3 * (matrix[y][x] == matrix[y][x + 1] == matrix[y + 1][x] == matrix[y + 1][x + 1])
    dark = sum(map(sum, matrix))
    return penalty + 10 * int(abs(dark * 20 - size * size * 10) / (size * size))


def encode(text: str) -> Matrix:
    """Return the rows of a QR code, where True is a dark square."""
    data = text.encode("utf-8")
    version = _choose_version(len(data))
    drawing = _Drawing(version)
    drawing.draw_data(_codewords(data, version))
    return min((drawing.masked(mask) for mask in range(8)), key=_penalty)


def to_svg(text: str) -> str:
    matrix = encode(text)
    size = len(matrix) + 2 * _QUIET_ZONE
    path = "".join(
        f"M{x + _QUIET_ZONE} {y + _QUIET_ZONE}h1v1h-1z"
        for y, row in enumerate(matrix) for x, dark in enumerate(row) if dark
    )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" shape-rendering="crispEdges" '
        f'role="img" aria-label="QR code to sign in to Steam">'
        f'<path fill="#fff" d="M0 0h{size}v{size}H0z"/><path d="{path}"/></svg>'
    )
