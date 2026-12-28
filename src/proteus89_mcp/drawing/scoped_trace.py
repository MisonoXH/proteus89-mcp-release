"""Scoped attachments and reuse of a calibrated native time chart."""

import re
import struct
from collections import defaultdict
from types import SimpleNamespace

from proteus89_mcp.subcircuits import directory

from .time_charts import chart as chart
from .time_charts import duration as duration
from .time_charts import preserved as preserved
from .time_charts import select
from .trace_records import (
    EMPTY,
    Signal,
    _attach,
    _box,
    _members,
    _pack,
    _parse_dsn,
    _pstr,
    _read_circuit_bytes,
    _read_pstr,
    _references,
    _statement,
    _tap,
    insert_symbol,
    palette,
    topology,
)


def mapping(ir, instances, groups, rows):
    if ir.diagnostics or ir.unknown_records or instances.get(1) != (0, "ROOT"):
        raise ValueError("incomplete drawing or unsupported hierarchy")
    roots = [s["index"] for s in ir.sheets if s["is_root"]]
    order = sorted((seq, g) for g, (inst, seq, _) in groups.items() if inst == 1)
    if (
        not roots
        or roots[0] != 0
        or len(set(k for k, _ in order)) != len(roots)
        or len(order) != len(roots)
    ):
        raise ValueError("ambiguous root ordering")
    result = {(s, ()): g for s, (_, g) in zip(roots, order)}
    if ir.hierarchy and all(
        link["binding_method"] == "subckt_rectangle_cdb" for link in ir.hierarchy
    ):
        for link in ir.hierarchy:
            result[link["child_sheet"], tuple(link["instance_path"])] = link["group"]
        if len(result) != len({g for g, (inst, _, _) in groups.items() if inst}):
            raise ValueError("duplicate or incomplete subcircuit paths")
        return result
    parts = {p["id"]: p for p in ir.components}
    for link in ir.hierarchy:
        obj = parts[link["instance_component_id"]]
        parent = result.get((obj["sheet_index"], ()))
        name = link["instance_reference"]
        key = (link["child_sheet"], (name,))
        matches = [
            g
            for g, (instance, _, _) in groups.items()
            if instances.get(instance) == (parent, name)
        ]
        if not parent or key in result or len(matches) != 1:
            raise ValueError("unresolved child instance")
        result[key] = matches[0]
    if set(result.values()) != {
        g for g, (instance, _, _) in groups.items() if instance
    }:
        raise ValueError("unmapped instance group")
    for (sheet, _), group in result.items():
        for p in ir.components:
            if (
                p["sheet_index"] == sheet
                and p["reference"]
                and rows.get((group, p["object_index"]), (None, None))[1]
                != p["reference"]
            ):
                raise ValueError("component identity does not match sheet group")
    return result


def target(ir, groups, pin):
    # A slash can be part of a pin name (P2.0/A8, R/W). Only remove a
    # prefix if it is the endpoint's complete, case-sensitive instance path.
    def matches_pin(ep):
        name = ep["pin_id"].casefold()
        path = ep.get("instance_path")
        if pin.casefold() == name:
            return True
        if not path:
            return False
        prefix = "/".join(path) + "/"
        return pin.startswith(prefix) and pin[len(prefix):].casefold() == name

    matches = [
        (net, e)
        for net in ir.nets
        for e in net["endpoints"]
        if matches_pin(e)
    ]
    if len(matches) != 1:
        raise ValueError(f"unknown or ambiguous instance/pin {pin}")
    net, ep = matches[0]
    (p,) = [p for p in ir.pins if p["id"] == ep["source_pin_id"]]
    (owner,) = [o for o in ir.components if o["id"] == ep["component_id"]]
    sheet = owner["sheet_index"]
    path = ep.get("instance_path", [])
    if (
        p["hidden"]
        or not p["wire_ref"]
        or p["position_status"] != "symbol_wire_checked"
    ):
        raise ValueError("unverified target pin")
    return (
        net["id"],
        ep["pin_id"],
        p,
        owner,
        dict(sheet=sheet, path=path, group=groups[sheet, tuple(path)]),
    )


def physical(d, t, ir, term):
    item = t.terminals[ir.terminals.index(term)]
    pos = item["offset"] - 33
    index = struct.unpack_from("<H", d, pos + 13)[0]
    ident, end = _read_pstr(d, pos + 15)
    if not re.fullmatch("P[A-F0-9]{8}", ident) or d[end : end + 8] != _pstr("$VPROBE"):
        raise ValueError("invalid physical probe")
    return index, ident, list(item["contact"])


def scoped(blob, pins, mode, span, probes_only, reuse, number=1, append=False):
    d, c = _members(blob)
    ir = _read_circuit_bytes(blob, EMPTY)
    t = _parse_dsn(d)
    refs = _references(d, t)
    instances, groups, at, end, rows = directory(c)
    scopes = mapping(ir, instances, groups, rows)
    style = palette()
    dark = any(
        d[w["offset"] + 10 : w["offset"] + 13] == b"\xa0\xa0\xa0" for w in t.wires
    )
    if dark:
        style = dict(
            style, voltagelabel=style["dark_label"], voltageprops=style["dark_props"]
        )
    box = None
    cuts = []
    adds = defaultdict(bytearray)
    if reuse:
        if probes_only:
            raise ValueError("reuse requires a chart")
        selected = select(d, mode, number)
        g, stop = selected.g, selected.stop
        box = struct.unpack_from("<4i", d, g)
    elif not probes_only:
        if b"\x04TIME" in d:
            raise ValueError("existing chart requires --reuse")
        box = _box(t)
    eid = max((a for a, _ in rows.values()), default=0)
    extra = bytearray()
    used = set()
    retained = selected.curves if append else ()
    names = {a.casefold() for a, _, _ in retained}
    if len(names) != len(retained) or "time" in names or len(names) + len(pins) > 128:
        raise ValueError("ambiguous or excessive retained curves")
    plan = []
    pending = {}
    moved = []
    occupied_indices = {index for _, index in rows}
    for alias, pin in pins:
        key = alias.casefold()
        if (
            not re.fullmatch("[A-Za-z][A-Za-z0-9_]{0,15}", alias)
            or key in names
            or key == "time"
        ):
            raise ValueError("invalid or duplicate channel")
        names.add(key)
        net, pin, p, owner, scope = target(ir, scopes, pin)
        if net in used:
            raise ValueError("duplicate target network")
        used.add(net)
        group = scope["group"]
        sheet = scope["sheet"]
        local = p["sheet_net_id"]
        matches = [
            x for x in ir.terminals if x["kind"] == "vprobe" and x["net_id"] == local
        ]
        fresh = not matches and local not in pending
        related = [v for (s, _), v in scopes.items() if s == sheet]
        if matches:
            (term,) = matches
            index, primary, contact = physical(d, t, ir, term)
            label = term["label"]
        elif not fresh:
            index, primary, contact, label = pending[local]
        else:
            if any(x["label"].casefold() == key for x in ir.terminals):
                raise ValueError("duplicate physical probe label")
            _, wire, lead, contact, forward = _tap(ir, t, pin, set())
            old = wire["offset"]
            (slot,) = [
                r.slot
                for r in refs
                if r.kind == "pin"
                and r.owner == owner["record_offset"]
                and r.target == old
            ]
            if sum(r.target == old for r in refs) != 2:
                raise ValueError("unverified lead references")
            index = next(
                (v for v in range(1, 65536) if v not in occupied_indices), None
            )
            if index is None:
                raise ValueError("no free physical object index")
            occupied_indices.add(index)
            label = alias
            for q in [group, *sorted(set(related) - {group})]:
                eid += 1
                ident = f"P{eid:08X}"
                if eid > 65535 or _pstr(ident) in c or _pstr(ident) in d:
                    raise ValueError("probe identifier unavailable")
                rows[q, index] = (eid, ident)
                extra += (
                    struct.pack("<4I", eid, q, 0, index)
                    + _pstr(ident)
                    + struct.pack("<3Ii", 0, 0, 0, -1)
                )
            first, primary = rows[group, index]
            pending[local] = (index, primary, contact, label)
            obj = SimpleNamespace(rows=[], data=bytearray(), slots={}, points={})
            _attach(obj, style, contact, label, eid=first)
            struct.pack_into("<H", obj.data, 13, index)
            tail = wire["points"][1:][::-1] if forward else wire["points"][:-1]
            header = d[old : old + 32]
            near = header + struct.pack("<H4i", 2, *lead, *contact)
            far = (
                header
                + struct.pack("<H", len(tail) + 1)
                + b"".join(struct.pack("<ii", *pt) for pt in [*tail, contact])
            )
            a, b = (near, far) if forward else (far, near)
            marker = t.sections[sheet]["object_end"] - 1
            if d[marker] != 255:
                raise ValueError("invalid sheet boundary")
            buf = adds[marker]
            buf += obj.data
            moved.append((marker, len(buf), len(a), old, slot, forward))
            buf += a + b
            cuts.append((old, wire["end"], b""))
        if (group, index) not in rows or not re.fullmatch(
            "P[A-F0-9]{8}", rows[group, index][1]
        ):
            raise ValueError("existing probe lacks instance binding")
        ident = rows[group, index][1]
        if any(key == ident for _, key, _ in retained):
            raise ValueError("requested probe already on chart")
        plan.append(
            dict(
                alias=alias,
                pin=pin,
                scope=scope,
                ident=ident,
                index=index,
                physical=primary,
                label=label,
                contact=list(contact),
                added=fresh,
            )
        )
    if box:
        if append:
            plan[0]["retained"] = [list(curve) for curve in retained]
        if number != 1:
            plan[0]["number"] = number
        graph = _statement(
            style, mode, span, [(r["ident"], r["alias"]) for r in plan], box
        )
        for r in plan:
            if r["label"] != r["alias"]:
                anchor = _pstr("P1") + _pstr(r["ident"])
                graph = graph.replace(
                    anchor + _pstr(r["alias"]), anchor + _pstr(r["label"]), 1
                )
        if reuse:
            offset = graph.index(b"\x04TIME") + 5
            payload = struct.pack("<H", len(plan) + len(retained))
            if append:
                payload += selected.definitions
            payload += graph[offset + 192 : -3]
            cuts.extend(
                [
                    (g + 16, g + 48, graph[offset + 16 : offset + 48]),
                    (selected.count_at, stop - 3, payload),
                ]
            )
        else:
            # New charts precede the new contacts on their own page.
            root_end = t.sections[0]["object_end"] - 1
            adds[root_end][:0] = graph
            moved = [
                (marker, offset + (len(graph) if marker == root_end else 0), *rest)
                for marker, offset, *rest in moved
            ]
    prefix = d[: t.sections[0]["offset"] - 5]
    if pending:
        cuts.append(
            (
                0,
                len(prefix),
                insert_symbol(
                    prefix, "$VPROBE", style["dark_probe" if dark else "probe"]
                ),
            )
        )
    cuts.extend((a, a, b) for a, b in adds.items())

    def shift(pos):
        return (
            pos + sum(len(buf) - (b - a) for a, b, buf in cuts if b <= pos)
            if pos
            else 0
        )

    slots = {}
    for marker, offset, length, old, slot, forward in moved:
        first = shift(marker) - len(adds[marker]) + offset
        pair = (first, first + length)
        struct.pack_into("<II", adds[marker], offset - 8, *pair)
        for r in refs:
            if r.target == old:
                slots[r.slot] = pair[int((r.slot == slot) != forward)]
    data = bytearray(d)
    for r in refs:
        if any(a <= r.slot < b for a, b, _ in cuts):
            raise ValueError("overlapping relocation")
        struct.pack_into("<I", data, r.slot, slots.get(r.slot, shift(r.target)))
    for a, b, buf in sorted(cuts, reverse=True):
        data[a:b] = buf
    db = c[:at] + struct.pack("<I", len(rows)) + c[at + 4 : end] + extra + c[end:]
    out = _pack(blob, bytes(data), db)
    if (reuse or probes_only) and preserved(blob, reuse, number) != preserved(
        out, reuse, number
    ):
        raise ValueError("unexpected change to chart settings or other graphs")
    verify(out, plan, mode, span, box, ir)
    return out, plan, box


def verify(blob, plan, mode, span, box, before):
    d, c = _members(blob)
    t = _parse_dsn(d)
    _references(d, t)
    ir = _read_circuit_bytes(blob, EMPTY)
    instances, groups, _, _, rows = directory(c)
    scopes = mapping(ir, instances, groups, rows)
    count = sum(r["added"] for r in plan)
    if (
        topology(ir) != topology(before)
        or len(ir.wires) != len(before.wires) + count
        or len(ir.terminals) != len(before.terminals) + count
    ):
        raise ValueError("unexpected circuit changes")
    signals = []
    for r in plan:
        _, pin, p, _, scope = target(ir, scopes, r["pin"])
        (term,) = [
            x
            for x in ir.terminals
            if x["kind"] == "vprobe" and x["net_id"] == p["sheet_net_id"]
        ]
        index, primary, contact = physical(d, t, ir, term)
        if (
            scope != r["scope"]
            or (index, contact) != (r["index"], r["contact"])
            or rows.get((scope["group"], index), (None, None))[1] != r["ident"]
            # Proteus can reserialize the shared object under a sibling's
            # reference. The curve must still use the exact selected group.
            or not {primary, r["physical"]}
            <= {
                rows.get((group, index), (None, None))[1]
                for (sheet, _), group in scopes.items()
                if sheet == scope["sheet"]
            }
            or term["label"] != r["label"]
            or (
                r["added"]
                and (
                    p["wire_ref"] not in term["wire_refs"]
                    or len(set(term["wire_refs"]) - {0}) != 2
                )
            )
        ):
            raise ValueError("wrong probe instance or contact")
        signals.append(Signal(term["id"], r["alias"], pin, r["alias"], mode))
    if box:
        graph = select(d, mode, plan[0].get("number", 1))
        g, curves = graph.g, list(graph.curves)
        if struct.unpack_from("<4i4d", d, g) != (*box, 0, span, 0, span) or curves != [
            tuple(v) for v in plan[0].get("retained", [])
        ] + [(r["alias"], r["ident"], r["label"]) for r in plan]:
            raise ValueError("wrong graph range or curve bindings")
    return ir, signals
