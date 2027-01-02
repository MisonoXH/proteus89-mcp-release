"""Plan an unambiguous single-sheet layout in memory. No PDS or file I/O."""

import re
from itertools import combinations, pairwise
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .drawing.base import GRID, GROUND, POWER, _intersects, _wire_conflict
from .offline_devices import INVERTER, LED, PROFILES, implicit_rails
from .offline_orientation import OFFLINE_ANGLES
from .offline_topology import networks, segment_at, split_routes, wire_id
from .picker import require
from .placement import _coordinate
from .transforms import orient_native

LIMIT = 12
MAX_NET_PINS = (LIMIT + 3) // 2  # A tree of n distinct pins uses 2*n - 3 wires.
RAILS = {"VCC": POWER, "GND": GROUND}
Ref = Annotated[str, Field(min_length=1, max_length=32)]
Angle = Annotated[
    int,
    Field(
        description="Absolute counterclockwise degrees about the anchor. See supported_angles_deg.",
        json_schema_extra={
            "enum": sorted({a for angles in OFFLINE_ANGLES.values() for a in angles})
        },
    ),
]


class Point(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    x_mm: int | float
    y_mm: int | float

    def native(self):
        x, y = _coordinate(self.x_mm), _coordinate(self.y_mm)
        require(abs(x) <= 40 * GRID and abs(y) <= 25 * GRID, "outside usable sheet")
        return x, y


class Part(Point):
    x_mm: int | float | None = None
    y_mm: int | float | None = None
    reference: Ref
    model: Ref
    package: Ref | None = None
    value: Ref | None = None
    sheet: int = 0
    angle: Angle = Field(
        default_factory=lambda data: (
            PROFILES[data["model"]].default_angle
            if data.get("model") in PROFILES
            else 0
        )
    )


class Connection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: Ref
    target: Ref
    # None asks for routing. An explicit [] means a straight segment only.
    via: list[Point] | None = Field(default=None, max_length=2)


class Branch(BaseModel):
    """One explicit three-pin net. Each pin gets its own route to the junction."""

    model_config = ConfigDict(extra="forbid", strict=True)

    pins: list[Ref] = Field(min_length=3, max_length=3)
    junction: Point


class Tap(BaseModel):
    """Add a free pin to the interior of an existing source-job wire."""

    model_config = ConfigDict(extra="forbid", strict=True)

    wire_id: str = Field(pattern=r"^w0:draft(?:0|[1-9][0-9]?)$")
    pin: Ref
    junction: Point
    via: list[Point] | None = Field(default=None, max_length=2)


class MultiPoint(BaseModel):
    """Pins 0 and 1 span a chain. Each following pin takes one junction in order."""

    model_config = ConfigDict(extra="forbid", strict=True)

    pins: list[Ref] = Field(min_length=3, max_length=MAX_NET_PINS)
    junctions: list[Point] | None = Field(
        default=None, min_length=1, max_length=MAX_NET_PINS - 2
    )


class Rail(BaseModel):
    """Connect one pin to an explicit unlabelled power or ground symbol."""

    model_config = ConfigDict(extra="forbid", strict=True)

    pin: Ref
    rail: Literal["VCC", "GND"]
    position: Point


class ComponentEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    reference: Ref
    value: Ref | None = None
    position: Point | None = None
    angle: Angle | None = None


def canonical_connection(item, models):
    """Resolve package numbers before reserving pins, routing or hashing a plan."""

    def resolve(endpoint):
        ref, _, key = endpoint.partition(".")
        spec = PROFILES.get(models.get(ref))
        if not spec or not key:
            return endpoint
        matches = [p for p in spec.pins if key in (p.name, p.number)]
        if not matches:
            return endpoint  # The planner reports the exact missing branch arm.
        require(len(matches) == 1, f"ambiguous reference.pin {endpoint}")
        pin = matches[0]
        require(not pin.hidden, f"hidden supply {ref}.{pin.name} has no wire contact")
        return f"{ref}.{pin.name}"

    if isinstance(item, Connection):
        changes = {"source": resolve(item.source), "target": resolve(item.target)}
    elif isinstance(item, (Branch, MultiPoint)):
        changes = {"pins": [resolve(name) for name in item.pins]}
    else:
        changes = {"pin": resolve(item.pin)}
    return item.model_copy(update=changes)


def _bounds(spec, x, y):
    left, bottom, right, top = spec.bounds
    return (x + left * GRID, y + bottom * GRID), (x + right * GRID, y + top * GRID)


def _fits_sheet(spec, x, y):
    return not spec.bounds or all(
        abs(u) <= 40 * GRID and abs(v) <= 25 * GRID for u, v in _bounds(spec, x, y)
    )


def _part(item):
    spec = PROFILES[item.model]
    require(item.sheet == 0, "only sheet 0")
    angles = OFFLINE_ANGLES.get(item.model, ())
    require(
        item.angle in angles,
        f"unverified angle {item.angle} for {spec.package or item.model}, supported degrees: {list(angles)}",
    )
    require(item.package in (None, spec.package), "unverified package")
    # Use the same integer ranges and value spellings as drawing.trace_records.RC.
    value = item.value if item.value is not None else spec.value
    require(re.fullmatch(spec.value_pattern, value), "unverified value")
    ref = item.reference
    require(
        ref in {spec.reference[0] + str(n) for n in range(1, 10)}, "invalid reference"
    )
    require(
        item.x_mm is not None and item.y_mm is not None,
        "provide both coordinates or neither",
    )
    x, y = item.native()
    require(_fits_sheet(spec, x, y), "component or labels outside usable sheet")
    return {
        "reference": ref,
        "model": item.model,
        "value": value,
        "package": spec.package,
        "x_10nm": x,
        "y_10nm": y,
        "sheet": 0,
        "angle": item.angle,
    }


def _geometry(parts):
    pins, bodies, areas = {}, {}, {}
    for p in parts:
        ref = p["reference"]
        x, y = p["x_10nm"], p["y_10nm"]
        angle = p["angle"]
        ends = []
        spec = PROFILES[p["model"]]
        for pin in spec.pins:
            if pin.hidden:
                continue
            dx, dy = orient_native(pin.x, pin.y, angle * 10, 0)
            name = ref + "." + pin.name
            require(name not in pins, "duplicate component pin name")
            pins[name] = (x + dx, y + dy)
            ends.append((x + dx, y + dy))
        # Keep the pin tips accessible. The actual labels on vertical parts
        # are horizontal, to the right of the body, including the value text.
        if spec.bounds:
            (left, bottom), (right, top) = _bounds(spec, x, y)
            bodies[ref] = ((left + 1, bottom), (right - 1, top))
        elif ends[0][0] == ends[1][0]:
            lo, hi = sorted(pt[1] for pt in ends)
            bodies[ref] = ((x - 3 * GRID, lo + 1), (x + 6 * GRID, hi - 1))
        else:
            lo, hi = sorted(pt[0] for pt in ends)
            bodies[ref] = ((lo + 1, y - 3 * GRID), (hi - 1, y + 3 * GRID))
        # Include pin tips when checking placement against a large symbol.
        xs, ys = zip(*ends, *bodies[ref], strict=True)
        areas[ref] = ((min(xs), min(ys)), (max(xs), max(ys)))
    return pins, bodies, areas


def _path(points, names, pins, bodies, occupied):
    require(
        len(points) in (2, 3, 4) and len(set(points)) == len(points),
        "repeated vertices",
    )
    require(
        all(abs(x) <= 40 * GRID and abs(y) <= 25 * GRID for x, y in points[1:-1]),
        "bend outside usable sheet",
    )
    segments = list(pairwise(points))
    joints = tuple(pins[n] for n in names if n.startswith("j0:"))
    if names[1].startswith("t0:"):
        require(points[-2][0] == points[-1][0], "expected vertical terminal lead")
    vertical = None
    for i, (a, b) in enumerate(segments):
        require((a[0] == b[0]) != (a[1] == b[1]), "expected orthogonal segments")
        axis = a[0] == b[0]
        require(axis != vertical, "collinear or reversing segments")
        vertical = axis
        require(
            not any(_intersects(a, b, *s) for s in segments[: max(0, i - 1)]),
            "self-intersection",
        )
        require(
            not any(_wire_conflict(a, b, *s, joints=joints) for s in occupied),
            "wire crossing, touch or junction",
        )
        for ref, box in bodies.items():
            require(not _intersects(a, b, *box), f"wire crosses component {ref}")
        for name, xy in pins.items():
            if (i == 0 and name == names[0]) or (
                i == len(segments) - 1 and name == names[1]
            ):
                continue
            require(not _intersects(a, b, xy, xy), f"wire touches pin {name}")
    return segments


def _paths(start, end):
    x, y = start
    u, v = end
    # Prefer short paths, then fewer bends, then horizontal leads. The
    # bounded search includes detours around another part or an earlier wire.
    if x == u or y == v:
        yield [start, end]
    if x != u and y != v:
        yield [start, (u, y), end]
        yield [start, (x, v), end]
    candidates = []
    for axis, limit in ((0, 40), (1, 25)):
        a, b = start[axis], end[axis]
        if start[1 - axis] == end[1 - axis]:
            continue
        for k in range(-limit, limit + 1):
            t = k * GRID
            if t not in (a, b):
                extra = abs(a - t) + abs(t - b) - abs(a - b)
                candidates.append((extra, axis, abs(2 * t - a - b), t))
    for _, axis, _, t in sorted(candidates):
        yield (
            [start, (t, y), (t, v), end] if axis == 0 else [start, (x, t), (u, t), end]
        )


def _automatic_paths(pairs, pins, bodies, occupied):
    """Prefer the v1 first-fit routes, then reconsider earlier automatic bends."""
    # The fixed segments include every explicit via and untouched source wire.
    # The work bound covers at least one complete grid pass for all 12 wires.
    budget = 4096
    selected = {}

    def solve(index, taken):
        nonlocal budget
        if index == len(pairs):
            return True
        key, names = pairs[index]
        start, end = (pins[name] for name in names)
        for points in _paths(start, end):
            if not budget:
                return False
            budget -= 1
            try:
                segments = _path(points, names, pins, bodies, taken)
            except ValueError:
                continue
            if solve(index + 1, taken + segments):
                selected[key] = points
                return True
        return False

    require(
        solve(0, occupied),
        "no clear route with at most two bends"
        if budget
        else "routing search limit reached",
    )
    return selected


def _connect(connections, pins, bodies, occupied, busy, junctions):
    fixed, automatic, issues = {}, [], []
    for i, item in enumerate(connections):
        names = (item.source, item.target)
        try:
            require(
                not item.source.startswith("t0:") and all(n in pins for n in names),
                "missing or ambiguous reference.pin",
            )
            require(
                item.source.split(".")[0] != item.target.split(".")[0], "same component"
            )
            require(
                not busy.intersection(names), "occupied endpoint or implicit junction"
            )
            if item.via is None:
                automatic.append((i, names))
            else:
                points = [
                    pins[item.source],
                    *(p.native() for p in item.via),
                    pins[item.target],
                ]
                occupied.extend(_path(points, names, pins, bodies, occupied))
                fixed[i] = points
            busy.update(name for name in names if name not in junctions)
        except ValueError as exc:
            issues.append([f"connections[{i}]", str(exc)])
    if issues:
        return [], issues
    try:
        selected = fixed | _automatic_paths(automatic, pins, bodies, occupied)
    except ValueError as exc:
        return [], [["connections", str(exc)]]
    return [
        {
            "source": item.source,
            "target": item.target,
            "vertices_10nm": list(map(list, selected[i])),
        }
        for i, item in enumerate(connections)
    ], []


def _nearest(points, contact, limit):
    x, y = contact
    return min(
        range(limit), key=lambda k: abs(points[k][0] - x) + abs(points[k][1] - y)
    )


def _auto_chain(names, contacts, bodies, occupied):
    """Project extra pins onto a clear trunk, independent of their input order."""
    require(all(n in contacts for n in names), "missing or ambiguous reference.pin")
    start, end = (contacts[n] for n in names[:2])
    leads = names[2:]
    for points in _paths(start, end):
        try:
            _path(points, names[:2], contacts, bodies, occupied)
        except ValueError:
            continue
        available = []
        for (x, y), (u, v) in pairwise(points):
            length = max(abs(u - x), abs(v - y)) // GRID
            dx, dy = (u - x) // length, (v - y) // length
            available.extend(
                (x + i * dx, y + i * dy)
                for i in range(1, length)
                if abs(x + i * dx) <= 40 * GRID and abs(y + i * dy) <= 25 * GRID
            )
        if len(available) < len(leads):
            continue

        order = sorted(
            leads, key=lambda n: (_nearest(available, contacts[n], len(available)), n)
        )
        # Reserve at least one distinct point for each remaining lead.
        result = []
        for i, name in enumerate(order):
            count = len(available) - len(leads) + i + 1
            choice = _nearest(available, contacts[name], count)
            result.append(available[choice])
            available = available[choice + 1 :]
        return result, order
    raise ValueError("no clear automatic trunk, specify junctions explicitly")


def _terminals(terminals, contacts, bodies, conflicts):
    for name, spec in terminals.items():
        x, y = spec["position_10nm"]
        step = GRID if spec["rail"] == "VCC" else -GRID
        contact = x, y - step
        # Leave the contact accessible from below VCC and above GND only.
        lo, hi = sorted((contact[1] + (1 if step > 0 else -1), y + 3 * step))
        box = ((x - 2 * GRID, lo), (x + 2 * GRID, hi))
        if (
            contact in contacts.values()
            or any(_intersects(*box, *other) for other in bodies.values())
            or any(_intersects(*box, p, p) for p in contacts.values())
        ):
            conflicts.append([name, "terminal overlaps a reserved area or contact"])
        contacts[name], bodies[name] = contact, box


def _separated(a, b):
    if max(abs(a[k] - b[k]) for k in ("x_10nm", "y_10nm")) >= 16 * GRID:
        return True
    # The saved LED-330R control also verifies this narrower horizontal pair.
    left, right = sorted((a, b), key=lambda p: p["x_10nm"])
    return (
        left["model"] == LED
        and right["model"] == "RES"
        and right["angle"] == 0
        and right["value"] == "330"
        and left["y_10nm"] == right["y_10nm"]
        and right["x_10nm"] - left["x_10nm"] == 12 * GRID
    )


def _check_inverter_outputs(parts, graph):
    """Check whole networks, including fan-out and taps into an existing wire."""
    if not any(p["model"] == INVERTER for p in parts):
        return
    outputs = {
        part["reference"] + "." + pin.name: part["model"]
        for part in parts
        for pin in PROFILES[part["model"]].pins
        if pin.direction == "output"
    }
    for net in graph:
        drivers = [name for name in net.pins if name in outputs]
        if any(outputs[name] == INVERTER for name in drivers):
            require(not net.rail, f"NOT output cannot drive {net.rail}")
            require(len(drivers) == 1, f"conflicting outputs on one network: {drivers}")


def _layout(devices, connections, previous, junctions, terminals, automatic):
    parts = list(previous["parts"])
    routes, conflicts = [], []
    require(
        0 < len(parts) + len(devices) <= LIMIT
        and len(previous["routes"]) + len(connections) <= LIMIT,
        "layout size outside supported range",
    )
    refs = {p["reference"] for p in parts}
    for i, item in enumerate(devices):
        key = f"devices[{i}]"
        if item.reference in refs:
            conflicts.append([key, "duplicate reference " + item.reference])
            continue
        refs.add(item.reference)
        if item.model not in PROFILES:
            conflicts.append([key, "no verified offline template for " + item.model])
            continue
        try:
            parts.append(_part(item))
        except ValueError as exc:
            conflicts.append([key, str(exc)])
    pins, bodies, areas = _geometry(parts)
    for a, b in combinations(parts, 2):
        if not _separated(a, b) or _intersects(
            *areas[a["reference"]], *areas[b["reference"]]
        ):
            conflicts.append(
                [a["reference"] + " / " + b["reference"], "overlapping reserved areas"]
            )
    contacts = dict(pins)
    for name, xy in junctions.items():
        if xy in contacts.values():
            conflicts.append([name, "junction coincides with pin or junction"])
        if any(_intersects(xy, xy, *box) for box in bodies.values()):
            conflicts.append([name, "junction overlaps a component"])
        contacts[name] = xy
    _terminals(terminals, contacts, bodies, conflicts)
    busy, occupied = set(), []
    # Explicit cuts have already been applied. Reserve all resulting sections.
    for i, wire in enumerate(previous["routes"]):
        names = (wire["source"], wire["target"])
        points = [tuple(p) for p in wire["vertices_10nm"]]
        require(
            points[0] == contacts[names[0]] and points[-1] == contacts[names[1]],
            "changed source wire",
        )
        try:
            occupied.extend(_path(points, names, contacts, bodies, occupied))
        except ValueError as exc:
            conflicts.append([f"source.routes[{i}]", str(exc)])
        busy.update(n for n in names if n not in junctions)
        routes.append(wire)
    if automatic:
        junctions = dict(junctions)
        for key, names, ids in automatic:
            try:
                points, order = _auto_chain(names, contacts, bodies, occupied)
                assigned = dict(zip(order, ids, strict=True))
                connections = [
                    item.model_copy(update={"target": assigned[item.source]})
                    if item.target in ids and item.source in assigned
                    else item
                    for item in connections
                ]
                additions = dict(zip(ids, points, strict=True))
                contacts.update(additions)
                junctions.update(additions)
            except ValueError as exc:
                conflicts.append([key, str(exc)])
        junctions = dict(sorted(junctions.items()))
    if not conflicts:
        planned, issues = _connect(
            connections, contacts, bodies, occupied, busy, junctions
        )
        routes.extend(planned)
        conflicts.extend(issues)
    nets = []
    if not conflicts:
        try:
            graph = networks(pins, routes, junctions, terminals, implicit_rails(parts))
            _check_inverter_outputs(parts, graph)
            nets = [list(n.pins) for n in graph]
        except ValueError as exc:
            conflicts.append(["connections", str(exc)])
    result = {
        "parts": parts,
        "routes": routes,
        "pins_10nm": {k: list(v) for k, v in pins.items()},
        "nets": nets,
    }
    if junctions:
        result["junctions_10nm"] = {name: list(xy) for name, xy in junctions.items()}
    if terminals:
        result["terminals"] = terminals
    return result, conflicts


def _slots(columns, rows):
    # Even grid spacing keeps every anchor exactly on the 2.54 mm grid.
    dx, dy = (24 if columns <= 4 else 16), (18 if rows <= 3 else 16)
    for j in range(rows):
        for i in range(columns):
            yield (
                (2 * i - columns + 1) * (dx // 2) * GRID,
                (rows - 2 * j - 1) * (dy // 2) * GRID,
            )


def _arrange(devices, previous):
    fixed = list(previous["parts"])
    auto = []
    for i, item in enumerate(devices):
        if item.x_mm is None and item.y_mm is None:
            auto.append(i)
        elif item.x_mm is not None and item.y_mm is not None:
            try:
                if item.model in PROFILES:
                    fixed.append(_part(item))
            except ValueError:
                pass  # The regular planner reports the specific invalid anchor.
    if not auto:
        yield devices
        return
    for columns in range(1, min(4, len(auto)) + 1):
        rows = (len(auto) + columns - 1) // columns
        if rows > 4:
            continue
        yield from _assign(devices, auto, list(_slots(columns, rows)), fixed)
    if fixed:
        # When extending an earlier job, fill the nearest free row first.
        free = list(_slots(6, 4))
        free.sort(key=lambda pt: (abs(pt[1]), abs(pt[0]), -pt[1], pt[0]))
        yield from _assign(devices, auto, free.copy(), fixed)
        # A wall of closely spaced pins can make the opposite side unreachable
        # within two bends. Also try the same slots from the right.
        if any(PROFILES[p["model"]].bounds for p in fixed) or any(
            devices[i].model in PROFILES and PROFILES[devices[i].model].bounds
            for i in auto
        ):
            yield from _assign(devices, auto, [(-x, y) for x, y in free], fixed)


def _at_slot(item, x, y):
    spec = PROFILES.get(item.model)
    if spec and spec.bounds:
        left, bottom, right, top = spec.bounds
        x -= (left + right) // 2 * GRID
        y -= (bottom + top) // 2 * GRID
        if not _fits_sheet(spec, x, y):
            return None
    return item.model_copy(update={"x_mm": x / 100000, "y_mm": y / 100000})


def _assign(devices, auto, free, fixed):
    """Choose slots by actual footprint. A DIL40 anchor is near its top left."""
    assigned = list(devices)
    placed = list({p["reference"]: p for p in fixed}.values())
    areas = _geometry(placed)[2]
    for i in auto:
        for slot in free:
            item = _at_slot(devices[i], *slot)
            if item is None:
                continue
            if item.model not in PROFILES:
                break  # Leave unknown model diagnostics to _layout.
            try:
                part = _part(item)
            except ValueError:
                break  # Report invalid values, packages or angles in _layout.
            area = _geometry([part])[2][item.reference]
            if any(
                not _separated(part, other)
                or _intersects(*area, *areas[other["reference"]])
                for other in placed
            ):
                continue
            placed.append(part)
            areas[item.reference] = area
            break
        else:
            return
        assigned[i] = item
        free.remove(slot)
    yield assigned


def _cost(result):
    layout, issues = result
    paths = [r["vertices_10nm"] for r in layout["routes"]]
    bends = sum(len(path) - 2 for path in paths)
    length = sum(
        abs(a[0] - b[0]) + abs(a[1] - b[1]) for path in paths for a, b in pairwise(path)
    )
    # Prefer a horizontal arrangement for unconnected parts.
    return len(issues), bends, length, len({p["y_10nm"] for p in layout["parts"]})


def plan_layout(devices, connections, *, previous=None):
    """Resolve every tap against the same immutable source, before routing new leads."""
    previous = previous or {"parts": [], "routes": []}
    originals = {wire_id(i): i for i in range(len(previous["routes"]))}
    models = {p["reference"]: p["model"] for p in previous["parts"]}
    models.update((p.reference, p.model) for p in devices)
    nodes = dict(previous.get("junctions_10nm", {}))
    terminals = dict(previous.get("terminals", {}))
    cuts, locations = {}, {}
    wires, automatic = [], []

    def add(item, location):
        locations[f"connections[{len(wires)}]"] = location
        wires.append(item)

    def node(position, location):
        name = f"j0:{len(nodes)}"
        nodes[name] = position
        locations[name] = location
        return name

    for i, item in enumerate(connections):
        key = f"connections[{i}]"
        try:
            item = canonical_connection(item, models)
            if isinstance(item, Connection):
                pins = [item.source, item.target]
            elif isinstance(item, (Branch, MultiPoint)):
                pins = item.pins
            else:
                pins = [item.pin]
            require(
                not any(p.startswith(("j0:", "t0:")) for p in pins),
                "expected component pins, not internal node IDs",
            )
            if isinstance(item, Tap):
                require(item.wire_id in originals, "unknown wire_id in source job")
                index = originals[item.wire_id]
                position = list(item.junction.native())
                segment, distance = segment_at(
                    previous["routes"][index]["vertices_10nm"], position
                )
                require(position not in nodes.values(), "duplicate tap position")
                target = node(position, key + ".junction")
                cuts.setdefault(index, []).append((segment, distance, target, position))
                add(Connection(source=item.pin, target=target, via=item.via), key)
            elif isinstance(item, (Branch, MultiPoint)):
                require(
                    len({p.split(".")[0] for p in pins}) == len(pins),
                    "expected pins on different devices",
                )
                if isinstance(item, Branch):
                    ids = [node(list(item.junction.native()), key + ".junction")]
                elif item.junctions is None:
                    ids = [node(None, key) for _ in pins[2:]]
                    automatic.append((key, pins, ids))
                else:
                    require(
                        len(item.junctions) == len(pins) - 2,
                        "expected one junction for each pin after the first two",
                    )
                    ids = [
                        node(list(pos.native()), f"{key}.junctions[{j}]")
                        for j, pos in enumerate(item.junctions)
                    ]
                for start, end in pairwise(ids):
                    add(Connection(source=start, target=end), key)
                targets = [ids[0], ids[-1], *ids]
                for arm, (pin, target) in enumerate(zip(pins, targets, strict=True)):
                    add(Connection(source=pin, target=target), f"{key}.pins[{arm}]")
            elif isinstance(item, Rail):
                name = f"t0:{len(terminals)}"
                terminals[name] = {
                    "rail": item.rail,
                    "position_10nm": list(item.position.native()),
                }
                locations[name] = key + ".position"
                add(Connection(source=item.pin, target=name), key)
            else:
                add(item, key)
        except ValueError as exc:
            return None, [[key, str(exc)]]
    if cuts:
        previous = {**previous, "routes": split_routes(previous["routes"], cuts)}
    layout, issues = plan_routes(
        devices, wires, nodes, terminals, previous=previous, automatic=automatic
    )
    return layout, [[locations.get(key, key), reason] for key, reason in issues]


def plan_routes(devices, connections, nodes, terminals, *, previous=None, automatic=()):
    """Compare a bounded set of grids. User coordinates and prior routes are fixed."""
    previous = previous or {"parts": [], "routes": []}
    require(
        set(nodes) == {f"j0:{i}" for i in range(len(nodes))}
        and set(terminals) == {f"t0:{i}" for i in range(len(terminals))},
        "invalid junction or terminal identifiers",
    )
    junctions = {}
    pending = {name for _, _, ids in automatic for name in ids}
    for name, point in nodes.items():
        if name in pending:
            continue
        x, y = point
        require(
            type(x) is int
            and type(y) is int
            and x % GRID == y % GRID == 0
            and abs(x) <= 40 * GRID
            and abs(y) <= 25 * GRID,
            "invalid junction position",
        )
        junctions[name] = (x, y)
    for name, terminal in terminals.items():
        x, y = terminal["position_10nm"]
        if not (
            set(terminal) == {"rail", "position_10nm"}
            and terminal["rail"] in RAILS
            and type(x) is int
            and type(y) is int
            and x % GRID == y % GRID == 0
            and abs(x) <= 38 * GRID
            and abs(y) <= 22 * GRID
        ):
            return None, [[name, "unsupported or out-of-bounds terminal"]]
    if len(previous["routes"]) + len(connections) > LIMIT:
        return None, [["connections", f"at most {LIMIT} wires including branch arms"]]
    options = (
        _layout(candidate, connections, previous, junctions, terminals, automatic)
        for candidate in _arrange(devices, previous)
    )
    result = min(options, key=_cost, default=None)
    if result is None:
        raise ValueError("no clear grid for automatic placement")
    return result
