"""Local calibration references and measured primitive record encoders."""

import os
import struct
from pathlib import Path

from ..project import sha256_file

WORK = Path(
    os.environ.get(
        "PROTEUS89_CALIBRATION_ROOT", Path(__file__).resolve().parents[3] / "workspace"
    )
).resolve()
CONTROL = WORK / "roadmap-0.3.0-gate" / "controls"
EMPTY = CONTROL / "empty.pdsprj"
PAIR = CONTROL / "pair.pdsprj"
HASHES = {
    EMPTY: "08d3bce5ad9ae78f19f22cbc2fdfea9eae26ce53c73bd3223652834e15ca7d1b",
    PAIR: "dabe95b391eefdc481bb3ce52e50a497f7e9c25ea7cf008098028e2b1b4b3c08",
}


def _check(path: Path, expected: str) -> None:
    if sha256_file(path) != expected:
        raise RuntimeError(f"project or evidence hash changed: {path.name}")


def _pstr(value: str) -> bytes:
    data = value.encode("ascii")
    return bytes([len(data)]) + data


GRID = 254000

GROUND = "$TERGROUND"

POWER = "$TERPOWER"


def _label(text, x, y, *, terminal=False):
    # Native default font, alignment and visible style in the measured controls.
    style = (8, 52) if terminal else (0, 48)
    kind = b"TERMINAL LABEL" if terminal else b"WIRE LABEL"
    return (
        b"\xff"
        + _pstr(text)
        + struct.pack("<iiIHH", x, y, 0, *style)
        + bytes.fromhex("000030e00300c0190300000000000120ff01")
        + b"Default Font\0"
        + kind
        + bytes(5)
    )


def _marker(symbol, xy):
    x, y = xy
    dy = 2 * GRID if symbol == POWER else -2 * GRID
    return (
        struct.pack("<BiiI", 16, x, y, 0)
        + _pstr(symbol)
        + b"\r"
        + bytes(5)
        + _label("", x - GRID, y + dy, terminal=True)
        + bytes(4)
    )


WIRE_HEADER = bytes.fromhex(
    "001d00000000c09e00000040000001ffffff00ffffff00027f57495245000000"
)


def _intersects(a, b, c, d):
    # Segments in these controls are axis-aligned. Even touching is forbidden.
    return all(
        max(min(a[k], b[k]), min(c[k], d[k])) <= min(max(a[k], b[k]), max(c[k], d[k]))
        for k in (0, 1)
    )


def _wire_conflict(a, b, c, d, *, joints=()):
    """A shared endpoint is valid only at an explicit junction on distinct arms."""
    for xy in joints:
        if xy in (a, b) and xy in (c, d):
            # A junction can be at either end of a bridge. A positive dot
            # product identifies overlapping collinear legs on the same side.
            p = b if xy == a else a
            q = d if xy == c else c
            return (p[0]-xy[0])*(q[0]-xy[0]) + (p[1]-xy[1])*(q[1]-xy[1]) > 0
    return _intersects(a, b, c, d)
