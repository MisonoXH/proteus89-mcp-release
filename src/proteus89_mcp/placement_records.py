"""Strict readback and length-preserving reference edit on a native placement copy."""

from __future__ import annotations

import re
import struct

from .calibration import PINS
from .device_definitions import embedded_definition
from .device_index import _digest
from .drawing.base import _pstr
from .graph_records import _members, _pack
from .passive_calibration import PROFILES
from .pdsprj_reader import _read_circuit_bytes
from .picker import require
from .sdf import read_sdf_file


def _labels(cdb, component):
    """Locate both length-prefixed references using object and property boundaries."""
    ref = component["reference"]
    model = component["device"]
    spec = PROFILES.get(model)
    prefix = spec.reference[0] if spec else "Q"
    require(re.fullmatch(prefix + "[1-9]", ref), "unexpected native reference")
    label = b"\x02" + ref.encode("ascii")
    key = struct.pack("<I", component["object_index"]) + label
    props = component["properties_raw"].encode("ascii")
    part = (
        label
        + _pstr(component["value"])
        + _pstr(model)
        + _pstr(spec.package if spec else "TO92/18")
        + struct.pack("<I", len(props) + 5)
        + props
        + b"\0"
    )
    require(
        cdb.count(key) == 1 and cdb.count(part) == 1 and cdb.count(label) == 2,
        "missing or ambiguous CDB reference",
    )
    first, second = cdb.index(key) + 4, cdb.index(part)
    # The next four bytes identify the next device, or terminate the list.
    tail = cdb[second + len(part) :]
    require(
        tail == bytes(4)
        or (ref == prefix + "1" and tail.startswith(struct.pack("<5I", 2, 1, 0, 0, 0))),
        "unexpected CDB part boundary",
    )
    require(first < second, "invalid CDB record order")
    count = struct.unpack_from("<I", cdb, first + len(label))[0]
    require(
        count in ((2,) if spec else (0, 3)) and count == component["cdb_pin_count"],
        "unexpected CDB pin count",
    )
    return first, second


def _passive_rows(ir, cdb, symbol, spec):
    require(
        not ir.diagnostics
        and not ir.unknown_records
        and len(ir.pins) == 2 * len(ir.components)
        and [(pin.name, pin.position, pin.direction) for pin in symbol.pins]
        == [(name, (dx, 0), "passive") for name, dx in spec.pins],
        "unexpected passive symbol or pin layout",
    )
    rows = {}
    for c in ir.components:
        ref = c["reference"]
        require(
            c["sheet_index"] == 0
            and c["device"] == symbol.model
            and c["rotation_raw_word"] == 0
            and c["pin_refs"] == [0, 0]
            and c["properties"] == spec.properties
            and c["value"] == spec.value
            and ref not in rows,
            "unexpected passive component or orientation",
        )
        _labels(cdb, c)
        pins = [p for p in ir.pins if p["component_id"] == c["id"]]
        anchor = c["raw_position"]
        require(len(pins) == 2, "missing passive pin")
        for p, (name, dx) in zip(pins, spec.pins, strict=True):
            require(
                p["name"] == p["number"] == name
                and p["direction"] == "passive"
                and not p["hidden"]
                and not p["wire_ref"]
                and p["local_position"] == {"x": dx / 100000, "y": 0}
                and p["sheet_position"]
                == {"x": (anchor["x"] + dx) / 100000, "y": anchor["y"] / 100000},
                "passive pin identity or direction changed",
            )
        rows[ref] = c
    return rows


def _components(blob, path, definition, model="BC547"):
    dsn, cdb = _members(blob)
    ir = _read_circuit_bytes(blob, path)
    require(
        [s["name"] for s in ir.sheets] == ["CCT000", "__DEFAULT__"]
        and ir.sheets[0]["size_mm"] == {"width": 254.0, "height": 177.8}
        and not (ir.wires or ir.terminals or ir.junctions or ir.annotations)
        and len(ir.components) == len(ir.flat_parts) in (1, 2),
        "unexpected project topology",
    )
    symbol = embedded_definition(dsn[: ir.sheets[0]["offset"] - 5], model)
    if model in PROFILES:
        require(
            _digest(symbol.body) == definition, "embedded passive definition changed"
        )
        return _passive_rows(ir, cdb, symbol, PROFILES[model])
    require(
        _digest(symbol.body) == definition
        and [(p.name, p.number) for p in symbol.pins] == PINS,
        "embedded BC547 changed",
    )
    compact = set()
    rows = {}
    for c in ir.components:
        ref = c["reference"]
        require(
            c["sheet_index"] == 0
            and c["device"] == c["value"] == "BC547"
            and c["rotation_raw_word"] == 0
            and c["pin_refs"] == [0, 0, 0]
            and c["properties"] == symbol.defaults
            and ref not in rows,
            "unexpected component",
        )
        _labels(cdb, c)
        if c["cdb_pin_count"] == 0:
            compact.add(c["id"])
        else:
            pins = [p for p in ir.pins if p["component_id"] == c["id"]]
            require(
                [(p["name"], p["number"]) for p in pins] == PINS
                and all(not p["hidden"] and not p["wire_ref"] for p in pins),
                "CDB pin identity changed",
            )
        rows[ref] = c
    require(
        sorted((d["kind"], d.get("component_id")) for d in ir.unknown_records)
        == [("component_without_cdb_pin_list", cid) for cid in sorted(compact)]
        and sorted((d["message"], d.get("component_id")) for d in ir.diagnostics)
        == [
            ("missing, ambiguous or incompatible symbol pin layout", cid)
            for cid in sorted(compact)
        ],
        "unresolved records outside the known empty pin lists",
    )
    return rows


def check_addition(blob, path, source, plan, ref):
    model = plan["model"]
    spec = PROFILES.get(model)
    first = spec.reference if spec else "Q1"
    original, cdb = _members(source)
    changed, next_cdb = _members(blob)
    old = _read_circuit_bytes(source, path)
    symbol = embedded_definition(original[: old.sheets[0]["offset"] - 5], model)
    definition = _digest(symbol.body)
    before = _components(source, path, definition, model)
    after = _components(blob, path, definition, model)
    require(
        set(before) == {first} and set(after) == {first, ref} and ref != first,
        "expected exactly one new matching part",
    )
    left, right = before[first], after[first]
    require(
        left["id"] == right["id"]
        and original[left["record_offset"] : left["record_end"]]
        == changed[right["record_offset"] : right["record_end"]],
        f"existing {first} record changed",
    )
    new = after[ref]
    if spec:
        # The native two-pin table ends with three words. Preserve the
        # complete old pin row and the old cached property record verbatim.
        old_row, old_part = _labels(cdb, left)
        row, part = _labels(next_cdb, right)
        require(
            cdb[old_row - 16 : old_row + 27] == next_cdb[row - 16 : row + 27]
            and cdb[old_part - 20 : -4]
            == next_cdb[part - 20 : part + len(cdb) - old_part - 4],
            "existing passive CDB record changed",
        )
    t = plan["target"]
    require(
        new["raw_position"] == {"x": t["x_10nm"], "y": t["y_10nm"], "unit": "10nm"}
        and new["object_index"] == 2,
        "placement missed the requested anchor or object",
    )
    return new


def _rename(blob, component, requested):
    old = component["reference"]
    spec = PROFILES.get(component["device"])
    prefix = spec.reference[0] if spec else "Q"
    require(
        old == prefix + "2" and re.fullmatch(prefix + "[2-9]", requested),
        "unsafe reference edit",
    )
    if requested == old:
        return blob
    dsn, cdb = _members(blob)
    offset = component["record_offset"]
    label = b"\x02" + old.encode("ascii")
    replacement = b"\x02" + requested.encode("ascii")
    require(
        dsn[offset : offset + 4] == b"\xff" + label
        and dsn.count(label) == 1
        and replacement not in dsn
        and replacement not in cdb,
        "ambiguous DSN label or reference conflict",
    )
    positions = _labels(cdb, component)
    new_dsn = bytearray(dsn)
    new_cdb = bytearray(cdb)
    new_dsn[offset + 3] = replacement[-1]
    for pos in positions:
        new_cdb[pos + 2] = replacement[-1]
    return _pack(blob, bytes(new_dsn), bytes(new_cdb))


def prepare_output(blob, path, source, plan):
    require(_digest(source) == plan["source_sha256"], "changed baseline")
    spec = PROFILES.get(plan["model"])
    new = check_addition(
        blob, path, source, plan, spec.reference[0] + "2" if spec else "Q2"
    )
    requested = plan["target"]["reference"]
    changed = _rename(blob, new, requested)
    check_addition(changed, path, source, plan, requested)
    return changed


def verify_sdf(baseline, actual, ref, *, model="BC547"):
    spec = PROFILES.get(model)
    first = spec.reference if spec else "Q1"
    require(re.fullmatch(first[0] + "[2-9]", ref), "wrong reference in netlist")
    before, after = read_sdf_file(baseline), read_sdf_file(actual)
    require(
        set(before.parts) == {first}
        and set(after.parts) == {first, ref}
        and after.parts[first] == before.parts[first]
        and after.header == before.header
        and after.metadata == before.metadata
        and after.properties == before.properties
        and after.modeldefs == before.modeldefs
        and after.script_sha256 == before.script_sha256,
        "unexpected changes to existing parts or properties",
    )
    for part, eid in ((before.parts[first], "1"), (after.parts[ref], "2")):
        properties = {"EID": eid, "PACKAGE": spec.package if spec else "TO92/18"}
        if model == "RES":
            properties["PRIMTYPE"] = "RESISTOR"
        require(
            part.device == model
            and part.value == (spec.value if spec else "BC547")
            and part.properties == properties
            and not part.extras,
            "wrong part, value or package",
        )

    def endpoints(netlist):
        require(
            len({n.name for n in netlist.nets}) == len(netlist.nets)
            and all(
                n.name
                and len(n.pins) == n.declared_count == 1
                and not n.terminals
                and not n.properties
                for n in netlist.nets
            ),
            "merged or non-isolated nets",
        )
        return sorted(
            (p.reference, p.section, p.pin) for n in netlist.nets for p in n.pins
        )

    old = endpoints(before)
    names = sorted(name for name, _ in (spec.pins if spec else PINS))
    require(
        old == [(first, "PS", pin) for pin in names]
        and endpoints(after) == sorted(old + [(ref, "PS", pin) for pin in names])
        and {(n.name, n.pins[0].pin) for n in before.nets}
        == {
            (n.name, n.pins[0].pin) for n in after.nets if n.pins[0].reference == first
        },
        "logical endpoints changed",
    )
    return {
        "parts": len(after.parts),
        "nets": len(after.nets),
        "existing_unchanged": True,
        "sha256": after.source_sha256,
    }
