"""AT89C51/52 Intel HEX validation, project-relative firmware and P2 evidence."""

import hashlib
import re
from statistics import median

from .waveform import Signal, bind_signals

ROMS = {"AT89C51": 4096, "AT89C52": 8192}
NAME = "P2.hex"
SHA256 = "51f5e02d9dd42a5ef55e3c2806aabf4241b8d4701831e8f499b64f73427311f0"
PINS = [(f"P2_{i}", f"U1.P2.{i}/A{8 + i}") for i in range(8)]
RESET_PIN = ("RST", "U1.RST")


def reset_rate(ms):
    # Keep the native CLOCK property in its >50-byte representation.
    return "5.0Hz" if ms == 100 else f"{500 // ms}Hz"


RESET_HZ = {reset_rate(ms): ms for ms in (1, 5, 10, 50, 100)}
CLOCKS = ("6MHz", "11.0592MHz", "12MHz", "24MHz")
MAX_HEX = 65536


def valid_program_name(name):
    return isinstance(name, str) and (
        name == NAME or bool(re.fullmatch(r"F[0-9a-f]{64}\.hex", name))
    )


def _image(raw, device="AT89C51"):
    """Preserve gaps. Extended records are limited to the zero base for this MCU."""
    if not 0 < len(raw) <= MAX_HEX:
        raise ValueError("expected a nonempty HEX up to 64 KiB")
    image = {}
    eof = False
    for n, line in enumerate(raw.splitlines(), 1):

        def invalid(reason):
            raise ValueError(f"HEX line {n}: {reason}")

        if (
            eof
            or len(line) > 521
            or not re.fullmatch(rb":[0-9a-fA-F]{10}(?:[0-9a-fA-F]{2})*", line)
        ):
            invalid("invalid record or data after EOF")
        rec = bytes.fromhex(line[1:].decode("ascii"))
        size, addr, kind = rec[0], int.from_bytes(rec[1:3], "big"), rec[3]
        if len(rec) != size + 5 or sum(rec) % 256:
            invalid("length or checksum mismatch")
        if kind == 1 and not size and not addr:
            eof = True
        elif kind in (2, 4) and addr == 0 and rec[4:-1] == b"\0\0":
            continue
        elif kind == 0 and size and addr + size <= ROMS[device]:
            for i, byte in enumerate(rec[4:-1], addr):
                if i in image:
                    invalid(f"overlapping address 0x{i:04X}")
                image[i] = byte
        else:
            invalid(
                "expected data within the selected MCU ROM, zero base type 02/04, or EOF"
            )
    if not eof or 0 not in image:
        raise ValueError("expected address 0000 and HEX EOF")
    return image


def validate_hex(raw):
    """Return populated bytes in address order, never used to relocate data."""
    image = _image(raw)
    return bytes(image[i] for i in sorted(image))


def describe(raw, device="AT89C51"):
    image = _image(raw, device)
    # Recognize an unambiguous LJMP at the reset vector. Other valid entry
    # sequences are left to the simulator, not disassembled here.
    target = None
    if image[0] == 2:
        if 1 not in image or 2 not in image:
            raise ValueError("truncated reset LJMP")
        target = image[1] * 256 + image[2]
        if target not in image:
            raise ValueError(f"reset LJMP targets absent address 0x{target:04X}")
    starts = [i for i in sorted(image) if i - 1 not in image]
    ends = [i for i in sorted(image) if i + 1 not in image]
    return dict(
        device=device,
        sha256=hashlib.sha256(raw).hexdigest(),
        rom_bytes=ROMS[device],
        programmed_bytes=len(image),
        highest_address=max(image),
        reset_jump=target,
        range_count=len(starts),
        ranges=list(map(list, zip(starts[:16], ends[:16]))),
    )


def _read(cfg, file):
    path = cfg.resolve(file, must_exist=True)
    if (
        path != file
        or path.suffix.lower() != ".hex"
        or ":" in path.name
        or not path.is_file()
        or path.stat().st_size > MAX_HEX
    ):
        raise ValueError("invalid firmware path or size")
    with path.open("rb") as stream:
        return stream.read(MAX_HEX + 1)


def inspect_hex(cfg, hex_path, device="AT89C51"):
    path = cfg.resolve(hex_path, must_exist=True)
    raw = _read(cfg, path)
    return describe(raw, device)


def firmware(cfg, file, name=NAME, device="AT89C51"):
    if not valid_program_name(name):
        raise ValueError("unsafe firmware filename")
    raw = _read(cfg, file)
    expected = SHA256 if name == NAME else name[1:-4]
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError(
            "unverified demo firmware" if name == NAME else "firmware SHA-256 mismatch"
        )
    describe(raw, device)
    return raw


def identify(ir, *, drawing=False, blob=None):
    parts = [p for p in ir.components if p["device"] in ROMS]
    if not parts or (
        drawing
        and not any(valid_program_name(p["properties"].get("PROGRAM")) for p in parts)
    ):
        return None
    props = parts[0]["properties"]
    name = props.get("PROGRAM")
    if (
        len(parts) != 1
        or not valid_program_name(name)
        or props.get("CLOCK") not in CLOCKS
    ):
        raise ValueError(
            "expected one AT89C51/52 with a bound relative HEX and supported clock"
        )
    info = dict(
        reference=parts[0]["reference"],
        clock=props["CLOCK"],
        file=name,
        sha256=SHA256 if name == NAME else name[1:-4],
    )
    if parts[0]["device"] != "AT89C51":
        info["device"] = parts[0]["device"]
    resets = [p for p in ir.components if p["reference"] == "RESET"]
    if resets:
        r = resets[0]["properties"]
        rate = r.get("CLOCK", "").removeprefix("}")
        if (
            len(resets) != 1
            or resets[0]["device"] != "CLOCK"
            or rate not in RESET_HZ
            or r.get("INIT") != "0"
        ):
            raise ValueError("invalid reset source")
        info["reset_half_ms"] = RESET_HZ[rate]
    generators = [
        t for t in ir.terminals if t["kind"] == "generator" and t["label"] == "U1(RST)"
    ]
    if generators:
        if len(generators) != 1 or resets or not blob:
            raise ValueError("ambiguous reset source")
        info.update(single=True, reset_half_ms=pulse_width(blob))
    return info


def pulse_width(blob):
    from .graph_records import _members
    from .pdsprj_reader import _parse_dsn, _parse_label_forward, _props_block, _u32

    d, _ = _members(blob)
    parsed = _parse_dsn(d)
    (t,) = [t for t in parsed.terminals if t["label"]["text"] == "U1(RST)"]
    props = _parse_label_forward(d, t["label"]["end"])
    long, n, start = _props_block(d, props)
    match = re.fullmatch(
        rb"\{INIT=LOW\}\n\{START=([0-9.e+-]+)\}\n\{COUNT=2\}\n\{WIDTH=([0-9.e+-]+)\}\n\{MANUALEDITS=FALSE\}\n\{HIDDENPROPS=TRUE\}\n",
        d[start : start + n],
    )
    end = start + n + 11
    # Native save can exchange the two references at an inline generator.
    refs = {t["ref"], *t["extra"]}
    if (
        not long
        or not match
        or d[t["offset"] - 8 : t["offset"]] != b"$DPULSE0"
        or _u32(d, end) != 12
        or d[end + 4 : end + 12] != bytes.fromhex("a0b6bf04d0050200")
        or len(refs) != 2
        or end + 12 not in refs
        or not refs <= {w["offset"] for w in parsed.wires}
        or float(match[1]) != float(match[2])
        or float(match[2]) * 1000 not in RESET_HZ.values()
    ):
        raise ValueError("invalid single pulse extension or parameters")
    return int(float(match[2]) * 1000)


def verify_program(sdf, info):
    part = sdf.parts.get(info["reference"])
    if (
        not part
        or part.device != info.get("device", "AT89C51")
        or any(
            part.properties.get(k) != v
            for k, v in {
                "PROGRAM": info["file"],
                "CLOCK": info["clock"],
                "ROM": str(ROMS[part.device]),
                "MODDLL": "MCS8051.DLL",
                "X2": "0",
            }.items()
        )
    ):
        raise ValueError("native MCU program or clock mismatch")


def verify_chaser(ir, sdf, info, *, ports=False):
    verify_program(sdf, info)
    groups = [{f"{p.reference}.{p.pin}" for p in n.pins} for n in sdf.nets]
    width = info.get("reset_half_ms")
    if info.get("single"):
        pulldown = sdf.parts.get("R0")
        if (
            not pulldown
            or pulldown.device != "RES"
            or pulldown.value != "10k"
            or {"U1.RST", "R0.2"} not in groups
            or {"U1.GND", "R0.1"} not in groups
        ):
            raise ValueError("incorrect RST pull-down")
        (pulse,) = [
            t
            for t in ir.terminals
            if t["kind"] == "generator" and t["label"] == "U1(RST)"
        ]
        (tap,) = [
            t for t in ir.terminals if t["kind"] == "vprobe" and t["label"] == "RST"
        ]
        if pulse["net_id"] != tap["net_id"]:
            raise ValueError("pulse source is off RST")
    elif width:
        reset = sdf.parts.get("RESET")
        if (
            not reset
            or reset.device != "CLOCK"
            or reset.properties.get("CLOCK") != reset_rate(width)
            or reset.properties.get("INIT") != "0"
            or {"RESET.*", "U1.RST"} not in groups
            or {"U1.GND"} not in groups
        ):
            raise ValueError("native reset wiring or frequency mismatch")
    elif {"U1.GND", "U1.RST"} not in groups:
        raise ValueError("missing reset ground")
    supply = {"U1.VCC", "U1.$EA$"}
    for i in range(1, 33 if ports else 9):
        pin = 1 if ports and 9 <= i <= 16 else 2
        supply.add(f"R{i}.{pin}")
    if (
        len(sdf.parts) != (34 if ports else 18) + bool(width)
        or "CLOCK" not in sdf.parts
        or sdf.parts["CLOCK"].device != "CLOCK"
        or sdf.parts["CLOCK"].properties.get("CLOCK") != info["clock"]
        or {"CLOCK.*", "U1.XTAL1"} not in groups
        or supply not in groups
    ):
        raise ValueError("invalid chaser supply, reset or clock")
    ids = {t["label"]: t["id"] for t in ir.terminals if t["kind"] == "vprobe"}
    from .drawing.chaser import port_pins

    pins = port_pins(info.get("device", "AT89C51")) if ports else PINS
    bound = bind_signals(
        ir, sdf, [Signal(ids.get(col), col, pin, col, "digital") for col, pin in pins]
    )
    if width:
        bind_signals(
            ir, sdf, [Signal(ids.get("RST"), "RST", "U1.RST", "RST", "digital")]
        )
    for i, item in enumerate(bound, 1):
        if ports:
            pin = 2 if 9 <= i <= 16 else 1
            res = sdf.parts[f"R{i}"]
            if (
                set(item["net_pins"]) != {item["pin"], f"R{i}.{pin}"}
                or res.device != "RES"
                or res.value != "10k"
            ):
                raise ValueError("wrong port pull-up")
            continue
        led, res = f"D{i}", f"R{i}"
        if (
            set(item["net_pins"]) != {item["pin"], led + ".K"}
            or {led + ".A", res + ".1"} not in groups
            or sdf.parts[led].device != "LED-RED"
            or sdf.parts[res].device != "RES"
            or sdf.parts[res].value != "330"
        ):
            raise ValueError("wrong LED branch")


def timing(rows, clock):
    """Keep original all-high handoff events. Score low assertions only."""
    scale = 12 / float(clock.removesuffix("MHz"))
    times = []
    off = None
    active = None
    for row in rows:
        t = float(row["x"])
        bits = [v["level"] for v in row["values"]]
        if len(bits) != 8 or set(bits) - {"0", "1"} or bits.count("0") > 1:
            raise ValueError("invalid P2 level or multiple active outputs")
        if "0" not in bits:
            if active is not None:
                off = t
            active = None
            continue
        index = bits.index("0")
        if active == index:
            continue
        if index != len(times) % 8 or (off is not None and t - off > 1e-8):
            raise ValueError("unexpected LED order or excessive all-high interval")
        times.append(t)
        off = None
        active = index
    gaps = [b - a for a, b in zip(times, times[1:])]
    if (
        float(rows[0]["x"]) != 0
        or float(rows[-1]["x"]) != 4.5 * scale
        or len(times) != 21
        or active != 4
        or not 0 < times[0] < 0.001 * scale
        or any(abs(g / scale - 0.21453) > 0.0001 for g in gaps)
    ):
        raise ValueError("incomplete P2 sweep or unexpected step time")
    return dict(
        active_low=True,
        assertions=len(times),
        full_cycles=(len(times) - 1) // 8,
        first_low_s=times[0],
        step_s=median(gaps),
        cycle_s=median(b - a for a, b in zip(times, times[8:])),
        order=[f"D{i}" for i in range(1, 9)],
    )
