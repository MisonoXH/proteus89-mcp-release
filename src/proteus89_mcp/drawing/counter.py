"""Rebuild the calibrated four-decade 74LS390 sheet and instrument its units digit."""

import hashlib
import struct
from collections import defaultdict

from ..graph_records import _members, _pack, _references
from ..pdsprj_reader import _parse_dsn, _read_circuit_bytes
from .trace_records import FX, instrument

SOURCE = FX / "Counter.pdsprj"
SOURCE_SHA = "982d1dedf2ef6e57d72c0351bd852fba99e9f62b00a7a6b1cceafa469f77a995"
GENERATED = "f59df7365ba6491e11cda35b5fb4a22509feab6e2aa9b656d7994ce8e20bf8bb"
SWAPPED = "188d05d07ab40388e3758a3270d8c4450c17806336bb2e105b9ba4ebdb6e0263"
GRID = 127000
STAGES = (24, 4, -18, -38)
PINS = [("CLK", "U1:A.CKA"), *((f"Q{i}", f"U1:A.Q{i}") for i in range(4))]


def routes():
    # Reset bus and three cascades. Each Q0 also clocks its own divide-by-five.
    lines = [((-33, -2), (-45, -2))]

    def cascade(y, lower, bend):
        lines.extend(
            [
                ((-13, y), (-7, y)),
                ((-33, lower), (-35, lower), (-35, bend), (-7, bend), (-7, y)),
            ]
        )

    cascade(-2, -18, -10)
    cascade(18, 4, 10)
    lines.extend(
        [
            ((-33, -44), (-45, -44), (-45, -24)),
            ((-45, -2), (-45, -24)),
            ((-33, -24), (-45, -24)),
        ]
    )
    cascade(-24, -38, -32)
    for y in reversed(STAGES):
        lines.extend(
            [
                ((-13, y), (-9, y)),
                ((-33, y - 2), (-35, y - 2), (-35, y - 12), (-9, y - 12), (-9, y)),
            ]
        )
    for stage, top in enumerate(STAGES):
        for bit in range(4):
            x, y = 68 - stage * 18 - bit * 3, top - bit * 2
            start = -9 if bit == 0 else -7 if bit == 3 and stage != 3 else -13
            leads = [((start, y), (x, y)), ((x, 31), (x, y)), ((75, y), (x, y))]
            if stage == 3 and bit == 0:
                leads.append(leads.pop(0))
            lines.extend(leads)
    lines.extend(
        [
            ((-33, 24), (-74, 24)),
            ((-33, 18), (-45, 18), (-45, 8)),
            ((-45, -2), (-45, 8)),
            ((-69, 8), (-45, 8)),
        ]
    )
    return lines


def _wire(style, points):
    if any((x == u) == (y == v) for (x, y), (u, v) in zip(points, points[1:])):
        raise ValueError("invalid counter segment")
    return (
        style
        + struct.pack("<H", len(points))
        + b"".join(struct.pack("<ii", x * GRID, y * GRID) for x, y in points)
    )


def assemble(blob):
    """Use local symbol, cache, label and sheet styles. Rebuild all wiring by contact."""
    if hashlib.sha256(blob).hexdigest() != SOURCE_SHA:
        raise ValueError("unexpected counter calibration")
    d, c = _members(blob)
    t = _parse_dsn(d)
    ir = _read_circuit_bytes(blob, SOURCE)
    anchors = [
        (-29, 26),
        (-29, 6),
        *((x, 52) for x in (39, 57, 3, 21)),
        (-29, -16),
        (-29, -36),
        *((75, y - 2 * i) for y in STAGES for i in range(4)),
        (-73, 8),
    ]
    # Retain native record order, including the split CDB unit IDs and the clock source.
    out = bytearray(d)
    slots = _references(d, t)
    for ref in slots:
        if ref.kind not in ("section", "trailer"):
            struct.pack_into("<I", out, ref.slot, 0)
    by_point = defaultdict(list)
    style = d[t.wires[0]["offset"] : t.wires[0]["offset"] + 32]
    for wire, points in zip(t.wires, routes(), strict=True):
        encoded = _wire(style, points)
        offset = wire["offset"]
        if offset + len(encoded) != wire["end"]:
            raise ValueError("incompatible route slot")
        out[offset : wire["end"]] = encoded
        for point in (points[0], points[-1]):
            by_point[point].append(offset)
    for component, part, (x, y) in zip(
        t.components, ir.components, anchors, strict=True
    ):
        start = component["end"] - 4 * component["np"]
        struct.pack_into("<ii", out, start - 25, x * GRID, y * GRID)
        pins = [
            p for p in ir.pins if p["component_id"] == part["id"] and not p["hidden"]
        ]
        if (
            len(pins) != component["np"]
            or part["rotation_deg"]
            or any(part["mirror"].values())
        ):
            raise ValueError("unexpected 74LS390 board orientation")
        for i, pin in enumerate(pins):
            local = pin["local_position"]
            point = (x + round(local["x"] / 1.27), y + round(local["y"] / 1.27))
            (lead,) = by_point.pop(point)
            struct.pack_into("<I", out, start + 4 * i, lead)
    (clock,) = by_point.pop((-74, 24))
    terminal = next(ref for ref in slots if ref.kind == "attachment")
    struct.pack_into("<I", out, terminal.slot, clock)
    for joint in t.junctions:
        x, y = joint["x"] // GRID, joint["y"] // GRID
        a, b, e = by_point.pop((x, y))
        struct.pack_into(
            "<BiiIIII", out, joint["offset"], 1, x * GRID, y * GRID, a, b, e, 0
        )
    if by_point or out != d:
        raise ValueError(
            "reconstructed counter differs from the native placement and wiring"
        )
    return _pack(blob, bytes(out), c)


def _cross(blob):
    """Swap physical leads before the fixed Q1 and Q2 taps. No junction at the crossing."""
    d, c = _members(blob)
    t = _parse_dsn(d)
    refs = _references(d, t)
    (part,) = [p for p in t.components if p["ref"] == "U1:A"]
    q1, q2 = part["pinRefs"][4:6]
    replacements = {
        q1: ((-13, 20), (0, 20), (0, 22), (9, 22)),
        q2: ((-13, 22), (-7, 22), (-7, 19), (5, 19), (5, 20), (9, 20)),
    }
    edits = []
    for offset, points in replacements.items():
        (wire,) = [w for w in t.wires if w["offset"] == offset]
        if len(wire["points"]) != 2 or wire["points"][-1] != tuple(
            v * GRID for v in points[-1]
        ):
            raise ValueError("unexpected probe location")
        edits.append((offset, wire["end"], _wire(d[offset : offset + 32], points)))

    def relocated(pos):
        return pos + sum(
            len(data) - (end - start) for start, end, data in edits if end <= pos
        )

    out = bytearray(d)
    for ref in refs:
        target = ref.target
        if ref.kind == "pin" and ref.owner == part["offset"]:
            target = {q1: q2, q2: q1}.get(target, target)
        struct.pack_into("<I", out, ref.slot, relocated(target))
    for start, end, data in sorted(edits, reverse=True):
        out[start:end] = data
    _references(out, _parse_dsn(out))
    result = _pack(blob, bytes(out), c)
    ir = _read_circuit_bytes(result, SOURCE)
    if ir.diagnostics or ir.unknown_records:
        raise ValueError("invalid counter crossover")
    return result


def drawing(swapped=False):
    board = assemble(SOURCE.read_bytes())
    output, bindings, _ = instrument(board, PINS, "digital", 1.0)
    if hashlib.sha256(output).hexdigest() != GENERATED:
        raise ValueError("instrumented counter differs from the native control")
    if swapped:
        output = _cross(output)
        if hashlib.sha256(output).hexdigest() != SWAPPED:
            raise ValueError("unexpected crossover layout")
        for entry in bindings:
            if entry["alias"] in ("Q1", "Q2"):
                entry["pin"] = "U1:A." + ("Q2" if entry["alias"] == "Q1" else "Q1")
    return output, bindings
