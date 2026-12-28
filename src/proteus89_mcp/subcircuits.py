"""Decode explicit block instances and physical sheet groups for 8.9 CDB v5."""

import re
import struct
from collections import defaultdict

from .pdsprj_reader import _parse_label_forward, _props_block, _read_pstr, _u32


def directory(c, pin_tables=None):
    if _u32(c, 0) != 5:
        raise ValueError("unsupported CDB version")
    pos = 8
    instances = {}
    for _ in range(_u32(c, 4)):
        key, parent = struct.unpack_from("<II", c, pos)
        name, pos = _read_pstr(c, pos + 8)
        pos += 9
        if key in instances:
            raise ValueError("duplicate instance")
        instances[key] = (parent, name)
    pos += 4
    groups = {}
    count = _u32(c, pos)
    pos += 4
    for _ in range(count):
        key, serial, instance = struct.unpack_from("<III", c, pos)
        name, pos = _read_pstr(c, pos + 12)
        if key in groups:
            raise ValueError("duplicate group")
        groups[key] = (instance, _u32(c, pos), serial)
        pos += 8
    at = pos
    pos += 4
    rows = {}
    for _ in range(_u32(c, at)):
        eid, group, flags, index = struct.unpack_from("<4I", c, pos)
        name, pos = _read_pstr(c, pos + 16)
        pins = _u32(c, pos)
        pos += 4
        if (
            not index
            or flags
            or group not in groups
            or (group, index) in rows
            or pins > 4096
        ):
            raise ValueError("ambiguous CDB row")
        pairs = []
        for _ in range(pins):
            label, pos = _read_pstr(c, pos)
            number, pos = _read_pstr(c, pos)
            pairs.append((label, number))
        if pin_tables is not None:
            pin_tables[group, index] = pairs
        rows[group, index] = (eid, name)
        pos += 12
    if len(set(v[0] for v in rows.values())) != len(rows) or c[
        pos : pos + 12
    ] != struct.pack("<III", 1, 1, 1):
        raise ValueError("unrecognized CDB boundary")
    return instances, groups, at, pos, rows


_KEY = r"[A-Za-z_][A-Za-z_0-9]*"
_REF = re.compile(rf"<({_KEY})>")
_LITERAL = re.compile(r"[a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)?")


def _substitute(token, parent):
    """8.9 emits textual substitution, including parentheses and operators, in SDF."""
    if _LITERAL.fullmatch(token):
        return token
    if len(token) > 255 or not _REF.search(token):
        raise ValueError("unsupported SUBCKT parameter expression")
    # Limit the grammar to tested reference concatenation and +/* templates.
    # Values come from the caller only. Never rescan inserted text or evaluate it.
    result = []
    length = depth = pos = 0
    expect_operand = True
    while pos < len(token):
        match = _REF.match(token, pos)
        literal = _LITERAL.match(token, pos)
        if match or literal:
            if pos and token[pos - 1] == ")":
                raise ValueError("missing SUBCKT operator")
            if match:
                if match[1] not in parent:
                    raise ValueError("unbound caller parameter " + match[0])
                part = parent[match[1]]
                pos = match.end()
            else:
                part = literal[0]
                pos = literal.end()
            expect_operand = False
        else:
            part = token[pos]
            pos += 1
            if part == "(" and expect_operand:
                depth += 1
            elif part == ")" and depth and not expect_operand:
                depth -= 1
            elif part in "+*" and not expect_operand:
                expect_operand = True
            else:
                raise ValueError("unsupported SUBCKT parameter expression")
        length += len(part)
        if length > 255:
            raise ValueError("expanded SUBCKT parameter is too long")
        result.append(part)
    if depth or expect_operand:
        raise ValueError("incomplete SUBCKT expression")
    return "".join(result)


def _parameters(text, parent):
    """Resolve literal assignments and explicit references in the caller's scope."""
    values = {}
    keys = set()
    for line in text.splitlines():
        if not line.strip():
            continue
        m = re.fullmatch(rf"\s*({_KEY})\s*=\s*(\S+)\s*", line)
        if not m or m[1].casefold() in keys:
            raise ValueError("malformed or duplicate SUBCKT parameter")
        keys.add(m[1].casefold())
        values[m[1]] = _substitute(m[2], parent)
    return values


def _part_cache(c, at):
    """Read the package-level component value cache shared by multi-unit gates."""
    count = _u32(c, at + 12)
    pos = at + 16
    cache = {}
    for _ in range(count):
        fields = []
        pos += 20
        for _field in range(4):
            item = _read_pstr(c, pos)
            if item is None:
                raise ValueError("truncated package field")
            text, pos = item
            fields.append(text)
        ref, value, device, _package = fields
        length = _u32(c, pos)
        if ref in cache or length < 5 or pos + length > len(c):
            raise ValueError("invalid part value cache")
        cache[ref] = (value, device)
        pos += length
    if c[pos:] != bytes(4):
        raise ValueError("unsupported part cache trailer")
    return cache


def expand_blocks(state, parsed, d, c, uf):
    """Resolve explicit SUBCKT ID rectangles through parent CDB groups.

    Repeated blocks use CDB instance references rather than the example
    reference printed on the shared child drawing. Publish only a complete tree.
    """
    pin_tables = {}
    instances, groups, _, cache_at, rows = directory(c, pin_tables)
    raw_params = {}
    cache = None
    roots = [s["index"] for s in state.sheets if s["is_root"]]
    order = sorted((seq, g) for g, (inst, seq, _) in groups.items() if inst == 1)
    if (
        instances.get(1) != (0, "ROOT")
        or len(roots) != len(order)
        or len(set(a for a, _ in order)) != len(order)
    ):
        raise ValueError("ambiguous roots")
    blocks = defaultdict(dict)
    labels = {l["offset"]: l for l in parsed.other_labels}
    by_name = {s["name"]: s["index"] for s in state.sheets if not s["is_root"]}
    if len(by_name) != sum(not s["is_root"] for s in state.sheets):
        raise ValueError("ambiguous subcircuit names")
    ports = defaultdict(dict)
    for label in labels.values():
        if label["kind"] != "SUBCKT ID":
            continue
        page = label["sheet"]
        kind, x0, y0, x1, y1, index = struct.unpack_from(
            "<B4iH", d, label["offset"] - 19
        )
        name = label["text"]
        target = labels.get(label["end"])
        if (
            kind != 5
            or x0 >= x1
            or y0 >= y1
            or not name
            or name in blocks[page]
            or not target
            or target["kind"] != "SUBCKT NAME"
            or target["text"] not in by_name
        ):
            raise ValueError("invalid subcircuit rectangle")
        props = _parse_label_forward(d, target["end"])
        if not props or props["kind"] != "PROPERTIES":
            raise ValueError("missing SUBCKT properties")
        separate, length, _ = _props_block(d, props)
        if separate or length != len(props["text"]):
            raise ValueError("unsupported SUBCKT property storage")
        raw_params[page, name] = props["text"]
        blocks[page][name] = (by_name[target["text"]], index, (x0, y0, x1, y1), {})
    for term in state.terminals:
        if term["api"] != "terminal":
            continue
        page = term["sheet_index"]
        if term["symbol"].startswith("$SCP"):
            x, y = (round(term["position_mm"][k] * 100000) for k in "xy")
            match = [
                pins
                for _, _, (a, b, u, v), pins in blocks[page].values()
                if (x in (a, u) and b <= y <= v) or (y in (b, v) and a <= x <= u)
            ]
            if len(match) != 1:
                raise ValueError("ambiguous subcircuit port")
            table = match[0]
        elif page not in roots:
            table = ports[page]
        else:
            continue
        key = term["label"].lstrip("*")
        if not key or key in table:
            raise ValueError("duplicate port")
        table[key] = term["net_id"]
    seen = set()
    serials = {}
    links = []
    parts = []
    endpoints = []
    refs = set()

    def descend(page, group, path, parents, params):
        nonlocal cache
        if page in parents or group in seen or len(path) > 64:
            raise ValueError("cyclic or duplicate subcircuit")
        seen.add(group)
        serial = groups[group][2]
        if serials.setdefault(page, serial) != serial or len(
            set(serials.values())
        ) != len(serials):
            raise ValueError("sheet serial mismatch")
        for obj in state.components:
            if obj["sheet_index"] != page:
                continue
            eid, ref = rows[group, obj["object_index"]]
            if not ref or ref.casefold() in refs or not obj["value"]:
                raise ValueError("ambiguous part identity or value")
            value = obj["value"]
            source = "literal"
            if "<" in value or ">" in value:
                m = re.fullmatch(rf"<({_KEY})>", value)
                if not m or m[1] not in params:
                    raise ValueError("unbound component parameter " + value)
                if cache is None:
                    cache = _part_cache(c, cache_at)
                package = ref.split(":")[0]
                if cache.get(package) != (value, obj["device"]):
                    raise ValueError("SUBCKT parameter disagrees with package cache")
                value = params[m[1]]
                source = "subckt_parameter"
            refs.add(ref.casefold())
            parts.append(
                dict(
                    reference=ref,
                    component_id=obj["id"],
                    instance_component_id=None,
                    instance_path=list(path),
                    group=group,
                    eid=eid,
                    device=obj["device"],
                    raw_value=obj["value"],
                    effective_value=value,
                    value_source=source,
                )
            )
            table = pin_tables[group, obj["object_index"]]
            for p in state.pins:
                if p["component_id"] == obj["id"] and p["sheet_net_id"]:
                    (number,) = [
                        number for label, number in table if label == p["name"]
                    ]
                    ep = dict(
                        reference=ref,
                        pin=p["name"],
                        pin_number=number,
                        pin_id=f"{ref}.{p['name']}",
                        source_pin_id=p["id"],
                        component_id=obj["id"],
                        instance_path=list(path),
                    )
                    endpoints.append(((group, p["sheet_net_id"]), ep))
        for name, (child, index, _, outlets) in blocks[page].items():
            candidates = [
                g
                for g, (instance, _, _) in groups.items()
                if instances.get(instance) == (group, name)
            ]
            if (
                len(candidates) != 1
                or not outlets
                or outlets.keys() != ports[child].keys()
            ):
                raise ValueError("unresolved subcircuit or port set")
            inner = candidates[0]
            for key, net in outlets.items():
                remote = ports[child][key]
                if net and remote:
                    uf.union((group, net), (inner, remote))
            bound = _parameters(raw_params[page, name], params)
            links.append(
                dict(
                    instance_reference=name,
                    instance_path=[*path, name],
                    child_sheet=child,
                    child_sheet_name=state.sheets[child]["name"],
                    parent_group=group,
                    group=inner,
                    block_index=index,
                    binding_method="subckt_rectangle_cdb",
                    bindings=sorted(outlets),
                    **({"parameters": bound} if bound else {}),
                )
            )
            descend(child, inner, (*path, name), parents | {page}, bound)

    root_names = []
    for page, (_, group) in zip(roots, order):
        descend(page, group, (), set(), {})
        for net in state.sheet_nets:
            if net["sheet_index"] == page and net["name"]:
                key = (net["name_source"], net["name"])
                uf.union((group, net["id"]), key)
                root_names.append(key)
    if seen != {k for k, v in groups.items() if v[0]} or set(serials) != {
        s["index"] for s in state.sheets if s["name"] != "__DEFAULT__"
    }:
        raise ValueError("incomplete nested group coverage")
    partitions = defaultdict(list)
    for node, ep in endpoints:
        partitions[uf.find(node)].append(ep)
    names = defaultdict(set)
    for key in root_names:
        names[uf.find(key)].add(key)
    nets = []
    for j, (node, eps) in enumerate(
        sorted(
            partitions.items(), key=lambda pair: sorted(e["pin_id"] for e in pair[1])
        )
    ):
        if len(names[node]) > 1:
            raise ValueError("ambiguous root net aliases")
        source, name = next(iter(names[node]), ("none", None))
        nets.append(
            dict(
                id=f"flatnet:{j:03d}",
                scope="whole_design_flattened",
                name=name,
                name_source=source,
                endpoints=sorted(eps, key=lambda e: e["pin_id"]),
                supply=source == "power_terminal" or name in ("VCC", "VDD"),
                ground=source == "ground_terminal" or name in ("GND", "VSS"),
                hierarchy_instances_expanded=sorted(
                    {"/".join(e["instance_path"]) for e in eps if e["instance_path"]}
                ),
            )
        )
    state.nets = nets
    state.hierarchy = links
    state.flat_parts = parts
