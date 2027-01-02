"""Build and extend Circuit IR v1 drafts on the verified single-sheet subset.

Only named objects and millimetres cross the encoder boundary. The compact
integer layout is retained for the geometry solver and existing v1 receipts.
"""

from __future__ import annotations

from .circuit_ir import SCHEMA_VERSION, CircuitIR
from .device_index import _encode
from .drawing.base import EMPTY, HASHES
from .offline_devices import PROFILES, implicit_rails
from .offline_layout import (
    RAILS,
    ComponentEdit,
    Connection,
    Part,
    plan_layout,
    plan_routes,
)
from .offline_topology import networks, wire_id
from .picker import require
from .placement import _coordinate
from .transforms import NATIVE_UNITS_PER_MM


def _point(x, y):
    return {"x": x / NATIVE_UNITS_PER_MM, "y": y / NATIVE_UNITS_PER_MM}


def grid_point(point):
    return tuple(_coordinate(point[k]) for k in "xy")


def _draft(layout, blank_sha256) -> CircuitIR:
    """Construct a new graph. File offsets and decoder coverage do not exist yet."""
    ir = CircuitIR(
        schema_version=SCHEMA_VERSION,
        project_hash=blank_sha256,
        source_format_version={
            "filever": "821",
            "release": "809",
            "cdb_header_version": 5,
            "dsn_magic": "ISIS SCHEMATIC FILE\\x1a",
        },
        project={"state": "draft", "file_name": "Circuit.pdsprj"},
        sheets=[
            {
                "index": i,
                "name": name,
                "is_root": i == 0,
                "size_mm": {"width": 254.0, "height": 177.8},
            }
            for i, name in enumerate(("CCT000", "__DEFAULT__"))
        ],
    )
    pins = {}
    for i, part in enumerate(layout["parts"], 1):
        ref, model, value = part["reference"], part["model"], part["value"]
        spec = PROFILES[model]
        cid = f"s0:o{i}"
        ids = []
        for j, contact in enumerate(spec.pins):
            key = f"{ref}.{contact.name}"
            pid = f"{cid}:i{j}"
            ids.append(pid)
            pin = {
                "id": pid,
                "component_id": cid,
                "name": contact.name,
                "number": contact.number,
                "direction": contact.direction,
                "hidden": contact.hidden,
                "local_position": None
                if contact.hidden
                else _point(contact.x, contact.y),
                "sheet_position": None
                if contact.hidden
                else _point(*layout["pins_10nm"][key]),
                "position_status": "unresolved" if contact.hidden else "planned",
            }
            ir.pins.append(pin)
            pins[key] = pin
        ir.components.append(
            {
                "id": cid,
                "sheet_index": part["sheet"],
                "reference": ref,
                "effective_reference": ref,
                "device": model,
                "value": value,
                "package": part["package"],
                "properties": dict(spec.properties),
                "pin_ids": ids,
                "pin_count": len(ids),
                "position_mm": _point(part["x_10nm"], part["y_10nm"]),
                "rotation_deg": part["angle"],
                "mirror": {"x": False, "y": False},
            }
        )
        ir.flat_parts.append(
            {
                "reference": ref,
                "component_id": cid,
                "device": model,
                "instance_component_id": None,
                "raw_value": value,
                "effective_value": value,
                "value_source": "literal",
            }
        )

    markers = layout.get("terminals", {})
    terminals = {}
    for route in layout["routes"]:
        tid = route["target"]
        if tid in markers:
            marker = markers[tid]
            terminals[tid] = {
                "id": tid,
                "sheet_index": 0,
                "api": "terminal",
                "kind": "terminal",
                "symbol": RAILS[marker["rail"]],
                "label": "",
                "position_mm": _point(*marker["position_10nm"]),
                "rotation_deg": 0,
            }
            ir.terminals.append(terminals[tid])
    joints = {}
    for name, position in layout.get("junctions_10nm", {}).items():
        joints[name] = {
            "id": name,
            "sheet_index": 0,
            "position_mm": _point(*position),
            "wire_ids": [],
        }
        ir.junctions.append(joints[name])
    graph = networks(
        layout["pins_10nm"],
        layout["routes"],
        joints,
        markers,
        implicit_rails(layout["parts"]),
    )
    require(
        [list(n.pins) for n in graph] == layout["nets"],
        "inconsistent network partition",
    )
    for i, net in enumerate(graph):
        nid = f"net:s0:{i:03d}"
        for name in net.junctions:
            joints[name]["net_id"] = nid
        tids = list(net.terminals)
        rail = net.rail
        origin = "none"
        if rail:
            origin = "implicit_power_pin"
            if tids:
                origin = "power_terminal" if rail == "VCC" else "ground_terminal"
        for tid in tids:
            require(markers[tid]["rail"] == rail, "power and ground short")
            terminals[tid]["net_id"] = nid
        endpoints = []
        for key in net.pins:
            pin = pins[key]
            pin["sheet_net_id"] = nid
            endpoints.append(
                {
                    "reference": key.split(".")[0],
                    "pin": pin["name"],
                    "pin_id": key,
                    "source_pin_id": pin["id"],
                    "component_id": pin["component_id"],
                }
            )
        ir.sheet_nets.append(
            {
                "id": nid,
                "sheet_index": 0,
                "scope": "sheet_raw",
                "name": rail,
                "name_source": origin,
                "endpoint_ids": [p["source_pin_id"] for p in endpoints],
                "terminal_ids": tids,
                "power": rail == "VCC",
                "ground": rail == "GND",
                "hierarchy_port": False,
            }
        )
        # The DIL40 reader retains a bare VCC as a supply without a flat
        # label. The sheet retains both names, including implicit GND.
        unnamed_supply = rail == "VCC" and not tids
        ir.nets.append(
            {
                "id": f"flatnet:{i:03d}",
                "scope": "whole_design_flattened",
                "name": None if unnamed_supply else rail,
                "name_source": "none" if unnamed_supply else origin,
                "endpoints": endpoints,
                "endpoint_count": len(endpoints),
                "supply": rail == "VCC",
                "ground": rail == "GND",
                "hierarchy_instances_expanded": [],
            }
        )
    contacts = pins | joints | terminals
    for i, route in enumerate(layout["routes"]):
        names = route["source"], route["target"]
        wid = wire_id(i)
        for name in names:
            if name in joints:
                joints[name]["wire_ids"].append(wid)
        a, b = (contacts[name] for name in names)
        nid = a.get("sheet_net_id", a.get("net_id"))
        require(
            nid and nid == b.get("sheet_net_id", b.get("net_id")),
            "wire joins different planned nets",
        )
        ir.wires.append(
            {
                "id": wid,
                "sheet_index": 0,
                "kind": "wire",
                "label": None,
                "endpoint_ids": [a["id"], b["id"]],
                "net_id": nid,
                "points_mm": [_point(*p) for p in route["vertices_10nm"]],
            }
        )
    return ir


def endpoint_names(ir: CircuitIR) -> dict[str, str]:
    refs = {c["id"]: c["reference"] for c in ir.components}
    names = {p["id"]: refs[p["component_id"]] + "." + p["name"] for p in ir.pins}
    names.update({j["id"]: j["id"] for j in ir.junctions})
    names.update({t["id"]: t["id"] for t in ir.terminals})
    return names


def _layout(ir: CircuitIR):
    """Lossless receipt projection for this subset, independent of binary offsets."""
    names = endpoint_names(ir)
    parts = []
    for c in ir.components:
        x, y = grid_point(c["position_mm"])
        parts.append(
            {
                "model": c["device"],
                "reference": c["reference"],
                "value": c["value"],
                "package": c["package"],
                "sheet": c["sheet_index"],
                "angle": c["rotation_deg"],
                "x_10nm": x,
                "y_10nm": y,
            }
        )
    routes = []
    for w in ir.wires:
        a, b = w["endpoint_ids"]
        routes.append(
            {
                "source": names[a],
                "target": names[b],
                "vertices_10nm": [list(grid_point(p)) for p in w["points_mm"]],
            }
        )
    layout = {
        "parts": parts,
        "routes": routes,
        "pins_10nm": {
            names[p["id"]]: list(grid_point(p["sheet_position"]))
            for p in ir.pins
            if not p["hidden"]
        },
        "nets": sorted(sorted(e["pin_id"] for e in n["endpoints"]) for n in ir.nets),
    }
    if ir.junctions:
        layout["junctions_10nm"] = {
            j["id"]: list(grid_point(j["position_mm"])) for j in ir.junctions
        }
    if ir.terminals:
        labels = {symbol: name for name, symbol in RAILS.items()}
        layout["terminals"] = {}
        for t in ir.terminals:
            require(t["symbol"] in labels, "unsupported terminal symbol")
            layout["terminals"][t["id"]] = {
                "rail": labels[t["symbol"]],
                "position_10nm": list(grid_point(t["position_mm"])),
            }
    return layout


def _inputs(layout):
    """Recover explicit positions and bends, without requesting new routing."""
    parts = [
        Part(
            reference=p["reference"],
            model=p["model"],
            package=p["package"],
            value=p["value"],
            sheet=p["sheet"],
            angle=p["angle"],
            x_mm=p["x_10nm"] / NATIVE_UNITS_PER_MM,
            y_mm=p["y_10nm"] / NATIVE_UNITS_PER_MM,
        )
        for p in layout["parts"]
    ]
    wires = [
        Connection(
            source=w["source"],
            target=w["target"],
            via=[
                {"x_mm": x / NATIVE_UNITS_PER_MM, "y_mm": y / NATIVE_UNITS_PER_MM}
                for x, y in w["vertices_10nm"][1:-1]
            ],
        )
        for w in layout["routes"]
    ]
    return parts, wires


def restore_ir(layout, *, blank_sha256=HASHES[EMPTY]) -> CircuitIR:
    """Replan explicit coordinates and bends; reject incomplete or altered receipts."""
    rebuilt, errors = plan_routes(
        *_inputs(layout), layout.get("junctions_10nm", {}), layout.get("terminals", {})
    )
    require(
        not errors and _encode(rebuilt) == _encode(layout),
        "invalid source geometry or nets",
    )
    return _draft(rebuilt, blank_sha256)


def checked_layout(ir: CircuitIR, *, blank_sha256=HASHES[EMPTY]):
    """Accept only a complete canonical draft. Never silently discard unknown data."""
    require(
        isinstance(ir, CircuitIR)
        and ir.schema_version == SCHEMA_VERSION
        and ir.project.get("state") == "draft"
        and not ir.unknown_records
        and not ir.diagnostics,
        "expected an offline Circuit IR draft",
    )
    layout = _layout(ir)
    require(
        _encode(restore_ir(layout, blank_sha256=blank_sha256).to_dict())
        == _encode(ir.to_dict()),
        "inconsistent or unsupported Circuit IR field",
    )
    return layout


def plan_ir(
    devices=(),
    connections=(),
    *,
    source: CircuitIR | None = None,
    blank_sha256=HASHES[EMPTY],
):
    """Add components and explicit connections, leaving the source graph intact."""
    previous = (
        checked_layout(source, blank_sha256=blank_sha256)
        if source is not None
        else None
    )
    layout, issues = plan_layout(devices, connections, previous=previous)
    if issues:
        return None, issues
    return _draft(layout, blank_sha256), []


def edit_ir(
    source: CircuitIR,
    edits: list[ComponentEdit],
    *,
    reroute_attached=False,
    blank_sha256=HASHES[EMPTY],
):
    """Change values, anchors or absolute angles while preserving logical pin identity."""
    original = checked_layout(source, blank_sha256=blank_sha256)
    parts, wires = _inputs(original)
    by_ref = {p.reference: p for p in parts}
    transformed, seen, issues = set(), set(), []
    require(
        edits and type(reroute_attached) is bool, "expected explicit component edits"
    )
    for i, edit in enumerate(edits):
        ref = edit.reference
        key = f"edits[{i}]"
        if ref not in by_ref or ref in seen:
            issues.append([key, "unknown or repeated reference " + ref])
            continue
        seen.add(ref)
        part = by_ref[ref]
        changed = False
        if edit.value is not None and edit.value != part.value:
            part.value = edit.value
            changed = True
        pos = edit.position
        if pos and (pos.x_mm, pos.y_mm) != (part.x_mm, part.y_mm):
            part.x_mm, part.y_mm = pos.x_mm, pos.y_mm
            transformed.add(ref)
            changed = True
        if edit.angle is not None and edit.angle != part.angle:
            part.angle = edit.angle
            transformed.add(ref)
            changed = True
        if not changed:
            issues.append([key, "no change to " + ref])
    fixed, reroute = [], []
    for w in wires:
        if any(pin.split(".")[0] in transformed for pin in (w.source, w.target)):
            if not reroute_attached:
                issues.append(
                    [
                        w.source + " / " + w.target,
                        "moving or rotating a connected part requires reroute_attached",
                    ]
                )
            reroute.append(Connection(source=w.source, target=w.target))
        else:
            fixed.append(w)
    if issues:
        return None, issues
    # Reserve every untouched path before choosing any replacement lead.
    # Restore record order afterwards so unchanged wire IDs remain stable.
    layout, issues = plan_routes(
        parts,
        [*fixed, *reroute],
        original.get("junctions_10nm", {}),
        original.get("terminals", {}),
    )
    if issues:
        return None, issues
    routes = {(r["source"], r["target"]): r for r in layout["routes"]}
    layout["routes"] = [routes[w.source, w.target] for w in wires]
    require(layout["nets"] == original["nets"], "edit changed electrical connectivity")
    return _draft(layout, blank_sha256), []
