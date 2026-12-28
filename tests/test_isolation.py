from __future__ import annotations

import copy
from pathlib import Path

import pytest

from proteus89_mcp.isolation import (
    IsolationPlanError,
    build_adi_script,
    compare_exports,
    has_export_difference,
)
from proteus89_mcp.sdf import SdfPart, parse_sdf

FIXTURE = Path(__file__).parent / "fixtures" / "minimal.sdf"


def _base():
    return parse_sdf(FIXTURE.read_text(encoding="utf-8"))


def _with_value(netlist, reference: str, value: str):
    changed = copy.deepcopy(netlist)
    old = changed.parts[reference]
    changed.parts[reference] = SdfPart(reference, old.device, value, dict(old.properties), old.extras)
    return changed


def _with_property(netlist, reference: str, key: str, value: str):
    changed = copy.deepcopy(netlist)
    old = changed.parts[reference]
    props = dict(old.properties)
    props[key] = value
    changed.parts[reference] = SdfPart(reference, old.device, old.value, props, old.extras)
    return changed


def test_guard_adds_component_identity_fields() -> None:
    baseline = _base()
    plan = build_adi_script({"R1": {"VALUE": "2k"}}, baseline, strong=True)
    assert 'IF REF="R1" AND DEVICE="RES" AND VALUE="1k" AND PACKAGE="RES40"' in plan["text"]
    assert ' VALUE="2k"' in plan["text"]
    assert plan["filters"]["R1"]["fields"] == ["REF", "DEVICE", "VALUE", "PACKAGE"]
    assert plan["optional_guard_fields_used"] is True
    fallback = build_adi_script({"R1": {"VALUE": "2k"}}, baseline, strong=False)
    assert 'IF REF="R1" AND DEVICE="RES"' in fallback["text"]
    assert fallback["filters"]["R1"]["fields"] == ["REF", "DEVICE"]


def test_guard_refuses_unknown_reference() -> None:
    with pytest.raises(IsolationPlanError, match="not present in the baseline"):
        build_adi_script({"U1": {"VALUE": "x"}}, _base(), strong=True)


def test_guard_omits_wildcard_bearing_value() -> None:
    baseline = _with_value(_base(), "R1", "1*")
    plan = build_adi_script({"R1": {"VALUE": "2k"}}, baseline, strong=True)
    assert 'VALUE=' not in plan["text"].split("\n")[0]
    assert any(item["field"] == "VALUE" and "wildcard" in item["reason"]
               for item in plan["filters"]["R1"]["omitted"])
    assert "DEVICE" in plan["filters"]["R1"]["fields"]
    assert "PACKAGE" in plan["filters"]["R1"]["fields"]


def test_exact_requested_diff_verifies() -> None:
    before = _base()
    after = _with_value(before, "R1", "2k")
    report = compare_exports(before, after, {"R1": {"VALUE": "2k"}})
    assert report["verified"] is True
    assert report["mismatches"] == []
    assert report["unexpected_changes"] == []
    assert report["unexpected_references"] == []
    assert report["topology_unchanged"] is True
    assert report["any_differences"] is True
    assert report["changed_parts"] == [{
        "reference": "R1", "expected": True, "only_requested_fields_changed": True,
        "changes": [{"reference": "R1", "field": "value", "before": "1k", "after": "2k"}],
    }]
    assert report["parts_checked"] == len(before.parts)
    assert report["baseline_counts"] == report["counts"] == before.counts


def test_unintended_reference_value_change_is_detected() -> None:
    before = _base()
    after = _with_value(_with_value(before, "R1", "2k"), "C1", "2u")
    report = compare_exports(before, after, {"R1": {"VALUE": "2k"}})
    assert report["verified"] is False
    assert report["unexpected_references"] == ["C1"]
    assert {"reference": "C1", "field": "value", "before": "1u", "after": "2u"} in report["unexpected_changes"]
    assert report["mismatches"] == []
    assert report["any_differences"] is True


def test_unrequested_property_change_on_target_is_detected() -> None:
    before = _base()
    after = _with_property(_with_value(before, "R1", "2k"), "R1", "EID", "CHANGED")
    report = compare_exports(before, after, {"R1": {"VALUE": "2k"}})
    assert report["verified"] is False
    assert report["unexpected_references"] == ["R1"]
    assert any(change["field"] == "property:EID" for change in report["unexpected_changes"])


def test_requested_property_change_is_allowed() -> None:
    before = _base()
    after = _with_property(before, "R1", "TOLERANCE", "1%")
    report = compare_exports(before, after, {"R1": {"TOLERANCE": "1%"}})
    assert report["verified"] is True
    assert report["changed_parts"][0]["changes"] == [{
        "reference": "R1", "field": "property:TOLERANCE", "before": None, "after": "1%",
    }]


def test_unchanged_target_is_not_verified() -> None:
    before = _base()
    report = compare_exports(before, copy.deepcopy(before), {"R1": {"VALUE": "2k"}})
    assert report["verified"] is False
    assert report["mismatches"] == [{
        "reference": "R1", "property": "VALUE", "expected": "2k", "actual": "1k",
    }]
    assert report["any_differences"] is False
    assert report["topology_unchanged"] is True


def test_topology_change_is_detected_even_when_target_matches() -> None:
    before = _base()
    after = _with_value(before, "R1", "2k")
    after.nets[0].name = "RENAMED_NET"
    report = compare_exports(before, after, {"R1": {"VALUE": "2k"}})
    assert report["verified"] is False
    assert report["topology_unchanged"] is False
    assert any(change.get("scope") == "document" and change["field"] == "nets"
               for change in report["unexpected_changes"])
    assert report["target_mismatches"] == []


def test_missing_part_after_is_detected() -> None:
    before = _base()
    after = copy.deepcopy(before)
    del after.parts["C1"]
    report = compare_exports(before, after, {"R1": {"VALUE": "2k"}})
    assert report["verified"] is False
    assert report["unexpected_references"] == ["C1"]
    assert report["counts_unchanged"] is False


def test_export_difference_ignores_source_hash_and_encoding() -> None:
    before = _base()
    after = copy.deepcopy(before)
    after.source_sha256 = "different"
    after.encoding = "cp1252"
    assert has_export_difference(before, after) is False
    after = _with_value(before, "R1", "2k")
    assert has_export_difference(before, after) is True
