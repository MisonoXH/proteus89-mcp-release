"""Explicit, on-demand calibration of a single approved device on an empty copy."""

from __future__ import annotations

import json
import os
import re
import struct
from pathlib import Path
from uuid import uuid4

from . import passive_calibration, recovery, winapi
from .controller import Controller
from .device_definitions import _candidates, extract_project
from .device_index import _digest, _encode, _read_source, open_catalog
from .device_library import _check_index
from .device_selection import resolve_candidate
from .discovery import discover_proteus
from .drawing.base import EMPTY, HASHES
from .evidence import snapshot
from .picker import require
from .project import sha256_file
from .tasks import Journal
from .writer import writer

BUILD = "8.9.28501.0"
TOOL = "device_calibration"
PINS = [("B", "2"), ("C", "1"), ("E", "3")]
SCHEMA = 1


def _local(cfg, relative):
    root = cfg.workspace.resolve()
    path = root / ".proteus-mcp" / "calibration" / relative
    require(
        path.resolve() == path and cfg.is_allowed(path) and path.is_relative_to(root),
        "redirected calibration path",
    )
    return path


def _atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix("." + uuid4().hex + ".tmp")
    data = _encode(value)
    try:
        with temp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        require(temp.read_bytes() == data, "cache verification failed")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _folder(cfg, job):
    # Keep the path passed to this legacy application short. Never reuse a folder.
    require(
        isinstance(job, str) and re.fullmatch("[0-9a-f]{32}", job), "invalid capture id"
    )
    path = cfg.workspace / ("dc-" + job[:12])
    require(path.resolve() == path and cfg.is_allowed(path), "redirected trial folder")
    return path


def _system_library(catalog, library):
    files = catalog.manifest["files"]
    path = Path(library).with_name("SYSTEM.LIB")
    require(str(path) in files, "missing SYSTEM.LIB beside the selected device library")
    data = _read_source(path, files)
    require(
        data.startswith(b"SYMBOL LIBRARY\x1a\0") and len(data) >= 160,
        "invalid SYSTEM.LIB",
    )
    fmt, capacity, count = struct.unpack_from("<IIH", data, 16)
    require(
        fmt == 0x100190 and count <= capacity and 160 + 80 * capacity <= len(data),
        "unrecognized system library",
    )
    rows = [
        i
        for i in range(160, 160 + 80 * count, 80)
        if data[i : i + 64].rstrip(b"\0") == b"$MKRORIGIN"
    ]
    require(len(rows) == 1, "missing or ambiguous $MKRORIGIN")
    pos = struct.unpack_from("<I", data, rows[0] + 64)[0]
    require(
        160 + 80 * capacity <= pos <= len(data) - 4
        and 4 <= struct.unpack_from("<I", data, pos)[0] <= len(data) - pos,
        "invalid $MKRORIGIN bounds",
    )
    index = path.with_suffix(".IDX")
    require(str(index) in files, "missing SYSTEM.IDX")
    _check_index(
        _read_source(index, files),
        [data[i + 68 : i + 72] for i in range(160, 160 + 80 * count, 80)],
        header=b"SYMBOL LIBRARY INDEX\x1a".ljust(32, b"\0"),
    )
    return {p.name: files[str(p)] for p in (path, index)}


def _bc547(cfg, catalog):
    model = "BC547"
    # Do not prefilter by library/package: an additional same-name record
    # must still stop the unattended picker, even with a different package.
    choice = resolve_candidate(catalog, model)
    require(
        choice["state"] == "resolved",
        f"unresolved BC547 selection: {choice['state']}",
    )
    [(hit, definition)] = _candidates(cfg, catalog, {model})[model.casefold()]
    require(
        hit["candidate_id"] == choice["selection"]["candidate_id"]
        and hit["model"] == model
        and Path(hit["library"]).name.upper() == "BIPOLAR.LIB"
        and hit["index"] == "checked"
        and hit["packages"] == ["TO92/18"]
        and definition.defaults.get("PACKAGE") == "TO92/18"
        and definition.defaults.get("PRIMITIVE") == "ANALOGUE,NPN"
        and not definition.device.get("PINOUT")
        and definition.variants == 0
        and [(p.name, p.number) for p in definition.pins] == PINS,
        "unexpected BC547 library definition",
    )
    return hit, definition, {}


def _prepare(cfg, roots, model):
    install = discover_proteus(cfg.executable)
    require(install and install.file_version == BUILD, "unsupported Proteus build")
    require(
        model == "BC547" or model in passive_calibration.PROFILES,
        "unsupported calibration model",
    )
    catalog = open_catalog(cfg, roots, build=BUILD)
    if model == "BC547":
        hit, definition, extra = _bc547(cfg, catalog)
    else:
        hit, definition, extra = passive_calibration.select(cfg, catalog, model)
    source = cfg.resolve(EMPTY, must_exist=True)
    require(sha256_file(source) == HASHES[EMPTY], "empty control changed")
    plan = {
        "schema": SCHEMA,
        "build": BUILD,
        "executable": str(install.executable),
        "model": model,
        "library": hit["library"],
        "candidate_id": hit["candidate_id"],
        "package": definition.defaults["PACKAGE"],
        **extra,
        "definition_sha256": _digest(definition.body),
        "system_sha256": _system_library(catalog, hit["library"]),
        "source": str(source),
        "source_sha256": HASHES[EMPTY],
        "directory": str(cfg.workspace / "dc-<job>"),
        "temporary": "private_per_job",
        "artifacts": str(cfg.artifact_dir),
        "actions": [
            "pick_exact",
            *(["inset_edge_row_if_needed", "verify_package_preview"] if extra else []),
            "verify_moving_preview",
            "place_once",
            "save_copy",
            "reopen",
            "export_logical_sdf",
            "verify",
            "cache",
        ],
    }
    return plan, catalog


def _entry(cfg, plan):
    return _local(cfg, "devices/" + plan["candidate_id"] + ".json")


def _pending(cfg, plan):
    return _local(cfg, "pending/" + plan["candidate_id"] + ".json")


def _expect_marker(path, expected):
    require(
        path.resolve() == path
        and path.is_file()
        and path.stat().st_size <= 4096
        and json.loads(path.read_bytes()) == expected,
        "device transaction marker changed",
    )


def _check_pending(cfg, plan, job, digest):
    _expect_marker(_pending(cfg, plan), {"job_id": job, "plan_sha256": digest})
    require(not _entry(cfg, plan).exists(), "calibration index changed")


def _archived_receipt(cfg, identity):
    """A missing index is not permission to repeat a previous capture."""
    found = None
    for folder in cfg.workspace.iterdir():
        if not re.fullmatch(r"dc-[0-9a-f]{12}", folder.name):
            continue
        report = folder / "verified.json"
        require(
            report.resolve() == report and cfg.is_allowed(report), "redirected receipt"
        )
        if not report.exists():
            require(
                not (folder / "capture.json").exists()
                and not (folder / "committed.png").exists(),
                "review incomplete calibration capture",
            )
            continue
        require(report.is_file() and report.stat().st_size <= 65536, "invalid receipt")
        receipt = json.loads(report.read_bytes())
        require(
            isinstance(receipt, dict)
            and isinstance(receipt.get("plan"), dict)
            and isinstance(receipt["plan"].get("candidate_id"), str),
            "invalid calibration archive",
        )
        if receipt["plan"]["candidate_id"] != identity["candidate_id"]:
            continue
        require(receipt["plan"] == identity, "review stale calibration archive")
        require(found is None, "ambiguous calibration archives")
        found = folder, receipt
    return found


def _lookup(cfg, plan, *, archived_job=None):
    path = _entry(cfg, plan)
    pending = _pending(cfg, plan)
    if pending.exists():
        return {"state": "review_required", "pending": str(pending)}
    if archived_job is None and not path.exists():
        return {"state": "missing"}
    try:
        digest = _digest(_encode(plan))
        if archived_job is None:
            require(
                path.is_file() and path.stat().st_size < 4096, "invalid registry entry"
            )
            entry = json.loads(path.read_bytes())
            require(entry["plan_sha256"] == digest, "plan changed")
            job = entry["job_id"]
        else:
            require(not path.exists(), "calibration registry changed")
            job = archived_job
        require(isinstance(job, str), "invalid job id")
        journal = Journal(cfg)
        task = journal.read(job)
        require(
            task["state"] == "succeeded"
            and task["tool"] == TOOL
            and task["plan_sha256"] == digest,
            "unverified task",
        )
        folder = _folder(cfg, task.get("capture_job_id", job))
        report = folder / "verified.json"
        required = {
            (folder / n).resolve().relative_to(cfg.workspace).as_posix()
            for n in (
                "verified.json",
                "capture.json",
                "Circuit.pdsprj",
                "native.sdf",
                "selected.png",
                "preview.png",
                "committed.png",
                "reopened.png",
            )
        }
        # Replay can choose a newer arm frame. Do not trust images added
        # after the verified capture was published.
        required.update(
            item.resolve().relative_to(cfg.workspace).as_posix()
            for item in folder.glob("*.png")
        )
        require(
            required <= task["files"].keys()
            and journal.check(task)["state"] == "current",
            "calibration evidence changed or missing",
        )
        receipt = json.loads(report.read_bytes())
        require(
            receipt["job_id"] == job
            and receipt["plan"] == plan
            and receipt["verified"] is True,
            "invalid calibration receipt",
        )
        return {
            "state": "hit",
            "job_id": job,
            "directory": str(folder),
            "capabilities": ["native_place"]
            if plan["model"] == "BC547"
            else ["native_calibration"],
            "reference": receipt["reference"],
        }
    except (OSError, KeyError, TypeError, ValueError, RecursionError) as exc:
        return {"state": "stale", "reason": str(exc)}


def _observed_q1_pair(cdb, sdf_sha256):
    """Exact native Q1 capture 1e2f294e. The differing bytes remain opaque."""
    return (
        len(cdb) == 270
        and _digest(cdb)
        == "1438929093d00092fdeca2436c878016e6b3707f6c7ed201ca3a1d147e5a34a0"
        and sdf_sha256
        == "776f6b60b8a2d4dfe0e9c350157440ef717a5b61b5d0a9461d5271d030fdb306"
    )


def _compact_pins(project, result, device, item, netlist):
    """One unconnected Q1 with a zero-length CDB pin list. Never infer a writing template."""
    from .graph_records import _members
    from .pdsprj_reader import _read_circuit_bytes

    blob = project.read_bytes()
    require(
        _digest(blob) == result["project_sha256"], "project changed during verification"
    )
    ir = _read_circuit_bytes(blob, project)
    require(
        len(ir.components) == len(ir.flat_parts) == 1
        and not (ir.wires or ir.terminals or ir.junctions or ir.annotations or ir.pins)
        and [s["name"] for s in ir.sheets] == ["CCT000", "__DEFAULT__"]
        and [(r["kind"], r["component_id"]) for r in ir.unknown_records]
        == [("component_without_cdb_pin_list", item["id"])]
        and [(d.get("component_id"), d["message"]) for d in ir.diagnostics]
        == [(item["id"], "missing, ambiguous or incompatible symbol pin layout")],
        "unrecognized compact project",
    )
    component = ir.components[0]
    require(
        component["object_index"] == 1
        and component["reference"] == item["reference"] == "Q1"
        and component["device"] == component["value"] == "BC547"
        and component["pin_refs"] == [0, 0, 0]
        and component["properties"] == device["defaults"]
        and not device["device_attributes"].get("PINOUT"),
        "compact component identity mismatch",
    )
    _, cdb = _members(blob)
    _, empty_cdb = _members(EMPTY.read_bytes())
    props = component["properties_raw"].encode("ascii")
    # Check the entire observed one-instance layout, including zero CDB pins.
    # A truncated, nonempty or differently structured list must not pass here.
    require(
        len(cdb) == 194 + len(props) + 5
        and cdb[:92] == empty_cdb[:92]
        and struct.unpack_from("<5I", cdb, 92) == (1, 1, 2, 0, 1)
        and cdb[112:115] == b"\x02Q1"
        and (
            struct.unpack_from("<13I", cdb, 115)
            == (0, 0, 1, 0xFFFFFFFF, 1, 1, 1, 1, 1, 1, 0, 0, 0)
            or _observed_q1_pair(cdb, netlist.source_sha256)
        )
        and cdb[167:190] == b"\x02Q1\x05BC547\x05BC547\x07TO92/18"
        and struct.unpack_from("<I", cdb, 190)[0] == len(props) + 5
        and cdb[194:] == props + bytes(5),
        "unrecognized compact CDB",
    )
    pins = device["symbol_pins"]
    part = netlist.parts["Q1"]
    require(
        [(p["name"], p["number"]) for p in pins] == PINS
        and all(p["direction"] == "passive" for p in pins)
        and part.device == part.value == "BC547"
        and part.properties.get("PACKAGE") == item["package"]
        and part.properties.get("EID") == "1"
        and len({n.name for n in netlist.nets}) == 3
        and {(e.reference, e.section, e.pin) for n in netlist.nets for e in n.pins}
        == {("Q1", "PS", name) for name, _ in PINS},
        "unverified compact symbol or SDF endpoints",
    )
    return pins


def _verify(cfg, folder, catalog, plan):
    project = folder / "Circuit.pdsprj"
    sdf = folder / "native.sdf"
    result = extract_project(cfg, project, catalog, sdf_path=sdf)
    require(
        list(result["devices"]) == [plan["model"]],
        "unexpected project contents",
    )
    device = result["devices"][plan["model"]]
    passive = plan["model"] in passive_calibration.PROFILES
    require(
        device["count"] == 1
        and device["match"]["state"] in {"identical", "corroborated"}
        and (
            passive
            or [c["candidate_id"] for c in device["match"]["candidates"]]
            == [plan["candidate_id"]]
        ),
        "wrong embedded definition",
    )
    item = device["instances"][0]
    require(
        item["sheet"] == 0
        and item["angle"] == 0
        and item["mirror"] == {"x": False, "y": False}
        and not item["unit"]
        and item["package"] == plan["package"],
        "unverified unit, orientation or package",
    )
    from .sdf import read_sdf_file

    netlist = read_sdf_file(sdf)
    require(
        list(netlist.parts) == [item["reference"]]
        and len(netlist.nets) == (2 if passive else 3)
        and all(len(n.pins) == 1 and not n.terminals for n in netlist.nets)
        and netlist.source_sha256 == result["sdf_sha256"],
        "unexpected logical netlist",
    )
    compact = bool(result["diagnostics"] or result["unknown_records"])
    if passive:
        pins = passive_calibration.verify(project, result, plan, netlist)
    elif compact:
        pins = _compact_pins(project, result, device, item, netlist)
    else:
        pins = item["pins"]
        require(
            item["pins_checked"]
            and [(p["name"], p["number"]) for p in pins] == PINS
            and not any(p["hidden"] for p in pins)
            and item["sdf"]["state"] == "checked"
            and len(item["sdf"]["parts"]) == 1
            and not set(device["limitations"]) - {"template_unverified"},
            "unverified BC547 pins or logical SDF",
        )
    return {
        "reference": item["reference"],
        "anchor": item["anchor"],
        "angle": item["angle"],
        "mirror": item["mirror"],
        "project_sha256": result["project_sha256"],
        "sdf_sha256": result["sdf_sha256"],
        "evidence_id": result["evidence_id"],
        "match": device["match"]["state"],
        "pins": pins,
        "pin_source": "embedded_symbol_and_sdf" if compact else "cdb_and_sdf",
        "template_readable": not compact
        and "read_clean_template" in device["capabilities"],
    }


def _publish(cfg, plan, catalog, digest, journal, task, folder, captured, native):
    job = task["job_id"]
    project = folder / "Circuit.pdsprj"
    capture = folder / "capture.json"
    if plan["model"] in passive_calibration.PROFILES and "capture_job_id" not in task:
        from .calibration_native import replay_capture

        # Capture coordinates are tuples in memory and JSON arrays on disk.
        # Replay the durable record, just as a later offline review would.
        stored = json.loads(capture.read_bytes())
        require(
            stored["job_id"] == job
            and stored["plan"] == plan
            and _encode(stored["native"]) == _encode(native),
            "passive capture changed before replay",
        )
        replay_capture(folder, plan, stored["native"])
    verified = _verify(cfg, folder, catalog, plan)
    require(native["saved_sha256"] == verified["project_sha256"], "saved copy changed")
    receipt = {
        "verified": True,
        "plan": plan,
        "job_id": job,
        "capture_job_id": task.get("capture_job_id", job),
        "native": native,
        **verified,
    }
    _check_pending(cfg, plan, receipt["capture_job_id"], digest)
    _atomic(folder / "verified.json", receipt)
    files = snapshot(
        cfg,
        [
            project,
            folder / "native.sdf",
            capture,
            folder / "verified.json",
            *folder.glob("*.png"),
        ],
    )
    require(
        captured.items() <= files.items(), "native capture changed before publication"
    )
    for name, key in (
        ("Circuit.pdsprj", "project_sha256"),
        ("native.sdf", "sdf_sha256"),
    ):
        relative = (folder / name).resolve().relative_to(cfg.workspace).as_posix()
        require(files.get(relative) == verified[key], "verified evidence changed")
    finished = journal.finish(task, "succeeded", files=files, stage="verified")
    require(
        journal.check(finished)["state"] == "current",
        "evidence changed before publication",
    )
    _check_pending(cfg, plan, receipt["capture_job_id"], digest)
    _atomic(_entry(cfg, plan), {"job_id": job, "plan_sha256": digest})
    _expect_marker(
        _pending(cfg, plan),
        {"job_id": receipt["capture_job_id"], "plan_sha256": digest},
    )
    _pending(cfg, plan).unlink()
    cached = _lookup(cfg, plan)
    require(cached["state"] == "hit", "cache readback failed")
    return {
        "executed": True,
        "cache": cached,
        "verified": True,
        "files": len(files),
    }


def review_capture(cfg, roots, job_id, expected_plan_sha256, *, model="BC547"):
    """Recheck a finished native capture after an offline verification failure. No PDS."""
    from .calibration_native import replay_capture

    require(not cfg.read_only, "writes disabled")
    with writer(independent=True):
        plan, catalog = _prepare(cfg, roots, model)
        digest = _digest(_encode(plan))
        require(digest == expected_plan_sha256, "capture plan changed")
        journal = Journal(cfg)
        previous = journal.read(job_id)
        require(
            previous
            and previous["tool"] == TOOL
            and previous["state"] == "failed"
            and previous["stage"] == "verify"
            and previous["plan_sha256"] == digest
            and journal.check(previous)["state"] == "current",
            "expected an intact post-capture verification failure",
        )
        pending = _pending(cfg, plan)
        require(
            json.loads(pending.read_bytes())
            == {"job_id": job_id, "plan_sha256": digest},
            "pending placement mismatch",
        )
        folder = _folder(cfg, job_id)
        capture = folder / "capture.json"
        require(
            previous["directory"] == str(folder)
            and not (folder / "verified.json").exists()
            and snapshot(
                cfg,
                [
                    folder / "Circuit.pdsprj",
                    folder / "native.sdf",
                    capture,
                    *folder.glob("*.png"),
                ],
            )
            == previous["files"],
            "capture file set changed",
        )
        record = json.loads(capture.read_bytes())
        require(
            record["job_id"] == job_id and record["plan"] == plan, "capture mismatch"
        )
        native = record["native"]
        replay_capture(folder, plan, native)
        task = journal.start(TOOL)
        try:
            journal.mark(
                task,
                stage="offline_review",
                plan_sha256=digest,
                directory=str(folder),
                capture_job_id=job_id,
            )
            result = _publish(
                cfg,
                plan,
                catalog,
                digest,
                journal,
                task,
                folder,
                previous["files"],
                native,
            )
            return {**result, "desktop_started": False, "capture_job_id": job_id}
        except BaseException as exc:
            if journal.current is task:
                journal.finish(task, "failed", error={"message": str(exc)})
            raise


def _run(cfg, roots, plan, digest, guard=None):
    from .calibration_native import calibrate, cleanup

    require(
        not Controller._open_proteus_processes(),
        "close existing Proteus sessions before confirming",
    )
    require(
        winapi.dpi_info()["system_dpi"] == 120, "requires the validated 125% desktop"
    )
    con = Controller(cfg)
    journal = Journal(cfg)
    task = journal.start(TOOL)
    job = task["job_id"]
    folder = _folder(cfg, job)

    def stage(name):
        journal.mark(task, stage=name, plan_sha256=digest, directory=str(folder))
        if guard is not None:
            guard(task)
        if name == "commit_once":
            require(
                _lookup(cfg, plan)["state"] == "missing", "calibration state changed"
            )
            _atomic(_pending(cfg, plan), {"job_id": job, "plan_sha256": digest})
        elif name in {"save", "reopen", "logical_sdf"}:
            _check_pending(cfg, plan, job, digest)

    try:
        folder.mkdir(parents=True, exist_ok=False)
        stage("prepare")
        project = folder / "Circuit.pdsprj"
        with project.open("xb") as dst:
            dst.write(Path(plan["source"]).read_bytes())
        require(sha256_file(project) == plan["source_sha256"], "copy source changed")
        native = calibrate(con, folder, plan, stage)
        # Preserve the native evidence before offline interpretation so a parser
        # mismatch can be investigated without another placement or export.
        capture = folder / "capture.json"
        _atomic(capture, {"plan": plan, "job_id": job, "native": native})
        captured = snapshot(
            cfg, [project, folder / "native.sdf", capture, *folder.glob("*.png")]
        )
        journal.mark(task, stage="verify", files=captured)
        if guard is not None:
            guard(task)
        current, catalog = _prepare(cfg, roots, plan["model"])
        require(
            current == plan and not Controller._open_proteus_processes(),
            "inputs changed or PDS still running",
        )
        return _publish(
            cfg, plan, catalog, digest, journal, task, folder, captured, native
        )
    except BaseException as exc:
        observed = recovery.inspect_failure(con)
        outcome = cleanup(con, folder)
        if journal.current is task:
            error = {"type": type(exc).__name__, "message": str(exc)}
            failure = recovery.bundle(cfg, task, outcome, error, observed)
            journal.finish(
                task, "failed", error=error, cleanup=outcome, failure_bundle=failure
            )
        if hasattr(exc, "add_note"):
            exc.add_note(
                f"Job {job}, stage {task.get('stage')}, evidence {folder}, cleanup {outcome}"
            )
        raise


def _calibrate_locked(cfg, roots, plan, digest, guard=None):
    from .calibration_native import startup_check

    check = startup_check(plan)
    require(check["ready"], f"startup blocked before launch: {check}")
    return _run(cfg, roots, plan, digest, guard)


def _standalone_cache(cfg, plan):
    cached = _lookup(cfg, plan)
    if cached["state"] == "missing" and _archived_receipt(cfg, plan):
        return {
            "state": "review_required",
            "reason": (
                "missing calibration index; review the joint restore preview"
                if plan["model"] == "BC547"
                else "missing passive calibration index; review archived evidence before retry"
            ),
        }
    return cached


def calibrate_device(
    cfg, roots, model="BC547", *, confirm=False, expected_plan_sha256=None
):
    """Preview is read-only. A hit or a stale confirmation never dispatches UI input."""
    roots = tuple(roots)
    plan, _ = _prepare(cfg, roots, model)
    digest = _digest(_encode(plan))
    cached = _standalone_cache(cfg, plan)
    if confirm:
        require(confirm is True and not cfg.read_only, "writes disabled")
        require(expected_plan_sha256 == digest, "confirmation does not match preview")
    if not confirm or cached["state"] == "hit":
        return {
            "executed": False,
            "preview": not confirm,
            "plan": plan,
            "plan_sha256": digest,
            "cache": cached,
            "requires_desktop": cached["state"] == "missing",
        }
    with writer(independent=True):
        fresh, _ = _prepare(cfg, roots, model)
        require(fresh == plan, "plan changed while waiting for writer")
        current = _standalone_cache(cfg, plan)
        if current["state"] == "hit":
            return {"executed": False, "cache": current}
        require(
            cached["state"] == current["state"] == "missing",
            "review pending or stale calibration before retry",
        )
        return _calibrate_locked(cfg, roots, plan, digest)
