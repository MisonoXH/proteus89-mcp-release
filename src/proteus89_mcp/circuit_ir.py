"""Circuit IR v1: the versioned, source-independent schematic data model.

This is the read-only draft.  It is intentionally independent from the
package version (``proteus89_mcp.__version__``) and from the Proteus file
format: a future 8.9 layout decoder or a new Proteus-version adapter must
produce the same shapes.  Upper layers never receive binary offsets as their
working model; offsets in the IR are provenance only.

The corresponding human-readable field definition and the list of fields that
are deliberately null (not yet experimentally verified) live in
``docs/circuit-ir-v1.md``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

# Bumped only for a breaking shape change.  Additive optional fields do not
# change this string.  This is NOT the package or file-format version.
SCHEMA_VERSION = "1.0.0"


@dataclass
class CircuitIR:
    """Versioned intermediate representation returned by the offline reader.

    ``components`` and ``pins`` describe every source sheet (including child
    sheets before hierarchy expansion).  ``sheets`` is the raw hierarchy.
    ``nets`` is the effective, flattened whole-design connectivity that matches
    a native ``Whole Design + Expand`` SDF; ``sheet_nets`` is the per-sheet
    wire-level grouping used for editing and for ``wires[].net_id``.

    All coordinates in the public part of the model are millimetres.  Raw
    integer coordinates are kept only as provenance under ``raw_position``.
    Unverified pin fields stay null. Flat part values are instance-specific.
    """

    schema_version: str
    project_hash: str
    source_format_version: dict[str, Any]
    project: dict[str, Any]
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
    coverage: dict[str, Any] = field(default_factory=dict)
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    flat_parts: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def empty_coverage() -> dict[str, Any]:
    """Coverage object with explicit scope (never imply whole-file byte coverage)."""
    return {
        "scope": "schematic object records in decoded ISIS CIRCUIT FILE sections; does not include embedded device/symbol definitions, SPICE options or trailer bytes",
        "recognized_objects": 0,
        "unknown_objects": 0,
        "coverage_ratio": None,
        "counts": {},
    }


def build_coverage(recognized: int, unknown: int, counts: dict[str, int]) -> dict[str, Any]:
    denominator = recognized + unknown
    return {
        "scope": empty_coverage()["scope"],
        "recognized_objects": recognized,
        "unknown_objects": unknown,
        "coverage_ratio": (round(recognized / denominator, 6) if denominator else None),
        "counts": counts,
    }
