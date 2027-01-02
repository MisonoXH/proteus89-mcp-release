"""One additional matching part on a copy of a verified single-component sheet."""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import win32api
from PIL import Image, ImageChops

from . import calibration as cal
from . import calibration_native as native
from . import recovery, winapi
from .controller import Controller
from .device_index import _digest, _encode
from .drawing.base import GRID
from .evidence import snapshot
from .passive_calibration import PROFILES
from .picker import canvas_state, moving_preview, palette_selected, require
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
    prefix = existing["reference"][0]
    require(
        prefix in ("Q", "R", "C")
        and isinstance(ref, str)
        and re.fullmatch(prefix + "[1-9]", ref),
        f"expected {prefix}1 through {prefix}9",
    )
    require(ref != existing["reference"], "reference already present")
    x, y = _coordinate(x_mm), _coordinate(y_mm)
    # Reserve a ten-grid perimeter for the preview, body and labels.
    require(abs(x) <= 40 * GRID and abs(y) <= 25 * GRID, "outside usable sheet")
    dx, dy = x - existing["anchor"]["x"], y - existing["anchor"]["y"]
    require(max(abs(dx), abs(dy)) >= 16 * GRID, "overlaps reserved component area")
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


def _same_control(original, calibrated, *, sdf_sha256=None):
    """Compare a fresh Q1 save to the pinned control, including every ZIP member."""
    return _digest(original) == CONTROL_SHA256 and same_native_save(
        original, calibrated, q1_sdf_sha256=sdf_sha256
    )


def native_save_times(dsn, xml):
    """Validate the correlated DSN and XML timestamps on these 8.9 controls."""
    import struct
    from datetime import datetime, timedelta, timezone

    require(len(dsn) >= 181, "truncated native save")
    created, modified = struct.unpack_from("<II", dsn, 173)
    require(
        modified >= created
        and xml.count(f'MODIFIED="{modified}"'.encode("ascii")) == 1
        and xml.count(f'CREATED="{created}"'.encode("ascii")) == 1,
        "DSN and XML timestamps disagree",
    )
    # This control records the save date in UTC+08, including saves just
    # after local midnight. Never mask an arbitrary date field.
    saved = datetime.fromtimestamp(modified, timezone(timedelta(hours=8)))
    require(
        dsn[139:147] == saved.strftime("%y/%m/%d").encode("ascii"),
        "DSN save date disagrees with MODIFIED",
    )
    return created, modified


def same_native_save(original, calibrated, *, q1_sdf_sha256=None):
    """Match every member except the measured, correlated 8.9 save timestamps."""
    with ZipFile(BytesIO(original)) as old, ZipFile(BytesIO(calibrated)) as new:
        names = old.namelist()
        if (
            len(set(names)) != len(names)
            or names != new.namelist()
            or old.comment != new.comment
        ):
            return False
        for name in names:
            if old.getinfo(name).file_size != new.getinfo(name).file_size:
                return False
            if name in {"ROOT.DSN", "PROJECT.XML"} or old.read(name) == new.read(name):
                continue
            # Only the pinned source can use this independently observed
            # CDB and native SDF pair. Do not mask or rewrite any CDB byte.
            if not (
                name == "ROOT.CDB"
                and q1_sdf_sha256 is not None
                and _digest(original) == CONTROL_SHA256
                and cal._observed_q1_pair(new.read(name), q1_sdf_sha256)
            ):
                return False

        def payload(archive):
            dsn = archive.read("ROOT.DSN")
            xml = archive.read("PROJECT.XML")
            _, modified = native_save_times(dsn, xml)
            marker = f'MODIFIED="{modified}"'.encode("ascii")
            return dsn[:139] + dsn[147:177] + dsn[181:], xml.replace(
                marker, b'MODIFIED=""'
            )

        return payload(old) == payload(new)


def _bound_plan(cfg, original, identity, cached, *target):
    spec = PROFILES.get(identity.get("model"))
    first = spec.reference if spec else "Q1"
    capability = "native_calibration" if spec else "native_place"
    require(
        cached["state"] == "hit" and capability in cached["capabilities"],
        "verified calibration required",
    )
    evidence = Path(cached["directory"])
    baseline = json.loads((evidence / "verified.json").read_bytes())
    original_hash = sha256_file(original)
    same = original_hash == baseline["project_sha256"]
    if (
        not spec
        and not same
        and original_hash == CONTROL_SHA256
        and baseline["anchor"] == CONTROL["anchor"]
    ):
        calibrated = (evidence / "Circuit.pdsprj").read_bytes()
        same = _digest(calibrated) == baseline["project_sha256"] and _same_control(
            original.read_bytes(), calibrated, sdf_sha256=baseline["sdf_sha256"]
        )
    require(
        baseline["reference"] == first
        and baseline["anchor"] == CONTROL["anchor"]
        and same
        and sha256_file(evidence / "native.sdf") == baseline["sdf_sha256"],
        f"only the verified {first} sheet or an identical copy is supported",
    )
    if spec:
        require(
            baseline["plan"] == identity
            and identity["package"] == spec.package
            and baseline["pin_source"] == "cdb_and_sdf"
            and baseline["angle"] == 0
            and baseline["mirror"] == {"x": False, "y": False}
            and [(p["name"], p["number"]) for p in baseline["pins"]]
            == [(name, name) for name, _ in spec.pins],
            "passive calibration does not match the source",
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
            "select_existing_" + identity["model"],
            "place_once",
            "save_native",
            "verify_new_" + baseline["reference"][0] + "2",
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
        "expected the calibrated part in the device palette",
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


def _run(cfg, plan, digest, identity, tool, operation, guard=None):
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
        if guard is not None:
            guard(task)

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
        and task["stage"] == ("captured" if tool == CAPTURE else "verified")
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
        ["preview.png", "palette.png", "hover.png"]
        if tool == CAPTURE
        else ["reopened.png", "native.sdf"]
    )
    if tool == CAPTURE:
        required.extend(p.name for p in folder.glob("arm-*.png"))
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
        and not {"job_id", "stage", "directory", "executed"} & receipt["result"].keys()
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


def replay_placement(cfg, plan, saved, result):
    """Recheck a linked native capture and delivery offline, without publishing."""
    from .placement_records import check_addition, prepare_output, verify_sdf

    require(
        saved and result and result["capture_job"] == saved["job_id"],
        "missing or unlinked placement evidence",
    )
    raw = cfg.resolve(saved["directory"], must_exist=True)
    final = cfg.resolve(result["directory"], must_exist=True)
    source = cfg.resolve(plan["source"], must_exist=True).read_bytes()
    baseline = cfg.resolve(plan["calibration"]["directory"]) / "native.sdf"
    target = plan["target"]
    model = plan["model"]

    def frame(folder, name):
        with Image.open(folder / (name + ".png")) as image:
            return image.convert("RGB")

    initial = frame(raw, "palette")
    start, end = _points(initial, target)
    arm = next(
        name for name in ("arm-2", "arm-1", "hover") if (raw / (name + ".png")).exists()
    )
    armed, preview = frame(raw, arm), frame(raw, "preview")
    first, second = canvas_state(armed), canvas_state(preview)
    moving_preview(first, second, start, end)
    require(
        not canvas_state(initial)
        and all(palette_selected(im, model) for im in (initial, armed, preview))
        and _points(preview, target) == (start, end)
        and _encode(saved["preview"])
        == _encode({"start": start, "end": end, "first": first, "second": second}),
        "placement preview changed",
    )
    _, reopened = _points(frame(final, "reopened"), target)
    require(
        all(abs(a - b) <= 2 for a, b in zip(end, reopened, strict=True))
        and sha256_file(raw / "committed.png") == sha256_file(final / "committed.png"),
        "sheet or committed image changed on reopen",
    )
    native._check_reopen(final, model, reopened)
    capture = raw / "Circuit.pdsprj"
    output = final / "Circuit.pdsprj"
    captured, delivered = capture.read_bytes(), output.read_bytes()
    require(
        _digest(captured) == saved["sha256"]
        and _digest(delivered) == result["sha256"]
        and sha256_file(baseline) == plan["baseline_sdf_sha256"],
        "changed placement files",
    )
    rebuilt = prepare_output(captured, capture, source, plan)
    # Different Python versions can compress identical members differently.
    with ZipFile(BytesIO(rebuilt)) as original, ZipFile(BytesIO(delivered)) as actual:
        names = original.namelist()
        require(
            len(names) == len(set(names))
            and names == actual.namelist()
            and original.comment == actual.comment
            and all(original.read(n) == actual.read(n) for n in names),
            "reference edit changed",
        )
    ref = target["reference"]
    added = check_addition(delivered, output, source, plan, ref)
    metrics = verify_sdf(baseline, final / "native.sdf", ref, model=model)
    require(
        metrics == result["netlist"]
        and added["position_mm"] == result["position_mm"]
        and result["angle"] == added["rotation_deg"] == target["angle"] == 0
        and result["reference"] == ref,
        "delivery receipt mismatch",
    )
    return added, metrics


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
    require(model == "BC547" or model in PROFILES, "unsupported placement model")
    args = (cfg, tuple(roots), source, model, reference, x_mm, y_mm, sheet, angle)
    from . import joint_placement as joint

    if auto_calibrate is True:
        require(model == "BC547", "only BC547 supports joint calibration and placement")
        require(
            not capture_only and from_capture is None,
            "capture options require a standalone placement",
        )
        return joint.place_joint(args, allow_desktop, confirm, expected_plan_sha256)
    require(auto_calibrate is False and allow_desktop is False, "invalid joint options")
    plan, identity = _plan(*args)
    # The standalone confirmation never authorizes rebuilding an index. A
    # missing index must not make an archived capture look like a new request.
    digest, state, history, restore = joint._history(cfg, plan)
    require(not restore, "review archived placement before retry")
    if not confirm:
        capture, verified = history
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
        require(
            joint._history(cfg, plan) == (digest, state, history, False),
            "placement history changed",
        )
        return _execute_locked(
            cfg,
            plan,
            identity,
            digest,
            state,
            capture_only,
            from_capture,
            expected_history=history,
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
    guard=None,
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
                    require(not state.exists(), "placement state changed before commit")
                    require(
                        cal._lookup(cfg, identity) == plan["calibration"],
                        "calibration changed before commit",
                    )
                    cal._atomic(state, {"pending": str(folder)})
                elif name == "save":
                    cal._expect_marker(state, {"pending": str(folder)})
                    require(
                        cal._lookup(cfg, identity) == plan["calibration"],
                        "calibration changed before save",
                    )

            result = _capture(con, folder, plan, checkpoint)
            cal._expect_marker(state, {"pending": str(folder)})
            return result

        saved = _run(cfg, plan, digest, identity, CAPTURE, capture, guard)
        cal._expect_marker(state, {"pending": saved["directory"]})
        cal._atomic(state, {"capture": saved["job_id"]})
        executed = True
    else:
        executed = False
    if capture_only:
        return {"executed": executed, **saved}
    return _finish(cfg, plan, digest, identity, saved, state, guard)


def _finish(cfg, plan, digest, identity, saved, state, guard=None):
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
        cal._expect_marker(state, {"capture": saved["job_id"]})
        project = folder / "Circuit.pdsprj"
        native._private_temp(folder)
        with project.open("xb") as stream:
            stream.write(output)
        require(project.read_bytes() == output, "modified output before reopen")
        with (folder / "committed.png").open("xb") as stream:
            stream.write((raw / "committed.png").read_bytes())
        stage("reopen")
        require(
            cal._lookup(cfg, identity) == plan["calibration"],
            "calibration changed before reopen",
        )
        pid = native._open(con, project)
        _, im = native._frame(con, folder, "reopened")
        stage("logical_sdf")
        cal._expect_marker(state, {"capture": saved["job_id"]})
        sdf = folder / "native.sdf"
        con.export_netlist(str(sdf), include_details=False, direct_file=True)
        native._close(con)
        stage("verify_output")
        cal._expect_marker(state, {"capture": saved["job_id"]})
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
        metrics = verify_sdf(baseline, sdf, target["reference"], model=plan["model"])
        return {
            "capture_job": saved["job_id"],
            "pid": pid,
            "sha256": _digest(output),
            "reference": target["reference"],
            "position_mm": new["position_mm"],
            "angle": new["rotation_deg"],
            "netlist": metrics,
        }

    result = _run(cfg, plan, digest, identity, TOOL, finish, guard)
    cal._expect_marker(state, {"capture": saved["job_id"]})
    cal._atomic(state, {"verified": result["job_id"], "capture": saved["job_id"]})
    return {"executed": True, **result}
