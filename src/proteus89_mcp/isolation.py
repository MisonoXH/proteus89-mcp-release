"""ADI guard construction and full SDF-diff verification.

Proteus ADI's ``IF RECORD`` expressions are evaluated against objects on every
sheet of a hierarchical design.  In the 8.9 555 tutorial, ``IF REF="R1"`` also
matches the local R1 inside each NE555 sub-sheet (``U1_R1`` / ``U2_R1`` in the
flattened SDF).  This module builds a narrower, data-derived guard and compares
the *whole* logical SDF before/after so that ``verified`` never means merely
"the target happens to have the expected value".

The comparison is intentionally limited to native logical SDF content (parts,
properties, modeldefs and nets).  The two raw exports are preserved by the
controller for auditing.
"""

from __future__ import annotations

from typing import Any

from .sdf import SdfNetlist, SdfPart


class IsolationPlanError(ValueError):
    """An ADI guard cannot be derived from the baseline SDF."""


def _safe_guard_value(value: str | None) -> bool:
    """Return True when a value can be quoted safely and contains no ADI wildcards."""
    if not value or not isinstance(value, str):
        return False
    if any(ord(char) < 32 or ord(char) > 126 for char in value):
        return False
    if '"' in value or "*" in value or "?" in value:
        return False
    return True


def _omit_reason(value: str | None) -> str:
    if not value:
        return "empty"
    if '"' in value:
        return "contains a double quote"
    if "*" in value or "?" in value:
        return "contains an ADI wildcard"
    if any(ord(char) < 32 or ord(char) > 126 for char in value):
        return "not printable ASCII"
    return "not usable"


def build_adi_script(updates: dict[str, dict[str, str]], baseline: SdfNetlist, *,
                     strong: bool = True) -> dict[str, Any]:
    """Build an ADI script whose IF terms include component identity fields.

    ``strong=True`` adds baseline VALUE and PACKAGE terms when they are safe;
    ``strong=False`` keeps only REF and DEVICE.  REF is mandatory.  Omitted
    criteria are reported in ``filters`` so a caller can see how narrow the
    guard actually was.  This function never weakens a guard based on a guess:
    the controller decides whether to retry and always verifies the full diff.
    """
    if not isinstance(updates, dict) or not updates:
        raise IsolationPlanError("updates must be a non-empty mapping")
    lines: list[str] = []
    filters: dict[str, dict[str, Any]] = {}
    for ref, props in updates.items():
        part = baseline.parts.get(ref)
        if part is None:
            raise IsolationPlanError(
                f"Reference {ref!r} is not present in the baseline logical SDF PARTLIST; "
                "a safe ADI guard cannot be derived."
            )
        if not _safe_guard_value(ref):
            raise IsolationPlanError(f"Reference {ref!r} cannot be used as an ADI guard value.")
        terms: list[str] = [f'REF="{ref}"']
        fields: list[str] = ["REF"]
        omitted: list[dict[str, str]] = []

        candidates: list[tuple[str, str | None]] = [("DEVICE", part.device)]
        if strong:
            candidates.extend([
                ("VALUE", part.value),
                ("PACKAGE", part.properties.get("PACKAGE")),
            ])
        for field, value in candidates:
            if not value:
                if field == "PACKAGE":
                    continue  # optional property is often absent
                omitted.append({"field": field, "reason": "empty"})
                continue
            if _safe_guard_value(value):
                terms.append(f'{field}="{value}"')
                fields.append(field)
            else:
                omitted.append({"field": field, "reason": _omit_reason(value)})

        lines.append("IF " + " AND ".join(terms))
        for key, value in props.items():
            lines.append(f' {key}="{value}"')
        lines.append("END")
        filters[ref] = {
            "fields": fields,
            "terms": terms,
            "omitted": omitted,
            "baseline": {
                "device": part.device,
                "value": part.value,
                "properties": {key: part.properties.get(key) for key in ("PACKAGE",) if key in part.properties},
            },
        }
    return {
        "text": "\n".join(lines) + "\n",
        "filters": filters,
        "optional_guard_fields_used": any(
            any(field not in {"REF", "DEVICE"} for field in item["fields"])
            for item in filters.values()
        ),
    }


def _part_changes(reference: str, before: SdfPart | None, after: SdfPart | None) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    if before is None and after is None:
        return changes
    if before is None:
        return [{"reference": reference, "field": "<part>", "before": None, "after": after.to_dict()}]
    if after is None:
        return [{"reference": reference, "field": "<part>", "before": before.to_dict(), "after": None}]
    if before.device != after.device:
        changes.append({"reference": reference, "field": "device", "before": before.device, "after": after.device})
    if before.value != after.value:
        changes.append({"reference": reference, "field": "value", "before": before.value, "after": after.value})
    for key in sorted(set(before.properties) | set(after.properties)):
        old = before.properties.get(key)
        new = after.properties.get(key)
        if old != new:
            changes.append({"reference": reference, "field": f"property:{key}", "before": old, "after": new})
    if before.extras != after.extras:
        changes.append({"reference": reference, "field": "extras", "before": list(before.extras), "after": list(after.extras)})
    return changes


def has_export_difference(before: SdfNetlist, after: SdfNetlist) -> bool:
    """True when engineering content of the two SDF exports differs.

    Header metadata dates are ignored; parts, document properties/modeldefs and
    net topology are compared.
    """
    return bool(
        before.parts != after.parts
        or before.properties != after.properties
        or before.modeldefs != after.modeldefs
        or before.script_sha256 != after.script_sha256
        or [net.to_dict() for net in before.nets] != [net.to_dict() for net in after.nets]
    )


def compare_exports(before: SdfNetlist, after: SdfNetlist,
                    updates: dict[str, dict[str, str]]) -> dict[str, Any]:
    """Compare every part and net, allowing only requested target fields to differ."""
    allowed_fields: dict[str, set[str]] = {}
    for ref, props in updates.items():
        allowed_fields[ref] = {
            ("value" if key == "VALUE" else f"property:{key}") for key in props
        }

    all_references = sorted(set(before.parts) | set(after.parts))
    changed_parts: list[dict[str, Any]] = []
    target_mismatches: list[dict[str, Any]] = []
    unexpected_changes: list[dict[str, Any]] = []

    for ref in all_references:
        old = before.parts.get(ref)
        new = after.parts.get(ref)
        changes = _part_changes(ref, old, new)
        if not changes:
            continue
        # For a target, keep only actual field changes.  Missing/added parts are
        # always unexpected regardless of reference.
        is_target = ref in updates
        allowed = allowed_fields.get(ref, set())
        expected_for_this_ref: list[dict[str, Any]] = []
        unexpected_for_this_ref: list[dict[str, Any]] = []
        for change in changes:
            if is_target and change["field"] in allowed:
                expected_for_this_ref.append(change)
            else:
                unexpected_for_this_ref.append(change)
        changed_parts.append({
            "reference": ref,
            "expected": is_target,
            "changes": changes,
            "only_requested_fields_changed": is_target and not unexpected_for_this_ref,
        })
        unexpected_changes.extend(unexpected_for_this_ref)

    for ref, props in updates.items():
        target = after.parts.get(ref)
        if target is None:
            target_mismatches.append({
                "reference": ref, "property": "<part>", "expected": "existing part",
                "actual": None, "reason": "reference missing after ADI update",
            })
            continue
        for key, expected in props.items():
            actual = target.value if key == "VALUE" else target.properties.get(key)
            if actual != expected:
                target_mismatches.append({
                    "reference": ref, "property": key, "expected": expected, "actual": actual,
                })

    nets_unchanged = [net.to_dict() for net in before.nets] == [net.to_dict() for net in after.nets]
    properties_unchanged = before.properties == after.properties
    modeldefs_unchanged = before.modeldefs == after.modeldefs and before.script_sha256 == after.script_sha256
    counts_unchanged = before.counts == after.counts

    document_level_checks = {
        "nets": nets_unchanged,
        "properties": properties_unchanged,
        "modeldefs": modeldefs_unchanged,
        "counts": counts_unchanged,
    }
    # Per-part changes are captured precisely in changed_parts / unexpected_changes;
    # this dictionary covers the document-wide invariants that are always forbidden.
    unexpected_engineering_change = not all(
        document_level_checks[key] for key in ("nets", "properties", "modeldefs", "counts")
    )
    if not nets_unchanged:
        unexpected_changes.append({
            "scope": "document", "field": "nets", "before": len(before.nets), "after": len(after.nets),
            "reason": "connectivity/netlist content changed",
        })
    if not properties_unchanged:
        unexpected_changes.append({"scope": "document", "field": "properties", "reason": "design properties changed"})
    if not modeldefs_unchanged:
        unexpected_changes.append({"scope": "document", "field": "modeldefs", "reason": "model definitions changed"})
    if not counts_unchanged:
        unexpected_changes.append({
            "scope": "document", "field": "counts", "before": before.counts, "after": after.counts,
        })

    verified = not target_mismatches and not unexpected_changes and not unexpected_engineering_change
    return {
        "verified": verified,
        "verified_scope": (
            "Full native logical SDF baseline-vs-after diff: every requested target field matches and "
            "all other parts, part properties, nets, document properties and modeldefs are unchanged. "
            "This is not a guarantee about state not represented in the logical SDF export."
        ),
        "mismatches": target_mismatches,
        "target_mismatches": target_mismatches,
        "unexpected_changes": unexpected_changes,
        "changed_parts": changed_parts,
        "unexpected_references": sorted({
            item["reference"] for item in unexpected_changes if item.get("reference")
        }),
        "topology_unchanged": nets_unchanged,
        "document_unchanged": properties_unchanged and modeldefs_unchanged,
        "counts_unchanged": counts_unchanged,
        "document_level_checks": document_level_checks,
        "counts": after.counts,
        "baseline_counts": before.counts,
        "parts_checked": len(all_references),
        "any_differences": has_export_difference(before, after),
    }
