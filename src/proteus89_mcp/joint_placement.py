"""Single-confirmation placement. Only BC547 can add a missing calibration."""

import json
import re

from . import calibration as cal
from . import calibration_native as native
from . import placement as place
from .device_index import _digest, _encode
from .picker import require
from .project import sha256_file
from .tasks import Journal
from .writer import writer


def _archive(cfg, identity, catalog):
    """A receipt locates a job. Only a current successful task can restore the index."""
    archived = cal._archived_receipt(cfg, identity)
    if not archived:
        return None
    folder, receipt = archived
    job = receipt["job_id"]
    require(isinstance(job, str), "missing calibration job")
    cached = cal._lookup(cfg, identity, archived_job=job)
    require(
        cached["state"] == "hit" and cached["directory"] == str(folder),
        "stale calibration archive",
    )
    _replay_calibration(cfg, identity, catalog, folder, receipt)
    return cached


def _replay_calibration(cfg, identity, catalog, folder, receipt):
    """Check the captured picker, copy, native netlist and verification receipt."""
    capture = json.loads((folder / "capture.json").read_bytes())
    require(
        capture["plan"] == identity
        and capture["job_id"] == receipt["capture_job_id"]
        and cal._folder(cfg, capture["job_id"]) == folder
        and capture["native"] == receipt["native"],
        "calibration capture mismatch",
    )
    native.replay_capture(folder, identity, capture["native"])
    verified = cal._verify(cfg, folder, catalog, identity)
    require(
        _encode(verified) == _encode({key: receipt[key] for key in verified})
        and capture["native"]["saved_sha256"] == verified["project_sha256"],
        "calibration recheck failed",
    )


def _history(cfg, plan):
    digest = _digest(_encode(plan))
    state = cal._local(cfg, "placement/" + digest + ".json")
    # Do not search around a pending dispatch or a damaged index. A saved
    # capture can survive a crash between successful verification and indexing.
    capture, verified = place._history(cfg, state, plan, digest)
    if verified:
        return digest, state, (capture, verified), False
    saved = capture
    for folder in cfg.workspace.iterdir():
        if not re.fullmatch(r"dp-[0-9a-f]{12}", folder.name):
            continue
        path = folder / "receipt.json"
        require(
            path.resolve() == path and cfg.is_allowed(path),
            "redirected placement receipt",
        )
        if not path.exists():
            continue
        require(
            path.is_file() and path.stat().st_size <= 65536, "invalid placement receipt"
        )
        receipt = json.loads(path.read_bytes())
        if receipt["plan"] != plan:
            continue
        job = receipt["job_id"]
        require(
            isinstance(job, str) and folder.name == "dp-" + job[:12],
            "unexpected placement receipt",
        )
        if "capture_job" in receipt["result"]:
            require(not verified, "ambiguous verified placements")
            verified = place._prior(cfg, plan, digest, job, place.TOOL)
        elif not capture:
            capture = place._prior(cfg, plan, digest, job, place.CAPTURE)
        else:
            require(capture["job_id"] == job, "ambiguous saved placements")
    if verified:
        require(
            capture and verified["capture_job"] == capture["job_id"],
            "unlinked verified placement",
        )
    return digest, state, (capture, verified), bool(verified or (capture and not saved))


def _preview(args, allow_desktop, *, prepared=None, auto_calibrate=True):
    cfg, roots, source, model, *target = args
    original = place._source(cfg, source)
    require(
        not auto_calibrate or model == "BC547", "only BC547 supports joint calibration"
    )
    identity, catalog = prepared or cal._prepare(cfg, roots, model)
    require(identity["model"] == model, "wrong calibration identity")
    cached = cal._lookup(cfg, identity)
    require(
        cached["state"] in {"hit", "missing"},
        "review stale or pending calibration before retry",
    )
    action = "reuse"
    if cached["state"] == "missing":
        require(auto_calibrate, "verified calibration required")
        cached = _archive(cfg, identity, catalog)
        action = "restore_index" if cached else "calibrate"
    if cached:
        plan = place._bound_plan(cfg, original, identity, cached, *target)
        _, _, (capture, verified), restore = _history(cfg, plan)
        require(not restore or auto_calibrate, "review archived placement before retry")
        if prepared is not None and verified:
            place.replay_placement(cfg, plan, capture, verified)
    else:
        source_hash = sha256_file(original)
        require(
            source_hash == place.CONTROL_SHA256,
            "missing calibration requires the known Q1 control",
        )
        plan = place._intent(
            cfg, original, source_hash, identity, place.CONTROL, *target
        )
        capture = verified = None
        restore = False
    phase, actions = "place", plan["actions"]
    if verified:
        phase, actions = "reuse_verified", []
    elif capture:
        first = cached["reference"][0]
        phase, actions = (
            "resume_capture",
            actions[actions.index("verify_new_" + first + "2") :],
        )
    joint = {
        "schema": "bc547.joint.v1" if auto_calibrate else "device.cached_placement.v1",
        "allow_desktop": allow_desktop,
        "requires_desktop": not verified,
        "calibration_action": action,
        "calibration_plan": identity,
        "placement": plan,
        "placement_action": phase,
        "restore_placement_index": restore,
        "capture_job_id": capture and capture["job_id"],
        "verified_job_id": verified and verified["job_id"],
        "calibration_steps": identity["actions"] if action == "calibrate" else [action],
        "placement_steps": (["restore_placement_index"] if restore else []) + actions,
    }
    return {
        "executed": False,
        "ready": not cfg.read_only and (allow_desktop or bool(verified)),
        "requires_desktop": joint["requires_desktop"],
        "blocked_by": (
            "read_only"
            if cfg.read_only
            else "desktop_permission"
            if not allow_desktop and not verified
            else None
        ),
        "plan": joint,
        "plan_sha256": _digest(_encode(joint)),
        "previous": verified or capture,
    }


def _complete_calibration(cfg, roots, joint, guard=None):
    identity = joint["calibration_plan"]
    plan = joint["placement"]
    action = joint["calibration_action"]
    if action == "calibrate":
        require(place.win32api.GetSystemMetrics(80) == 1, "requires one display")
        place.winapi.move_pointer(*place.winapi._cursor_point())
        result = cal._calibrate_locked(
            cfg, roots, identity, plan["calibration_sha256"], guard
        )
        return result["cache"]
    cached = plan["calibration"]
    if action == "restore_index":
        require(cal._lookup(cfg, identity)["state"] == "missing", "registry changed")
        cal._atomic(
            cal._entry(cfg, identity),
            {
                "job_id": cached["job_id"],
                "plan_sha256": plan["calibration_sha256"],
            },
        )
    return cached


def _execute(args, joint, digest, guard=None):
    cfg, roots = args[:2]
    journal = Journal(cfg)
    task = journal.start("joint_device_placement")
    action = joint["calibration_action"]
    try:
        journal.mark(task, plan_sha256=digest, stage=action, calibration_action=action)
        if guard is not None:
            guard(task)
        cached = _complete_calibration(cfg, roots, joint, guard)
        journal.mark(task, stage="bind_placement", calibration_job_id=cached["job_id"])
        if guard is not None:
            guard(task)
        bound, identity = place._plan(*args)
        require(
            identity == joint["calibration_plan"] and bound["calibration"] == cached,
            "calibration changed after confirmation",
        )
        # A new calibration produces two previously unknown values. The rest
        # of the placement, including the source bytes, must match exactly.
        expected = dict(joint["placement"])
        if action == "calibrate":
            expected.update(
                calibration=cached, baseline_sdf_sha256=bound["baseline_sdf_sha256"]
            )
        require(bound == expected, "placement changed after confirmation")
        key, state, history, restore = _history(cfg, bound)
        capture, verified = history
        require(
            (capture and capture["job_id"]) == joint["capture_job_id"]
            and restore == joint["restore_placement_index"]
            and (verified and verified["job_id"]) == joint["verified_job_id"],
            "placement history changed",
        )
        journal.mark(
            task,
            stage=joint["placement_action"],
            placement_sha256=key,
            capture_job_id=joint["capture_job_id"],
        )
        if guard is not None:
            guard(task)
        if restore:
            index = {"capture": capture["job_id"]}
            if verified:
                index["verified"] = verified["job_id"]
            cal._atomic(state, index)
        result = place._execute_locked(
            cfg, bound, identity, key, state, expected_history=history, guard=guard
        )
        journal.finish(
            task,
            "succeeded",
            stage="verified",
            placement_job_id=result["job_id"],
            capture_job_id=result["capture_job"],
        )
        return {
            **result,
            "executed": True,
            "joint_job_id": task["job_id"],
            "desktop_started": joint["requires_desktop"],
            "placement_executed": result["executed"],
            "placement_index_restored": restore,
            "calibration_job_id": cached["job_id"],
            "calibration_action": action,
            "plan_sha256": digest,
        }
    except BaseException as exc:
        if journal.current is task:
            journal.finish(
                task,
                "failed",
                error={"type": type(exc).__name__, "message": str(exc)},
                recovery="preview_again_review_pending_before_retry",
            )
        if hasattr(exc, "add_note"):
            exc.add_note(
                f"Joint job {task['job_id']} at {task.get('stage')}. Preview again before retry."
            )
        raise


def place_joint(args, allow_desktop, confirm, expected_plan_sha256):
    require(type(allow_desktop) is bool, "expected explicit desktop permission")
    preview = _preview(args, allow_desktop)
    if not confirm:
        return preview
    require(confirm is True and not args[0].read_only, "writes disabled")
    require(
        preview["plan_sha256"] == expected_plan_sha256, "joint confirmation mismatch"
    )
    require(preview["ready"], "desktop permission required in preview")
    with writer(independent=True):
        require(_preview(args, allow_desktop) == preview, "joint plan changed")
        joint = preview["plan"]
        if (
            joint["calibration_action"] == "reuse"
            and not joint["requires_desktop"]
            and not joint["restore_placement_index"]
        ):
            return {
                **preview["previous"],
                "executed": False,
                "placement_executed": False,
                "placement_index_restored": False,
                "desktop_started": False,
                "calibration_action": "reuse",
                "calibration_job_id": joint["placement"]["calibration"]["job_id"],
                "plan_sha256": expected_plan_sha256,
            }
        return _execute(args, joint, expected_plan_sha256)
