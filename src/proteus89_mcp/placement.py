"""One BC547 on a new copy of the verified Q1 sheet. Never replay a dispatched click."""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

import win32api
from PIL import Image, ImageChops

from . import calibration as cal
from . import calibration_native as native
from . import recovery, winapi
from .controller import Controller
from .device_index import _digest, _encode
from .drawing.base import GRID
from .evidence import snapshot
from .picker import canvas_state, palette_selected, require
from .project import sha256_file
from .tasks import Journal
from .writer import writer

CAPTURE = "place_device_capture"
TOOL = "place_device"


def _coordinate(value):
    try:
        mm = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("expected a decimal coordinate in mm") from exc
    require(
        mm.is_finite()
        and -12 <= mm.as_tuple().exponent <= 4
        and len(mm.as_tuple().digits) <= 18
        and mm.copy_abs() <= 127,
        "outside sheet",
    )
    numerator, denominator = mm.as_integer_ratio()
    raw, fraction = divmod(numerator * 100000, denominator)
    require(not fraction and raw % GRID == 0, "expected 2.54 mm grid")
    return raw


def _target(ref, x_mm, y_mm, sheet, angle, existing):
    require(
        type(sheet) is int and sheet == 0 and type(angle) is int and angle == 0,
        "only sheet 0 and default orientation are verified",
    )
    require(
        isinstance(ref, str) and re.fullmatch("Q[1-9]", ref), "expected Q1 through Q9"
    )
    require(ref != existing["reference"], "reference already present")
    x, y = _coordinate(x_mm), _coordinate(y_mm)
    # Reserve a ten-grid perimeter for the preview, body and labels.
    require(abs(x) <= 40 * GRID and abs(y) <= 25 * GRID, "outside usable sheet")
    dx, dy = x - existing["anchor"]["x"], y - existing["anchor"]["y"]
    require(max(abs(dx), abs(dy)) >= 16 * GRID, "overlaps reserved Q1 area")
    return {"reference": ref, "x_10nm": x, "y_10nm": y, "sheet": sheet, "angle": angle}


# Only this known Q1 control may be requested before calibration exists.
CONTROL_SHA256 = "aedb009964b02a22a3777afff5c1bce5814194d1c8a23547613f80c22fd67873"
CONTROL = {"reference": "Q1", "anchor": {"unit": "10nm", "x": 508000, "y": 1016000}}


def _source(cfg, source):
    original = cfg.resolve(source, must_exist=True)
    require(
        original.suffix.lower() == ".pdsprj"
        and ".invalid" not in original.name.lower(),
        "expected a trusted project",
    )
    return original


def _plan(cfg, roots, source, model, ref, x_mm, y_mm, sheet, angle):
    original = _source(cfg, source)
    identity, _ = cal._prepare(cfg, roots, model)
    cached = cal._lookup(cfg, identity)
    return _bound_plan(
        cfg, original, identity, cached, ref, x_mm, y_mm, sheet, angle
    ), identity


def _same_control(original, calibrated):
    """Compare a fresh Q1 save to the pinned control, including every ZIP member."""
    import io
    import struct
    from zipfile import ZipFile

    if _digest(original) != CONTROL_SHA256:
        return False
    with ZipFile(io.BytesIO(original)) as old, ZipFile(io.BytesIO(calibrated)) as new:
        names = old.namelist()
        if names != new.namelist() or old.comment != new.comment:
            return False
        for name in names:
            if old.getinfo(name).file_size != new.getinfo(name).file_size:
                return False
            if name not in {"ROOT.DSN", "PROJECT.XML"} and old.read(name) != new.read(
                name
            ):
                return False

        # The two 32-bit words are CREATED and MODIFIED in this exact 8.9
        # control. Check the matching XML attribute before normalizing MODIFIED.
        def payload(archive):
            dsn = archive.read("ROOT.DSN")
            xml = archive.read("PROJECT.XML")
            created, modified = struct.unpack_from("<II", dsn, 173)
            marker = f'MODIFIED="{modified}"'.encode("ascii")
            require(
                modified >= created
                and xml.count(marker) == 1
                and xml.count(f'CREATED="{created}"'.encode("ascii")) == 1,
                "Q1 DSN and XML timestamps disagree",
            )
            return dsn[:177] + dsn[181:], xml.replace(marker, b'MODIFIED=""')

        return payload(old) == payload(new)


def _bound_plan(cfg, original, identity, cached, *target):
    require(
        cached["state"] == "hit" and "native_place" in cached["capabilities"],
        "verified BC547 calibration required",
    )
    evidence = Path(cached["directory"])
    baseline = json.loads((evidence / "verified.json").read_bytes())
    original_hash = sha256_file(original)
    same = original_hash == baseline["project_sha256"]
    if (
        not same
        and original_hash == CONTROL_SHA256
        and baseline["anchor"] == CONTROL["anchor"]
    ):
        calibrated = (evidence / "Circuit.pdsprj").read_bytes()
        same = _digest(calibrated) == baseline["project_sha256"] and _same_control(
            original.read_bytes(), calibrated
        )
    require(
        baseline["reference"] == "Q1"
        and baseline["anchor"] == CONTROL["anchor"]
        and same
        and sha256_file(evidence / "native.sdf") == baseline["sdf_sha256"],
        "only the verified Q1 sheet or an identical copy is supported",
    )
    return {
        **_intent(cfg, original, original_hash, identity, baseline, *target),
        "calibration": cached,
        "baseline_sdf_sha256": baseline["sdf_sha256"],
    }


def _intent(cfg, original, original_hash, identity, baseline, *target):
    return {
        "schema": 1,
        "model": identity["model"],
        "package": identity["package"],
        "candidate_id": identity["candidate_id"],
        "build": identity["build"],
        "calibration_sha256": _digest(_encode(identity)),
        "source": str(original),
        "source_sha256": original_hash,
        "target": _target(*target, baseline),
        "workspace": str(cfg.workspace),
        "output": "dp-<job>/Circuit.pdsprj",
        "actions": [
            "copy",
            "select_existing_BC547",
            "place_once",
            "save_native",
            "verify_new_Q2",
            "rename_new_reference_if_needed",
            "reopen",
            "compare_logical_sdf",
        ],
    }


def _points(frame, target):
    """Measure the 254 x 177.8 mm full-page frame, including its centre marker."""
    require(frame.size in ((1550, 996), (1550, 997)), "unexpected desktop geometry")
    r, g, b = frame.crop((216, 179, 1530, 947)).split()
    mask = ImageChops.darker(
        b.point(lambda v: 255 if v == 192 else 0),
        ImageChops.lighter(r, g).point(lambda v: 255 if v == 0 else 0),
    )
    box = mask.getbbox()
    require(box, "missing page frame")
    left, top, right, bottom = box
    width, height = right - left - 1, bottom - top - 1
    require(1068 <= width <= 1072 and 747 <= height <= 751, "unexpected sheet scale")
    for edge in (
        (left, top, right, top + 1),
        (left, bottom - 1, right, bottom),
        (left, top, left + 1, bottom),
        (right - 1, top, right, bottom),
    ):
        band = mask.crop(edge)
        require(
            band.histogram()[255] >= max(band.size) * 0.98, "incomplete sheet border"
        )
    cx, cy = left + width / 2, top + height / 2
    require(
        mask.crop(
            (round(cx) - 6, round(cy) - 6, round(cx) + 7, round(cy) + 7)
        ).histogram()[255]
        >= 20,
        "missing sheet origin",
    )
    x, y = target["x_10nm"] // GRID, target["y_10nm"] // GRID
    # Arm away from Q1. The clipped clearance area must also stay on the sheet.
    options = [a for a in (x - 14, x + 14) if abs(a) <= 40]
    arm = max(
        options,
        key=lambda a: min(abs(a - 2), abs(x - 2)) if (a - 2) * (x - 2) > 0 else 0,
    )

    def point(col):
        return round(216 + cx + col * width / 100), round(179 + cy - y * height / 70)

    return point(arm), point(x)


def _capture(con, folder, plan, stage):
    project = folder / "Circuit.pdsprj"
    native._private_temp(folder)
    with project.open("xb") as dst:
        dst.write(Path(plan["source"]).read_bytes())
    require(
        sha256_file(project) == plan["source_sha256"], "source changed while copying"
    )
    stage("open_copy")
    pid = native._open(con, project)
    token, entry = native._frame(con, folder, "entry")
    _points(entry, plan["target"])
    con.hover(token, 500, 121, settle_ms=350)
    token, im = native._frame(con, folder, "opened")
    _points(im, plan["target"])
    require(
        palette_selected(im, plan["model"]) and not canvas_state(im),
        "expected the existing BC547 selection",
    )
    # Reuse the verified component-mode icon. Do not open a second picker.
    with Image.open(Path(plan["calibration"]["directory"]) / "palette.png") as known:
        icon = (19, 225, 34, 240)

        def yellow(frame):
            return (
                frame.crop(icon)
                .convert("RGB")
                .getchannel("B")
                .point(lambda v: 255 if v < 100 else 0)
            )

        require(
            ImageChops.difference(yellow(known), yellow(im)).histogram()[255] <= 3
            and im.getpixel((26, 230)) in {(252, 206, 57), (255, 231, 73)},
            "component tool icon not recognized",
        )
    stage("select_component_mode")
    con.click(token, 26, 230, dwell_ms=120)
    # The toolbar changes tint while the pointer remains on the button.
    token, _ = native._frame(con, folder, "tool-hover")
    con.hover(token, 500, 121, settle_ms=320)

    def locate(frame):
        require(
            frame.getpixel((13, 190)) == (226, 240, 248)
            and frame.getpixel((13, 220)) in {(176, 208, 226), (199, 225, 240)},
            "component mode not active",
        )
        return _points(frame, plan["target"])

    stage("preview")
    preview = native._place(con, folder, plan, stage, locate=locate)
    stage("save")
    native._owned(con, project)
    con.save()
    saved = sha256_file(project)
    native._close(con)
    require(
        saved != plan["source_sha256"] and saved == sha256_file(project),
        "native save failed",
    )
    return {"pid": pid, "preview": preview, "sha256": saved}


def _run(cfg, plan, digest, identity, tool, operation):
    require(
        not Controller._open_proteus_processes(),
        "close existing Proteus sessions first",
    )
    require(
        winapi.dpi_info()["system_dpi"] == 120 and win32api.GetSystemMetrics(80) == 1,
        "requires one 125% display",
    )
    check = native.startup_check(identity)
    require(check["ready"], f"startup blocked before launch: {check}")
    # Test the current position before opening the editor. An exclusive desktop
    # can allow screenshots while rejecting even a same-position cursor call.
    winapi.move_pointer(*winapi._cursor_point())
    con = Controller(cfg)
    journal = Journal(cfg)
    task = journal.start(tool)
    job = task["job_id"]
    folder = cfg.workspace / ("dp-" + job[:12])

    def stage(name):
        journal.mark(task, stage=name, plan_sha256=digest, directory=str(folder))

    try:
        require(
            folder.resolve() == folder and cfg.is_allowed(folder),
            "unsafe output directory",
        )
        folder.mkdir(exist_ok=False)
        stage("prepare")
        result = operation(con, folder, plan, stage)
        require(
            not Controller._open_proteus_processes()
            and sha256_file(Path(plan["source"])) == plan["source_sha256"]
            and cal._lookup(cfg, identity) == plan["calibration"],
            "source, session or calibration changed",
        )
        cal._atomic(
            folder / "receipt.json", {"job_id": job, "plan": plan, "result": result}
        )
        files = snapshot(
            cfg,
            [
                folder / "Circuit.pdsprj",
                folder / "receipt.json",
                *folder.glob("*.png"),
                *folder.glob("*.sdf"),
            ],
        )
        require(
            files[(folder / "Circuit.pdsprj").relative_to(cfg.workspace).as_posix()]
            == result["sha256"],
            "output changed",
        )
        if tool == TOOL:
            require(
                files.get(
                    (folder / "native.sdf")
                    .resolve()
                    .relative_to(cfg.workspace)
                    .as_posix()
                )
                == result["netlist"]["sha256"],
                "netlist changed",
            )
        finished = journal.finish(
            task,
            "succeeded",
            stage="captured" if tool == CAPTURE else "verified",
            files=files,
        )
        require(journal.check(finished)["state"] == "current", "evidence changed")
        return {
            "job_id": job,
            "directory": str(folder),
            "stage": finished["stage"],
            **result,
        }
    except BaseException as exc:
        observed = recovery.inspect_failure(con)
        outcome = native.cleanup(con, folder)
        if journal.current is task:
            error = {"type": type(exc).__name__, "message": str(exc)}
            failure = recovery.bundle(cfg, task, outcome, error, observed)
            journal.finish(
                task, "failed", error=error, cleanup=outcome, failure_bundle=failure
            )
        if hasattr(exc, "add_note"):
            exc.add_note(f"Job {job}, stage {task.get('stage')}, cleanup {outcome}")
        raise


def _prior(cfg, plan, digest, job, tool):
    journal = Journal(cfg)
    task = journal.read(job)
    require(
        task
        and task["tool"] == tool
        and task["state"] == "succeeded"
        and task["plan_sha256"] == digest
        and journal.check(task)["state"] == "current",
        "placement task is pending, failed or stale; review its evidence",
    )
    folder = cfg.workspace / ("dp-" + job[:12])
    require(
        folder.resolve() == folder and task["directory"] == str(folder),
        "unexpected task folder",
    )
    required = ["receipt.json", "Circuit.pdsprj", "committed.png"]
    required += (
        ["preview.png", "palette.png"]
        if tool == CAPTURE
        else ["reopened.png", "native.sdf"]
    )
    for name in required:
        require(
            (folder / name).resolve().relative_to(cfg.workspace).as_posix()
            in task["files"],
            "incomplete placement evidence",
        )
    receipt = json.loads((folder / "receipt.json").read_bytes())
    require(
        receipt["job_id"] == job
        and receipt["plan"] == plan
        and receipt["result"]["sha256"] == sha256_file(folder / "Circuit.pdsprj"),
        "receipt mismatch",
    )
    return {
        "job_id": job,
        "directory": str(folder),
        "stage": task["stage"],
        **receipt["result"],
    }


def _history(cfg, state, plan, digest):
    if not state.exists():
        return None, None
    data = json.loads(state.read_bytes())
    require(
        isinstance(data, dict) and set(data) in ({"capture"}, {"verified", "capture"}),
        "unresolved placement; review prior task before retry",
    )
    capture = _prior(cfg, plan, digest, data["capture"], CAPTURE)
    result = None
    if "verified" in data:
        result = _prior(cfg, plan, digest, data["verified"], TOOL)
        require(result["capture_job"] == capture["job_id"], "capture linkage mismatch")
    return capture, result


def place_device(
    cfg,
    roots,
    source,
    model,
    reference,
    x_mm,
    y_mm,
    *,
    sheet=0,
    angle=0,
    confirm=False,
    expected_plan_sha256=None,
    capture_only=False,
    from_capture=None,
    auto_calibrate=False,
    allow_desktop=False,
):
    args = (cfg, tuple(roots), source, model, reference, x_mm, y_mm, sheet, angle)
    if auto_calibrate is True:
        from .joint_placement import place_joint

        require(
            not capture_only and from_capture is None,
            "capture options require a standalone placement",
        )
        return place_joint(args, allow_desktop, confirm, expected_plan_sha256)
    require(auto_calibrate is False and allow_desktop is False, "invalid joint options")
    plan, identity = _plan(*args)
    digest = _digest(_encode(plan))
    state = cal._local(cfg, "placement/" + digest + ".json")
    if not confirm:
        capture, verified = _history(cfg, state, plan, digest)
        return {
            "executed": False,
            "plan": plan,
            "plan_sha256": digest,
            "previous": verified or capture,
        }
    require(confirm is True and not cfg.read_only, "writes disabled")
    require(expected_plan_sha256 == digest, "confirmation mismatch")
    with writer(independent=True):
        require(_plan(*args)[0] == plan, "placement plan changed")
        return _execute_locked(
            cfg, plan, identity, digest, state, capture_only, from_capture
        )


def _execute_locked(
    cfg,
    plan,
    identity,
    digest,
    state,
    capture_only=False,
    from_capture=None,
    *,
    expected_history=None,
):
    saved, verified = _history(cfg, state, plan, digest)
    if expected_history is not None:
        require((saved, verified) == expected_history, "placement history changed")
    if from_capture is not None:
        require(
            saved and saved["job_id"] == from_capture and not capture_only,
            "requested capture unavailable; refusing another placement",
        )
    if verified:
        return {"executed": False, **verified}
    if not saved:
        require(not state.exists(), "unknown placement state")

        def capture(con, folder, plan, stage):
            def checkpoint(name):
                stage(name)
                if name == "commit_once":
                    cal._atomic(state, {"pending": str(folder)})

            return _capture(con, folder, plan, checkpoint)

        saved = _run(cfg, plan, digest, identity, CAPTURE, capture)
        cal._atomic(state, {"capture": saved["job_id"]})
        executed = True
    else:
        executed = False
    if capture_only:
        return {"executed": executed, **saved}
    return _finish(cfg, plan, digest, identity, saved, state)


def _finish(cfg, plan, digest, identity, saved, state):
    from .placement_records import check_addition, prepare_output, verify_sdf

    raw = Path(saved["directory"])
    source = Path(plan["source"]).read_bytes()
    captured = (raw / "Circuit.pdsprj").read_bytes()
    require(_digest(captured) == saved["sha256"], "captured project changed")
    target = plan["target"]
    output = prepare_output(captured, raw / "Circuit.pdsprj", source, plan)
    baseline = Path(plan["calibration"]["directory"]) / "native.sdf"
    require(
        sha256_file(baseline) == plan["baseline_sdf_sha256"], "baseline SDF changed"
    )

    def finish(con, folder, plan, stage):
        project = folder / "Circuit.pdsprj"
        native._private_temp(folder)
        with project.open("xb") as stream:
            stream.write(output)
        require(project.read_bytes() == output, "modified output before reopen")
        with (folder / "committed.png").open("xb") as stream:
            stream.write((raw / "committed.png").read_bytes())
        stage("reopen")
        pid = native._open(con, project)
        _, im = native._frame(con, folder, "reopened")
        stage("logical_sdf")
        sdf = folder / "native.sdf"
        con.export_netlist(str(sdf), include_details=False, direct_file=True)
        native._close(con)
        stage("verify_output")
        require(project.read_bytes() == output, "reopen changed project")
        _, end = _points(im, target)
        require(
            all(
                abs(a - b) <= 2
                for a, b in zip(end, saved["preview"]["end"], strict=True)
            ),
            "sheet position changed on reopen",
        )
        native._check_reopen(folder, plan["model"], end)
        new = check_addition(output, project, source, plan, target["reference"])
        metrics = verify_sdf(baseline, sdf, target["reference"])
        return {
            "capture_job": saved["job_id"],
            "pid": pid,
            "sha256": _digest(output),
            "reference": target["reference"],
            "position_mm": new["position_mm"],
            "angle": new["rotation_deg"],
            "netlist": metrics,
        }

    result = _run(cfg, plan, digest, identity, TOOL, finish)
    cal._atomic(state, {"verified": result["job_id"], "capture": saved["job_id"]})
    return {"executed": True, **result}
