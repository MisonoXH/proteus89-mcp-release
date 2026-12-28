"""Static checks and whole-design pin partition comparison for 8.9 SP2."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from math import isfinite

from .circuit_ir import CircuitIR
from .sdf import SdfEndpoint, SdfNet, SdfNetlist, SdfPart

_SECTIONS = {"input": "IP", "output": "OP", "bidir": "IO", "passive": "PS", "power": "PP"}


def _name(net):
    if re.fullmatch(r"#\d+", net.name):
        return ""
    return net.name


def _pins(net):
    return sorted(f"{p.reference}.{p.pin}" for p in net.pins)


def _group(net):
    return {"name": _name(net), "pins": _pins(net),
            "terminals": sorted([t["name"], t["kind"]] for t in net.terminals),
            "power_class": net.properties.get("CLASS") == "POWER"}


def _index(sdf, issues, side):
    lookup, names, groups = {}, set(), []
    for i, net in enumerate(sdf.nets):
        group = _group(net)
        groups.append(group)
        if net.name and net.name.casefold() in names:
            issues.append(dict(code="duplicate_net", side=side, name=net.name))
        names.add(net.name.casefold())
        if net.declared_count != len(net.pins) + len(net.terminals):
            issues.append(dict(code="invalid_count", side=side, net=group))
        for pin in net.pins:
            key = (pin.reference, pin.pin)
            if key in lookup:
                issues.append(dict(code="duplicate_pin", side=side, pin=".".join(key)))
            if pin.reference not in sdf.parts or not pin.pin or not pin.section:
                issues.append(dict(code="unknown_pin", side=side, pin=".".join(key)))
            lookup[key] = (i, pin.section)
    for ref, count in Counter(r.casefold() for r in sdf.parts).items():
        if count > 1 or not ref:
            issues.append(dict(code="duplicate_reference", side=side, reference=ref))
    return lookup, groups


def _rail_kinds(net):
    names = {net.name, *(t["name"] for t in net.terminals),
             *(p.pin for p in net.pins if p.section == "PP")}
    return bool(names & {"VCC", "VDD", "VCC/VDD"}), bool(names & {"GND", "VSS", "0"})


def _lint(actual, issues):
    for net in actual.nets:
        if all(_rail_kinds(net)):
            issues.append(dict(code="power_conflict", net=_group(net)))
        if sum(p.section == "OP" for p in net.pins) > 1:
            issues.append(dict(code="multiple_outputs", net=_group(net)))


def _singletons(sdf):
    return {(p.reference, p.pin) for n in sdf.nets if len(n.pins) == 1 and not n.terminals
            and not _name(n) and n.properties.get("CLASS") != "POWER" for p in n.pins}


def compare_netlists(expected: SdfNetlist, actual: SdfNetlist) -> dict:
    """Match (reference, pin), preserving pin directions and ignoring anonymous net numbers."""
    issues = []
    before, old = _index(expected, issues, "expected")
    after, new = _index(actual, issues, "actual")
    missing = sorted(".".join(k) for k in before.keys() - after.keys())
    extra = sorted(".".join(k) for k in after.keys() - before.keys())
    for ref in sorted(expected.parts.keys() | actual.parts.keys()):
        a, b = expected.parts.get(ref), actual.parts.get(ref)
        if not a or not b:
            issues.append(dict(code="missing_part" if not b else "extra_part", reference=ref))
        elif (a.device, a.value) != (b.device, b.value):
            issues.append(dict(code="changed_part", reference=ref, expected=[a.device, a.value],
                               actual=[b.device, b.value]))
    for pins, code in ((missing, "missing_pin"), (extra, "extra_pin")):
        if pins:
            issues.append(dict(code=code, pins=pins))
    # A split by itself is an open, a merge by itself a short. A crossing
    # between a split and a merge is a reassignment, e.g. swapping channels.
    split, merge = defaultdict(set), defaultdict(set)
    changed = []
    for key in sorted(before.keys() & after.keys()):
        i, a = before[key]
        j, b = after[key]
        split[i].add(j)
        merge[j].add(i)
        if a != b or old[i] != new[j]:
            changed.append(dict(pin=".".join(key), expected_net=i, actual_net=j,
                                expected_section=a, actual_section=b))
    for i, dest in sorted(split.items()):
        if len(dest) > 1 and all(len(merge[j]) == 1 for j in dest):
            issues.append(dict(code="open", expected_net=i, actual_nets=sorted(dest), pins=old[i]["pins"]))
    for j, src in sorted(merge.items()):
        if len(src) > 1 and all(len(split[i]) == 1 for i in src):
            issues.append(dict(code="short", actual_net=j, expected_nets=sorted(src), pins=new[j]["pins"]))
    crossed = [(i, j) for i, indices in split.items() for j in sorted(indices)
               if len(indices) > 1 and len(merge[j]) > 1]
    if crossed:
        issues.append(dict(code="miswire", pins=[row["pin"] for row in changed
                           if len(split[row["expected_net"]]) > 1 or len(merge[row["actual_net"]]) > 1],
                           expected_nets=sorted({i for i, _ in crossed}),
                           actual_nets=sorted({j for _, j in crossed})))
    for row in changed:
        i, j = row["expected_net"], row["actual_net"]
        a, b = old[i], new[j]
        if row["expected_section"] != row["actual_section"]:
            issues.append(dict(code="pin_type", pin=row["pin"]))
        if len(split[i]) == len(merge[j]) == 1 and (
                a["name"], a["terminals"], a["power_class"]) != (
                b["name"], b["terminals"], b["power_class"]):
            code = "open" if (a["name"] or a["terminals"]) and not (b["name"] or b["terminals"]) else "miswire"
            issues.append(dict(code=code, pin=row["pin"], expected_net=i, actual_net=j))
    def peers(groups, index, key):
        n = groups[index[key][0]]
        return n["name"], n["terminals"], sorted(set(n["pins"]) - {".".join(key)})

    for ref, part in expected.parts.items():
        if part.device.startswith("LED"):
            a, k = (ref, "A"), (ref, "K")
            if all(p in before and p in after for p in (a, k)):
                if (peers(old, before, a) != peers(old, before, k)
                        and peers(old, before, a) == peers(new, after, k)
                        and peers(old, before, k) == peers(new, after, a)):
                    issues.append(dict(code="reversed_polarity", reference=ref))
    if sorted((n for n in old if not n["pins"]), key=str) != sorted((n for n in new if not n["pins"]), key=str):
        issues.append(dict(code="terminal_net_difference"))
    return dict(matches=not issues and not changed, missing=missing, extra=extra, changed=changed,
                expected_nets=old, actual_nets=new, issues=issues)


def _geometry(ir, issues):
    sizes = {s["index"]: s.get("size_mm") for s in ir.sheets}
    for item in [*ir.components, *ir.terminals, *ir.junctions, *ir.wires]:
        size = sizes.get(item["sheet_index"])
        points = item.get("points_mm") or [item.get("position_mm")]
        if not size or not all(points):
            issues.append(dict(code="unknown_geometry", object=item["id"]))
            continue
        for p in points:
            if any(not isfinite(p[d]) or abs(p[d]) > size[k]/2
                   for d, k in (("x", "width"), ("y", "height"))):
                issues.append(dict(code="out_of_bounds", object=item["id"], point=p))
    for t in ir.terminals:
        if not t["wire_refs"]:
            issues.append(dict(code="floating_terminal", object=t["id"]))


def _timer_ports(ir):
    """Instance-scoped GT ports in the legacy NE555 sheet without PWRRAILS.DAT."""
    members = {name.upper() for name in ir.project.get("members", ())}
    if members != {"PROJECT.XML", "ROOT.CDB", "ROOT.DSN"}:
        return {}
    terminals = {t["id"]: t for t in ir.terminals}
    ports = {}
    for instance in ir.hierarchy:
        if instance["child_sheet_name"] != "NE555":
            continue
        ref = instance["instance_reference"]
        for group in ir.sheet_nets:
            if (group["sheet_index"] != instance["child_sheet"]
                    or group["name_source"] != "hierarchy_terminal"
                    or group["name"] not in {"*VCC", "*GND"}
                    or len(group["terminal_ids"]) != 1):
                continue
            terminal = terminals[group["terminal_ids"][0]]
            if terminal["symbol"] != "$TERDEFAULT" or terminal["label"] != group["name"]:
                continue
            for pid in group["endpoint_ids"]:
                ports[ref, pid] = ref + "_" + group["name"][1:]
    return ports


def _from_ir(ir, issues):
    parts, nets = {}, []
    for part in ir.flat_parts:
        ref = part["reference"]
        if ref in parts:
            issues.append(dict(code="duplicate_reference", reference=ref))
        parts[ref] = SdfPart(ref, part["device"], part["effective_value"], {})
    pins = {p["id"]: p for p in ir.pins}
    if len(pins) != len(ir.pins):
        issues.append(dict(code="duplicate_pin_id"))
    for raw in ir.sheet_nets:
        if raw["power"] and raw["ground"]:
            issues.append(dict(code="power_conflict", sheet_net=raw["id"], terminals=raw["terminal_ids"]))
    ports = _timer_ports(ir)
    # 74LS390 units in the calibrated TTL counter have implicit PT rails.
    # Require the complete hidden pin group, never infer from a net's name alone.
    counter_rails = {}
    units = {p["component_id"] for p in ir.flat_parts if p["device"] == "74LS390"}
    if len(units) == 4 and set(ir.project.get("members", [])) == {"ROOT.DSN","ROOT.CDB","PROJECT.XML"}:
        for label, number in (("VCC", "16"), ("GND", "8")):
            ids = frozenset(p["id"] for p in ir.pins if p["component_id"] in units
                            and p["hidden"] and p["name"] == label and p["number"] == number)
            if len(ids) == 4:
                counter_rails[ids] = label
    seen = set()
    for raw in ir.nets:
        net = SdfNet(raw["name"] or "")
        if raw["name_source"] == "default_terminal":
            net.terminals.append(dict(name=net.name, kind="GT"))
        # A split may leave the top-level PT and the child GT on separate nets.
        rail = raw["name_source"] in ("ground_terminal", "power_terminal")
        counter_label = counter_rails.get(frozenset(ep["source_pin_id"] for ep in raw["endpoints"]))
        if counter_label and raw["name_source"] == "none":
            net.name = counter_label
            net.terminals.append(dict(name=net.name, kind="PT"))
        elif ports:
            if rail:
                net.terminals.append(dict(name=net.name, kind="PT"))
            keys = ((ep["instance_path"][0], ep["source_pin_id"])
                    for ep in raw["endpoints"] if ep.get("instance_path"))
            aliases = sorted({ports[key] for key in keys if key in ports})
            if not net.name and len(aliases) == 1:
                net.name = aliases[0]
            net.terminals.extend(dict(name=name, kind="GT") for name in aliases)
        elif rail or (raw["name_source"] == "implicit_power_pin" and net.name == "GND"):
            if raw["name_source"] == "power_terminal" and net.name == "VCC":
                net.name = "VCC/VDD"
                net.terminals.append(dict(name="VCC", kind="PT"))
            net.terminals.append(dict(name=net.name, kind="PR"))
            net.properties["CLASS"] = "POWER"
        for ep in raw["endpoints"]:
            pid = ep["source_pin_id"]
            pin = pins.get(pid)
            section = _SECTIONS.get(pin["direction"], "") if pin else ""
            if (not section or pin["name"] != ep["pin"] or pin["component_id"] != ep["component_id"]
                    or (pin["wire_ref"] and pin["position_status"] != "symbol_wire_checked")):
                issues.append(dict(code="unknown_pin", pin=ep["pin_id"], source=pid))
            seen.add((ep["reference"], pid))
            net.pins.append(SdfEndpoint(ep["reference"], section, ep["pin"], 0))
        net.declared_count = len(net.pins) + len(net.terminals)
        nets.append(net)
    components = {c["id"]: c for c in ir.components}
    for part in ir.flat_parts:
        component = components[part["component_id"]]
        for pid in component["pin_ids"]:
            if (part["reference"], pid) not in seen:
                issues.append(dict(code="omitted_pin", reference=part["reference"], source=pid))
    return SdfNetlist("IR", {}, {}, [], parts, nets)


def validate_circuit(ir: CircuitIR, expected: SdfNetlist | None = None) -> dict:
    """No reference means lint only. An anonymous single-pin reference net is intentional."""
    issues = []
    if ir.diagnostics or ir.unknown_records:
        issues.append(dict(code="incomplete_ir", diagnostics=ir.diagnostics, unknown=len(ir.unknown_records)))
    _geometry(ir, issues)
    actual = _from_ir(ir, issues)
    allowed = _singletons(expected) if expected else set()
    floating = _singletons(actual)
    for key in sorted(floating - allowed):
        issues.append(dict(code="floating_pin", pin=".".join(key)))
    comparison = None
    if expected is not None:
        comparison = compare_netlists(expected, actual)
        issues.extend(comparison["issues"])
    else:
        _index(actual, issues, "actual")
    _lint(actual, issues)
    return dict(verified=bool(comparison and comparison["matches"] and not issues),
                mode="reference" if expected else "lint", counts=actual.counts,
                intentional_singletons=sorted(".".join(k) for k in floating & allowed),
                comparison=comparison, issues=issues)
