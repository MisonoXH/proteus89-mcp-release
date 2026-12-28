"""A native CLOCK drives XTAL1. The 8051 model also needs its CLOCK property."""

import hashlib
import struct
from dataclasses import replace

from ..graph_records import _members
from ..mcu import NAME, reset_rate, valid_program_name
from ..pdsprj_reader import _parse_dsn, _u32
from ..symbols import symbol_pins
from .base import CONTROL, EMPTY, HASHES, PAIR, WORK, _pstr
from .gate_records import Device, Sheet, _populate, library

MCU = CONTROL / "RunningLight51.pdsprj"
PULSE = WORK / "roadmap-0.5.0c/PulseCal.pdsprj"
MCU52 = WORK / "roadmap-0.5.0c/MCU52Cal.pdsprj"
MCU52_SHA = "c6a728bc6497ff4bd70124d3a334bb1935630048232bcd28cbf4908dea796372"
CLOCK = WORK / "roadmap-0.5.0c/ClockCal.pdsprj"
HEX = WORK / "51-running-light/firmware/RunningLight51.hex"
SOURCES = {
    EMPTY: HASHES[EMPTY],
    PAIR: HASHES[PAIR],
    MCU: "4ef98fc4956543bd3474ae2135cafef4cc394cfdfb99dda4cc89fb48f392855c",
    CLOCK: "4fae809f31923746844469d38056763c4a819f4869d2dd97211320c33486e838",
}


def _source(path):
    blob = path.read_bytes()
    if (
        hashlib.sha256(blob).hexdigest()
        != {
            **SOURCES,
            PULSE: "08045707f98f21150193dd9b30bcbd18713c3f003924279184c6161350727765",
            MCU52: MCU52_SHA,
        }[path]
    ):
        raise ValueError(f"changed calibration {path.name}")
    return blob


def _properties(dev, props):
    # The long property label and the CDB cache must carry identical bytes.
    def block(raw):
        if len(raw) <= 50:
            raise ValueError("expected long properties")
        return struct.pack("<I", len(raw)) + raw

    before = block(dev.props)
    if dev.template.count(before) != 1:
        raise ValueError("ambiguous property block")
    return replace(
        dev, props=props, template=dev.template.replace(before, block(props))
    )


def _clock(freq):
    d, _ = _members(_source(CLOCK))
    (p,) = [x for x in _parse_dsn(d).components if x["device"] == "CLOCK"]
    start = d.index(_pstr("CLOCK"))
    pos = start + 6
    lib = d[start : pos + 4 + _u32(d, pos + 4)]
    pins = tuple(symbol_pins(lib, "CLOCK", 1))
    template = d[p["offset"] - 1 : p["end"] - 4] + bytes(4)
    props = p["propertiesText"].encode("ascii")
    dev = Device(lib, template, "CLOCK", "", props, pins, (p["x"], p["y"]), 0)
    return _properties(dev, props.replace(b"0.5Hz", freq))


def _pulse(sheet, d, width, xy):
    # Retain the native hidden property flag, two labels and long property block.
    start = d.rindex(b"$DPULSE0") - 26
    block = bytearray(d[start : start + 26 + 175 + 90 + 2 + 8 + 5])
    label = d.index(b"\xff\x15{INIT=LOW}", start)
    raw = d.index(b"{INIT=LOW}", label + 3)
    if raw - start != len(block) - 105:
        raise ValueError("unexpected pulse record")
    n = len(sheet.rows) + 1
    ident = f"M{n:08X}"
    sheet.rows.append(
        struct.pack("<4I", n, 2, 0, n) + _pstr(ident) + struct.pack("<3Ii", 0, 0, 0, -1)
    )
    struct.pack_into("<ii", block, 1, *xy)
    struct.pack_into("<H", block, 13, n)
    block[15:25] = _pstr(ident)
    for pos, dy in [(45, 381000), (label - start + 23, 254000)]:
        struct.pack_into("<ii", block, pos, xy[0] - 482600, xy[1] + dy)
    block[35:45] = _pstr("U1(RST)")
    props = (
        d[raw : raw + 90]
        .replace(b"1e-005", f"{width / 1000:g}".encode())
        .replace(b"2e-006", f"{width / 1000:g}".encode())
    )
    block[-109:-15] = struct.pack("<I", len(props)) + props
    block[-13:-5] = bytes(8)
    sheet.slots[ident] = len(sheet.data) + len(block) - 13
    sheet.points[ident] = xy
    # The trailing length includes its own DWORD. DPULSE stores 8 more bytes than DCLOCK.
    if _u32(block, len(block) - 4) != 12:
        raise ValueError("invalid DPULSE extension")
    sheet.data += block + d[start + 306 : start + 314]
    sheet.wire("U1.RST", ident)
    # This generator is an inline contact between two collinear segments.
    right = sheet.segments.pop()
    if not sheet.points["R0.2"][0] < xy[0] < sheet.points["U1.RST"][0]:
        raise ValueError("invalid reset tap")
    sheet.slots[ident] += 4
    sheet.wire("R0.2", ident)
    sheet.segments.append(right)


def _mcu52():
    d, _ = _members(_source(MCU52))
    (p,) = [x for x in _parse_dsn(d).components if x["device"] == "AT89C52"]
    start = d.index(_pstr("AT89C52"))
    pos = start + 8
    lib = d[start : pos + 4 + _u32(d, pos + 4)]
    pins = tuple(symbol_pins(lib, "AT89C52", 40))
    template = d[p["offset"] - 1 : p["end"] - 160] + bytes(160)
    props = p["propertiesText"].encode("ascii")
    return Device(lib, template, "AT89C52", "DIL40", props, pins, (p["x"], p["y"]), 0)


def port_pins(device):
    names = [f"P0.{i}/AD{i}" for i in range(8)]
    names += [
        f"P1.{i}" + (("/T2", "/T2EX")[i] if device == "AT89C52" and i < 2 else "")
        for i in range(8)
    ]
    names += [f"P2.{i}/A{8 + i}" for i in range(8)]
    names += [
        f"P3.{i}/{fn}"
        for i, fn in enumerate(
            ("RXD", "TXD", "$INT0$", "$INT1$", "T0", "T1", "$WR$", "$RD$")
        )
    ]
    return [(f"P{n // 8}_{n % 8}", "U1." + pin) for n, pin in enumerate(names)]


def _ports(sheet, device, ground):
    from .base import GRID, GROUND, POWER
    from .gate_records import _xy

    sheet.part("U1", device, device, -28, 14)
    for n, (_, pin) in enumerate(port_pins(device)):
        left = n // 8 == 1
        i = n if n < 8 else n - 8
        x, y = (-42, -5 - 2 * (n - 8)) if left else (8, 24 - 2 * i)
        bend = -39 + (n - 8) if left else -10 + min(i, 23 - i)
        ref = f"R{n + 1}"
        sheet.part(ref, "RES", "10k", x, y)
        v = sheet.points[pin][1]
        sheet.wire(
            pin,
            ref + (".2" if left else ".1"),
            [] if v == y * GRID else [(bend * GRID, v), _xy(bend, y)],
        )
        sheet.rail(ref + (".1" if left else ".2"), POWER, -47 if left else 15, y + 2)
    sheet.rail("U1.$EA$", POWER, -35, 1)
    if ground:
        sheet.rail("U1.RST", GROUND, -40, 3)


def drawing(
    mhz, program=NAME, reset_ms=None, *, single=False, device="AT89C51", ports=False
):

    if not valid_program_name(program):
        raise ValueError("unsafe program name")
    if mhz not in (6, 11.0592, 12, 24):
        raise ValueError("unsupported model clock")
    if (single or reset_ms is not None) and reset_ms not in (1, 5, 10, 50, 100):
        raise ValueError("unsupported reset width")
    freq = f"{mhz}MHz".encode("ascii")
    if device not in ("AT89C51", "AT89C52"):
        raise ValueError("unsupported MCU")
    mcu = _mcu52() if device == "AT89C52" else library(_source(MCU), MCU)["AT89C51"]
    props = mcu.props.replace(b"{CLOCK=12MHz}", b"{CLOCK=" + freq + b"}")
    props = b"".join(
        line for line in props.splitlines(True) if not line.startswith(b"{PROGRAM=")
    )
    mcu = _properties(mcu, props + f"{{PROGRAM={program}}}\n".encode("ascii"))
    pair = library(_source(PAIR), PAIR)
    devices = {
        device: mcu,
        "LED-RED": pair["LED-RED"],
        "RES": pair["RES"],
        "CLOCK": _clock(freq),
    }
    sheet = Sheet(_source(EMPTY), devices)
    if single:
        from ..graph_records import _pack
        from .logic_records import _xy, insert_symbol, palette

        pulse = _source(PULSE)
        control = _members(pulse)[0]
        sym = control[5217:5804]
        style = palette()
        sheet.definitions = style["dc"] + sym + sheet.definitions
    if ports:
        _ports(sheet, device, reset_ms is None)
    else:
        _populate(sheet, True, ground_reset=reset_ms is None, mcu_kind=device)
    sheet.part("CLOCK", "CLOCK", "", -42, 13)
    sheet.wire("CLOCK.*", "U1.XTAL1")
    if single:
        from .base import GROUND

        sheet.part("R0", "RES", "10k", -44, 6)
        sheet.rail("R0.1", GROUND, -48, 3)
        _pulse(sheet, control, reset_ms, _xy(-37, 6))
        built = sheet.build()
        d, c = _members(built)
        prefix = insert_symbol(_members(sheet.blank)[0][:63665], "$DCGEN", style["dc"])
        prefix = insert_symbol(prefix, "$DPULSE0", sym)
        return _pack(built, prefix + d[len(prefix) :], c)
    if reset_ms is not None:
        # Same library symbol, independent instance properties and CDB row.
        reset = _clock(reset_rate(reset_ms).encode("ascii"))
        sheet.devices["CLOCK"] = reset
        sheet.part("RESET", "CLOCK", "", -42, 6)
        sheet.wire("RESET.*", "U1.RST")
    return sheet.build()
