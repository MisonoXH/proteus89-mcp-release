"""Native TIME records, including legacy axes and cached P1 curves."""

import re
import struct
from dataclasses import dataclass

from .trace_records import _members, _parse_dsn, _read_pstr, _u32


@dataclass(frozen=True)
class TimeGraph:
    start: int
    g: int
    count_at: int
    stop: int
    title: str
    mode: str
    sheet: int
    curves: tuple
    definitions: bytes

    def settings(self, d):
        return (
            d[self.start : self.g + 16]
            + d[self.g + 48 : self.count_at]
            + d[self.stop - 3 : self.stop]
        )

    def describe(self, d, number):
        return dict(
            number=number,
            title=self.title,
            mode=self.mode,
            sheet=self.sheet + 1,
            time_s=struct.unpack_from("<dd", d, self.g + 16),
            channels=[c[0] for c in self.curves],
        )


def _decode(d, pos, limit):
    n = struct.unpack_from("<H", d, pos)[0]
    if n > 128:
        raise ValueError("invalid channel count")
    at = pos + 2
    curves = []
    definitions = bytearray()
    digital = d[at] if n else d[at + 1]
    if digital not in (0, 1):
        raise ValueError("invalid trace type")
    for _ in range(n):
        a = at
        if d[a : a + 2] != bytes([digital, 255]):
            raise ValueError("mixed or unsupported trace")
        name, at = _read_pstr(d, a + 2)
        key, at = _read_pstr(d, at + 51)
        ident, at = _read_pstr(d, at)
        ref, at = _read_pstr(d, at)
        width, blocks = struct.unpack_from("<HI", d, at + 8)
        if (
            key != "P1"
            or not name
            or not ident
            or d[at : at + 8] != bytes(8)
            or width != (12 if digital else 16)
            or blocks > 65535
        ):
            raise ValueError("unsupported curve or cache")
        at += 14
        definitions += d[a : at - 4] + bytes(4)
        for _ in range(blocks):
            at += 4 + width * _u32(d, at)
            if at > limit:
                raise ValueError("truncated curve")
        curves.append((name, ident, ref))
    if (
        at + 3 > limit
        or d[at : at + 2] != bytes([1 - digital, digital])
        or d[at + 2] not in (0, 1)
    ):
        raise ValueError("invalid TIME trailer")
    return (
        at + 3,
        ("digital" if digital else "voltage"),
        tuple(curves),
        bytes(definitions),
    )


def catalog(d):
    sections = _parse_dsn(d).sections
    records = []
    for marker in re.finditer(b"\x04TIME", d):
        g = marker.end()
        page = next(
            (s for s in sections if s["object_start"] <= g < s["object_end"]), None
        )
        if not page or (records and g <= records[-1].stop):
            continue
        start = d.rfind(b"\x28", page["object_start"], g - 5)
        while start >= 0:
            pos = start + 2 + d[start + 1]
            if (
                pos + 4 <= g - 5
                and pos + _u32(d, pos) == g - 5
                and d[pos + 4 : pos + 14] == b"{*OPTIONS}"
            ):
                break
            start = d.rfind(b"\x28", page["object_start"], start)
        if start < 0:
            # A probe label or property named TIME is not a graph.
            continue
        title, _ = _read_pstr(d, start + 1)
        choices = []
        for pos in (g + 190, g + 168):
            try:
                stop, mode, curves, defs = _decode(d, pos, page["object_end"])
                if not curves and title not in (
                    "ANALOGUE ANALYSIS",
                    "DIGITAL ANALYSIS",
                ):
                    continue
                if title in ("ANALOGUE ANALYSIS", "DIGITAL ANALYSIS") and (
                    title == "DIGITAL ANALYSIS"
                ) != (mode == "digital"):
                    continue
                choices.append(
                    TimeGraph(
                        start, g, pos, stop, title, mode, page["index"], curves, defs
                    )
                )
            except (ValueError, TypeError, IndexError, struct.error):
                pass
        if len(choices) != 1:
            raise ValueError(f"unsupported or ambiguous TIME layout at {g}")
        records.extend(choices)
    return records


def select(d, mode, number=1):
    records = catalog(d)
    if type(number) != int or not 1 <= number <= len(records):
        raise ValueError("TIME graph number out of range")
    record = records[number - 1]
    if record.mode != mode:
        raise ValueError("TIME graph mode mismatch")
    return record


def chart(d, mode, offset=0):
    r = next((a for a in catalog(d) if a.g - 5 >= offset), None)
    if not r or r.mode != mode:
        raise ValueError("expected matching native TIME graph")
    return r.start, r.g, r.stop, list(r.curves)


def preserved(blob, reuse, number=1, *, native=False):
    d, _ = _members(blob)
    records = []
    for j, r in enumerate(catalog(d), 1):
        if reuse and j == number:
            settings = r.settings(d)
            if native:
                # PDS reflows the legend extent when the selected curve list changes.
                pos = r.g - r.start + 82 - 32
                settings = settings[:pos] + bytes(2) + settings[pos + 2 :]
            records.append(settings)
        else:
            records.append(d[r.start : r.stop])
    return records


def duration(blob, mode, number=1):
    d, _ = _members(blob)
    graph = select(d, mode, number)
    start, end = struct.unpack_from("<dd", d, graph.g + 16)
    if start != 0:
        raise ValueError("specify --seconds to reset a nonzero TIME origin")
    return end


def isolated(blob, number, mode):
    """Derive a single-chart export copy for PDS's implicit graph menu target."""
    from .trace_records import _pack, _references

    d, c = _members(blob)
    t = _parse_dsn(d)
    r = select(d, mode, number)
    records = catalog(d)
    at = t.sections[0]["object_end"] - 1
    if d[at] != 255 or any(x.start < at < x.stop for x in records):
        raise ValueError("unsafe export projection")
    cuts = [(x.start, x.stop, b"") for x in records]
    cuts.append((at, at, d[r.start : r.stop]))
    data = bytearray(d)
    for ref in _references(d, t):
        if any(a <= ref.slot < b or a <= ref.target < b for a, b, _ in cuts):
            raise ValueError("graph overlaps a relocation")
        if ref.target:
            delta = sum(len(buf) - (b - a) for a, b, buf in cuts if b <= ref.target)
            struct.pack_into("<I", data, ref.slot, ref.target + delta)
    for a, b, buf in sorted(cuts, reverse=True):
        data[a:b] = buf
    result = bytes(data)
    _references(result, _parse_dsn(result))
    (one,) = catalog(result)
    if one.sheet != 0 or result[one.start : one.stop] != d[r.start : r.stop]:
        raise ValueError("selected graph changed")
    return _pack(blob, result, c)


def _layout_neutral(record):
    data = bytearray(record.definitions)
    offset = 0
    for _, _, _ in record.curves:
        _, font = _read_pstr(data, offset + 2)
        # PDS resizes and repositions legends to fit a new lane count.
        data[font + 4 : font + 8] = bytes(4)
        data[font + 18 : font + 22] = bytes(4)
        offset = font + 51
        for _ in range(3):
            _, offset = _read_pstr(data, offset)
        offset += 14
    if offset != len(data):
        raise ValueError("invalid curve definition lengths")
    return bytes(data)


def verify_retained(original, modified, mode, number, *, native=False):
    """Check retained definitions separately from regenerated sample caches."""
    old = select(_members(original)[0], mode, number)
    new = select(_members(modified)[0], mode, number)
    defs = _layout_neutral if native else lambda graph: graph.definitions
    if (
        not defs(new).startswith(defs(old))
        or new.curves[: len(old.curves)] != old.curves
    ):
        raise ValueError("existing curve definitions changed")
    return old.curves
