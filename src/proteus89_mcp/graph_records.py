"""8.9 graph record decoding and checked single-chart projection."""

import io
import re
import struct
import zipfile
from dataclasses import asdict, dataclass

from .pdsprj_reader import (
    _parse_dsn,
    _parse_label_forward,
    _props_block,
    _read_pstr,
    _u16,
    _u32,
)


@dataclass(frozen=True)
class Reference:
    kind: str
    owner: int
    slot: int
    target: int


def _references(data: bytes, parsed) -> list[Reference]:
    if parsed.warnings or not parsed.sections or parsed.trailer_offset is None:
        raise ValueError("unverified DSN layout")
    wires = {w["offset"]: w["sheet"] for w in parsed.wires}
    if len(wires) != len(parsed.wires):
        raise ValueError("ambiguous wire offsets")
    refs = []

    def add(kind, owner, slot, target, sheet=None):
        if _u32(data, slot) != target:
            raise ValueError(f"invalid {kind} reference at {slot}")
        if sheet is not None and target and wires.get(target) != sheet:
            raise ValueError("missing wire or cross-sheet reference")
        refs.append(Reference(kind, owner, slot, target))

    first = parsed.sections[0]["offset"]
    trailer = parsed.trailer_offset
    add("trailer", first - 4, first - 4, trailer)
    if _u16(data, trailer) != len(parsed.sections):
        raise ValueError("unexpected section count")
    entry = trailer + 2
    for section in parsed.sections:
        name = _read_pstr(data, entry + 4)
        if not name or name[0] != section["name"] or _u16(data, name[1]) != 0:
            raise ValueError("unsupported section directory entry")
        slot = name[1] + 2
        add("section", entry, slot, section["offset"])
        entry = slot + 4
    for c in parsed.components:
        start = c["end"] - 4 * c["np"]
        for i, target in enumerate(c["pinRefs"]):
            add("pin", c["offset"], start + 4 * i, target, c["sheet"])
    for j in parsed.junctions:
        for i, target in enumerate(j["refs"]):
            add("junction", j["offset"], j["offset"] + 9 + 4 * i, target, j["sheet"])
    for t in parsed.terminals:
        slot = t["label"]["end"]
        if t["api"] == "attachment":
            label = _parse_label_forward(data, slot)
            if not label or label["kind"] != "PROPERTIES":
                raise ValueError("unsupported attachment layout")
            block, length, start = _props_block(data, label)
            slot = start + (length if block else 0) + 2
        for i, target in enumerate([t["ref"], *t["extra"]]):
            add(t["api"], t["offset"], slot + 4 * i, target, t["sheet"])
    refs.sort(key=lambda r: r.slot)
    if any(a.slot + 4 > b.slot for a, b in zip(refs, refs[1:])):
        raise ValueError("overlapping reference slots")
    return refs


def _members(blob):
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        return archive.read("ROOT.DSN"), archive.read("ROOT.CDB")


def _pack(original, dsn, cdb):
    output = io.BytesIO()
    changes = {"ROOT.DSN": dsn, "ROOT.CDB": cdb}
    with (
        zipfile.ZipFile(io.BytesIO(original)) as src,
        zipfile.ZipFile(output, "w") as dst,
    ):
        dst.comment = src.comment
        for info in src.infolist():
            dst.writestr(
                info,
                changes[info.filename] if info.filename in changes else src.read(info),
            )
    return output.getvalue()


@dataclass(frozen=True)
class Curve:
    column: str
    expression: str
    inputs: list
    side: str
    unit: str | None
    digital: bool
    blocks: list


@dataclass(frozen=True)
class Graph:
    start: int
    stop: int
    sheet: int
    title: str
    axis: str
    analysis: str
    curves: list[Curve]

    def describe(self, number):
        data = asdict(self)
        if self.analysis == "distortion":
            data["stop"] = None
        for curve in data["curves"]:
            curve["cached_points"] = sum(n for _, n in curve.pop("blocks"))
        return {
            "number": number,
            "axis_unit": "Hz" if self.axis == "FREQ" else "s",
            **data,
        }


def _decode(d, pos, limit, kind, axis, sources, offset):
    count = _u16(d, pos)
    if not 1 <= count <= 128:
        raise ValueError("unsupported curve count")
    z = pos + 2
    curves = []
    for _ in range(count):
        mode = d[z]
        expected = (
            ((3,) if offset == 213 else (2,))
            if kind == 41
            else (4,)
            if axis == "FREQ"
            else (0, 1)
        )
        if mode not in expected or d[z + 1] != 255:
            raise ValueError("unknown graph mode")
        col, o = _read_pstr(d, z + 2)
        expr, o = _read_pstr(d, o + 51)
        inputs = []
        for slot in range(1, 5):
            ident, o = _read_pstr(d, o)
            ref, o = _read_pstr(d, o)
            if ident:
                inputs.append(dict(slot=slot, id=ident, ref=ref))
            elif ref:
                raise ValueError("orphan graph input")
        flag, width, blocks = struct.unpack_from("<HHI", d, o)
        if (
            not col
            or not expr
            or not inputs
            or flag > 1
            or width != (12 if mode == 1 else 16)
            or blocks > 65535
        ):
            raise ValueError("invalid curve metadata")
        z = o + 8
        cache = []
        for _ in range(blocks):
            count = _u32(d, z)
            cache.append((z + 4, count))
            z += 4 + width * count
            if z > limit:
                raise ValueError("truncated graph data")
        # Expressions are descriptive only. The native engine computes the columns.
        kinds = [sources.get(item["ref"]) for item in inputs]
        unit = None
        if mode == 1:
            unit = "logic"
        elif mode == 3 or (kind == 41 and offset == 204):
            unit = None
        elif mode == 2:
            unit = "deg" if flag else "dB"
        elif expr == "P1" and kinds == ["iprobe"]:
            unit = "A"
        elif expr in ("P1", "P1-P2", "P2-P1") and all(
            k in ("vprobe", "generator") for k in kinds
        ):
            unit = "V"
        elif expr == "(P1-P2)*P3" and kinds == ["generator", "vprobe", "iprobe"]:
            unit = "W"
        curves.append(
            Curve(
                col, expr, inputs, "right" if flag else "left", unit, mode == 1, cache
            )
        )
    if kind == 41:
        source_id, z = _read_pstr(d, z)
        source_name, z = _read_pstr(d, z)
        if (
            axis != "FREQ"
            or bool(source_id) != bool(source_name)
            or d[z : z + 5] != bytes.fromhex("000a000000")
        ):
            raise ValueError("unknown frequency response trailer")
        if offset == 213 and d[z + 5 : z + 9] == bytes.fromhex("00010081"):
            return z + 9, "noise", curves
        if offset == 204 and d[z + 5 : z + 7] == bytes.fromhex("0100"):
            # Only the cache prefix is decoded. Never splice across a distortion graph.
            return z + 7, "distortion", curves
        if offset != 182 or d[z + 5] != 1:
            raise ValueError("unsupported frequency analysis")
        return z + 6, "ac", curves
    if d[z : z + 3] not in (b"\1\0\1", b"\0\1\1", b"\1\1\1", b"\1\0\0", b"\0\1\0"):
        raise ValueError("unknown graph trailer")
    if axis == "FREQ":
        if d[z + 35 : z + 41] != bytes(6):
            raise ValueError("unrecognized FFT footer")
        return z + 41, "fft", curves
    if d[z : z + 11] == bytes.fromhex("0100000100100044ac0000"):
        return z + 19, "audio", curves
    modes = {c.digital for c in curves}
    return (
        z + 3,
        ("mixed" if len(modes) > 1 else "digital" if True in modes else "transient"),
        curves,
    )


def catalog(d):
    t = _parse_dsn(d)
    sources = {}
    for item in t.terminals:
        if item["api"] == "attachment":
            name = item["label"]["text"]
            k = item["kind"]
            sources[name] = k if sources.get(name, k) == k else None
    result = []
    for m in re.finditer(rb"\{\*OPTIONS\}", d):
        pos = m.start() - 4
        page = next(
            (s for s in t.sections if s["object_start"] <= pos < s["object_end"]), None
        )
        if not page or (result and pos < result[-1].stop):
            continue
        starts = [
            a
            for a in range(max(page["object_start"], pos - 257), pos - 1)
            if d[a] in (40, 41) and a + 2 + d[a + 1] == pos
        ]
        if len(starts) != 1:
            raise ValueError("unsupported graph header")
        start = starts[0]
        title, _ = _read_pstr(d, start + 1)
        axis, g = _read_pstr(d, pos + _u32(d, pos))
        if axis not in ("TIME", "FREQ"):
            raise ValueError("unsupported graph axis")
        matches = []
        limit = page["object_end"]
        for offset in (168, 182, 190, 202, 204, 213):
            try:
                stop, analysis, curves = _decode(
                    d, g + offset, limit, d[start], axis, sources, offset
                )
                if stop < limit and ((analysis == "audio") == (offset == 202)):
                    matches.append(
                        Graph(start, stop, page["index"], title, axis, analysis, curves)
                    )
            except (TypeError, ValueError, IndexError, struct.error):
                continue
        if len(matches) != 1:
            raise ValueError(f"unrecognized graph layout at {start}")
        result.extend(matches)
    return result


def isolated(blob, number):
    """Derive a single-chart export copy for PDS's implicit graph menu target."""

    d, c = _members(blob)
    t = _parse_dsn(d)
    records = catalog(d)
    if type(number) is not int or not 1 <= number <= len(records):
        raise ValueError("graph number out of range")
    r = records[number - 1]
    if r.analysis in ("audio", "noise", "distortion"):
        raise ValueError("cache-only analysis")
    if number == 1 and r.sheet == 0:
        _references(d, t)
        return blob
    if any(x.analysis in ("fft", "audio", "noise", "distortion") for x in records):
        raise ValueError(
            "unsafe FFT/audio projection blocked. Use the stored cache instead"
        )
    at = t.sections[0]["object_end"] - 1
    if d[at] != 255 or any(x.start < at < x.stop for x in records):
        raise ValueError("unsafe export projection")
    # A graph must end on a measured object boundary. In particular FFT
    # includes six reserved bytes after its four doubles, not four.
    boundaries = {c["offset"] - 1 for c in t.components} | {x.start for x in records}
    boundaries.update(s["object_end"] - 1 for s in t.sections)
    boundaries.update(w["offset"] for w in t.wires)
    for x in records:
        if x.stop not in boundaries and d[x.stop] not in (1, 2, 48, 49, 57):
            raise ValueError("unverified record after graph")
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
