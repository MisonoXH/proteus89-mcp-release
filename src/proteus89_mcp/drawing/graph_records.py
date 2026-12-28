"""Compose a fresh 8.9 time graph, source and inline probes from local drawing styles."""

from __future__ import annotations

import hashlib
import json
import struct
from dataclasses import dataclass, replace

from proteus89_mcp.pdsprj_reader import (
    _parse_dsn,
    _parse_label_forward,
    _read_circuit_bytes,
)
from proteus89_mcp.waveform import Signal

from ..graph_records import _members, _pack, _references
from .base import EMPTY, HASHES, PAIR, WORK, _check, _pstr
from .gate_records import GROUND, Sheet, _xy, library

AREA = WORK / "roadmap-0.5.0b"
STYLES = AREA / "palette" / "styles.json"
CAL = "8ed95e0955d6a832442bb49a8828f79ace23cf41050ee64125da6b9e6c963742"
STYLE_HASH = "db162117ece38ad08a4c7857a038b977884782c0692f057b783b9bab7162d3a5"


def extract_styles(blob):
    """One-time calibration on our unsimulated blank-sheet UI drawing only."""
    if hashlib.sha256(blob).hexdigest() != CAL:
        raise ValueError("unrecognized native calibration")
    d, _ = _members(blob)
    fields = {
        "sine": d[9635:10226],
        "probe": d[13855:14135],
        "options": d[67378:67872],
        "axes": d[67920:68062],
        "trace_font": d[68072:68123],
    }
    for key, pos in [("source", 68193), ("voltage", 68481)]:
        for suffix in ("label", "props"):
            label = _parse_label_forward(d, pos)
            fields[key + suffix] = d[pos + 2 + d[pos + 1] + 8 : label["end"]]
            pos = label["end"]
    return json.dumps({k: v.hex() for k, v in fields.items()}, sort_keys=True).encode(
        "ascii"
    )


def styles():
    # A local palette contains only symbol/style fragments. If the cache is
    # absent, reconstruct these fragments from the original UI calibration.
    data = (
        STYLES.read_bytes()
        if STYLES.is_file()
        else extract_styles((STYLES.parent / "GraphCal.pdsprj").read_bytes())
    )
    if hashlib.sha256(data).hexdigest() != STYLE_HASH:
        raise ValueError("unverified local symbol and graph styles")
    return {k: bytes.fromhex(v) for k, v in json.loads(data).items()}


@dataclass(frozen=True)
class Plan:
    resistors: tuple[int, ...] = (10000, 10000)
    frequency: int = 2
    amplitude: int = 1
    cycles: int = 2
    taps: tuple[int, ...] | None = None

    def __post_init__(self):
        object.__setattr__(self, "resistors", tuple(self.resistors))
        if self.taps is not None:
            object.__setattr__(self, "taps", tuple(self.taps))
        n = len(self.resistors)
        if not 2 <= n <= 5 or any(
            type(x) is not int or not 100 <= x <= 99999 for x in self.resistors
        ):
            raise ValueError("expected 2..5 series resistors, 100..99999 ohms")
        if any(
            type(x) is not int or not 1 <= x <= limit
            for x, limit in [
                (self.frequency, 10000),
                (self.amplitude, 10),
                (self.cycles, 6),
            ]
        ):
            raise ValueError("invalid sine parameters")
        if self.taps is None:
            object.__setattr__(self, "taps", tuple(range(1, n)))
        if (
            not self.taps
            or any(type(i) is not int or not 1 <= i < n for i in self.taps)
            or len(set(self.taps)) != len(self.taps)
        ):
            raise ValueError("select distinct internal resistor taps")

    @property
    def signals(self):
        return [self.probes[j] for j in (0, *self.taps)]

    @property
    def probes(self):
        return [
            Signal(
                f"t0:{j + 1}",
                f"V{j}" if j else "VIN",
                f"R{j + 1}.1",
                f"V{j}" if j else "VIN",
                "voltage",
            )
            for j in range(len(self.resistors))
        ]

    @property
    def duration(self):
        return self.cycles / self.frequency


def graph(style, duration, bindings):
    # No saved samples. Each trace uses one P1 input whose key is its CDB instance.
    record = b"\x28" + _pstr("ANALOGUE ANALYSIS") + style["options"]
    record += struct.pack(
        "<4i4d", *_xy(-40, -24), *_xy(40, 3), 0, duration, 0, duration
    )
    record += style["axes"] + struct.pack("<H", len(bindings))
    for ident, column in bindings:
        record += b"\x00\xff" + _pstr(column) + style["trace_font"]
        record += (
            _pstr("P1")
            + _pstr(ident)
            + _pstr(column)
            + bytes(8)
            + struct.pack("<HI", 16, 0)
        )
    return record + b"\x01\x00\x01"


def _attach(sheet, style, xy, column, props=None, *, eid=None):
    if props and len(props.encode("ascii")) > 50:
        raise ValueError("long attachment properties require a separate native block")
    source = props is not None
    prefix, kind, code = ("M", "$SINEGEN", 0x39) if source else ("P", "$VPROBE", 0x30)
    index = len(sheet.rows) + 1 if eid is None else eid
    ident = f"{prefix}{index:08X}"
    sheet.rows.append(
        struct.pack("<4I", index, 2, 0, index)
        + _pstr(ident)
        + struct.pack("<3Ii", 0, 0, 0, -1)
    )
    sheet.data += (
        struct.pack("<BiiIH", code, *xy, 0, index) + _pstr(ident) + _pstr(kind)
    )
    key = "source" if source else "voltage"
    x = xy[0] + (-457200 if source else 508000)
    for text, dy, suffix in [(column, 381000, "label"), (props or "", 254000, "props")]:
        sheet.data += (
            b"\xff"
            + _pstr(text)
            + struct.pack("<ii", x, xy[1] + dy)
            + style[key + suffix]
        )
    sheet.data += struct.pack("<IH", len(props or ""), 256)
    for side in ("L", "R"):
        sheet.slots[ident + side] = len(sheet.data)
        sheet.points[ident + side] = xy
        sheet.data += bytes(4)
    if source:
        del sheet.points[ident + "R"]
        # A length-prefixed empty string still needs its terminating NUL.
        sheet.data += struct.pack("<BIB", 0, 5, 0)
    return ident


class GraphSheet(Sheet):
    def wire(self, a, b, bends=()):
        # Both sides of an inline probe have the same physical contact.
        # Keep one contact during collision tests, split only the two intended halves.
        points, segments = self.points, self.segments
        other = a[:-1] + ("L" if a.endswith("R") else "R")
        if not a.startswith("P") or other not in points:
            return super().wire(a, b, bends)
        # Only the opposite collinear half is allowed to touch this point.
        x, y = points[a]
        if bends or points[b][1] != y or (points[b][0] < x) != a.endswith("L"):
            raise ValueError("invalid inline probe lead")
        self.points = {k: v for k, v in points.items() if k != other}
        self.segments = [(p, q) for p, q in segments if points[a] not in (p, q)]
        try:
            super().wire(a, b, bends)
            segments.append(self.segments[-1])
        finally:
            self.points, self.segments = points, segments


def draw(plan):
    _check(EMPTY, HASHES[EMPTY])
    _check(PAIR, HASHES[PAIR])
    style = styles()
    dev = library(PAIR.read_bytes(), PAIR)["RES"]
    sheet = GraphSheet(EMPTY.read_bytes(), {"RES": dev})
    sheet.definitions = style["sine"] + style["probe"] + dev.library
    n = len(plan.resistors)
    x0 = -7 * (n - 1)
    for i, ohms in enumerate(plan.resistors):
        # Resize the value field before the normal placement writer checks its layout.
        start = _parse_label_forward(dev.template, 1)["end"] + 1
        end = start + 1 + dev.template[start]
        value = str(ohms)
        sheet.devices["RES"] = replace(
            dev, template=dev.template[:start] + _pstr(value) + dev.template[end:]
        )
        sheet.part(f"R{i + 1}", "RES", value, x0 + 14 * i, 16)
    sine = f"{{AMP={plan.amplitude}}}\n{{OFFSET=0}}\n{{FREQ={plan.frequency}}}\n{{PHASE=0}}\n"
    gen = _attach(sheet, style, _xy(x0 - 16, 16), "DRIVE", sine)
    bindings = []
    # Place in physical order so changing the trace selection cannot change
    # the probe identifiers, component cache or wire partition.
    for tap, signal in enumerate(plan.probes):
        xy = _xy(x0 + 14 * tap - 8, 16)
        probe = _attach(sheet, style, xy, signal.column)
        bindings.append((probe, signal.column))
        sheet.wire(probe + "L", f"R{tap}.2" if tap else gen + "L")
        sheet.wire(probe + "R", signal.pin)
    bindings = [bindings[j] for j in (0, *plan.taps)]
    sheet.rail(f"R{n}.2", GROUND, -x0 + 10, 10)
    sheet.data += graph(style, plan.duration, bindings)
    assembled = sheet.build()
    dsn, cdb = _members(assembled)
    # Symbols belong before the device library. Reorder within the prefix
    # without changing any absolute sheet or wire offset.
    prefix = (
        dsn[:8990] + style["sine"] + dsn[8990:12619] + style["probe"] + dsn[12619:63665]
    )
    result = _pack(assembled, prefix + dsn[len(prefix) :], cdb)
    validate_drawing(result, plan)
    return result


def validate_drawing(blob, plan):
    """Check the native record boundaries, not just the flattened connectivity."""
    d, c = _members(blob)
    if (
        hashlib.sha256(d[181:65750]).hexdigest()
        != "d9fc23e20a73d26801ec13d0a07dc774752f7aa09db625ec89652fa1f26a3cab"
    ):
        raise ValueError("unexpected symbol/device sections")
    t = _parse_dsn(d)
    _references(d, t)
    ir = _read_circuit_bytes(blob, EMPTY)
    n = len(plan.resistors)
    signals = plan.probes
    if (
        ir.diagnostics
        or ir.unknown_records
        or ir.hierarchy
        or ir.junctions
        or len(ir.terminals) != 2 + len(signals)
        or len(ir.wires) != n + 1 + len(signals)
        or len(ir.flat_parts) != n
        or len(t.sections) != 2
        or struct.unpack_from("<I", c, 92)[0] != n + 1 + len(signals)
    ):
        raise ValueError("invalid drawing structure")
    expected_parts = {
        f"R{i + 1}": ("RES", str(r)) for i, r in enumerate(plan.resistors)
    }
    if {
        p["reference"]: (p["device"], p["effective_value"]) for p in ir.flat_parts
    } != expected_parts:
        raise ValueError("wrong ladder values")
    partition = {("R1.1",), (f"R{n}.2",)} | {
        (f"R{i}.2", f"R{i + 1}.1") for i in range(1, n)
    }
    if (
        len(ir.nets) != n + 1
        or {tuple(sorted(e["pin_id"] for e in net["endpoints"])) for net in ir.nets}
        != partition
        or [e["pin_id"] for net in ir.nets if net["ground"] for e in net["endpoints"]]
        != [f"R{n}.2"]
        or any(p["position_status"] != "symbol_wire_checked" for p in ir.pins)
    ):
        raise ValueError("wrong ladder connectivity")
    wires = {w["offset"]: w["points"] for w in t.wires}
    source = t.terminals[0]
    props = _parse_label_forward(d, source["label"]["end"])
    if (
        not props
        or len(props["text"]) > 50
        or props["text"]
        != f"{{AMP={plan.amplitude}}}\n{{OFFSET=0}}\n{{FREQ={plan.frequency}}}\n{{PHASE=0}}\n"
    ):
        raise ValueError("wrong sine source or invalid inline properties")
    # The length includes its own DWORD. Require an explicitly terminated field.
    tail = props["end"] + 14
    size = struct.unpack_from("<I", d, tail + 1)[0]
    after = tail + 1 + size
    if (
        size < 5
        or d[after - 1 : after] != b"\0"
        or after != t.terminals[1]["offset"] - 33
    ):
        raise ValueError("invalid generator trailer")
    expected_ids = []
    for i, name in enumerate(["DRIVE", *(s.column for s in signals)]):
        term = t.terminals[i]
        ident = ("P" if i else "M") + f"{n + i + 1:08X}"
        token = _pstr(ident)
        key = token + _pstr("$VPROBE" if i else "$SINEGEN")
        pos = term["offset"] - len(key)
        contact = struct.unpack_from("<ii", d, pos - 14)
        if (
            d[pos : term["offset"]] != key
            or c.count(token) != 1
            or d.count(token) != (2 if i and i - 1 in (0, *plan.taps) else 1)
            or term["label"]["text"] != name
            or struct.unpack_from("<H", d, pos - 2)[0] != n + i + 1
        ):
            raise ValueError("attachment ID or label mismatch")
        refs = [v for v in (term["ref"], *term["extra"]) if v]
        if (
            len(refs) != len(set(refs))
            or len(refs) != (2 if i else 1)
            or any(contact not in (wires[r][0], wires[r][-1]) for r in refs)
        ):
            raise ValueError("attachment contact not on wire ends")
        if i:
            expected_ids.append((ident, name))
            signal = signals[i - 1]
            net = next(
                net for net in ir.sheet_nets if net["id"] == ir.terminals[i]["net_id"]
            )
            pin = next(
                p
                for net_ in ir.nets
                for p in net_["endpoints"]
                if p["pin_id"] == signal.pin
            )
            if (
                ir.terminals[i]["id"] != signal.probe_ref
                or pin["source_pin_id"] not in net["endpoint_ids"]
                or (i == 1 and source["ref"] not in refs)
            ):
                raise ValueError("probe assigned to a different resistor")
    if d.count(b"\x04TIME") != 1 or d.count(b"\x28\x11ANALOGUE ANALYSIS") != 1:
        raise ValueError("expected one native time graph")
    time = d.index(b"\x04TIME") + 5
    if struct.unpack_from("<4i", d, time) != (*_xy(-40, -24), *_xy(40, 3)):
        raise ValueError("graph box moved outside calibrated layout")
    if struct.unpack_from("<4d", d, time + 16) != (
        0,
        plan.duration,
        0,
        plan.duration,
    ) or struct.unpack_from("<H", d, time + 190)[0] != len(plan.signals):
        raise ValueError("invalid simulation span or trace count")
    pos = time + 192
    for ident, name in (expected_ids[j] for j in (0, *plan.taps)):
        # Proteus may move the legend during save. Verify its text, unique P1
        # reference, voltage type and absence of a stored sample buffer.
        title = b"\x00\xff" + _pstr(name)
        end = pos + len(title) + 51
        binding = (
            _pstr("P1")
            + _pstr(ident)
            + _pstr(name)
            + bytes(8)
            + struct.pack("<HI", 16, 0)
        )
        if not d.startswith(title, pos) or not d.startswith(binding, end):
            raise ValueError("wrong graph trace or cached data")
        pos = end + len(binding)
    if d[pos : t.sections[0]["object_end"]] != b"\x01\x00\x01\xff":
        raise ValueError("unexpected graph trailer")
    return ir
