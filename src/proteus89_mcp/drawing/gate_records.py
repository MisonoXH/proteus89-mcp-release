"""Generate the measured single-sheet LED and AT89C51 layouts on a blank 8.9 file."""
from __future__ import annotations

import struct
from collections import Counter
from dataclasses import dataclass, replace
from itertools import pairwise

from proteus89_mcp.pdsprj_reader import (
    _parse_dsn,
    _parse_label_forward,
    _read_circuit_bytes,
    _u32,
)
from proteus89_mcp.symbols import symbol_pins
from proteus89_mcp.transforms import orient_native

from ..graph_records import _members, _pack, _references
from .base import (
    GRID,
    GROUND,
    POWER,
    WIRE_HEADER,
    _intersects,
    _marker,
    _pstr,
    _wire_conflict,
)


@dataclass(frozen=True)
class Device:
    library: bytes
    template: bytes
    kind: str
    package: str
    props: bytes
    pins: tuple
    anchor: tuple
    angle: int


def library(blob, source):
    """Extract native device definitions and unconnected placement styles only."""
    dsn, _ = _members(blob)
    ir = _read_circuit_bytes(blob, source)
    if ir.diagnostics or ir.unknown_records or ir.wires or ir.terminals:
        raise ValueError("expected a clean, unconnected calibration")
    result = {}
    prefix = dsn[:ir.sheets[0]["offset"]-5]
    for part in ir.components:
        kind = part["device"]
        key = _pstr(kind)
        if prefix.count(key) != 1:
            raise ValueError("ambiguous library definition")
        start = prefix.index(key)
        end = start + len(key) + 4 + _u32(prefix, start+len(key)+4)
        pins = symbol_pins(prefix, kind, part["pin_count"])
        if kind == "RES" and pins and [(p.name, p.number) for p in pins] == [("1", ""), ("2", "")]:
            # The native RES40 CDB uses the two pin names as package numbers.
            pins = [replace(p, number=p.name) for p in pins]
        if not pins or [(p.name, p.number) for p in pins] != [
                (p["name"], p["number"]) for p in ir.pins if p["component_id"] == part["id"]]:
            raise ValueError("symbol does not match native CDB")
        result[kind] = Device(
            prefix[start:end], dsn[part["record_offset"]-1:part["record_end"]], kind,
            part["properties"].get("PACKAGE", ""), part["properties_raw"].encode("ascii"),
            tuple(pins), tuple(part["raw_position"][k] for k in "xy"), part["rotation_raw_s16"])
    return result


def _instance(dev, ref, value, xy, index):
    data = bytearray(dev.template)
    pos = 1
    device_label = "COMPONENT VALUE" if dev.kind in ("NAND_2", "NAND_3", "BUFFER", "CLOCK") else "SUBCKT NAME"
    for kind, text in (("COMPONENT ID", ref), ("COMPONENT VALUE", value),
                       (device_label, dev.kind), ("PROPERTIES", "")):
        label = _parse_label_forward(data, pos)
        if kind == "PROPERTIES" and dev.kind in ("CAP", "NOT", "NAND_2", "NAND_3", "BUFFER") and len(dev.props) <= 50:
            text=dev.props.decode("ascii")
            if not label or label["text"]!=text:
                raise ValueError("inline component properties disagree")
        if label and dev.kind=="RES" and kind=="COMPONENT ID" and len(text)==3 and len(label["text"])==2:
            data[pos+1:pos+4]=_pstr(text)
            label=_parse_label_forward(data,pos)
        if not label or label["kind"] != kind or len(label["text"]) != len(text):
            raise ValueError("incompatible component label")
        data[pos+1:pos+2+len(text)] = _pstr(text)
        struct.pack_into("<ii", data, pos+2+len(text),
                         label["x"]+xy[0]-dev.anchor[0], label["y"]+xy[1]-dev.anchor[1])
        pos = label["end"]
    header = len(data)-4*len(dev.pins)-25
    struct.pack_into("<ii", data, header, *xy)
    struct.pack_into("<I", data, header+12, index)
    flags = bytes.fromhex("000000001000000000") if dev.kind == "CLOCK" else bytes(9)
    if data[header+16:header+25] != flags or any(data[header+25:]):
        raise ValueError("unexpected instance flags or existing pin references")
    return data


def _tables(dev, index, ref, value):
    row = struct.pack("<4I", index, 2, 0, index) + _pstr(ref) + struct.pack("<I", len(dev.pins))
    row += b"".join(_pstr(p.name)+_pstr(p.number) for p in dev.pins)
    row += struct.pack("<III", 0, index, 0)
    cache = struct.pack("<5I", index, 1, 0, 0, 0)
    cache += b"".join(_pstr(v) for v in (ref, value, dev.kind, dev.package))
    cache += struct.pack("<I", len(dev.props)+5) + dev.props + b"\0"
    return row, cache


def _xy(x, y):
    return x*GRID, y*GRID


def _tee_record(x, y, refs):
    """8.9 type 1, position and four slots. All 18 base controls use the first three."""
    a, b, c = refs
    return struct.pack("<Bii4I", 1, x, y, a, b, c, 0)


class Sheet:
    def __init__(self, blank, devices):
        self.blank = blank
        dsn, cdb = _members(blank)
        parsed = _parse_dsn(dsn)
        self.start = parsed.sections[0]["object_start"]
        if (len(cdb) != 116 or cdb[92:] != struct.pack("<6I", 0, 1, 1, 1, 0, 0)
                or self.start != 63717 or dsn[self.start] != 255
                or len(_references(dsn, parsed)) != 3 or dsn[63665] != 0):
            raise ValueError("expected empty root and master sheet")
        self.devices = devices
        self.definitions = b"".join(v.library for v in devices.values())
        self.data = bytearray()
        self.rows, self.caches = [], []
        self.points, self.slots = {}, {}
        self.joints = {}
        self.segments = []
        self.routes = []

    def part(self, ref, kind, value, x, y):
        dev = self.devices[kind]
        if any(name.startswith(ref+".") for name in self.slots):
            raise ValueError("duplicate reference")
        index = len(self.rows)+1
        xy = _xy(x, y)
        self.data += _instance(dev, ref, value, xy, index)
        row, entry = _tables(dev, index, ref, value)
        self.rows.append(row)
        self.caches.append(entry)
        for i, pin in enumerate(dev.pins):
            if pin.direction == "power":
                continue
            dx, dy = orient_native(*pin.position, dev.angle, 0)
            name = ref+"."+pin.name
            self.points[name] = (xy[0]+dx, xy[1]+dy)
            self.slots[name] = len(self.data)-4*(len(dev.pins)-i)

    def tee(self, name, xy):
        if name in self.points or xy in self.points.values():
            raise ValueError("occupied junction")
        self.points[name] = xy
        self.joints[name] = 0
        self.slots[name] = len(self.data) + 9
        self.data += _tee_record(*xy, (0, 0, 0))

    def wire(self, a, b, bends=()):
        if a == b or any(self.joints.get(n, 0) >= 3 for n in (a, b)):
            raise ValueError("expected distinct endpoints with free slots")
        joints = tuple(self.points[n] for n in (a, b) if n in self.joints)
        points = [self.points[a], *bends, self.points[b]]
        for p, q in pairwise(points):
            if (p[0] == q[0]) == (p[1] == q[1]):
                raise ValueError("zero-length or diagonal segment")
            if any(_wire_conflict(p, q, u, v, joints=joints) for u, v in self.segments):
                raise ValueError("intersecting branches")
            if any(_intersects(p, q, v, v) for name, v in self.points.items() if name not in (a, b)):
                raise ValueError("segment touches unrelated pin")
        if len(points) == 4 and _intersects(*points):
            raise ValueError("self-intersecting path")
        self.segments.extend(pairwise(points))
        addr = self.start + len(self.definitions) + len(self.data)
        for name in (a, b):
            slot = self.slots[name]
            if _u32(self.data, slot):
                raise ValueError("occupied endpoint")
            struct.pack_into("<I", self.data, slot, addr)
            if name in self.joints:
                self.joints[name] += 1
                self.slots[name] += 4
        self.data += WIRE_HEADER + struct.pack("<H", len(points))
        self.data += b"".join(struct.pack("<ii", *p) for p in points)
        self.routes.append({"from": a, "to": b, "points": [list(p) for p in points], "offset": addr})

    def terminal(self, name, symbol, x, y):
        if name in self.points or symbol not in (POWER, GROUND):
            raise ValueError("duplicate or unsupported rail")
        self.data += _marker(symbol, _xy(x, y))
        self.slots[name] = len(self.data)-4
        self.points[name] = _xy(x, y+(-1 if symbol == POWER else 1))

    def rail(self, pin, symbol, x, y):
        name = ("VCC" if symbol == POWER else "GND") + ":" + pin
        self.terminal(name, symbol, x, y)
        self.wire(pin, name, [(x*GRID, self.points[pin][1])])

    def build(self):
        if any(count != 3 for count in self.joints.values()):
            raise ValueError("incomplete three-way junction")
        dsn, cdb = _members(self.blank)
        out = bytearray(dsn)
        # Symbol definitions precede both sheets. Only the second sheet and
        # trailer move by the additional size of the root drawing.
        for r in _references(dsn, _parse_dsn(dsn)):
            target = r.target + len(self.definitions) + (len(self.data) if r.target > self.start else 0)
            struct.pack_into("<I", out, r.slot, target)
        out[self.start:self.start] = self.data
        out[63665:63665] = self.definitions
        parsed = _parse_dsn(bytes(out))
        refs = _references(bytes(out), parsed)
        ends = Counter(r.target for r in refs if r.kind in ("pin", "terminal", "attachment", "junction") and r.target)
        if ends != Counter({r["offset"]: 2 for r in self.routes}):
            raise ValueError("inconsistent wire references")
        n = len(self.rows)
        tables = cdb[:92] + struct.pack("<I", n) + b"".join(self.rows)
        tables += cdb[96:108] + struct.pack("<I", len(self.caches)) + b"".join(self.caches) + cdb[-4:]
        return _pack(self.blank, bytes(out), tables)


def draw(blank, devices, design):
    if design not in ("small", "chaser"):
        raise ValueError("unsupported design")
    full = design == "chaser"
    sheet = Sheet(blank, {k: devices[k] for k in (("AT89C51", "LED-RED", "RES") if full else ("LED-RED", "RES"))})
    _populate(sheet, full)
    return sheet.build(), sheet.routes


def _populate(sheet, full, led_order=range(1, 9), *, ground_reset=True, mcu_kind="AT89C51"):
    if full:
        sheet.part("U1", mcu_kind, mcu_kind, -28, 14)
    for i in range(8 if full else 1):
        x, y = (8, 24-7*i) if full else (-6, 0)
        led, resistor = f"D{led_order[i]}", f"R{i+1}"
        sheet.part(led, "LED-RED", "LED-RED", x, y)
        if full:
            port = f"U1.P2.{i}/A{i+8}"
            bend = -9+2*min(i, 7-i)
            sheet.wire(port, led+".K", [(bend*GRID, sheet.points[port][1]), _xy(bend, y)])
        sheet.part(resistor, "RES", "330", x+12, y)
        sheet.wire(led+".A", resistor+".1")
    for i in range(8 if full else 1):
        power_xy = (30, 27-7*i) if full else (16, 4)
        sheet.rail(f"R{i+1}.2", POWER, *power_xy)
    if full:
        sheet.rail("U1.$EA$", POWER, -35, 1)
        if ground_reset:
            sheet.rail("U1.RST", GROUND, -40, 3)
    else:
        sheet.rail("D1.K", GROUND, -16, -4)
