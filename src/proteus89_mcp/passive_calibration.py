"""Fixed DEVICE library trials. These profiles do not enable target placement."""

from dataclasses import dataclass
from pathlib import Path

from .device_definitions import _candidates
from .device_index import _digest
from .device_selection import resolve_candidate
from .pdsprj_reader import _read_circuit_bytes
from .picker import require


@dataclass(frozen=True)
class Passive:
    package: str
    reference: str
    value: str
    pins: tuple

    @property
    def properties(self):
        if self.reference == "R1":
            return {
                "PRIMITIVE": "ANALOG",
                "PRIMTYPE": "RESISTOR",
                "PACKAGE": self.package,
            }
        return {"PRIMITIVE": "ANALOGUE,CAPACITOR", "PACKAGE": self.package}


# Pin order is the symbol's native order, not left-to-right sorting.
PROFILES = {
    "RES": Passive("RES40", "R1", "10k", (("1", -508000), ("2", 762000))),
    "CAP": Passive("CAP10", "C1", "1nF", (("2", 508000), ("1", -508000))),
}


def select(cfg, catalog, model):
    spec = PROFILES[model]
    choice = resolve_candidate(
        catalog, model, library="DEVICE.LIB", package=spec.package
    )
    require(
        choice["state"] == "resolved",
        f"unresolved {model} selection: {choice['state']}",
    )
    # A library filename is all that the picker displays. Two same-named
    # libraries cannot be distinguished there, even by a different package.
    rows = choice["candidates"]
    require(
        sorted(r["library"].upper() for r in rows) == ["DEVICE.LIB", "DEVIEEE.LIB"]
        and all(r["model"] == model for r in rows),
        "unexpected same-name library set",
    )
    selection = choice["selection"]
    candidates = _candidates(cfg, catalog, {model})[model.casefold()]
    matches = [
        (hit, d)
        for hit, d in candidates
        if hit["candidate_id"] == selection["candidate_id"]
    ]
    require(len(matches) == 1, "passive library identity changed")
    hit, definition = matches[0]
    require(
        hit["default_package"] == spec.package
        and hit["index"] == "checked"
        and definition.defaults == {"VALUE": spec.value, **spec.properties}
        and not definition.device.get("PINOUT")
        and definition.variants == 0
        and [(p.name, p.number, p.direction, p.position) for p in definition.pins]
        == [(name, "", "passive", (x, 0)) for name, x in spec.pins],
        "unexpected passive library definition",
    )
    steps = (
        ["0402_RES", "0603_RES", "0805_RES", "1206_RES", "RES40"]
        if model == "RES"
        else ["CAP10"]
    )
    require(hit["packages"][: len(steps)] == steps, "unexpected package list")
    return (
        hit,
        definition,
        {
            "selection_id": selection["selection_id"],
            "package_preview_steps": steps,
            "same_name_candidates": sorted(r["candidate_id"] for r in rows),
            "reference": spec.reference,
            "value": spec.value,
        },
    )


def verify(project, report, plan, netlist):
    """Check a complete one-part native save, never promote a multi-part sample."""
    model = plan["model"]
    spec = PROFILES[model]
    device = report["devices"][model]
    item = device["instances"][0]
    matches = device["match"]["candidates"]
    strong = [c for c in matches if c["level"] in ("identical", "corroborated")]
    require(
        sorted(c["candidate_id"] for c in matches) == plan["same_name_candidates"]
        and len(strong) == 1
        and not strong[0]["package_conflict"]
        and strong[0]["candidate_id"] == plan["candidate_id"]
        and strong[0]["definition_sha256"] == plan["definition_sha256"]
        and strong[0]["library"].upper()
        == Path(plan["library"]).name.upper()
        == "DEVICE.LIB",
        "unverified passive library source",
    )
    blob = project.read_bytes()
    require(_digest(blob) == report["project_sha256"], "passive project changed")
    ir = _read_circuit_bytes(blob, project)
    require(
        len(ir.components) == len(ir.flat_parts) == 1
        and not (
            ir.diagnostics
            or ir.unknown_records
            or ir.wires
            or ir.terminals
            or ir.junctions
            or ir.annotations
        )
        and [s["name"] for s in ir.sheets] == ["CCT000", "__DEFAULT__"]
        and len(ir.pins) == 2,
        "expected a clean single passive with a complete CDB",
    )
    component = ir.components[0]
    require(
        component["object_index"] == 1
        and component["pin_refs"] == [0, 0]
        and component["properties"] == spec.properties
        and item["reference"] == plan["reference"] == spec.reference
        and item["value"] == plan["value"] == spec.value
        and item["package"] == spec.package
        and item["pins_checked"]
        and item["sdf"]["state"] == "checked"
        and [
            (p["name"], p["number"], p["direction"], p["hidden"]) for p in item["pins"]
        ]
        == [(name, name, "passive", False) for name, _ in spec.pins],
        "passive properties or pin order mismatch",
    )
    part = netlist.parts[spec.reference]
    require(
        part.device == model
        and part.value == spec.value
        and part.properties.get("EID") == "1"
        and part.properties.get("PACKAGE") == spec.package
        and len({n.name for n in netlist.nets}) == 2
        and all(n.declared_count == 1 and not n.properties for n in netlist.nets)
        and {(p.reference, p.section, p.pin) for n in netlist.nets for p in n.pins}
        == {(spec.reference, "PS", "1"), (spec.reference, "PS", "2")},
        "passive logical endpoints disagree",
    )
    return item["pins"]
