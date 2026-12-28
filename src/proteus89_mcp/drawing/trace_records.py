"""8.9 SP2 analogue and digital time graphs. All writes target a new in-memory copy."""

from __future__ import annotations

import hashlib
import json
import math
import re
import struct
from dataclasses import dataclass, replace
from types import SimpleNamespace

from proteus89_mcp.pdsprj_reader import (
    _parse_dsn,
    _parse_label_forward,
    _read_circuit_bytes,
    _read_pstr,
    _u32,
)
from proteus89_mcp.symbols import symbol_pins
from proteus89_mcp.waveform import Signal

from ..graph_records import _members, _pack, _references
from .base import EMPTY, GRID, GROUND, HASHES, PAIR, WORK, _check, _pstr
from .gate_records import Device, Sheet, _xy, library
from .graph_records import AREA, _attach, graph, styles

FX = WORK / "roadmap-0.2.0-fixtures"
TIMING = AREA / "palette/TimingCal.pdsprj"
PALETTE = AREA / "palette/native-time.json"
PALETTE_SHA = "75dfc4e4705de8d01084589497fd7229420f112c64544c42bcc639bfc249956c"


def extract():
    """Local one-time calibration. No graph data or complete circuit is retained."""
    _check(TIMING, "e28e7457ec6461739af4a42f4a3abbec17b15aea89c30734969b6ece7163ffca")
    rc_parts = AREA / "palette/RcParts.pdsprj"
    _check(rc_parts, "a1956be0312464c95585543587506de348b6d2f62b37838b164df53bf4c94e47")
    d, _ = _members(TIMING.read_bytes())
    g = d.index(b"\x04TIME") + 5
    parts = dict(
        digital_font=d[g + 204 : g + 255],
        digital_axes=d[g + 48 : g + 190],
        dark_probe=d[13749:14029],
        dark_label=d[150708:150764],
        dark_props=d[150774:150828],
    )
    d, _ = _members(rc_parts.read_bytes())
    parts.update(
        dc=d[2413:3058],
        pulse=d[6956:7544],
        CAP=d[64898:65771],
        cap_instance=d[67037:67402],
    )
    return json.dumps({k: v.hex() for k, v in parts.items()}, sort_keys=True).encode(
        "ascii"
    )


def palette():
    data = PALETTE.read_bytes() if PALETTE.is_file() else extract()
    if hashlib.sha256(data).hexdigest() != PALETTE_SHA:
        raise ValueError("invalid transient calibration")
    return dict(styles(), **{k: bytes.fromhex(v) for k, v in json.loads(data).items()})


def symbols(data):
    """Walk native symbol definitions up to the first device-specific symbol."""
    marker = re.search(rb"\xfe\xff.\$", data[:64000])
    if not marker:
        raise ValueError("missing native symbol table")
    pos = marker.start() + 2
    entries = {}
    while pos < len(data) - 10 and data[pos] and data[pos + 1 : pos + 2] == b"$":
        key, end = _read_pstr(data, pos)
        nxt = end + 4 + _u32(data, end + 4)
        if key in entries or not end + 8 < nxt < len(data):
            raise ValueError("invalid native symbol record")
        entries[key] = pos
        pos = nxt
    if "$TERPOWER" not in entries or list(entries) != sorted(entries):
        raise ValueError("unrecognized native symbol directory")
    return entries, pos


def insert_symbol(data, name, symbol):
    entries, end = symbols(data)
    if name in entries:
        return data
    if not symbol.startswith(_pstr(name)):
        raise ValueError("wrong symbol")
    pos = next((v for k, v in entries.items() if k > name), end)
    out = data[:pos] + symbol + data[pos:]
    if symbols(out)[0].get(name) != pos:
        raise ValueError("symbol insertion mismatch")
    return out


def table(data):
    """Read a single-root object table with or without a named master sheet."""
    if (
        data[:12] != struct.pack("<3I", 5, 1, 1)
        or data[16:21] != b"\x04ROOT"
        or _u32(data, 34) != 2
    ):
        raise ValueError("only flat native CDB v5 drawings are supported")
    pos = 38
    for _ in range(2):
        _, pos = _read_pstr(data, pos + 12)
        pos += 8
    at = pos
    count = _u32(data, at)
    pos += 4
    rows = {}
    indices = set()
    for _ in range(count):
        eid, group, reserved, index = struct.unpack_from("<4I", data, pos)
        name, pos = _read_pstr(data, pos + 16)
        pins = _u32(data, pos)
        pos += 4
        if (
            group != 2
            or reserved
            or not index
            or index in indices
            or eid in rows
            or pins > 4096
        ):
            raise ValueError("ambiguous object table")
        for _ in range(2 * pins):
            _, pos = _read_pstr(data, pos)
        if struct.unpack_from("<i", data, pos + 8)[0] not in (0, -1):
            raise ValueError("unknown object flags")
        rows[eid] = (index, name)
        indices.add(index)
        pos += 12
    if data[pos : pos + 12] != struct.pack("<3I", 1, 1, 1):
        raise ValueError("missing component cache boundary")
    return at, pos, rows


def _statement(style, mode, span, bindings, box):
    if (
        mode not in ("digital", "voltage")
        or not math.isfinite(span)
        or not 1e-9 <= span <= 100
    ):
        raise ValueError("invalid graph mode or time window")
    analog = graph(style, span, bindings)
    start = analog.index(b"\x04TIME") + 5
    if mode == "voltage":
        return analog[:start] + struct.pack("<4i", *box) + analog[start + 16 :]
    out = b"\x28" + _pstr("DIGITAL ANALYSIS") + style["options"]
    out += (
        struct.pack("<4i4d", *box, 0, span, 0, span)
        + style["digital_axes"]
        + struct.pack("<H", len(bindings))
    )
    for ident, name in bindings:
        out += (
            b"\x01\xff"
            + _pstr(name)
            + style["digital_font"]
            + _pstr("P1")
            + _pstr(ident)
            + _pstr(name)
        )
        out += bytes(8) + struct.pack("<HI", 12, 0)
    return out + b"\x00\x01\x01"


@dataclass(frozen=True)
class RC:
    ohms: int = 10000
    nf: int = 1000
    volts: int = 5

    def __post_init__(self):
        for x, low, high in (
            (self.ohms, 100, 99999),
            (self.nf, 1, 99999),
            (self.volts, 1, 10),
        ):
            if type(x) != int or not low <= x <= high:
                raise ValueError("invalid R, C or step voltage")
        if not 1e-5 <= self.tau <= 1:
            raise ValueError("supported RC time constants are 10 us to 1 s")

    @property
    def tau(self):
        return self.ohms * self.nf * 1e-9

    @property
    def span(self):
        return 12.1 * self.tau

    def drawing(self):
        _check(EMPTY, HASHES[EMPTY])
        _check(PAIR, HASHES[PAIR])
        style = palette()
        res = library(PAIR.read_bytes(), PAIR)["RES"]
        cap = Device(
            style["CAP"],
            style["cap_instance"],
            "CAP",
            "CAP10",
            b"{PRIMITIVE=ANALOGUE,CAPACITOR}\n\n{PACKAGE=CAP10}\n\n",
            tuple(
                replace(p, number=p.name) for p in symbol_pins(style["CAP"], "CAP", 2)
            ),
            _xy(10, 18),
            0,
        )
        sheet = Sheet(EMPTY.read_bytes(), {"CAP": cap, "RES": res})
        sheet.definitions = style["dc"] + style["pulse"] + cap.library + res.library
        for dev, ref, value, x, y in [
            (cap, "C1", str(self.nf) + "nF", 10, 18),
            (res, "R1", "10k" if self.ohms == 10000 else str(self.ohms), -10, 18),
        ]:
            off = _parse_label_forward(dev.template, 1)["end"] + 1
            end = off + 1 + dev.template[off]
            sheet.devices[dev.kind] = replace(
                dev, template=dev.template[:off] + _pstr(value) + dev.template[end:]
            )
            sheet.part(ref, dev.kind, value, x, y)
        sheet.rows[0] = sheet.rows[0][:-4] + b"\xff" * 4
        sheet.wire("C1.1", "R1.2")
        props = self.pulse()
        if len(props) <= 50:
            raise ValueError("native pulse needs a separate property block")
        ident = "M00000003"
        sheet.rows.append(
            struct.pack("<4I", 3, 2, 0, 3)
            + _pstr(ident)
            + struct.pack("<3Ii", 0, 0, 0, -1)
        )
        xy = _xy(-30, 18)
        sheet.data += (
            struct.pack("<BiiIH", 0x3A, *xy, 0, 3) + _pstr(ident) + _pstr("$PULSEGEN")
        )
        for label, dy, key in [
            ("R1(1)", 381000, "sourcelabel"),
            ("", 254000, "sourceprops"),
        ]:
            sheet.data += (
                b"\xff"
                + _pstr(label)
                + struct.pack("<ii", xy[0] - 457200, xy[1] + dy)
                + style[key]
            )
        sheet.data += struct.pack("<I", len(props)) + props.encode() + bytes(2)
        sheet.slots[ident] = len(sheet.data)
        sheet.points[ident] = xy
        sheet.data += bytes(8) + struct.pack("<BI", 0, 4)
        sheet.wire("R1.1", ident)
        sheet.rail("C1.2", GROUND, 22, 10)
        result = sheet.build()
        d, c = _members(result)
        base = _members(EMPTY.read_bytes())[0]
        prefix = insert_symbol(base[:63665], "$DCGEN", style["dc"])
        prefix = insert_symbol(prefix, "$PULSEGEN", style["pulse"])
        result = _pack(result, prefix + d[len(prefix) :], c)
        self.validate(result)
        return result

    def validate(self, blob):
        d, c = _members(blob)
        t = _parse_dsn(d)
        _references(d, t)
        prefix = d[181 : t.sections[0]["offset"] - 5]
        if (
            hashlib.sha256(prefix).hexdigest()
            != "6e33ba36731635720ce200974b7ba014e487b0608311ca3e37f02e0031edff91"
        ):
            raise ValueError("unexpected native RC library")
        if (
            len(t.wires) != 3
            or len(t.terminals) != 2
            or len(t.components) != 2
            or table(c)[2] != {1: (1, "C1"), 2: (2, "R1"), 3: (3, "M00000003")}
        ):
            raise ValueError("unexpected native RC layout")
        cap, res = t.components
        first, source, ground = t.wires
        if (
            cap["pinRefs"] != [ground["offset"], first["offset"]]
            or res["pinRefs"] != [source["offset"], first["offset"]]
            or first["offset"] != res["end"]
            or t.terminals[0]["ref"] != source["offset"]
            or t.terminals[1]["ref"] != ground["offset"]
            or t.terminals[1]["offset"] != source["end"]
        ):
            raise ValueError("unexpected RC lead or partition")
        attrs = self.pulse().encode()
        block = (
            struct.pack("<I", len(attrs))
            + attrs
            + struct.pack("<HIIBI", 0, source["offset"], 0, 0, 4)
        )
        if not d[: source["offset"]].endswith(block):
            raise ValueError("invalid pulse attributes or trailer")
        if cap["value"] != f"{self.nf}nF" or res["value"] != (
            "10k" if self.ohms == 10000 else str(self.ohms)
        ):
            raise ValueError("wrong RC values")

    def pulse(self):
        attrs = dict(
            LOW=0,
            HIGH=self.volts,
            TD=f"{0.1 * self.tau:.10g}",
            TR=f"{self.tau * 1e-4:.10g}",
            TF=f"{self.tau * 1e-4:.10g}",
            PW="50%",
            FREQ=f"{1 / (12 * self.tau):.11g}",
        )
        return "".join(f"{{{k}={v}}}\n" for k, v in attrs.items())


def topology(ir):
    parts = sorted(
        (p["reference"], p["device"], p["effective_value"]) for p in ir.flat_parts
    )
    nets = sorted(
        (
            tuple(sorted(e["pin_id"] for e in net["endpoints"])),
            net["name"] or "",
            net["ground"],
            net["supply"],
        )
        for net in ir.nets
    )
    return parts, nets


def _tap(ir, parsed, pin_id, occupied):
    found = [
        (n, e)
        for n in ir.nets
        for e in n["endpoints"]
        if e["pin_id"].casefold() == pin_id.casefold()
    ]
    if len(found) != 1:
        raise ValueError(f"unknown or ambiguous pin {pin_id}")
    net, ep = found[0]
    if net["id"] in occupied:
        raise ValueError(f"duplicate target network at {pin_id}")
    occupied.add(net["id"])
    (pin,) = [v for v in ir.pins if v["id"] == ep["source_pin_id"]]
    if (
        pin["hidden"]
        or not pin["wire_ref"]
        or pin["position_status"] != "symbol_wire_checked"
    ):
        raise ValueError(f"hidden, disconnected or unverified pin {pin_id}")
    (wire,) = [w for w in parsed.wires if w["offset"] == pin["wire_ref"]]
    if (
        wire["bus"]
        or wire["label"]
        or not pin["id"].startswith(f"s{wire['sheet']}:")
        or wire["end"] != wire["offset"] + 34 + 8 * len(wire["points"])
    ):
        raise ValueError(f"unsupported pin wire {pin_id}")
    location = tuple(round(pin["sheet_position"][k] * 100000) for k in "xy")
    points = wire["points"]
    if (points[0] == location) == (points[-1] == location):
        raise ValueError("ambiguous lead end")
    start = points[0] == location
    neighbor = points[1 if start else -2]
    dx, dy = (a - b for a, b in zip(neighbor, location))
    length = abs(dx) + abs(dy)
    if dx * dy or length < GRID // 4:
        raise ValueError(f"no straight tap site at {pin_id}")
    # The edited endpoint slides along its own lead. The added wire fills
    # exactly the removed interval. Avoid all other segments and vertices.
    step = GRID // 2
    sites = sorted(
        range(step, min(length - step, 30 * GRID) + 1, step),
        key=lambda v: (abs(v - min(length / 2, 10.5 * GRID)), -v),
    )
    if length < GRID:
        # Native 25/50 mil stubs can be bisected without moving either end.
        if length % 2:
            raise ValueError("non-integral short lead midpoint")
        sites = [length // 2]
    for distance in sites:
        x, y = (
            location[0] + dx * distance // length,
            location[1] + dy * distance // length,
        )
        if not any(
            min(u[0], v[0]) <= x <= max(u[0], v[0])
            and min(u[1], v[1]) <= y <= max(u[1], v[1])
            for w in parsed.wires
            if w["sheet"] == wire["sheet"]
            for j, (u, v) in enumerate(zip(w["points"], w["points"][1:]))
            if w != wire or j != (0 if start else len(points) - 2)
        ):
            return ep["pin_id"], wire, location, (x, y), start
    raise ValueError(f"no clear tap site at {pin_id}")


def _box(parsed):
    size = parsed.sections[0]["size_mm"]
    w, h = (int(size[k] / 5.08) for k in ("width", "height"))
    if not 12 <= w <= 350 or not 10 <= h <= 350:
        raise ValueError("unsupported page dimensions")
    # Keep title/footer margins. Protect lead segments, contacts and component anchors.
    blocked = [
        (min(a, c), min(b, d), max(a, c), max(b, d))
        for wire in parsed.wires
        for (a, b), (c, d) in zip(wire["points"], wire["points"][1:])
    ]
    for obj in parsed.components + parsed.terminals:
        x, y = obj["x"], obj["y"]
        blocked.append((x - 3 * GRID, y - 4 * GRID, x + 5 * GRID, y + 2 * GRID))
    for width, height in [(80, 26), (62, 18), (46, 14), (38, 12), (28, 10)]:
        for x in range(-w + 2, w - width - 1, 2):
            for y in range(-h + 7, h - height - 3):
                l, b = _xy(x, y)
                r, t = _xy(x + width, y + height)
                if not any(
                    l <= xx + GRID
                    and r >= x0 - GRID
                    and b <= yy + GRID
                    and t >= y0 - GRID
                    for x0, y0, xx, yy in blocked
                ):
                    return l, b, r, t
    raise ValueError("no free graph rectangle on first sheet")


def instrument(
    blob, pins, mode, span, *, probes_only=False, reuse=False, number=1, append=False
):
    """pins are ordered (alias, qualified logical pin) pairs. Never mutate the caller's file."""
    # The calibrated ninth trace is the reset line on an eight-bit P2 bank.
    reset_bank = (
        mode == "digital" and not reuse and len(pins) == 9
        and pins[-1] == ("RST", "U1.RST")
        and all(pair == (f"P2_{i}", f"U1.P2.{i}/A{8 + i}") for i, pair in enumerate(pins[:8]))
    )
    ports = mode=="digital" and not reuse and len(pins) in (32,33) and [a for a,_ in pins]==[f"P{i}_{k}" for i in range(4) for k in range(8)]+(["RST"] if len(pins)==33 else [])
    if (not ports and not reset_bank and not 1 <= len(pins) <= 8) or mode not in ("digital", "voltage"):
        raise ValueError("expected 1..8 traces and an explicit analysis type")
    if not math.isfinite(span) or not 1e-9 <= span <= 100:
        raise ValueError("invalid time window")
    d, c = _members(blob)
    ir = _read_circuit_bytes(blob, EMPTY)
    t = _parse_dsn(d)
    if b"\x04FREQ" in d and b"{*OPTIONS}" in d:
        from proteus89_mcp.graph_records import catalog as all_graphs

        if any(g.analysis in ("fft","audio") for g in all_graphs(d)):
            raise ValueError("pin insertion into FFT frequency or audio projects is not calibrated")
    if (append or number != 1) and not reuse:
        raise ValueError("select an existing chart for append or explicit number")
    if reuse or ir.hierarchy or len(t.sections) > 2:
        from .scoped_trace import scoped

        return scoped(blob, pins, mode, span, probes_only, reuse, number, append)
    if (
        ir.diagnostics
        or ir.unknown_records
        or ir.hierarchy
        or len(t.sections) != 2
        or t.sections[1]["name"] != "__DEFAULT__"
        or any(w["bus"] for w in t.wires)
    ):
        raise ValueError("expected a fully parsed flat root and master sheet")
    end = t.sections[0]["object_end"] - 1
    if d[end] != 255 or (not probes_only and b"\x04TIME" in d):
        raise ValueError("existing time graph or unsupported sheet boundary")
    at, cache, rows = table(c)
    used = {i for i, name in rows.values()}
    if (
        not {o["objectIndex"] for o in t.components} <= used
        or len(used)
        != len(t.components) + sum(a["api"] == "attachment" for a in ir.terminals)
        or max(rows, default=0) + len(pins) > 65535
    ):
        raise ValueError("unaccounted CDB objects")
    style = palette()
    refs = _references(d, t)
    prefix = d[: t.sections[0]["offset"] - 5]
    dark = any(
        d[w["offset"] + 10 : w["offset"] + 13] == b"\xa0\xa0\xa0" for w in t.wires
    )
    newprefix = insert_symbol(
        prefix, "$VPROBE", style["dark_probe" if dark else "probe"]
    )
    delta = len(newprefix) - len(prefix)
    data = bytearray(d)
    added = bytearray()
    extra = bytearray()
    # The native editor removes the old lead and writes two complete wires
    # immediately after the new attachment, both ending at the contact.
    cuts = []
    pin_slots = {}
    if dark:
        style = dict(
            style, voltagelabel=style["dark_label"], voltageprops=style["dark_props"]
        )
    names = {item["label"].casefold() for item in ir.terminals}
    for alias, _ in pins:
        if (
            not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,15}", alias)
            or alias.casefold() in names
            or alias.casefold() == "time"
        ):
            raise ValueError("invalid or duplicate trace name")
        names.add(alias.casefold())
    occupied = set()
    plan = []
    # Match the native timing calibration: the graph precedes its probe records.
    box = None
    if not probes_only:
        box = _box(t)
        bindings = [
            (f"P{max(rows, default=0) + j:08X}", a) for j, (a, _) in enumerate(pins, 1)
        ]
        added += _statement(style, mode, span, bindings, box)
    selected = [_tap(ir, t, pin, occupied) for _, pin in pins]
    removed = sum(w["end"] - w["offset"] for _, w, _, _, _ in selected)
    for j, (alias, pin_id) in enumerate(pins, 1):
        pin, wire, lead, contact, start = selected[j - 1]
        old = wire["offset"]
        if any(
            x["kind"] == "vprobe"
            and x["net_id"] == next(w["net_id"] for w in ir.wires if w["offset"] == old)
            for x in ir.terminals
        ):
            raise ValueError("selected net already has a voltage probe")
        owner = next(
            e["component_id"]
            for n in ir.nets
            for e in n["endpoints"]
            if e["pin_id"] == pin
        )
        pos = next(p["record_offset"] for p in ir.components if p["id"] == owner)
        matches = [
            r for r in refs if r.kind == "pin" and r.owner == pos and r.target == old
        ]
        if len(matches) != 1 or sum(r.target == old for r in refs) != 2:
            raise ValueError("unverified endpoint references")
        slot = matches[0].slot
        cuts.append((old, wire["end"]))
        eid = max(rows, default=0) + j
        index = next(i for i in range(1, 65536) if i not in used)
        used.add(index)
        # DSN contact indexes and CDB row IDs are independent on older projects.
        scratch = SimpleNamespace(rows=[], data=bytearray(), slots={}, points={})
        if eid > 65535:
            raise ValueError("CDB ID out of range")
        ident = _attach(scratch, style, contact, alias, eid=eid)
        if _pstr(ident) in d or _pstr(ident) in c:
            raise ValueError("existing attachment identifier")
        row = bytearray(scratch.rows[-1])
        struct.pack_into("<I", row, 12, index)
        struct.pack_into("<H", scratch.data, 13, index)
        extra += row
        new = end + delta - removed + len(added) + len(scratch.data)
        tail = wire["points"][1:][::-1] if start else wire["points"][:-1]
        header = d[old : old + 32]
        near = header + struct.pack("<H4i", 2, *lead, *contact)
        far = (
            header
            + struct.pack("<H", len(tail) + 1)
            + b"".join(struct.pack("<ii", *q) for q in [*tail, contact])
        )
        blocks = (near, far) if start else (far, near)
        addresses = (new, new + len(blocks[0]))
        struct.pack_into("<II", scratch.data, len(scratch.data) - 8, *addresses)
        added += scratch.data + b"".join(blocks)
        for r in refs:
            if r.target == old:
                pin_slots[r.slot] = addresses[int((r.slot == slot) != start)]
        plan.append(
            dict(alias=alias, pin=pin, ident=ident, index=index, contact=list(contact))
        )
    for r in refs:
        shifted = r.target + delta - sum(b - a for a, b in cuts if b <= r.target)
        if r.target >= end:
            shifted += len(added)
        target = pin_slots.get(r.slot, shifted if r.target else 0)
        struct.pack_into("<I", data, r.slot, target)
    data[end:end] = added
    for a, b in sorted(cuts, reverse=True):
        del data[a:b]
    data = newprefix + data[len(prefix) :]
    db = (
        c[:at]
        + struct.pack("<I", len(rows) + len(plan))
        + c[at + 4 : cache]
        + extra
        + c[cache:]
    )
    out = _pack(blob, data, db)
    check(out, plan, mode, span, box, ir)
    return out, plan, box


def check(blob, plan, mode, span, box, before):
    d, c = _members(blob)
    t = _parse_dsn(d)
    _references(d, t)
    if plan and "scope" in plan[0]:
        from .scoped_trace import verify

        return verify(blob, plan, mode, span, box, before)
    _, _, rows = table(c)
    ir = _read_circuit_bytes(blob, EMPTY)
    if (
        ir.diagnostics
        or ir.unknown_records
        or topology(ir) != topology(before)
        or len(ir.wires) != len(before.wires) + len(plan)
        or len(ir.terminals) != len(before.terminals) + len(plan)
    ):
        raise ValueError("circuit changed after probe insertion")
    symbols(d)
    result = []
    wires = {w["offset"]: w["points"] for w in t.wires}
    ends = {w["offset"]: w["end"] for w in t.wires}
    for r in plan:
        ident, alias = r["ident"], r["alias"]
        (term,) = [
            v for v in ir.terminals if v["kind"] == "vprobe" and v["label"] == alias
        ]
        item = t.terminals[ir.terminals.index(term)]
        pos = item["offset"] - 33
        label = _parse_label_forward(d, item["label"]["end"])
        if not label or label["text"] or label["kind"] != "PROPERTIES":
            raise ValueError("invalid probe properties")
        first = label["end"] + 14
        if (
            first not in wires
            or set(term["wire_refs"]) != {first, ends[first]}
            or any(wires[a][-1] != item["contact"] for a in term["wire_refs"])
        ):
            raise ValueError("expected adjacent lead pair ending at probe contact")
        if (
            (r["index"], ident) not in rows.values()
            or tuple(r["contact"]) != item["contact"]
            or d[pos + 15 : pos + 33] != _pstr(ident) + _pstr("$VPROBE")
            or _u32(d, pos + 13) & 65535 != r["index"]
            or len(set(term["wire_refs"])) != 2
            or not all(
                a and item["contact"] in (wires[a][0], wires[a][-1])
                for a in term["wire_refs"]
            )
        ):
            raise ValueError("broken probe binding")
        (ep,) = [e for n in ir.nets for e in n["endpoints"] if e["pin_id"] == r["pin"]]
        (lead,) = [p for p in ir.pins if p["id"] == ep["source_pin_id"]]
        if (
            lead["wire_ref"] not in term["wire_refs"]
            or lead["position_status"] != "symbol_wire_checked"
            or lead["sheet_net_id"] != term["net_id"]
        ):
            raise ValueError("probe is off target")
        result.append(Signal(term["id"], alias, r["pin"], alias, mode))
    if box:
        g = d.index(b"\x04TIME") + 5
        if (
            d.count(b"\x04TIME") != 1
            or struct.unpack_from("<4i4d", d, g) != (*box, 0, span, 0, span)
            or struct.unpack_from("<H", d, g + 190)[0] != len(plan)
        ):
            raise ValueError("graph range or channel count changed")
        if g + 192 >= min(
            x["offset"]
            for x in t.terminals
            if x["label"]["text"] in {r["alias"] for r in plan}
        ):
            raise ValueError("expected graph before newly inserted probes")
        cursor = g + 192
        for r in plan:
            head = bytes([int(mode == "digital"), 255]) + _pstr(r["alias"])
            key = (
                _pstr("P1")
                + _pstr(r["ident"])
                + _pstr(r["alias"])
                + bytes(8)
                + struct.pack("<HI", 12 if mode == "digital" else 16, 0)
            )
            if not d.startswith(head, cursor) or not d.startswith(
                key, cursor + len(head) + 51
            ):
                raise ValueError("unexpected curve type, name, cache or reference")
            cursor += len(head) + 51 + len(key)
        if d[cursor : cursor + 3] != (
            b"\x00\x01\x01" if mode == "digital" else b"\x01\x00\x01"
        ):
            raise ValueError("graph mode mismatch")
    return ir, result
