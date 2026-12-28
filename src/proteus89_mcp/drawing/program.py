"""Replace program properties and cache in a verified, standalone HEX copy."""

import hashlib
import io
import re
import struct
import zipfile

from .. import mcu
from ..graph_records import _members, _pack, _references
from ..pdsprj_reader import _parse_dsn, _read_circuit_bytes
from .base import _pstr
from .chaser import MCU52_SHA
from .trace_records import topology

COUNTDOWN_SHA = "0a8528ea09e566ab7fbcd664fc050797a82eccd9f6167e6b3f01dadddde15341"


def standalone_copy(blob):
    """Studio may override PROGRAM on open. Detach only calibrated projects."""
    with zipfile.ZipFile(io.BytesIO(blob)) as src:
        studio = [
            n
            for n in src.namelist()
            if n.replace("\\", "/").casefold().split("/")[0]
            in {"firmware.xml", "firmware"}
        ]
        if not studio:
            return blob, []
        if hashlib.sha256(blob).hexdigest() not in (MCU52_SHA, COUNTDOWN_SHA):
            raise ValueError(
                "unverified embedded VSM Studio project may override PROGRAM"
            )
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as dst:
            dst.comment = src.comment
            for entry in src.infolist():
                if entry.filename not in studio:
                    dst.writestr(entry, src.read(entry))
    return out.getvalue(), studio


def replace_program(path, blob, ir, graphs, reference, name):
    if ir.diagnostics or ir.unknown_records or ir.hierarchy or len(ir.sheets) != 2:
        raise ValueError("need a fully decoded single-sheet MCU project")
    if not mcu.valid_program_name(name):
        raise ValueError("unsafe firmware name")
    if any(
        g.analysis != "digital" or any(curve.blocks for curve in g.curves)
        for g in graphs
    ):
        raise ValueError(
            "only graphless or uncached digital projects can change firmware"
        )
    parts = [p for p in ir.components if p["device"] in mcu.ROMS]
    if len(parts) != 1 or parts[0]["reference"] != reference:
        raise ValueError("expected a single matching MCU")
    part = parts[0]
    props = part["properties"]
    if (
        props.get("MODDLL") != "MCS8051.DLL"
        or props.get("CLOCK") not in mcu.CLOCKS
        or props.get("ROM") != str(mcu.ROMS[part["device"]])
    ):
        raise ValueError("unverified MCU model, ROM or clock")
    blob, detached = standalone_copy(blob)
    d, c = _members(blob)
    # The DSN reader maps bytes 1:1 with Latin-1. Preserve the old local-codepage
    # path until both DSN and CDB match, never resolve it as a filesystem path.
    old = part["properties_raw"].encode("latin-1")
    line = b"{PROGRAM=" + name.encode("ascii") + b"}\n"
    new, n = re.subn(rb"(?m)^\{PROGRAM=[^{}\r\n]*\}\n", line, old)
    if n == 0:
        if b"PROGRAM" in old.upper() or not old.endswith(b"\n"):
            raise ValueError("unrecognized program encoding")
        new = old + line
    if n > 1 or new.upper().count(b"PROGRAM=") != 1 or min(len(old), len(new)) <= 50:
        raise ValueError("ambiguous MCU properties")
    if not new.isascii():
        raise ValueError("non-ASCII MCU properties outside PROGRAM")

    def size(raw, extra=0):
        return struct.pack("<I", len(raw) + extra)

    key = b"".join(_pstr(part[k]) for k in ("reference", "value", "device")) + _pstr(
        props.get("PACKAGE", "")
    )
    cache = key + size(old, 5) + old + b"\0"
    block = size(old) + old
    if d.count(block) != 1 or c.count(cache) != 1:
        raise ValueError("DSN/CDB firmware block disagreement")
    start = d.index(block)
    end = start + len(block)
    if not part["record_offset"] < start < end < part["record_end"]:
        raise ValueError("firmware block outside MCU record")

    def shift(pos):
        if start <= pos < end:
            raise ValueError("unexpected reference inside properties")
        return pos + (len(new) - len(old) if pos >= end else 0)

    changed = bytearray(d[:start] + size(new) + new + d[end:])
    refs = _references(d, _parse_dsn(d))
    for ref in refs:
        struct.pack_into("<I", changed, shift(ref.slot), shift(ref.target))
    after = _references(bytes(changed), _parse_dsn(bytes(changed)))
    if [(r.kind, r.slot, r.target) for r in after] != [
        (r.kind, shift(r.slot), shift(r.target)) for r in refs
    ]:
        raise ValueError("unexpected DSN relocation")
    output = _pack(
        blob, bytes(changed), c.replace(cache, key + size(new, 5) + new + b"\0")
    )
    check = _read_circuit_bytes(output, path)
    if (
        check.diagnostics
        or check.unknown_records
        or topology(check) != topology(ir)
        or mcu.identify(check, blob=output)["file"] != name
    ):
        raise ValueError("unverified firmware replacement")
    return output, detached
