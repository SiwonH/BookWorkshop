"""Pure-Python ISO/IEC 18004 QR Code SVG generator (Byte mode, ECC Level M, Versions 1-10)."""

from __future__ import annotations

from html import escape

# (version): (ec_per_block, [(block_count, data_cw_per_block), ...])
_ECC_M_SPECS: dict[int, tuple[int, list[tuple[int, int]]]] = {
    1: (10, [(1, 16)]),
    2: (16, [(1, 28)]),
    3: (26, [(1, 44)]),
    4: (18, [(2, 32)]),
    5: (24, [(2, 43)]),
    6: (16, [(4, 27)]),
    7: (18, [(4, 31)]),
    8: (22, [(2, 38), (2, 39)]),
    9: (22, [(3, 36), (2, 37)]),
    10: (26, [(4, 43), (1, 44)]),
}

_ALIGNMENT_CENTERS: dict[int, list[int]] = {
    1: [],
    2: [6, 18],
    3: [6, 22],
    4: [6, 26],
    5: [6, 30],
    6: [6, 34],
    7: [6, 22, 38],
    8: [6, 24, 42],
    9: [6, 26, 46],
    10: [6, 28, 50],
}

_REMAINDER_BITS: dict[int, int] = {
    1: 0,
    2: 7,
    3: 7,
    4: 7,
    5: 7,
    6: 7,
    7: 0,
    8: 0,
    9: 0,
    10: 0,
}

# GF(256) with primitive polynomial x^8 + x^4 + x^3 + x^2 + 1 (0x11D)
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator_poly(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        next_poly = [0] * (len(poly) + 1)
        root = _GF_EXP[i]
        for j, coef in enumerate(poly):
            next_poly[j] ^= coef
            next_poly[j + 1] ^= _gf_mul(coef, root)
        poly = next_poly
    return poly


def _rs_compute_ecc(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator_poly(ec_len)
    rem = [0] * ec_len
    for byte in data:
        factor = byte ^ rem[0]
        rem = rem[1:] + [0]
        if factor != 0:
            for i in range(ec_len):
                rem[i] ^= _gf_mul(gen[i + 1], factor)
    return rem


def _choose_version(byte_len: int) -> int:
    for version in range(1, 11):
        _ec_len, groups = _ECC_M_SPECS[version]
        total_data_cw = sum(cnt * cw for cnt, cw in groups)
        count_bits = 8 if version <= 9 else 16
        capacity_bits = total_data_cw * 8
        needed_bits = 4 + count_bits + byte_len * 8
        if needed_bits <= capacity_bits:
            return version
    raise ValueError(f"QR 코드(버전 10-M) 최대 길이(213바이트)를 초과했습니다: {byte_len}바이트")


def _encode_codewords(payload: bytes, version: int) -> list[int]:
    ec_per_block, groups = _ECC_M_SPECS[version]
    total_data_cw = sum(cnt * cw for cnt, cw in groups)
    capacity_bits = total_data_cw * 8
    count_bits = 8 if version <= 9 else 16

    bits: list[int] = []

    def append_bits(value: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((value >> shift) & 1)

    # Byte mode indicator: 0100
    append_bits(0b0100, 4)
    append_bits(len(payload), count_bits)
    for b in payload:
        append_bits(b, 8)

    # Terminator (up to 4 zero bits)
    terminator_len = min(4, capacity_bits - len(bits))
    bits.extend([0] * terminator_len)

    # Pad to byte boundary
    while len(bits) % 8 != 0:
        bits.append(0)

    data_bytes = [
        int("".join(str(bit) for bit in bits[i : i + 8]), 2)
        for i in range(0, len(bits), 8)
    ]

    # Alternating pad codewords 0xEC, 0x11
    pad_idx = 0
    while len(data_bytes) < total_data_cw:
        data_bytes.append(0xEC if pad_idx % 2 == 0 else 0x11)
        pad_idx += 1

    # Split into blocks and compute RS ECC per block
    data_blocks: list[list[int]] = []
    ecc_blocks: list[list[int]] = []
    offset = 0
    for count, cw_len in groups:
        for _ in range(count):
            blk = data_bytes[offset : offset + cw_len]
            offset += cw_len
            data_blocks.append(blk)
            ecc_blocks.append(_rs_compute_ecc(blk, ec_per_block))

    # Interleave data codewords, then ECC codewords
    interleaved: list[int] = []
    max_data_len = max(len(b) for b in data_blocks)
    for i in range(max_data_len):
        for blk in data_blocks:
            if i < len(blk):
                interleaved.append(blk[i])
    for i in range(ec_per_block):
        for ecc in ecc_blocks:
            interleaved.append(ecc[i])
    return interleaved


def _format_bits_ecc_m(mask_id: int) -> int:
    data = mask_id & 0x07  # ECC Level M indicator is 0b00
    rem = data << 10
    for i in range(4, -1, -1):
        if (rem >> (i + 10)) & 1:
            rem ^= 0x537 << i
    return ((data << 10) | rem) ^ 0x5412


def _version_bits(version: int) -> int:
    rem = version << 12
    for i in range(5, -1, -1):
        if (rem >> (i + 12)) & 1:
            rem ^= 0x1F25 << i
    return (version << 12) | rem


def _mask_condition(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask_id == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask_id == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _build_base_matrix(version: int) -> tuple[list[list[bool]], list[list[bool]]]:
    size = version * 4 + 17
    modules = [[False] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, dark: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            modules[r][c] = dark
            is_func[r][c] = True

    def place_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if 0 <= dr <= 6 and 0 <= dc <= 6:
                    dark = (
                        dr in (0, 6)
                        or dc in (0, 6)
                        or (2 <= dr <= 4 and 2 <= dc <= 4)
                    )
                else:
                    dark = False
                set_func(r, c, dark)

    place_finder(0, 0)
    place_finder(0, size - 7)
    place_finder(size - 7, 0)

    # Alignment patterns
    centers = _ALIGNMENT_CENTERS[version]
    for cr in centers:
        for cc in centers:
            if (cr <= 8 and cc <= 8) or (cr <= 8 and cc >= size - 9) or (cr >= size - 9 and cc <= 8):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dark = max(abs(dr), abs(dc)) in (0, 2)
                    set_func(cr + dr, cc + dc, dark)

    # Timing patterns
    for i in range(8, size - 8):
        dark = i % 2 == 0
        if not is_func[6][i]:
            set_func(6, i, dark)
        if not is_func[i][6]:
            set_func(i, 6, dark)

    # Dark module
    set_func(4 * version + 9, 8, True)

    # Reserve format info cells
    for i in range(9):
        if not is_func[8][i]:
            set_func(8, i, False)
        if not is_func[i][8]:
            set_func(i, 8, False)
    for i in range(8):
        if not is_func[8][size - 1 - i]:
            set_func(8, size - 1 - i, False)
    for i in range(7):
        if not is_func[size - 1 - i][8]:
            set_func(size - 1 - i, 8, False)

    # Version info for v >= 7
    if version >= 7:
        vbits = _version_bits(version)
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            set_func(size - 11 + (i % 3), i // 3, bit)
            set_func(i // 3, size - 11 + (i % 3), bit)

    return modules, is_func


def _write_format_info(modules: list[list[bool]], mask_id: int) -> None:
    size = len(modules)
    fmt = _format_bits_ecc_m(mask_id)
    # Copy 1 around top-left finder
    for i in range(6):
        modules[8][i] = bool((fmt >> (14 - i)) & 1)
    modules[8][7] = bool((fmt >> 8) & 1)
    modules[8][8] = bool((fmt >> 7) & 1)
    modules[7][8] = bool((fmt >> 6) & 1)
    for i in range(6):
        modules[5 - i][8] = bool((fmt >> (5 - i)) & 1)

    # Copy 2 split between bottom-left and top-right
    for i in range(7):
        modules[size - 1 - i][8] = bool((fmt >> (14 - i)) & 1)
    for i in range(8):
        modules[8][size - 8 + i] = bool((fmt >> (7 - i)) & 1)


def _penalty_score(modules: list[list[bool]]) -> int:
    size = len(modules)
    score = 0

    def line_penalty(seq: list[bool]) -> int:
        p = 0
        run_len = 1
        for i in range(1, len(seq)):
            if seq[i] == seq[i - 1]:
                run_len += 1
            else:
                if run_len >= 5:
                    p += 3 + (run_len - 5)
                run_len = 1
        if run_len >= 5:
            p += 3 + (run_len - 5)
        return p

    # N1: runs in rows and columns
    for r in range(size):
        score += line_penalty(modules[r])
    for c in range(size):
        score += line_penalty([modules[r][c] for r in range(size)])

    # N2: 2x2 blocks
    for r in range(size - 1):
        for c in range(size - 1):
            v = modules[r][c]
            if v == modules[r][c + 1] == modules[r + 1][c] == modules[r + 1][c + 1]:
                score += 3

    # N3: finder-like patterns in rows and columns
    pat1 = (True, False, True, True, True, False, True, False, False, False, False)
    pat2 = (False, False, False, False, True, False, True, True, True, False, True)
    for r in range(size):
        row = modules[r]
        for c in range(size - 10):
            seg = tuple(row[c : c + 11])
            if seg == pat1 or seg == pat2:
                score += 40
    for c in range(size):
        col = [modules[r][c] for r in range(size)]
        for r in range(size - 10):
            seg = tuple(col[r : r + 11])
            if seg == pat1 or seg == pat2:
                score += 40

    # N4: dark ratio balance
    dark_count = sum(1 for row in modules for cell in row if cell)
    percent = (dark_count * 100) / (size * size)
    k = abs(percent - 50.0) // 5
    score += int(k) * 10
    return score


def encode_qr_matrix(text: str) -> list[list[bool]]:
    """Encode a UTF-8 string into an ISO/IEC 18004 QR boolean matrix (True = dark)."""
    raw = str(text or "").encode("utf-8")
    if not raw:
        raise ValueError("QR 코드로 변환할 텍스트가 비어 있습니다.")
    version = _choose_version(len(raw))
    codewords = _encode_codewords(raw, version)

    bitstream: list[bool] = []
    for cw in codewords:
        for shift in range(7, -1, -1):
            bitstream.append(bool((cw >> shift) & 1))
    bitstream.extend([False] * _REMAINDER_BITS[version])

    base_modules, is_func = _build_base_matrix(version)
    size = len(base_modules)

    # Zig-zag data placement
    bit_idx = 0
    upward = True
    col = size - 1
    while col >= 1:
        if col == 6:
            col -= 1
            continue
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not is_func[r][c]:
                    base_modules[r][c] = bitstream[bit_idx] if bit_idx < len(bitstream) else False
                    bit_idx += 1
        upward = not upward
        col -= 2

    best_matrix: list[list[bool]] | None = None
    best_penalty = -1
    for mask_id in range(8):
        cand = [row[:] for row in base_modules]
        for r in range(size):
            for c in range(size):
                if not is_func[r][c] and _mask_condition(mask_id, r, c):
                    cand[r][c] = not cand[r][c]
        _write_format_info(cand, mask_id)
        pen = _penalty_score(cand)
        if best_matrix is None or pen < best_penalty:
            best_penalty = pen
            best_matrix = cand

    assert best_matrix is not None
    return best_matrix


def render_qr_svg(text: str, *, quiet: int = 4) -> str:
    """Render a crisp offline SVG QR code with white quiet zone and single dark path."""
    matrix = encode_qr_matrix(text)
    q = max(1, int(quiet))
    size = len(matrix)
    dim = size + q * 2

    path_parts: list[str] = []
    for r, row in enumerate(matrix):
        y = r + q
        c = 0
        while c < size:
            if not row[c]:
                c += 1
                continue
            start = c
            while c < size and row[c]:
                c += 1
            width = c - start
            path_parts.append(f"M{start + q},{y}h{width}v1h-{width}z")

    label = escape(f"QR 코드: {str(text)[:80]}")
    d_attr = "".join(path_parts)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" '
        f'width="{dim}" height="{dim}" shape-rendering="crispEdges" '
        f'role="img" aria-label="{label}">'
        f'<rect width="{dim}" height="{dim}" fill="#ffffff"/>'
        f'<path d="{d_attr}" fill="#111111"/>'
        f"</svg>"
    )
