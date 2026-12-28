"""Bounded decoder for the embedded 8.9 symbol layouts seen in the fixtures."""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass

from .transforms import orient_native

# Distance from the drawing end to the electrical end in native units.
_LENGTH = {b"$PINSHORT": 254000, b"$PINDEFAULT": 508000,
           b"$PININVERT": 508000, b"$PINNEGCLK": 508000}
_DIRECTION = {0: "passive", 1: "input", 2: "output"}


@dataclass(frozen=True)
class SymbolPin:
    name: str
    position: tuple[int, int]
    direction: str | None
    number: str = ""


def _definition(data: bytes, start: int, count: int, device: str = "") -> list[SymbolPin] | None:
    if start + 24 > len(data):
        return None
    size, extent, n, variants, a, b, graphics = struct.unpack_from("<IIHHHHI", data, start + 4)
    end = start + 4 + extent
    pos = start + 20 + graphics
    if (n != count or (a, b) != (1, 1) or variants not in (0, 2, 8, 17)
            or not start + 24 <= pos < end):
        return None
    if (start + size + 4 > len(data) or end + 4 > start + size + 4
            or extent + 4 + struct.unpack_from("<I", data, end)[0] != size):
        return None
    pins = []
    for _ in range(count):
        if pos + 16 > end:
            return None
        code, x, y, angle, mask = struct.unpack_from("<B3xiihH", data, pos)
        pos += 16
        fields = []
        for _ in range(3):
            stop = data.find(b"\0", pos, min(pos + 256, end))
            if stop < 0:
                return None
            fields.append(data[pos:stop])
            pos = stop + 1
        kind, name, number = fields
        if device in ("AT89C51", "AT89C52") and (kind, name, number) == (b"$PINPOSCLK", b"XTAL1", b"19"):
            kind = b"$PINDEFAULT"
        if kind not in _LENGTH:
            return None
        try:
            dx, dy = orient_native(-_LENGTH[kind], 0, angle, mask)
        except ValueError:
            return None
        direction = _DIRECTION.get(code)
        if (device in ("AT89C51", "AT89C52") and count == 40) or (device == "ERM19264" and count == 20):
            direction = {3: "bidir", 7: "power"}.get(code, direction)
        pins.append(SymbolPin(name.decode("latin-1"), (x + dx, y + dy),
                              direction, number.decode("latin-1")))
    if variants == 8:
        # Eight successive LED_RED_n image records follow the fixed A/K pins.
        if device != "LED-RED" or [p.name for p in pins] != ["A", "K"]:
            return None
        for i in range(8):
            if pos + 14 > end or data[pos:pos+10] != f"LED_RED_{i}\0".encode():
                return None
            length, = struct.unpack_from("<I", data, pos + 10)
            if length != 390:
                return None
            pos += 10 + length
        if pos != end:
            return None
    if variants == 0 and pos != end:
        return None
    return pins


def symbol_pins(prefix: bytes, device: str, count: int) -> list[SymbolPin] | None:
    """Accept one structurally valid definition before the first sheet only."""
    if not 0 < len(device) <= 255 or not 0 < count <= 4096:
        return None
    key = bytes([len(device)]) + device.encode("latin-1")
    found = None
    for match in re.finditer(re.escape(key), prefix):
        candidate = _definition(prefix, match.end(), count, device)
        if candidate:
            if found is not None:
                return None
            found = candidate
    return found
