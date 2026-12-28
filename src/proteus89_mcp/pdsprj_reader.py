"""Read-only Circuit IR reader for Proteus 8.9 SP2.

This module is deliberately *read only*.  It re-implements the observed 8.9
CDB5 / SCHEMATIC layout and the observed component/wire/terminal records; it
has no packer and no byte-patching function.

Validation scope: the parsed whole-design connectivity is checked against
Proteus' own exported logical SDF for the supported fixtures. Unsupported
symbol layouts and ambiguous mappings remain unresolved.

The parser relies on the project formats described in
``docs/pdsprj-8.9-format.md``.  Provenance of the general record-layout ideas:
Fretzzz/proteus-mcp's format notes (MIT); it was written for 8.13 and was
revalidated and adapted to the 8.9 layout here (for example rotation is a
signed 16-bit value, and 8.9 wire records differ in the trailer).
"""

from __future__ import annotations

import hashlib
import io
import re
import struct
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from .circuit_ir import SCHEMA_VERSION, CircuitIR, build_coverage
from .symbols import SymbolPin, symbol_pins
from .transforms import MM_PER_NATIVE_UNIT as NATIVE_MM
from .transforms import orient_native

SECTION_MAGIC = b"ISIS CIRCUIT FILE\x1a"
_DIL40_MCUS = {"AT89C51", "AT89C52"}
OBJECT_DATA = b"OBJECT DATA\0"
LABEL_FIXED = 24
STYLE_HEADER = 0x19
LABEL_KINDS = [
    "COMPONENT ID", "COMPONENT VALUE", "SUBCKT NAME", "SUBCKT ID", "PROPERTIES",
    "TERMINAL LABEL", "WIRE LABEL", "VPROBE LABEL", "IPROBE LABEL", "GENERATOR LABEL",
    "TAPE LABEL", "SCRIPT", "DESCRIPTION", "ACTIVE REGION",
]
ATTACHMENT_LABELS = {
    "GENERATOR LABEL": "generator", "VPROBE LABEL": "vprobe", "IPROBE LABEL": "iprobe",
    "TAPE LABEL": "tape",
}
COMPONENT_LABELS = {"COMPONENT ID", "COMPONENT VALUE", "SUBCKT NAME", "SUBCKT ID", "PROPERTIES"}


class CircuitReadError(ValueError):
    """The project cannot be interpreted by the read-only reader."""


class UnsupportedCircuitFormat(CircuitReadError):
    """The file is not the specific 8.9 SP2 CDB5 / FILEVER821 layout this reader supports."""


@dataclass
class _Parsed:
    sections: list[dict[str, Any]]
    trailer_offset: int | None
    components: list[dict[str, Any]]
    wires: list[dict[str, Any]]
    terminals: list[dict[str, Any]]
    junctions: list[dict[str, Any]]
    other_labels: list[dict[str, Any]]
    warnings: list[str]
    component_header: int | None


def _i32(b: bytes, o: int) -> int:
    return struct.unpack_from("<i", b, o)[0]


def _u32(b: bytes, o: int) -> int:
    return struct.unpack_from("<I", b, o)[0]


def _u16(b: bytes, o: int) -> int:
    return struct.unpack_from("<H", b, o)[0]


def _in_bounds(b: bytes, o: int, n: int = 1) -> bool:
    return o >= 0 and o + n <= len(b)


def _is_printable(c: int) -> bool:
    return 0x20 <= c < 0x7F


def _is_text_byte(c: int) -> bool:
    return c in (9, 10, 13) or (32 <= c < 0x7F)


def _index_all(b: bytes, needle: bytes, lo: int = 0, hi: int | None = None) -> list[int]:
    if hi is None:
        hi = len(b)
    out: list[int] = []
    pos = lo - 1
    while True:
        pos = b.find(needle, pos + 1)
        if pos < 0 or pos >= hi:
            return out
        out.append(pos)


def _parse_label_at(b: bytes, kind_offset: int) -> dict[str, Any] | None:
    kind_end = b.find(b"\0", kind_offset)
    if kind_end < 0 or kind_offset < 1 or b[kind_offset - 1] != 0:
        return None
    kind = b[kind_offset:kind_end].decode("latin-1")
    fs = kind_offset - 2
    while fs >= 0 and _is_printable(b[fs]) and kind_offset - 2 - fs < 64:
        fs -= 1
    if fs < 0 or b[fs] > 1 or fs - 1 < 0 or b[fs - 1] != 0xFF:
        return None
    font = b[fs + 1:kind_offset - 1].decode("latin-1")
    if not font:
        return None
    marker = fs - 1
    coords_end = marker - LABEL_FIXED
    for length in range(255):
        start = coords_end - 8 - length - 2
        if start < 0:
            break
        if b[start] != 0xFF or b[start + 1] != length:
            continue
        if any(not _is_text_byte(c) for c in b[start + 2:start + 2 + length]):
            continue
        return {
            "offset": start, "end": kind_end + 1 + 4, "kind": kind,
            "text": b[start + 2:start + 2 + length].decode("latin-1"),
            "x": _i32(b, start + 2 + length), "y": _i32(b, start + 6 + length),
            "visible": b[fs] == 1, "font": font,
        }
    return None


def _parse_label_forward(b: bytes, start: int) -> dict[str, Any] | None:
    if not _in_bounds(b, start, 2) or b[start] != 0xFF:
        return None
    length = b[start + 1]
    marker = start + 2 + length + 8 + LABEL_FIXED
    if not _in_bounds(b, marker, 3) or b[marker] != 0xFF or b[marker + 1] > 1:
        return None
    font_end = b.find(b"\0", marker + 2)
    if font_end < 0 or font_end - marker > 66:
        return None
    kind_end = b.find(b"\0", font_end + 1)
    if kind_end < 0 or kind_end - font_end > 40:
        return None
    label = _parse_label_at(b, font_end + 1)
    return label if label and label["offset"] == start else None


def _nearest_pstr(b: bytes, before: int, floor: int) -> str | None:
    for end in range(before, max(floor, before - 24), -1):
        for n in range(1, 64):
            start = end - n - 1
            if start < floor:
                break
            if b[start] == n and all(_is_printable(c) for c in b[start + 1:end]):
                return b[start + 1:end].decode("latin-1")
    return None


def _find_sections(b: bytes) -> tuple[list[dict[str, Any]], int | None, int | None, list[str]]:
    starts = _index_all(b, SECTION_MAGIC)
    warnings: list[str] = []
    sections: list[dict[str, Any]] = []
    trailer: int | None = None
    pointer_slot: int | None = None
    if starts and starts[0] >= 4:
        candidate = _i32(b, starts[0] - 4)
        if starts[0] < candidate <= len(b):
            trailer, pointer_slot = candidate, starts[0] - 4
        else:
            warnings.append("trailer pointer before first circuit section not recognised")
    for idx, offset in enumerate(starts):
        object_data = b.find(OBJECT_DATA, offset)
        following = starts[idx + 1] if idx + 1 < len(starts) else (trailer or len(b))
        object_start = object_data + len(OBJECT_DATA) if 0 <= object_data < following else following
        sections.append({
            "index": idx, "name": None, "offset": offset,
            "object_start": object_start, "object_end": following,
        })
    if trailer is not None:
        for section in sections:
            for hit in _index_all(b, struct.pack("<i", section["offset"]), trailer, len(b)):
                name = _nearest_pstr(b, hit, trailer)
                if name:
                    section["name"] = name
                    break
    return sections, trailer, pointer_slot, warnings


def _read_pstr(b: bytes, offset: int) -> tuple[str, int] | None:
    if not _in_bounds(b, offset):
        return None
    n = b[offset]
    if not _in_bounds(b, offset + 1, n):
        return None
    return b[offset + 1:offset + 1 + n].decode("latin-1"), offset + 1 + n


def _props_block(b: bytes, label: dict[str, Any]) -> tuple[bool, int, int]:
    length = _i32(b, label["end"]) if _in_bounds(b, label["end"], 4) else 0
    start = label["end"] + 4
    fits = 0 < length < (1 << 20) and _in_bounds(b, start, length)
    has_block = fits and (len(label["text"]) == 0 or length != len(label["text"]) or b[start] == 0x7B)
    return has_block, length, start


def _parse_dsn(data: bytes) -> _Parsed:
    b = data
    sections, trailer, _slot, warnings = _find_sections(b)
    components: list[dict[str, Any]] = []
    wires: list[dict[str, Any]] = []
    terminals: list[dict[str, Any]] = []
    junctions: list[dict[str, Any]] = []
    other_labels: list[dict[str, Any]] = []
    component_header: int | None = None
    for section in sections:
        lo, hi = section["object_start"], section["object_end"]
        if hi <= lo:
            continue
        sheet = section["index"]
        header = section["offset"]
        if lo == header + 47 and b[header + 35:lo] == OBJECT_DATA:
            width, height = struct.unpack_from("<ii", b, header + 25)
            if width > 0 and height > 0:
                section["size_mm"] = {"width": round(width * NATIVE_MM, 5),
                                      "height": round(height * NATIVE_MM, 5)}
        wire_offsets: set[int] = set()
        for kind_name in ("WIRE", "BUS WIRE"):
            pattern = b"\x02\x7f" + kind_name.encode("latin-1") + b"\0"
            for at in _index_all(b, pattern, lo, hi):
                o = at + 2 + len(kind_name) + 1
                if not _in_bounds(b, o, 4):
                    continue
                has_label = _u16(b, o)
                o += 2
                label = None
                if has_label == 1:
                    label = _parse_label_forward(b, o)
                    if not label:
                        warnings.append(f"wire label not parsed at {o:#x}")
                        continue
                    o = label["end"]
                elif has_label != 0:
                    continue
                n = _u16(b, o)
                o += 2
                if n < 1 or n > 10000 or not _in_bounds(b, o, 8 * n):
                    continue
                points = [(_i32(b, o + 8 * k), _i32(b, o + 8 * k + 4)) for k in range(n)]
                wire_offset = at + 2 - STYLE_HEADER
                wires.append({
                    "sheet": sheet, "offset": wire_offset, "end": o + 8 * n,
                    "bus": kind_name == "BUS WIRE", "label": label, "points": points,
                })
                wire_offsets.add(wire_offset)
        valid = lambda v: v == 0 or v in wire_offsets  # noqa: E731
        labels: list[dict[str, Any]] = []
        seen: set[int] = set()
        for kind_name in LABEL_KINDS:
            for at in _index_all(b, b"\0" + kind_name.encode("latin-1") + b"\0", lo, hi):
                label = _parse_label_at(b, at + 1)
                if label and label["offset"] not in seen:
                    seen.add(label["offset"])
                    labels.append(label)
        labels.sort(key=lambda x: x["offset"])
        by_end = {label["end"]: label for label in labels}
        used: set[int] = set()
        for w in wires:
            if w["sheet"] == sheet and w["label"]:
                for label in labels:
                    if label["offset"] == w["label"]["offset"]:
                        used.add(label["offset"])
        pending: list[dict[str, Any]] = []
        for pl in labels:
            if pl["kind"] != "PROPERTIES":
                continue
            chain = [pl]
            cur = pl
            while True:
                prev = by_end.get(cur["offset"])
                if not prev or prev["kind"] == "PROPERTIES":
                    break
                if not (prev["kind"] in COMPONENT_LABELS or prev["kind"] in ATTACHMENT_LABELS):
                    break
                chain.insert(0, prev)
                cur = prev
            if chain[0]["kind"] in ATTACHMENT_LABELS:
                gl = chain[0]
                has_block, length, text_start = _props_block(b, pl)
                text_end = text_start + length if has_block else text_start
                ref_slot = text_end + 2
                ref = _i32(b, ref_slot) if _in_bounds(b, ref_slot, 4) else 0
                ref2 = _i32(b, ref_slot + 4) if _in_bounds(b, ref_slot + 4, 4) else 0
                for label in chain:
                    used.add(label["offset"])
                # The probe text can be offset from its electrical contact.
                contact = None
                pos = gl["offset"] - 32
                if (gl["kind"] == "VPROBE LABEL" and pos > lo and b[pos - 1] == 0x30
                        and re.fullmatch(rb"\x09P[0-9A-F]{8}\x07\$VPROBE", b[pos + 14:gl["offset"]])):
                    contact = struct.unpack_from("<ii", b, pos)
                terminals.append({
                    "contact": contact,
                    "sheet": sheet, "offset": gl["offset"], "symbol": "?",
                    "kind": ATTACHMENT_LABELS[gl["kind"]], "label": gl,
                    "x": gl["x"], "y": gl["y"], "rotation": 0.0,
                    "ref": ref if valid(ref) else 0, "extra": [ref2 if valid(ref2) else 0],
                    "api": "attachment",
                })
                continue
            if not _in_bounds(b, pl["end"], 4):
                continue
            has_block, length, text_start = _props_block(b, pl)
            o = text_start
            properties_text = pl["text"]
            if has_block:
                properties_text = b[text_start:text_start + length].decode("latin-1")
                o = text_start + length
            if not _in_bounds(b, o, 3):
                continue
            pin_count = _u16(b, o)
            dev = _read_pstr(b, o + 2)
            if not dev or pin_count > 4096 or not dev[0]:
                # Deliberately leave this label unused: it is an unattached
                # property/annotation block (SPICE options, model text, ...).
                continue
            if any(not _is_text_byte(c) or c < 0x20 for c in dev[0].encode("latin-1")):
                continue
            for label in chain:
                used.add(label["offset"])
            pending.append({
                "chain": chain, "pl": pl, "propertiesText": properties_text,
                "device": dev[0], "r": dev[1], "np": pin_count,
            })

        def refs_at(p: dict[str, Any], header: int) -> list[int] | None:
            start = p["r"] + 8 + header
            if not _in_bounds(b, start, 4 * p["np"]):
                return None
            return [_i32(b, start + 4 * k) for k in range(p["np"])]

        votes: dict[int, int] = defaultdict(int)
        decided: dict[int, int] = {}
        for p in pending:
            fits = [h for h in (17, 13)
                    if (refs := refs_at(p, h)) is not None
                    and all(valid(v) for v in refs)
                    and any(v != 0 for v in refs)]
            if len(fits) == 1:
                decided[id(p)] = fits[0]
                votes[fits[0]] += 1
        file_header = max(votes, key=lambda k: votes[k]) if votes else (component_header or 17)
        if votes:
            component_header = file_header
        for p in pending:
            header = decided.get(id(p), file_header)
            refs = refs_at(p, header) or []
            start = p["r"] + 8 + header
            if not all(valid(v) for v in refs):
                warnings.append(f"component {p['device']} at {p['pl']['offset']:#x}: pin refs do not all point at wires")
            get = lambda key: next((label["text"] for label in p["chain"] if label["kind"] == key), None)  # noqa: E731
            r = p["r"]
            raw_rot_word = _i32(b, r + 8)
            module = None
            if len(p["chain"]) == 4 and p["chain"][2]["kind"] in {"COMPONENT VALUE", "SUBCKT NAME"}:
                module = p["chain"][2]["text"]
            components.append({
                "module": module,
                "sheet": sheet, "offset": p["chain"][0]["offset"], "end": start + 4 * p["np"],
                "ref": get("COMPONENT ID"), "value": get("COMPONENT VALUE"), "device": p["device"],
                "x": _i32(b, r), "y": _i32(b, r + 4),
                "rotation_raw_word": raw_rot_word,
                "rotation_raw_s16": struct.unpack_from("<h", b, r + 8)[0],
                "objectIndex": _i32(b, r + 12),
                "flags": ([_i32(b, r + 16), _i32(b, r + 20), b[r + 24]] if header == 17
                          else [_i32(b, r + 16), 0, b[r + 20]]),
                "propertiesText": p["propertiesText"], "pinRefs": [v if valid(v) else 0 for v in refs],
                "header": header, "np": p["np"],
            })
        for label in labels:
            if label["kind"] != "TERMINAL LABEL":
                continue
            used.add(label["offset"])
            sym_end = label["offset"] - 6
            symbol = ""
            sym_start = -1
            for n in range(1, 64):
                start = sym_end - n - 1
                if start < 0:
                    break
                if b[start] == n and start + 1 < len(b) and b[start + 1] == 0x24:
                    symbol = b[start + 1:sym_end].decode("latin-1")
                    sym_start = start
                    break
            ref_slot = label["end"]
            ref = _i32(b, ref_slot) if _in_bounds(b, ref_slot, 4) else 0
            base = sym_start - 12
            ok = sym_start > 0 and base >= 0
            terminals.append({
                "sheet": sheet, "offset": base - 1 if ok else label["offset"],
                "symbol": symbol or "?", "kind": "terminal", "label": label,
                "x": _i32(b, base) if ok else label["x"],
                "y": _i32(b, base + 4) if ok else label["y"],
                "rotation": _i32(b, base + 8) / 10 if ok else 0.0,
                "ref": ref if valid(ref) else 0, "extra": [], "api": "terminal",
            })
            if not valid(ref):
                warnings.append(f"terminal {label['text']!r} at {label['offset']:#x}: ref does not point at a wire")
        if wire_offsets:
            candidates: set[int] = set()
            for w in wire_offsets:
                candidates.update(_index_all(b, struct.pack("<i", w), lo, hi))
            known: set[int] = set()
            for c in components:
                if c["sheet"] == sheet:
                    start = c["end"] - 4 * c["np"]
                    known.update(start + 4 * k for k in range(c["np"]))
            for t in terminals:
                if t["sheet"] == sheet and t["api"] == "terminal":
                    known.add(t["label"]["end"])
            tried: set[int] = set()
            for pos in sorted(candidates):
                if pos in known:
                    continue
                for k in range(4):
                    start = pos - 9 - 4 * k
                    if start < lo or start in tried:
                        continue
                    if b[start] != 1 or not _in_bounds(b, start, 25):
                        continue
                    refs = [_i32(b, start + 9 + 4 * j) for j in range(4)]
                    if not all(valid(v) for v in refs) or not any(refs):
                        continue
                    tried.add(start)
                    known.update(start + 9 + 4 * j for j in range(4))
                    junctions.append({
                        "sheet": sheet, "offset": start, "x": _i32(b, start + 1),
                        "y": _i32(b, start + 5), "refs": refs,
                    })
                    break
        for label in labels:
            if label["offset"] not in used:
                label["sheet"] = sheet
                if label["kind"] == "SCRIPT" and label["end"] + 4 <= hi:
                    length = _u32(b, label["end"])
                    start = label["end"] + 4
                    if 0 < length <= 20000 and start + length < hi and b[start + length] == 0:
                        label["script"] = b[start:start + length].decode("latin-1")
                other_labels.append(label)
    return _Parsed(sections, trailer, components, wires, terminals, junctions,
                   other_labels, warnings, component_header)


# ---------------------------------------------------------------- CDB pins

def _cdb_pins(cdb: bytes, object_index: int, ref: str, pin_count: int) -> list[tuple[str, str]] | None:
    """Look up the pin-name/number list; it is keyed by object index + reference."""
    try:
        key = struct.pack("<I", object_index) + bytes([len(ref)]) + ref.encode("latin-1")
    except ValueError:
        return None
    start = -1
    while True:
        start = cdb.find(key, start + 1)
        if start < 0:
            return None
        o = start + len(key)
        if o + 4 > len(cdb) or _u32(cdb, o) != pin_count:
            continue
        o += 4
        pins: list[tuple[str, str]] = []
        ok = True
        for _ in range(pin_count):
            a = _read_pstr(cdb, o)
            if not a:
                ok = False
                break
            b = _read_pstr(cdb, a[1])
            if not b:
                ok = False
                break
            pins.append((a[0], b[0]))
            o = b[1]
        if ok:
            return pins


def _pinout_blocks(dsn: bytes) -> dict[str, dict[str, Any]]:
    """Read the small embedded *PINOUT ... text definitions (power pins, dirs)."""
    result: dict[str, dict[str, Any]] = {}
    pattern = re.compile(rb"\*PINOUT ([^\r\n\x00]+)\r?\n")
    for match in pattern.finditer(dsn):
        name = match.group(1).decode("latin-1").strip()
        end = dsn.find(b"\x00", match.end())
        if end < 0:
            continue
        text = dsn[match.start():end].decode("latin-1", errors="replace")
        entry: dict[str, Any] = {
            "offset": match.start(), "name": name, "elements": None, "pins": None,
            "directions": {}, "power_pins": [],
        }
        for line in text.splitlines()[1:]:
            line = line.strip()
            m = re.fullmatch(r"ELEMENTS\s*=\s*(\d+)", line)
            if m:
                entry["elements"] = int(m.group(1))
                continue
            m = re.fullmatch(r"PINS\s*=\s*(\d+)", line)
            if m:
                entry["pins"] = int(m.group(1))
                continue
            m = re.fullmatch(r"(IP|OP|IO|PP)\s*(?:\(([^)]+)\))?\s*=\s*([\d,\s]+)", line)
            if m:
                kind, bracketed, nums = m.groups()
                names = [n.strip() for n in nums.split(",") if n.strip()]
                if kind == "PP":
                    entry["power_pins"].append({"name": (bracketed or "").strip(), "numbers": names})
                else:
                    pin_name = bracketed or ""
                    if not pin_name:
                        # IP CKA = 1,15 -> use first token as name and rest as nums
                        # (this branch is only for completeness; observed blocks use names).
                        continue
                    entry["directions"][pin_name.strip()] = {
                        "IP": "input", "OP": "output", "IO": "bidir"}[kind]
                if kind != "PP" and bracketed is None:
                    pass
        # IP CKA = 1,15 (without brackets): the pin name is the token after IP.
        for line in text.splitlines()[1:]:
            m = re.fullmatch(r"(IP|OP|IO)\s+(\S+)\s*=\s*([\d,\s]+)", line.strip())
            if m:
                entry["directions"][m.group(2).strip()] = {
                    "IP": "input", "OP": "output", "IO": "bidir"}[m.group(1)]
        result[name] = entry
    return result


# -------------------------------------------------------------- union-find

class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[Any, Any] = {}

    def add(self, item: Any) -> None:
        self.parent.setdefault(item, item)

    def find(self, item: Any) -> Any:
        self.add(item)
        root = item
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[item] != item:
            parent = self.parent[item]
            self.parent[item] = root
            item = parent
        return root

    def union(self, a: Any, b: Any) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def _parse_properties(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in text.splitlines():
        m = re.fullmatch(r"\s*\{?\s*([^=}\n{}]+?)\s*=\s*(.*?)\s*\}?\s*", line)
        if m and m.group(1).strip():
            result[m.group(1).strip()] = m.group(2).strip()
    return result


def _effective_ref(comp: dict[str, Any]) -> str:
    return comp["ref"] if comp["ref"] else f"{comp['device']}#{comp['objectIndex']:04X}"


@dataclass
class _ReadState:
    sheets: list[dict[str, Any]] = field(default_factory=list)
    hierarchy: list[dict[str, Any]] = field(default_factory=list)
    components: list[dict[str, Any]] = field(default_factory=list)
    pins: list[dict[str, Any]] = field(default_factory=list)
    wires: list[dict[str, Any]] = field(default_factory=list)
    terminals: list[dict[str, Any]] = field(default_factory=list)
    junctions: list[dict[str, Any]] = field(default_factory=list)
    nets: list[dict[str, Any]] = field(default_factory=list)
    sheet_nets: list[dict[str, Any]] = field(default_factory=list)
    annotations: list[dict[str, Any]] = field(default_factory=list)
    unknown_records: list[dict[str, Any]] = field(default_factory=list)
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    flat_parts: list[dict[str, Any]] = field(default_factory=list)


def _point(x: int, y: int) -> dict[str, float]:
    return {"x": round(x * NATIVE_MM, 5), "y": round(y * NATIVE_MM, 5)}


def _geometry(state: _ReadState, prefix: bytes) -> None:
    wires = {w["offset"]: w["raw_points"] for w in state.wires}
    pins = {p["id"]: p for p in state.pins}
    symbols: dict[tuple[str, int], list[SymbolPin] | None] = {}
    for c in state.components:
        angle, mask = c["rotation_raw_s16"], c["rotation_raw_word"] >> 16
        try:
            orient_native(0, 0, angle, mask)
        except ValueError:
            state.diagnostics.append({"severity": "warning", "component_id": c["id"],
                                      "message": "unverified orientation"})
            continue
        c["mirror"] = {"x": bool(mask & 1), "y": bool(mask & 2)}
        c["orientation_status"] = "calibrated_orthogonal_89"
        key = c["device"], c["cdb_pin_count"]
        if key not in symbols:
            symbols[key] = symbol_pins(prefix, *key)
        layout = symbols[key]
        if layout and c["device"] in _DIL40_MCUS and c["properties"].get("PACKAGE") == "DIL40":
            actual = [(pins[pid]["name"], pins[pid]["number"], pins[pid]["hidden"]) for pid in c["pin_ids"]]
            if actual == [(p.name, p.number, p.direction == "power") for p in layout]:
                layout = [spec for spec in layout if spec.direction != "power"]
            else:
                layout = None
        rows = [pins[pid] for pid in c["pin_ids"] if not pins[pid]["hidden"]]
        if not layout or [p.name for p in layout] != [p["name"] for p in rows]:
            state.diagnostics.append({"severity": "warning", "component_id": c["id"],
                                      "message": "missing, ambiguous or incompatible symbol pin layout"})
            continue
        positions = []
        for pin, spec in zip(rows, layout):
            dx, dy = orient_native(*spec.position, angle, mask)
            x, y = c["raw_position"]["x"] + dx, c["raw_position"]["y"] + dy
            points = wires.get(pin["wire_ref"])
            if pin["wire_ref"] and (not points or [x, y] not in (points[0], points[-1])):
                state.diagnostics.append({"severity": "warning", "pin_id": pin["id"],
                                          "message": "symbol and wire endpoint disagree"})
                break
            positions.append((x, y))
        else:
            # Reject the whole layout on any mismatch, including its unwired pins.
            for pin, spec, position in zip(rows, layout, positions):
                pin["local_position"] = _point(*spec.position)
                pin["sheet_position"] = _point(*position)
                pin["position_status"] = "symbol_wire_checked" if pin["wire_ref"] else "symbol_only"
                if not pin["direction"] and spec.direction:
                    pin["direction"] = spec.direction
                    pin["direction_status"] = "embedded_symbol"


def _wire_name(wire: dict[str, Any]) -> str | None:
    """The ASCII identifier subset observed on ordinary wires. Exclude IC=... and buses."""
    label = wire["label"] or ""
    if wire["kind"] == "wire" and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", label):
        return label.upper()
    return None


def _raw_nets_and_pins(parsed: _Parsed, cdb: bytes, pinouts: dict[str, dict[str, Any]]) -> _ReadState:
    """Build raw components/pins and per-sheet physical nets."""
    state = _ReadState()
    # public copy of sheets (raw source sections, no byte-dump object handles)
    for sec in parsed.sections:
        state.sheets.append({
            "index": sec["index"], "name": sec["name"], "offset": sec["offset"],
            "object_start": sec["object_start"], "object_end": sec["object_end"],
            "is_root": sec["index"] == 0 or bool(re.fullmatch(r"CCT\d{3}", sec["name"] or "")),
            "size_mm": sec.get("size_mm"),
        })

    # components + pins ---------------------------------------------------
    pins_by_component: dict[str, list[dict[str, Any]]] = defaultdict(list)
    comp_by_id: dict[str, dict[str, Any]] = {}
    pin_by_id: dict[str, dict[str, Any]] = {}
    for c in parsed.components:
        sheet = c["sheet"]
        cid = f"s{sheet}:o{c['objectIndex']}"
        if cid in comp_by_id:
            state.unknown_records.append({
                "kind": "duplicate_component_id", "offset": c["offset"], "component_id": cid,
                "status": "unrecognized", "reason": "object index is not unique on this sheet; no stable id assigned",
            })
            cid = f"s{sheet}:o{c['objectIndex']}:at{c['offset']}"
        ref = c["ref"] if c["ref"] else None
        device = c["device"]
        pinout = pinouts.get(device)
        pins = _cdb_pins(cdb, c["objectIndex"], c["ref"], c["np"])
        if pins is None:
            state.unknown_records.append({
                "kind": "component_without_cdb_pin_list", "offset": c["offset"],
                "component_id": cid, "status": "unrecognized",
                "reason": "CDB pin list keyed by object index/ref/pin count was not found",
            })
            pins = []
        raw_pin_count = len(pins)
        pin_rows: list[dict[str, Any]] = []
        for i, (name, number) in enumerate(pins):
            pid = f"s{sheet}:o{c['objectIndex']}:i{i}"
            direction = (pinout or {}).get("directions", {}).get(name)
            # On the measured DIL40 the implicit rails also occupy CDB pin
            # slots. PP entries have no connection points on the drawing.
            implicit = (device in _DIL40_MCUS and c["np"] == 40
                        and "{PACKAGE=DIL40}" in c["propertiesText"].splitlines()
                        and (name, number) in {("VCC", "40"), ("GND", "20")})
            if implicit:
                direction = "power"
            row = {
                "id": pid, "component_id": cid, "name": name, "number": number,
                "direction": direction, "direction_status": "from_pinout_text" if direction else "unresolved",
                "local_position": None, "sheet_position": None,
                "position_status": "unresolved",
                "wire_ref": c["pinRefs"][i] if i < len(c["pinRefs"]) else 0,
                "hidden": implicit, "pinout_source": bool(direction) and not implicit,
            }
            if implicit:
                row["direction_status"] = "embedded_symbol"
                if row["wire_ref"]:
                    state.diagnostics.append({"severity": "warning", "pin_id": pid,
                                              "message": "unexpected explicit wire at implicit supply"})

            pin_rows.append(row)
            pin_by_id[pid] = row
        # hidden implicit power pins from embedded *PINOUT text -----------------
        explicit_names = {n.upper() for n, _ in pins}
        for j, pp in enumerate((pinout or {}).get("power_pins", [])):
            name = pp["name"].strip()
            if not name or name.upper() in explicit_names:
                continue
            pid = f"s{sheet}:o{c['objectIndex']}:h{j}"
            numbers = pp.get("numbers") or [""]
            row = {
                "id": pid, "component_id": cid, "name": name, "number": numbers[0] if numbers else "",
                "direction": "power", "direction_status": "from_pinout_text",
                "local_position": None, "sheet_position": None,
                "position_status": "unresolved", "wire_ref": 0, "hidden": True,
                "pinout_source": True,
            }
            pin_rows.append(row)
            pin_by_id[pid] = row
        for row in pin_rows:
            pins_by_component[cid].append(row)
        comp_entry = {
            "id": cid, "sheet_index": sheet,
            "reference": ref, "effective_reference": _effective_ref(c),
            "device": device, "value": c["value"], "package": None,
            "position_mm": {"x": round(c["x"] * NATIVE_MM, 6), "y": round(c["y"] * NATIVE_MM, 6)},
            "raw_position": {"x": c["x"], "y": c["y"], "unit": "10nm"},
            "rotation_deg": round(c["rotation_raw_s16"] / 10.0, 3),
            "rotation_raw_word": c["rotation_raw_word"], "rotation_raw_s16": c["rotation_raw_s16"],
            "module_label": c["module"],
            "mirror": None, "orientation_status": "unresolved",
            "properties": _parse_properties(c["propertiesText"]),
            "properties_raw": c["propertiesText"],
            "object_index": c["objectIndex"], "pin_count": len(pin_rows),
            "cdb_pin_count": raw_pin_count, "pin_ids": [p["id"] for p in pin_rows],
            "pin_refs": list(c["pinRefs"]),
            "device_definition_source": {
                "status": "embedded_pinout_text" if pinout else "unresolved",
                "pinout_offset": pinout.get("offset") if pinout else None,
                "elements": pinout.get("elements") if pinout else None,
                "pins": pinout.get("pins") if pinout else None,
            },
            "record_offset": c["offset"], "record_end": c["end"],
            "source_flags": list(c["flags"]),
        }
        if comp_entry["reference"] is None:
            comp_entry["reference_status"] = "unnamed_in_dsn; effective_reference_is_generated"
        state.components.append(comp_entry)
        comp_by_id[cid] = comp_entry
        state.pins.extend(pin_rows)

    # raw wires / terminals / junctions with ids -------------------------
    wire_by_offset: dict[int, dict[str, Any]] = {}
    for w in parsed.wires:
        wid = f"w{w['sheet']}:{w['offset']}"
        wire_obj = {
            "id": wid, "sheet_index": w["sheet"], "offset": w["offset"], "kind": "bus" if w["bus"] else "wire",
            "points_mm": [{"x": round(x * NATIVE_MM, 6), "y": round(y * NATIVE_MM, 6)} for x, y in w["points"]],
            "raw_points": [[x, y] for x, y in w["points"]],
            "label": w["label"]["text"] if w["label"] else None,
            "net_id": None,
        }
        state.wires.append(wire_obj)
        wire_by_offset[w["offset"]] = wire_obj
    term_by_id: dict[str, dict[str, Any]] = {}
    for i, t in enumerate(parsed.terminals):
        tid = f"t{t['sheet']}:{i}"
        row = {
            "id": tid, "sheet_index": t["sheet"], "api": t["api"], "kind": t["kind"],
            "symbol": t["symbol"], "label": t["label"]["text"],
            "position_mm": {"x": round(t["x"] * NATIVE_MM, 6), "y": round(t["y"] * NATIVE_MM, 6)},
            "rotation_deg": re_float(t["rotation"]),
            "wire_refs": [t.get("ref", 0), *(t.get("extra") or [])],
            "net_id": None,
        }
        if t["kind"] == "vprobe":
            row["contact_position_mm"] = _point(*t["contact"]) if t.get("contact") else None
        term_by_id[tid] = row
        state.terminals.append(row)
    for i, j in enumerate(parsed.junctions):
        state.junctions.append({
            "id": f"j{j['sheet']}:{i}", "sheet_index": j["sheet"], "offset": j["offset"],
            "position_mm": {"x": round(j["x"] * NATIVE_MM, 6), "y": round(j["y"] * NATIVE_MM, 6)},
            "raw_position": {"x": j["x"], "y": j["y"]}, "wire_refs": list(j["refs"]), "net_id": None,
        })

    # annotations from the DSN (scripts, descriptions, unattached properties)
    ann_i = 0
    for lab in parsed.other_labels:
        state.annotations.append({
            "id": f"a{ann_i}", "sheet_index": lab.get("sheet", 0),
            "kind": lab["kind"], "text": lab["text"][:20000], "offset": lab["offset"],
            **({"script": lab.get("script")} if lab["kind"] == "SCRIPT" else {}),
            "position_mm": {"x": round(lab["x"] * NATIVE_MM, 6), "y": round(lab["y"] * NATIVE_MM, 6)},
        })
        ann_i += 1
    state.diagnostics.extend({"severity": "warning", "message": msg} for msg in parsed.warnings)

    # per-sheet union-find: wires, pins, terminals, junctions and attachments
    for sheet in range(len(parsed.sections)):
        uf = _UnionFind()
        wire_objs = [w for w in state.wires if w["sheet_index"] == sheet]
        wires_here = {w["offset"] for w in wire_objs}
        for off in wires_here:
            uf.add(("wire", off))
        for w in wire_objs:
            if name := _wire_name(w):
                uf.union(("wire", w["offset"]), ("label", name))
        for j in parsed.junctions:
            if j["sheet"] != sheet:
                continue
            refs = [r for r in j["refs"] if r in wires_here]
            for r in refs[1:]:
                uf.union(("wire", refs[0]), ("wire", r))
        # probes/generators can split a wire into two records; their slots bridge | the two halves
        for t in parsed.terminals:
            if t["sheet"] != sheet or t["api"] == "terminal":
                continue
            slots = [x for x in [t.get("ref", 0), *(t.get("extra") or [])] if x in wires_here]
            for x in slots[1:]:
                uf.union(("wire", slots[0]), ("wire", x))
        # terminal markers and their wire associations
        for tid, t in term_by_id.items():
            if t["sheet_index"] != sheet:
                continue
            refs = [r for r in t["wire_refs"] if r in wires_here]
            for r in refs:
                uf.union(("term", tid), ("wire", r))
            if not refs:
                uf.add(("term", tid))
        # hidden power pinout pins join the same-name implicit supply group
        for row in state.pins:
            if row["component_id"] not in comp_by_id:
                continue
            if comp_by_id[row["component_id"]]["sheet_index"] != sheet:
                continue
            if row["hidden"]:
                uf.union(("pin", row["id"]), ("implicit", row["name"].upper()))
                if comp_by_id[row["component_id"]]["device"] in _DIL40_MCUS:
                    symbol = "$TERGROUND" if row["name"] == "GND" else "$TERPOWER"
                    uf.union(("pin", row["id"]), ("power", symbol, row["name"]))
        # pin nodes + their wire refs
        for row in state.pins:
            row_comp = comp_by_id.get(row["component_id"])
            if row_comp is None or row_comp["sheet_index"] != sheet:
                continue
            uf.add(("pin", row["id"]))
            wr = row["wire_ref"]
            if wr and wr in wires_here:
                uf.union(("pin", row["id"]), ("wire", wr))
        # power/ground terminal names have sheet-global identity
        for tid, t in term_by_id.items():
            if t["sheet_index"] != sheet or t["api"] != "terminal":
                continue
            sym = t["symbol"]
            if sym in {"$TERPOWER", "$TERGROUND"}:
                name = t["label"] or ("GND" if sym == "$TERGROUND" else "VCC")
                # Anchor the terminal itself, even before wiring. A separate
                # unattached anchor would materialize a phantom empty net.
                uf.union(("term", tid), ("power", sym, name))
        # component property pin bindings (e.g. V+=*VCC); look up terminal by label
        terminal_by_label = {}
        for tid, t in term_by_id.items():
            if t["sheet_index"] == sheet and t["api"] == "terminal":
                terminal_by_label[t["label"].lstrip("*").upper()] = t["id"]
        for cid, comp_entry in comp_by_id.items():
            if comp_entry["sheet_index"] != sheet:
                continue
            for line in comp_entry["properties_raw"].splitlines():
                m = re.fullmatch(r"\s*\{?\s*([^=\n{}]+?)\s*=\s*(\*[^*\s{}]+)\s*\}?\s*", line)
                if not m:
                    continue
                pin_name, target = m.group(1).strip(), m.group(2).strip()
                pin_id = next((p["id"] for p in pins_by_component[cid] if p["name"] == pin_name), None)
                ttid = terminal_by_label.get(target.lstrip("*").upper())
                if pin_id and ttid:
                    uf.union(("pin", pin_id), ("term", ttid))
        # materialize groups
        root_to_key: dict[Any, Any] = {}
        for k in list(uf.parent):
            root_to_key.setdefault(uf.find(k), k)
        # assign deterministic raw-net ids by minimum representative
        groups: dict[Any, list[Any]] = defaultdict(list)
        for k in list(uf.parent):
            groups[uf.find(k)].append(k)
        def sort_key(root: Any) -> tuple[int, int, str]:
            wire_nums = [k[1] for k in groups[root] if isinstance(k, tuple) and k and k[0] == "wire"]
            if wire_nums:
                return (0, min(wire_nums), "")
            return (1, 0, min(repr(k) for k in groups[root]))
        ordered = sorted(groups, key=sort_key)
        root_net: dict[Any, str] = {}
        for idx, root in enumerate(ordered):
            nid = f"net:s{sheet}:{idx:03d}"
            root_net[root] = nid
            members = groups[root]
            endpoint_ids = sorted(k[1] for k in members if isinstance(k, tuple) and k[0] == "pin")
            terminal_ids = sorted(k[1] for k in members if isinstance(k, tuple) and k[0] == "term")
            wire_objs_in = sorted(wire_objs, key=lambda w: w["offset"])
            w_offs = sorted(w["offset"] for w in wire_objs_in if uf.find(("wire", w["offset"])) == root)
            net = {
                "id": nid, "sheet_index": sheet, "scope": "sheet_raw",
                "name": None, "name_source": "none",
                "endpoint_ids": endpoint_ids,
                "wire_offsets": w_offs, "terminal_ids": terminal_ids,
                "power": False, "ground": False, "hierarchy_port": False,
            }
            # names/flags from terminal symbols or implicit supply pins
            labels = {k[1] for k in members if k[0] == "label"}
            if len(labels) == 1:
                net.update(name=next(iter(labels)), name_source="wire_label")
            for tid in terminal_ids:
                t = term_by_id[tid]
                if t["api"] != "terminal":
                    continue
                if t["symbol"] == "$TERPOWER":
                    net["name"] = t["label"] or "VCC"
                    net["name_source"] = "power_terminal"
                    net["power"] = True
                elif t["symbol"] == "$TERGROUND":
                    net["name"] = t["label"] or "GND"
                    net["name_source"] = "ground_terminal"
                    net["ground"] = True
                elif t["symbol"].startswith("$TER") and net["name"] is None:
                    net["name"] = t["label"] or None
                    net["name_source"] = "hierarchy_terminal"
                    net["hierarchy_port"] = True
            implicit_names = sorted({k[1] for k in members if isinstance(k, tuple) and k[0] == "implicit"})
            if implicit_names and not net["name"]:
                net["name"] = implicit_names[0]
                net["name_source"] = "implicit_power_pin"
                net["power"] = implicit_names[0] not in {"GND", "VSS", "V-"}
                net["ground"] = implicit_names[0] in {"GND", "VSS", "V-"}
            state.sheet_nets.append(net)
            for tid in terminal_ids:
                term_by_id[tid]["net_id"] = nid
            for w in wire_objs_in:
                if uf.find(("wire", w["offset"])) == root:
                    w["net_id"] = nid
        # map pin -> raw net
        for row in state.pins:
            row_comp = comp_by_id.get(row["component_id"])
            if row_comp is not None and row_comp["sheet_index"] == sheet:
                row["sheet_net_id"] = root_net[uf.find(("pin", row["id"]))]
        for j in state.junctions:
            if j["sheet_index"] == sheet:
                refs = [r for r in j["wire_refs"] if r in wires_here]
                j["net_id"] = (wire_by_offset[refs[0]]["net_id"] if refs else None)
    return state


def re_float(value: float) -> float:
    """Small helper: round negative zero consistently for JSON."""
    return round(float(value), 3) + 0.0


def _map_on_value(scripts: list[str | None], selector: str, key: str) -> tuple[str | None, str]:
    """Resolve complete literal rows. Never evaluate expressions or guess casing."""
    unresolved = (None, "unresolved")
    if not re.fullmatch(r"[A-Za-z0-9_]+", selector) or any(s is None for s in scripts):
        return unresolved
    table: dict[str, dict[str, str]] = {}
    seen = False
    for script in scripts:
        active = False
        for raw in (script or "").splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith("*"):
                active = line == "*MAP ON VALUE"
                if line.upper().startswith("*MAP") and (not active or seen):
                    return unresolved
                seen |= active
            elif active:
                m = re.fullmatch(r"(\w+)\s*:\s*(.+)", line, re.ASCII)
                if not m or m[1].upper() in {k.upper() for k in table}:
                    return unresolved
                row = {}
                for assignment in m[2].split(","):
                    item = re.fullmatch(r"([A-Za-z_]\w*)\s*=\s*(\d+(?:\.\d+)?[A-Za-z]*)",
                                        assignment.strip(), re.ASCII)
                    if not item or item[1].upper() in {k.upper() for k in row}:
                        return unresolved
                    row[item[1]] = item[2]
                table[m[1]] = row
    if selector in table and selector != "DEFAULT" and key in table[selector]:
        return table[selector][key], "map_on_value_exact"
    if key in table.get("DEFAULT", {}) and selector.upper() not in {k.upper() for k in table}:
        return table["DEFAULT"][key], "map_on_value_default"
    return unresolved


def _flat_part(state: _ReadState, c: dict[str, Any], parent: dict[str, Any] | None = None) -> None:
    ref = c["effective_reference"]
    if parent:
        ref = parent["effective_reference"] + "_" + ref
    value = c["value"]
    source = "literal"
    if value is None or "<" in value or ">" in value:
        match = re.fullmatch(r"<([A-Za-z_]\w*)>", value or "")
        value, source = None, "unresolved"
        if parent and match and match[1] not in parent["properties"]:
            scripts = [a["script"] for a in state.annotations
                       if a["sheet_index"] == c["sheet_index"] and a["kind"] == "SCRIPT"]
            value, source = _map_on_value(scripts, parent["value"] or "", match[1])
        if value is None:
            state.diagnostics.append({"severity": "warning", "reference": ref,
                                      "message": "unresolved effective part value"})
    state.flat_parts.append({"reference": ref, "component_id": c["id"], "device": c["device"],
                             "instance_component_id": parent["id"] if parent else None,
                             "raw_value": c["value"], "effective_value": value, "value_source": source})


def _flat_nets(state: _ReadState) -> None:
    """Build effective (flattened) nets; mirrors native SDF endpoint partitions."""
    # index lookups
    comp_by_id = {c["id"]: c for c in state.components}
    pins_by_comp: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in state.pins:
        pins_by_comp[p["component_id"]].append(p)
    pins_by_sheet: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for p in state.pins:
        pins_by_sheet[comp_by_id[p["component_id"]]["sheet_index"]].append(p)
    term_by_id = {t["id"]: t for t in state.terminals}
    pin_net = {p["id"]: p.get("sheet_net_id") for p in state.pins}
    # term -> raw net id (sheet-level net_id)
    term_net = {tid: t.get("net_id") for tid, t in term_by_id.items()}

    def pin_net_id(pid: str) -> str:
        return pin_net[pid]

    roots = {s["index"] for s in state.sheets if s["is_root"]}
    top_components = [c for c in state.components if c["sheet_index"] in roots]
    # Require the stored module label as well as a compatible port interface.
    mappings: list[tuple[dict[str, Any], int, list[tuple[str, str]]]] = []
    unresolved = []
    for comp in top_components:
        pnames = {p["name"] for p in pins_by_comp[comp["id"]]}
        cands: list[tuple[int, int]] = []
        for sec in state.sheets:
            sh = sec["index"]
            if sh in roots or sec["name"] == "__DEFAULT__" or not comp["module_label"]:
                continue
            if sec["name"] != comp["module_label"]:
                continue
            tlabels = sorted({t["label"].lstrip("*") for t in state.terminals
                              if t["sheet_index"] == sh and t["api"] == "terminal" and t["label"]})
            if tlabels and set(tlabels) <= pnames:
                cands.append((len(tlabels), sh))
        if not cands:
            continue
        best = max(n for n, _ in cands)
        best_sheets = [sh for n, sh in cands if n == best]
        if len(best_sheets) != 1:
            unresolved.append({"component_id": comp["id"], "candidate_sheets": best_sheets,
                               "reason": "ambiguous hierarchy binding"})
            continue
        sh = best_sheets[0]
        child_labels = [x for x in sorted({t["label"] for t in state.terminals
                                            if t["sheet_index"] == sh and t["api"] == "terminal"})
                        if x]
        bindings = [(name, name) for name in (p["name"] for p in pins_by_comp[comp["id"]])
                    if name in {x.lstrip("*") for x in child_labels}]
        mappings.append((comp, sh, bindings))
    for comp, sh, bindings in mappings:
        state.hierarchy.append({
            "instance_component_id": comp["id"], "instance_reference": comp["effective_reference"],
            "child_sheet": sh, "child_sheet_name": state.sheets[sh]["name"],
            "binding_method": "module_label_and_terminal_subset",
            "bindings": [{"pin": a, "child_terminal": b} for a, b in bindings],
            "warning": "name-based binding, no numeric parent pointer verified",
        })
    for item in unresolved:
        state.diagnostics.append({"severity": "warning", "message": "hierarchy binding ambiguous", **item})

    bound = {comp["id"]: sh for comp, sh, _ in mappings}
    for c in top_components:
        if c["id"] not in bound:
            _flat_part(state, c)
        else:
            for child in state.components:
                if child["sheet_index"] == bound[c["id"]]:
                    _flat_part(state, child, c)
    for sec in state.sheets:
        if sec["index"] not in roots and sec["name"] != "__DEFAULT__" and sec["index"] not in bound.values():
            state.diagnostics.append({"severity": "warning", "sheet_index": sec["index"],
                                      "message": "unbound sheet excluded from flat design"})

    # union-find over effective net *instances*
    uf = _UnionFind()
    # Only top-level sheets share these names. Child labels stay per instance.
    # A PT can own a wire that also has a global LBL. Keep both connections.
    aliases: dict[str, set[tuple[str, str]]] = defaultdict(set)
    # Native GT records on the LCD board join matching ordinary terminals.
    # Scope these to their root sheet; child ports are bridged per instance below.
    for term in state.terminals:
        if (term["sheet_index"] in roots and term["api"] == "terminal"
                and term["symbol"] == "$TERDEFAULT" and term["net_id"]
                and re.fullmatch(r"[A-Za-z0-9_$/]+", term["label"])):
            uf.union(("top", term["net_id"]), ("default", term["sheet_index"], term["label"]))
            aliases[term["net_id"]].add(("default_terminal", term["label"]))
    for wire in state.wires:
        if wire["sheet_index"] in roots and (name := _wire_name(wire)):
            aliases[wire["net_id"]].add(("wire_label", name))
    # A bare hidden DIL40 GND has a PR row even without a drawn terminal.
    # Other power pins and user labels have no such calibration here.
    mcu_ground = {p["id"] for p in state.pins if p["hidden"] and p["name"] == "GND"
                  and p["number"] == "20" and comp_by_id[p["component_id"]]["device"] in _DIL40_MCUS}
    for net in state.sheet_nets:
        if net["sheet_index"] not in roots:
            continue
        node = ("top", net["id"])
        uf.add(node)
        if net["name_source"] in {"ground_terminal", "power_terminal"}:
            aliases[net["id"]].add((net["name_source"], net["name"]))
        elif (net["name_source"] == "implicit_power_pin" and net["name"] == "GND"
              and mcu_ground.intersection(net["endpoint_ids"])):
            aliases[net["id"]].add(("implicit_power_pin", "GND"))
        for key in sorted(aliases[net["id"]]):
            if key[0] != "default_terminal":
                uf.union(node, key)
    for comp, sh, _ in mappings:
        pref = comp["effective_reference"]
        for net in state.sheet_nets:
            if net["sheet_index"] == sh:
                uf.add(("inst", pref, net["id"]))
    # port bridges
    for comp, sh, _ in mappings:
        pref = comp["effective_reference"]
        for p in pins_by_comp[comp["id"]]:
            tid = next((t for t in state.terminals if t["sheet_index"] == sh and t["api"] == "terminal"
                        and t["label"].lstrip("*") == p["name"]), None)
            if tid is None:
                continue
            tn = term_net[tid["id"]]
            pn = pin_net[p["id"]]
            if pn and tn:
                uf.union(("top", pn), ("inst", pref, tn))
    # endpoint lists per effective node
    hier_pin_ids = {p["id"] for comp, _, _ in mappings for p in pins_by_comp[comp["id"]]}
    ep: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    for p in state.pins:
        comp = comp_by_id[p["component_id"]]
        if comp["sheet_index"] in roots and p["id"] not in hier_pin_ids:
            net_id = pin_net[p["id"]]
            if net_id:
                ref = comp["effective_reference"]
                ep[uf.find(("top", net_id))].append({
                    "reference": ref, "pin": p["name"],
                    "pin_id": f"{ref}.{p['name']}", "source_pin_id": p["id"],
                    "component_id": comp["id"],
                })
    for comp, sh, _ in mappings:
        pref = comp["effective_reference"]
        for p in pins_by_sheet[sh]:
            c2 = comp_by_id[p["component_id"]]
            net_id = pin_net[p["id"]]
            if net_id:
                ref_name = f"{pref}_{c2['effective_reference']}"
                ep[uf.find(("inst", pref, net_id))].append({
                    "reference": ref_name, "pin": p["name"],
                    "pin_id": f"{ref_name}.{p['name']}", "source_pin_id": p["id"],
                    "component_id": c2["id"],
                    "instance_path": [pref],
                })
    root_names: dict[Any, set[tuple[str, str]]] = defaultdict(set)
    for nid, keys in aliases.items():
        root_names[uf.find(("top", nid))].update(keys)
    flat = [(root, sorted(endpoints, key=lambda e: (e["reference"], e["pin"])))
            for root, endpoints in ep.items()]
    flat.sort(key=lambda pair: tuple((x["reference"], x["pin"]) for x in pair[1]))
    for i, (root, endpoints) in enumerate(flat):
        fid = f"flatnet:{i:03d}"
        keys = root_names[root]
        rails = {key for key in keys if key[0] in {"ground_terminal", "power_terminal"}}
        preferred = rails or keys
        source, label = next(iter(preferred)) if len(preferred) == 1 else ("none", None)
        if len(preferred) > 1:
            state.diagnostics.append({"severity": "warning", "message": "ambiguous top-level net names",
                                      "net_id": fid, "names": sorted(name for _, name in preferred)})
        names = {e["pin"].upper() for e in endpoints}
        if rails:
            is_ground = source == "ground_terminal"
            is_power = source == "power_terminal"
        else:
            is_ground = bool(names & {"GND", "VSS", "V-"})
            is_power = bool(names & {"VCC", "VDD", "V+"}) and not is_ground
        state.nets.append({
            "id": fid, "scope": "whole_design_flattened", "name": label, "name_source": source,
            "endpoints": endpoints, "supply": is_power, "ground": is_ground,
            "hierarchy_instances_expanded": sorted({e["reference"].split("_", 1)[0]
                                                    for e in endpoints if "_" in e["reference"]} - {None}),
        })


def _shape_state(state: _ReadState) -> None:
    """Validate/normalize some public shapes after building nets."""
    for net in state.nets:
        net["endpoint_count"] = len(net["endpoints"])


def read_circuit_ir(path: str | Path) -> CircuitIR:
    """Read a saved 8.9 SP2 ``.pdsprj`` into Circuit IR v1 (read-only)."""
    file_path = Path(path).resolve()
    if file_path.suffix.lower() != ".pdsprj":
        raise CircuitReadError("Expected a .pdsprj file")
    if not file_path.is_file():
        raise CircuitReadError(f"Project does not exist: {file_path}")
    return _read_circuit_bytes(file_path.read_bytes(), file_path)


def _read_circuit_bytes(blob: bytes, file_path: Path) -> CircuitIR:
    """Parse an immutable project snapshot. file_path supplies provenance only."""
    project_hash = hashlib.sha256(blob).hexdigest()
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            names = archive.namelist()
            if len(set(names)) != len(names):
                raise CircuitReadError("Project archive contains duplicate member names")
            missing = {"PROJECT.XML", "ROOT.DSN", "ROOT.CDB"} - set(names)
            if missing:
                raise CircuitReadError(f"Not a Proteus project; missing members: {sorted(missing)}")
            if archive.testzip() is not None:
                raise CircuitReadError("Project archive has a CRC mismatch")
            xml = archive.read("PROJECT.XML")
            dsn = archive.read("ROOT.DSN")
            cdb = archive.read("ROOT.CDB")
    except zipfile.BadZipFile as exc:
        raise CircuitReadError(f"Not a ZIP-based .pdsprj: {exc}") from exc
    root = ET.fromstring(xml)
    timestamp = next((child for child in root if child.tag.upper() == "TIMESTAMP"), None)
    attrs = {k.upper(): v for k, v in (timestamp.attrib.items() if timestamp is not None else [])}
    filever = attrs.get("FILEVER")
    release = attrs.get("RELEASE")
    cdb_version = _u32(cdb, 0) if len(cdb) >= 4 else None
    if not dsn.startswith(b"ISIS SCHEMATIC FILE\x1a"):
        raise CircuitReadError("ROOT.DSN does not start with ISIS SCHEMATIC FILE magic")
    if filever != "821" or release != "809" or cdb_version != 5:
        raise UnsupportedCircuitFormat(
            f"Read-only reader requires FILEVER 821 / RELEASE 809 / CDB 5 "
            f"(got FILEVER {filever!r}, RELEASE {release!r}, CDB {cdb_version!r})"
        )
    parsed = _parse_dsn(dsn)
    if not parsed.sections:
        raise CircuitReadError("ROOT.DSN has no circuit sections")
    pinouts = _pinout_blocks(dsn)
    state = _raw_nets_and_pins(parsed, cdb, pinouts)
    _geometry(state, dsn[:parsed.sections[0]["offset"]])
    if any(x["kind"]=="SUBCKT ID" for x in parsed.other_labels):
        from .subcircuits import expand_blocks
        try:
            expand_blocks(state,parsed,dsn,cdb,_UnionFind())
        except (ValueError, KeyError, IndexError, struct.error) as exc:
            state.diagnostics.append(dict(severity="warning",message=f"unsupported subcircuit: {exc}"))
            _flat_nets(state)
    else:
        _flat_nets(state)
    _shape_state(state)
    known_counts = {
        "components": len(state.components),
        "pins": len(state.pins),
        "wires": len(state.wires),
        "terminals": sum(1 for t in state.terminals if t["api"] == "terminal"),
        "attachments": sum(1 for t in state.terminals if t["api"] == "attachment"),
        "junctions": len(state.junctions),
        "annotations": len(state.annotations),
        "nets": len(state.nets),
    }
    # Count semantic schematic objects in the coverage denominator.  Labels
    # that were classified as annotations are recognised (not unknown).
    recognized = sum(known_counts[k] for k in ("components", "pins", "wires", "terminals", "attachments", "junctions", "annotations"))
    unknown = len(state.unknown_records)
    coverage = build_coverage(recognized, unknown, {**known_counts, "recognized_objects": recognized,
                                                     "unknown_objects": unknown})
    coverage["semantic_scope"] = "connectivity-bearing schematic objects; annotation blocks included only in `annotations`"
    title = root.get("TITLE")
    project = {
        "path": str(file_path), "file_name": file_path.name, "size": len(blob), "title": title,
        "members": names,
    }
    source_fmt = {
        "filever": filever, "release": release, "cdb_header_version": cdb_version,
        "dsn_magic": "ISIS SCHEMATIC FILE\\x1a",
    }
    return CircuitIR(
        schema_version=SCHEMA_VERSION, project_hash=project_hash,
        source_format_version=source_fmt, project=project,
        sheets=state.sheets, hierarchy=state.hierarchy, components=state.components,
        pins=state.pins, wires=state.wires, terminals=state.terminals,
        junctions=state.junctions, nets=state.nets, sheet_nets=state.sheet_nets,
        annotations=state.annotations, unknown_records=state.unknown_records,
        coverage=coverage, diagnostics=state.diagnostics,
        flat_parts=state.flat_parts,
    )


def read_circuit_dict(path: str | Path) -> dict[str, Any]:
    """JSON-friendly wrapper for :func:`read_circuit_ir`."""
    return read_circuit_ir(path).to_dict()
