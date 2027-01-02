"""Connectivity of verified single-sheet drafts, independent of wire geometry."""

from collections import defaultdict
from dataclasses import dataclass
from itertools import pairwise

from .picker import require


@dataclass(frozen=True)
class Network:
    pins: tuple[str, ...]
    junctions: tuple[str, ...]
    terminals: tuple[str, ...]
    rail: str | None


def networks(pins, routes, junctions, terminals, implicit):
    """Trace physical trees first. Hidden supplies never own wire endpoints."""
    require(not set(pins).intersection(implicit), "hidden pin has a drawing contact")
    adjacent = {key: set() for key in (*pins, *junctions, *terminals)}
    for route in routes:
        a, b = route["source"], route["target"]
        require(
            a in adjacent and b in adjacent and a != b and a not in terminals,
            "unknown or invalid wire endpoints",
        )
        require(b not in adjacent[a], "duplicate wire")
        adjacent[a].add(b)
        adjacent[b].add(a)
    require(all(len(adjacent[p]) <= 1 for p in pins), "occupied endpoint")
    require(all(len(adjacent[t]) == 1 for t in terminals), "unconnected terminal")
    require(
        all(len(adjacent[j]) == 3 for j in junctions),
        "expected three arms per junction",
    )

    unseen = set(adjacent)
    groups = []
    supplies = defaultdict(set)
    while unseen:
        tree = set()
        pending = [next(iter(unseen))]
        while pending:
            name = pending.pop()
            if name not in unseen:
                continue
            unseen.remove(name)
            tree.add(name)
            pending.extend(adjacent[name] & unseen)
        require(
            sum(len(adjacent[k]) for k in tree) == 2 * (len(tree) - 1), "wire cycle"
        )
        ends = tree.intersection(terminals)
        require(
            len(ends) <= 1 and tree.intersection(pins), "short or unanchored network"
        )
        if ends:
            supplies[terminals[ends.pop()]["rail"]].update(tree)
        else:
            groups.append((None, tree))

    for name, rail in implicit.items():
        supplies[rail].add(name)

    result = []
    for rail, group in [*groups, *supplies.items()]:
        # The MCU can have a visible lead (e.g. EA) on its own implicit VCC.
        # Still forbid two visible pins on one component sharing a network.
        contacts = group.intersection(pins)
        require(
            len({p.split(".")[0] for p in contacts}) == len(contacts),
            "same component connected twice to one network",
        )
        result.append(
            Network(
                tuple(sorted(contacts | group.intersection(implicit))),
                tuple(sorted(group.intersection(junctions))),
                tuple(sorted(group.intersection(terminals))),
                rail,
            )
        )
    return sorted(result, key=lambda n: n.pins)


def wire_id(index):
    return f"w0:draft{index}"


def segment_at(points, xy):
    """Select exactly one open segment. Endpoints and elbows never count."""
    x, y = xy
    for i, ((ax, ay), (bx, by)) in enumerate(pairwise(points)):
        if (ax == bx == x and min(ay, by) < y < max(ay, by)) or (
            ay == by == y and min(ax, bx) < x < max(ax, bx)
        ):
            return i, abs(x - ax) + abs(y - ay)
    raise ValueError("junction must lie strictly inside the selected wire segment")


def split_routes(routes, cuts):
    """Partition original polylines without rerouting or renumbering other wires.

    Keep the last section in the original slot so any terminal still appears in
    its original record order. Append earlier sections in traversal order.
    """
    result = list(routes)
    for index in sorted(cuts):
        route = routes[index]
        points = route["vertices_10nm"]
        start = route["source"]
        next_vertex = 0
        section = []
        for segment, _, name, point in sorted(cuts[index]):
            section.extend(points[next_vertex : segment + 1])
            result.append(
                {"source": start, "target": name, "vertices_10nm": [*section, point]}
            )
            start, next_vertex, section = name, segment + 1, [point]
        result[index] = {
            "source": start,
            "target": route["target"],
            "vertices_10nm": [*section, *points[next_vertex:]],
        }
    return result
