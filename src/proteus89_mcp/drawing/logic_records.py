"""Build a driven inverter chain from a blank drawing and unconnected native styles."""

import hashlib
import struct
from dataclasses import dataclass

from proteus89_mcp.pdsprj_reader import _parse_dsn
from proteus89_mcp.symbols import symbol_pins

from ..graph_records import _members, _pack
from .gate_records import Device, Sheet, _xy
from .trace_records import (
    AREA,
    EMPTY,
    HASHES,
    _check,
    _pstr,
    insert_symbol,
    palette,
    table,
)

CLOCK_PARTS = AREA / "palette/ClockParts.pdsprj"
CONTROL = AREA / "palette/LogicCal.pdsprj"


@dataclass(frozen=True)
class Logic:
    gates: int = 3
    hz: int = 10
    cycles: int = 4
    clock_gap_mil: int | None = None
    gate: str = "NOT"

    def __post_init__(self):
        if self.gate not in ("NOT", "NAND_2", "NAND_3"):
            raise ValueError("unsupported primitive")
        if self.gate != "NOT" and (self.gates != 3 or self.clock_gap_mil is not None):
            raise ValueError("NAND uses one gate and two buffers with standard leads")
        if self.clock_gap_mil is not None and (
            type(self.clock_gap_mil) != int or self.clock_gap_mil not in (25, 50)
        ):
            raise ValueError("short clock lead must be 25 or 50 mil")
        for v, low, high in [
            (self.gates, 2, 5),
            (self.hz, 1, 10000),
            (self.cycles, 2, 32),
        ]:
            if type(v) != int or not low <= v <= high:
                raise ValueError(
                    "expected 2..5 inverters, 1..10000 Hz and 2..32 periods"
                )

    @property
    def pins(self):
        if self.gate != "NOT":
            return [(f"D{i}", f"U1.D{i}") for i in range(int(self.gate[-1]))] + [
                ("Y", "U1.Q"),
                ("BUF", "U2.Q"),
            ]
        return [("CLK", "U1.D"), *((f"Q{k}", f"U{k}.Q") for k in range(1, self.gates))]

    @property
    def span(self):
        return self.cycles / self.hz

    def drawing(self):
        _check(EMPTY, HASHES[EMPTY])
        _check(
            CLOCK_PARTS,
            "5a66b4d852cedd98cbd2be175d3bfdf588a70ef42bae12e0358e7bae407b4f0c",
        )
        style = palette()
        d, _ = _members(CLOCK_PARTS.read_bytes())
        clock = d[3058:3885]
        if self.gate != "NOT":
            return _nand(self, style, clock)
        lib = d[65137:65759]
        gate = Device(
            lib,
            d[65811:66156],
            "NOT",
            "",
            b"{PRIMITIVE=DIGITAL,INVERTER}\n",
            tuple(symbol_pins(lib, "NOT", 2)),
            _xy(-18, 18),
            0,
        )
        blank = EMPTY.read_bytes()
        sheet = Sheet(blank, {"NOT": gate})
        sheet.definitions = style["dc"] + clock + lib
        step = min(20, 80 // self.gates)
        x0 = -18 if self.gates == 3 else -(self.gates - 2) * step // 2 - 8
        for k in range(1, self.gates + 1):
            sheet.part(f"U{k}", "NOT", "NOT", x0 + (k - 1) * step, 18)
            if k > 1:
                sheet.wire(f"U{k - 1}.Q", f"U{k}.D")
        eid, ident, props = _clock(
            sheet, style, "U1.D", _xy(x0 - step, 18), self.hz, self.clock_gap_mil
        )
        assembled = sheet.build()
        d, c = _members(assembled)
        prefix = insert_symbol(_members(blank)[0][:63665], "$DCGEN", style["dc"])
        prefix = insert_symbol(prefix, "$DCLOCK0", clock)
        d = prefix + d[len(prefix) :]
        parsed = _parse_dsn(d)
        if (
            hashlib.sha256(d[181:65759]).hexdigest()
            != "1660ad10840d895c93fe5a8f82968c3c8b4fa470f085145724df193de582f8db"
            or len(parsed.wires) != self.gates
            or len(parsed.components) != self.gates
            or table(c)[2][eid] != (eid, ident)
            or d.count(props.encode()) != 1
            or any(
                part["ref"] != f"U{k}" or part["device"] != "NOT"
                for k, part in enumerate(parsed.components, 1)
            )
        ):
            raise ValueError("invalid logic layout")
        return _pack(assembled, d, c)


def _clock(sheet, style, pin, xy, hz, gap=None):
    eid = len(sheet.rows) + 1
    ident = f"M{eid:08X}"
    sheet.rows.append(
        struct.pack("<4I", eid, 2, 0, eid)
        + _pstr(ident)
        + struct.pack("<3Ii", 0, 0, 0, -1)
    )
    if gap is not None:
        x, y = sheet.points[pin]
        xy = x - gap * 2540, y
    sheet.data += (
        struct.pack("<BiiIH", 0xBB, *xy, 0, eid) + _pstr(ident) + _pstr("$DCLOCK0")
    )
    props = f"{{INIT=LOW}}\n{{START=0}}\n{{COUNT=-1}}\n{{CLOCK={hz}.0}}\n"
    if len(props) > 50:
        raise ValueError("invalid clock properties")
    for text, dy, key in [
        (pin.replace(".", "(") + ")", 381000, "sourcelabel"),
        (props, 254000, "sourceprops"),
    ]:
        sheet.data += (
            b"\xff"
            + _pstr(text)
            + struct.pack("<ii", xy[0] - 482600, xy[1] + dy)
            + style[key]
        )
    sheet.data += struct.pack("<IH", len(props), 0)
    sheet.slots[ident] = len(sheet.data)
    sheet.points[ident] = xy
    sheet.data += bytes(8) + struct.pack("<BI", 0, 4)
    sheet.wire(pin, ident)
    return eid, ident, props


def _nand(spec, style, clock):
    from .trace_records import FX, _read_circuit_bytes, _u32

    source = FX / "555.pdsprj"
    _check(source, "331a5a2f696b917af0aeb3fb5e6a1772acd71f340a85636924bc80bb5240f79b")
    d, _ = _members(source.read_bytes())
    parts = _parse_dsn(d).components
    devices = {}
    n = int(spec.gate[-1])
    for kind, ref, count in [
        ("BUFFER", "U3", 2),
        (spec.gate, "U2" if n == 2 else "U4", n + 1),
    ]:
        (part,) = [v for v in parts if v["device"] == kind and v["ref"] == ref]
        start = d.index(_pstr(kind))
        pos = start + len(kind) + 1
        lib = d[start : pos + 4 + _u32(d, pos + 4)]
        template = d[part["offset"] - 1 : part["end"] - 4 * count] + bytes(4 * count)
        anchor = struct.unpack_from("<ii", template, len(template) - 4 * count - 25)
        props = b"{PRIMITIVE=DIGITAL}\n" + (b"\n" if kind == "BUFFER" else b"")
        devices[kind] = Device(
            lib,
            template,
            kind,
            "",
            props,
            tuple(symbol_pins(lib, kind, count)),
            anchor,
            0,
        )
    blank = EMPTY.read_bytes()
    sheet = Sheet(blank, devices)
    sheet.definitions = style["dc"] + clock + sheet.definitions
    sheet.part("U1", spec.gate, spec.gate, -8, 18)
    for j in (2, 3):
        sheet.part(f"U{j}", "BUFFER", "BUFFER", 10 + (j - 2) * 18, 18)
        sheet.wire(f"U{j - 1}.Q", f"U{j}.D")
    for j in range(n):
        pin = f"U1.D{j}"
        _clock(
            sheet,
            style,
            pin,
            (_xy(-28 - 5 * j, 0)[0], sheet.points[pin][1]),
            spec.hz * 2**j,
        )
    built = sheet.build()
    d, c = _members(built)
    prefix = insert_symbol(_members(blank)[0][:63665], "$DCGEN", style["dc"])
    prefix = insert_symbol(prefix, "$DCLOCK0", clock)
    result = _pack(built, prefix + d[len(prefix) :], c)
    ir = _read_circuit_bytes(result, EMPTY)
    if (
        ir.diagnostics
        or len(ir.wires) != n + 2
        or [p["device"] for p in ir.flat_parts] != [spec.gate, "BUFFER", "BUFFER"]
    ):
        raise ValueError("invalid NAND drawing")
    return result
