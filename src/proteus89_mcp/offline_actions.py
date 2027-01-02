"""Preview and materialize an offline drawing. Only new, private project copies."""

import json
import os
import re
from pathlib import Path

from .calibration import BUILD
from .circuit_builder import (
    checked_layout,
    edit_ir,
    endpoint_names,
    grid_point,
    plan_ir,
    restore_ir,
)
from .device_index import _digest, _encode
from .evidence import snapshot
from .offline_devices import PROFILES, implicit_rails
from .offline_layout import (
    LIMIT,
    MAX_NET_PINS,
    RAILS,
    Branch,
    MultiPoint,
    Rail,
    Tap,
    canonical_connection,
)
from .offline_library import LibraryFiles
from .offline_orientation import OFFLINE_ANGLES
from .offline_records import (
    ControlFiles,
    check_project,
    encode_ir,
    fingerprints,
    legacy_digest,
    load_templates,
    previous_definition_order,
)
from .offline_topology import segment_at
from .picker import Unverified, require
from .tasks import Journal
from .writer import writer

PLACE = "proteus_place_devices"
CONNECT = "proteus_connect_pins"
EDIT = "proteus_edit_devices"
DRAWING_TOOLS = (PLACE, CONNECT, EDIT)
SCHEMA = "proteus89.offline_layout.v1"
PROJECT = "Circuit.pdsprj"
RECEIPT = "design.json"


def _local(cfg, name):
    path = cfg.workspace / name
    require(
        path.resolve() == path and path.is_relative_to(cfg.workspace),
        "redirected layout path",
    )
    return path


def _folder(cfg, digest, *, pending=False):
    require(re.fullmatch("[0-9a-f]{64}", digest), "invalid plan digest")
    return _local(cfg, "ol-" + digest[:20] + (".pending" if pending else ""))


def _read(path):
    require(
        path.resolve() == path and path.is_file() and path.stat().st_size <= 131072,
        "invalid offline artifact",
    )
    return path.read_bytes()


def _task(cfg, job):
    journal = Journal(cfg)
    record = journal.read(job)
    require(
        record
        and record["tool"] in DRAWING_TOOLS
        and record["state"] == "succeeded"
        and record["stage"] == "verified_offline"
        and journal.check(record)["state"] == "current",
        "unknown, incomplete or changed offline task",
    )
    digest = record["plan_sha256"]
    folder = _folder(cfg, digest)
    project, receipt = (folder / name for name in (PROJECT, RECEIPT))
    product = folder.name + "/" + PROJECT
    require(
        record["product"] == product
        and set(record["files"]) == {product, folder.name + "/" + RECEIPT},
        "incomplete offline evidence",
    )
    raw = _read(receipt)
    data = json.loads(raw)
    plan = data["plan"]
    blob = _read(project)
    require(
        data["job_id"] == job
        and data["plan_sha256"] == digest == _digest(_encode(plan))
        and plan["schema"] == SCHEMA
        and plan["build"] == BUILD
        and plan["tool"] == record["tool"]
        and plan["workspace"] == str(cfg.workspace)
        and plan["copy_only"] is True
        and _digest(raw) == record["files"][folder.name + "/" + RECEIPT]
        and _digest(blob) == plan["project_sha256"] == record["files"][product],
        "changed layout receipt or product",
    )
    return (
        data,
        blob,
        restore_ir(plan["layout"], blank_sha256=plan["controls"]["blank_sha256"]),
    )


def _unconnected_inputs(layout):
    """List visible input pins without a physical lead, independent of ERC."""
    inputs = {
        part["reference"] + "." + pin.name
        for part in layout["parts"]
        for pin in PROFILES[part["model"]].pins
        if pin.direction == "input" and not pin.hidden
    }
    for route in layout["routes"]:
        inputs.discard(route["source"])
        inputs.discard(route["target"])
    return sorted(inputs)


def _summary(data):
    plan = data["plan"]
    return {
        "job_id": data["job_id"],
        "plan_sha256": data["plan_sha256"],
        "project_path": str(
            Path(plan["workspace"]) / ("ol-" + data["plan_sha256"][:20]) / PROJECT
        ),
        "project_sha256": plan["project_sha256"],
        "counts": plan["counts"],
        "unconnected_inputs": _unconnected_inputs(plan["layout"]),
        "verification": "offline_readback",
        "native_sdf": "not_run",
        "erc": "not_run",
        "simulation": "not_run",
    }


def _write(path, blob):
    with path.open("xb") as f:
        f.write(blob)
        f.flush()
        os.fsync(f.fileno())
    require(_read(path) == blob, "staged artifact changed")


def _component_state(part, other):
    state = {"value": part["value"], "position_mm": part["position_mm"]}
    # Keep the exact v1 digest for value/position edits at zero degrees.
    if part["rotation_deg"] or other["rotation_deg"]:
        state["rotation_deg"] = part["rotation_deg"]
    return state


def _merge(item):
    if isinstance(item, (Branch, MultiPoint)):
        return list(item.pins)
    if isinstance(item, Tap):
        return [item.pin, item.wire_id]
    if isinstance(item, Rail):
        return [item.pin, item.rail]
    return [item.source, item.target]


def _wire_catalog(draft):
    """Stable source-job handles. Do not expose offsets from any particular save."""
    names = endpoint_names(draft)
    nets = {n["id"]: n for n in draft.sheet_nets}
    result = {}
    for wire in draft.wires:
        source, target = (names[pid] for pid in wire["endpoint_ids"])
        net = nets[wire["net_id"]]
        result[wire["id"]] = {
            "wire_id": wire["id"],
            "source": source,
            "target": target,
            "points_mm": wire["points_mm"],
            "pins": sorted(names[pid] for pid in net["endpoint_ids"]),
            "rail": net["name"],
        }
    return result


def _wire_splits(previous, draft, connections, new_supplies):
    """Verify preserved vertices and the exact requested pin additions before confirmation."""
    old = _wire_catalog(previous)
    new = _wire_catalog(draft)
    by_ends = {(w["source"], w["target"]): w for w in new.values()}
    joints = {grid_point(j["position_mm"]): j["id"] for j in draft.junctions}
    taps = [c for c in connections if isinstance(c, Tap)]
    results = []
    for wid, before in old.items():
        additions = {t.pin for t in taps if old[t.wire_id]["pins"] == before["pins"]}
        additions.update(
            c.pin
            for c in connections
            if isinstance(c, Rail) and c.rail == before["rail"]
        )
        additions.update(
            pin for pin, rail in new_supplies.items() if rail == before["rail"]
        )
        expected = sorted([*before["pins"], *additions])
        require(
            new[wid]["pins"] == expected and new[wid]["rail"] == before["rail"],
            "unexpected change to a source network",
        )
        points = [grid_point(p) for p in before["points_mm"]]
        changes = [t for t in taps if t.wire_id == wid]
        if not changes:
            require(
                all(
                    new[wid][k] == before[k] for k in ("source", "target", "points_mm")
                ),
                "unrequested source wire change",
            )
            continue
        changes.sort(key=lambda t: segment_at(points, t.junction.native()))
        sections, leads = [], []
        current = before["source"]
        for t in changes:
            xy = t.junction.native()
            node = joints[xy]
            sections.append(by_ends[current, node])
            lead = by_ends[t.pin, node]
            leads.append(
                {
                    "pin": t.pin,
                    "junction_id": node,
                    "position_mm": lead["points_mm"][-1],
                    "lead_wire_id": lead["wire_id"],
                }
            )
            current = node
        sections.append(by_ends[current, before["target"]])
        # Drop only the inserted contact points. All former bends must survive.
        restored = [sections[0]["points_mm"][0]]
        for section in sections:
            restored.extend(section["points_mm"][1:-1])
        restored.append(sections[-1]["points_mm"][-1])
        require(restored == before["points_mm"], "source polyline changed during split")
        results.append(
            {
                "before": before,
                "section_wire_ids": [w["wire_id"] for w in sections],
                "taps": leads,
                "pins_after": expected,
            }
        )
    return results


class OfflineActions:
    def __init__(self, cfg, calibration_root, *, allow_copies=False):
        require(
            cfg.workspace.resolve() == cfg.workspace
            and cfg.workspace.is_dir()
            and cfg.artifact_dir == _local(cfg, ".proteus-mcp")
            and cfg.resolve(cfg.artifact_dir) == cfg.artifact_dir,
            "use an existing workspace with local tasks",
        )
        self.cfg = cfg
        self.root = (
            calibration_root
            if isinstance(calibration_root, (ControlFiles, LibraryFiles))
            else ControlFiles(calibration_root, portable=False)
        )
        self.enabled = allow_copies is True and not cfg.read_only
        if self.enabled and isinstance(self.root, LibraryFiles):
            require(
                not cfg.workspace.is_relative_to(self.root.directory),
                "choose an output workspace outside the library directory",
            )

    def capabilities(self):
        blank, templates, missing = load_templates(self.root, PROFILES)
        details = {}
        if isinstance(self.root, LibraryFiles):
            details["template_source"] = "local_library"
        elif self.root.portable:
            details["control_files"] = self.root.inventory()
        return {
            "build": BUILD,
            "copy_enabled": self.enabled,
            "desktop_required": False,
            **details,
            "devices": {
                k: {
                    "package": PROFILES[k].package,
                    "value": PROFILES[k].value,
                    "value_format": PROFILES[k].value_format,
                    "reference_prefix": PROFILES[k].reference[0],
                    "default_angle": PROFILES[k].default_angle,
                    "supported_angles_deg": list(OFFLINE_ANGLES[k]),
                    "pin_offsets_mm": {
                        p.name: [p.x / 100000, p.y / 100000]
                        for p in PROFILES[k].pins
                        if not p.hidden
                    },
                    "pins": [
                        {
                            "name": p.name,
                            "number": p.number,
                            "direction": p.direction,
                            "hidden": p.hidden,
                        }
                        for p in PROFILES[k].pins
                    ],
                    **(
                        {"reserved_bounds_mm": [v * 2.54 for v in PROFILES[k].bounds]}
                        if PROFILES[k].bounds
                        else {}
                    ),
                }
                for k in templates
            },
            "missing_calibrations": missing,
            "controls": fingerprints(templates, blank),
            "limits": {
                "parts": LIMIT,
                "automatic_layout": True,
                "grid_mm": 2.54,
                "sheet": 0,
                "angle_convention": "absolute counterclockwise degrees about the anchor",
                "pin_offsets_frame": "device local, before rotation",
                "pin_address": "reference.full_name or reference.unique_package_number, visible pins only",
                "max_abs_mm": [101.6, 63.5],
                "min_separation_one_axis_mm": 40.64,
                "compact_pair": "LED-RED exactly 30.48 mm left of a 0 degree 330 ohm RES",
                "max_bends": 2,
                "junctions": True,
                "pins_per_junction": 3,
                "max_pins_per_signal_net": MAX_NET_PINS,
                "tap_source": "source_job_id and wire_id from proteus_task_status, strictly inside a segment",
                "automatic_junctions": True,
                "rails": list(RAILS),
                "same_rail_merges": True,
                "max_abs_rail_anchor_mm": [96.52, 55.88],
                "max_wires_including_branch_arms": LIMIT,
            },
        }

    def _source(self, job):
        data, blob, draft = _task(self.cfg, job)
        plan = data["plan"]
        blank, templates, missing = load_templates(
            self.root, [c["device"] for c in draft.components]
        )
        require(
            not missing and fingerprints(templates) == plan["controls"],
            "missing source controls",
        )
        expected, counts = encode_ir(blank, templates, draft)
        require(
            counts == plan["counts"]
            and (
                expected == blob
                or previous_definition_order(blank, templates, draft) == blob
                or legacy_digest(blank, templates, draft) == plan["project_sha256"]
            ),
            "cannot reproduce offline source",
        )
        # For an old layout only the authenticated logical draft is reused.
        # New previews and publication always go through the current encoder.
        return data, draft

    def status(self, job_id):
        task = Journal(self.cfg).read(job_id)
        require(task and task["tool"] in DRAWING_TOOLS, "expected offline drawing task")
        result = {"task": task, "evidence": Journal(self.cfg).check(task)}
        if (
            task["state"] == "succeeded"
            and task["stage"] == "verified_offline"
            and result["evidence"]["state"] == "current"
        ):
            data, blob, draft = _task(self.cfg, job_id)
            result["wires"] = list(_wire_catalog(draft).values())
            result["unconnected_inputs"] = _unconnected_inputs(data["plan"]["layout"])
            try:
                check_project(blob, data["plan"]["layout"])
            except Unverified as exc:
                result["record_check"] = {"state": "failed", "reason": str(exc)}
            else:
                result["record_check"] = {"state": "verified_offline"}
        return result

    def _prepare(
        self, tool, devices, connections, source_job_id, edits, reroute_attached
    ):
        cfg = self.cfg
        require(
            (
                tool == EDIT
                and source_job_id
                and edits
                and not devices
                and not connections
            )
            or (
                not edits
                and reroute_attached is False
                and (
                    (tool == PLACE and devices)
                    or (
                        tool == CONNECT
                        and source_job_id
                        and connections
                        and not devices
                    )
                )
            ),
            "expected a placement, connection or explicit offline edit",
        )
        source, previous = (
            self._source(source_job_id) if source_job_id is not None else (None, None)
        )
        models = {p.model for p in devices}
        if previous is not None:
            models.update(c["device"] for c in previous.components)
        blank, templates, missing = load_templates(self.root, models)
        controls = fingerprints(templates, blank)
        blank_sha256 = controls["blank_sha256"]
        if source:
            prior = source["plan"]["controls"]
            require(
                blank_sha256 == prior["blank_sha256"]
                and all(
                    controls["devices"].get(k) == v for k, v in prior["devices"].items()
                ),
                "source controls changed during preview",
            )
        if tool == EDIT:
            draft, conflicts = edit_ir(
                previous,
                edits,
                reroute_attached=reroute_attached,
                blank_sha256=blank_sha256,
            )
        else:
            draft, conflicts = plan_ir(
                devices, connections, source=previous, blank_sha256=blank_sha256
            )
        if conflicts or missing:
            return {
                "ready": False,
                "blocked_by": "invalid_layout",
                "executed": False,
                "desktop_started": False,
                "conflicts": conflicts,
                "missing_calibrations": missing,
                "plan": None,
                "plan_sha256": None,
                "previous": None,
            }, None
        layout = checked_layout(draft, blank_sha256=blank_sha256)
        blob, counts = encode_ir(blank, templates, draft)
        refs = {p["reference"]: p["model"] for p in layout["parts"]}
        connections = [canonical_connection(item, refs) for item in connections]
        plan = {
            "schema": SCHEMA,
            "build": BUILD,
            "tool": tool,
            "workspace": str(cfg.workspace),
            "source": {
                k: _summary(source)[k]
                for k in ("job_id", "plan_sha256", "project_sha256")
            }
            if source
            else None,
            "controls": controls,
            "copy_only": True,
            "requires_desktop": False,
            "output": "ol-<plan-prefix>/" + PROJECT,
            "project_sha256": _digest(blob),
            "layout": layout,
            "counts": counts,
            "added_references": [p.reference for p in devices],
            "merges": [_merge(w) for w in connections],
            "nets_before": source["plan"]["layout"]["nets"] if source else [],
        }
        hidden = implicit_rails(layout["parts"])
        if hidden:
            plan["implicit_power_pins"] = hidden
        if previous is not None and tool != EDIT:
            added = {
                k: v
                for k, v in hidden.items()
                if k.partition(".")[0] in plan["added_references"]
            }
            splits = _wire_splits(previous, draft, connections, added)
            if splits:
                plan["wire_splits"] = splits
        if draft.terminals or hidden:
            names = endpoint_names(draft)
            plan["power_nets_before"] = (
                source["plan"].get("power_nets", {}) if source else {}
            )
            plan["power_nets"] = {
                n["name"]: sorted(names[pid] for pid in n["endpoint_ids"])
                for n in draft.sheet_nets
                if n["power"] or n["ground"]
            }
        if tool == EDIT:
            plan["reroute_attached"] = reroute_attached
            plan["component_changes"] = [
                {
                    "reference": a["reference"],
                    "before": _component_state(a, b),
                    "after": _component_state(b, a),
                }
                for a, b in zip(previous.components, draft.components, strict=True)
                if a != b
            ]
            plan["route_changes"] = [
                {
                    "source": route["source"],
                    "target": route["target"],
                    "before_mm": a["points_mm"],
                    "after_mm": b["points_mm"],
                }
                for route, a, b in zip(
                    layout["routes"], previous.wires, draft.wires, strict=True
                )
                if a != b
            ]
        digest = _digest(_encode(plan))
        folder, pending = _folder(cfg, digest), _folder(cfg, digest, pending=True)
        require(not pending.exists(), "review interrupted layout before writing")
        if draft.wires and any(cfg.workspace.glob("ol-*.pending")):
            # A change to physical record order must not bypass an interrupted
            # publication of this same request under its former digest.
            old_plan = dict(plan, project_sha256=legacy_digest(blank, templates, draft))
            old_digest = _digest(_encode(old_plan))
            require(
                not _folder(cfg, old_digest, pending=True).exists(),
                "review interrupted layout before writing",
            )
        # A valid earlier RC receipt may have the same records with its two
        # definitions reversed. Reuse only an existing verified product. Never
        # let the older digest authorize publication of different bytes.
        exists = folder.exists()
        earlier = previous_definition_order(blank, templates, draft)
        if earlier is not None:
            alternative = dict(plan, project_sha256=_digest(earlier))
            alternate_digest = _digest(_encode(alternative))
            require(
                not _folder(cfg, alternate_digest, pending=True).exists(),
                "review interrupted layout before writing",
            )
            alternate_folder = _folder(cfg, alternate_digest)
            if not exists and alternate_folder.exists():
                require(check_project(earlier, layout) == counts, "invalid old layout")
                folder, digest, plan = alternate_folder, alternate_digest, alternative
                blob, exists = earlier, True
        prior = None
        if exists:
            job = json.loads(_read(folder / RECEIPT))["job_id"]
            saved, old, _ = _task(cfg, job)
            require(
                saved["plan_sha256"] == digest and old == blob,
                "changed or conflicting prior result",
            )
            prior = _summary(saved)
        return {
            "ready": self.enabled,
            "blocked_by": None if self.enabled else "read_only",
            "executed": False,
            "desktop_started": False,
            "previous": prior,
            "unconnected_inputs": _unconnected_inputs(layout),
            "circuit_ir": draft.to_dict(),
            "plan": plan,
            "plan_sha256": digest,
            "requires_write": prior is None,
            "project_path": str(folder / PROJECT),
            "conflicts": [],
            "missing_calibrations": {},
        }, blob

    def call(
        self,
        tool,
        *,
        devices=(),
        connections=(),
        source_job_id=None,
        edits=(),
        reroute_attached=False,
        confirm=False,
        expected_plan_sha256=None,
    ):
        require(
            type(confirm) is bool and confirm == (expected_plan_sha256 is not None),
            "confirm and expected_plan_sha256 must be supplied together",
        )
        args = (tool, devices, connections, source_job_id, edits, reroute_attached)
        view, blob = self._prepare(*args)
        if not confirm:
            return view
        require(self.enabled, "offline copy creation is read_only")
        require(
            view["ready"] and expected_plan_sha256 == view["plan_sha256"],
            "invalid or changed plan",
        )
        with writer(independent=True):
            current, candidate = self._prepare(*args)
            require(
                current == view and candidate == blob,
                "layout changed under writer lock",
            )
            if view["previous"]:
                return {**view["previous"], "executed": False, "desktop_started": False}
            return self._publish(view, blob)

    def _publish(self, view, blob):
        cfg = self.cfg
        plan, digest = view["plan"], view["plan_sha256"]
        folder, stage = _folder(cfg, digest), _folder(cfg, digest, pending=True)
        journal = Journal(cfg)
        task = journal.start(plan["tool"])
        data = {"job_id": task["job_id"], "plan_sha256": digest, "plan": plan}
        try:
            journal.mark(
                task, stage="stage_copy", plan_sha256=digest, directory=folder.name
            )
            stage.mkdir()
            _write(stage / PROJECT, blob)
            _write(stage / RECEIPT, _encode(data))
            require(
                check_project(_read(stage / PROJECT), plan["layout"]) == plan["counts"],
                "staged project mismatch",
            )
            if plan["source"]:
                prior, _ = self._source(plan["source"]["job_id"])
                require(
                    prior["plan_sha256"] == plan["source"]["plan_sha256"],
                    "changed input project",
                )
            _, templates, missing = load_templates(
                self.root, plan["controls"]["devices"]
            )
            require(
                not missing and fingerprints(templates) == plan["controls"],
                "controls changed during staging",
            )
            journal.mark(task, stage="publish")
            require(
                _folder(cfg, digest) == folder
                and not folder.exists()
                and _folder(cfg, digest, pending=True) == stage,
                "conflicting publication",
            )
            stage.rename(folder)
            files = snapshot(cfg, [folder / PROJECT, folder / RECEIPT])
            require(
                files
                == {
                    folder.name + "/" + PROJECT: _digest(blob),
                    folder.name + "/" + RECEIPT: _digest(_encode(data)),
                },
                "changed final project or receipt",
            )
            journal.finish(
                task,
                "succeeded",
                stage="verified_offline",
                files=files,
                product=folder.name + "/" + PROJECT,
            )
            return {**_summary(data), "executed": True, "desktop_started": False}
        except BaseException as exc:
            if journal.current is task:
                journal.finish(
                    task,
                    "failed",
                    error=str(exc),
                    recovery="review_staged_copy",
                    pending=stage.name,
                )
            raise
