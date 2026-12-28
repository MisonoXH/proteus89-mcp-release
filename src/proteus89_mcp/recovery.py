"""Bounded local failure evidence and a single-use cancel for the native compiler."""

import hashlib
import json
import zipfile
from pathlib import Path

from . import winapi as ui
from .controller import ControllerError
from .project import sha256_file


def dialogs(con):
    if not con.target:
        return []
    target = con._require_target()
    found = []
    for w in ui.list_dialogs(target.pid):
        if not w.visible or not w.enabled or w.pid != target.pid:
            continue
        controls = ui.list_controls(w.hwnd, visible_only=True)
        buttons = [
            dict(hwnd=c.hwnd, cid=c.cid, text=c.text[:100])
            for c in controls
            if c.cls == "Button" and c.enabled
        ]
        labels = [c.text[:512] for c in controls if c.cls == "Static" and c.text]
        ids = {b["cid"] for b in buttons}
        cancel = [b["hwnd"] for b in buttons if b["cid"] == 2]
        known = (
            w.cls == "#32770"
            and w.title == "Netlist Compiler"
            and target.owned
            and target.project_verified
            and w.owner == target.hwnd
            and len(cancel) == 1
            and any(
                b["cid"] == 2 and b["text"] in {"取消(&C)", "Cancel", "&Cancel"}
                for b in buttons
            )
            and any(b["cid"] == 2560 and b["text"] == "SDF" for b in buttons)
            and {1, 2, 512, 513, 1025, 1537, 2049, 2560} <= ids
        )
        found.append(
            dict(
                hwnd=w.hwnd,
                owner=w.owner,
                pid=w.pid,
                title=w.title[:256],
                cls=w.cls,
                buttons=buttons[:64],
                messages=labels[:12],
                kind="netlist_compiler" if known else "unknown",
                cancel=cancel[0] if known else None,
            )
        )
    return found


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def inspect_failure(con):
    try:
        return dict(dialogs=dialogs(con))
    except Exception as exc:
        return dict(dialogs=[], observation_error=str(exc)[:512])


def ticket(live, observed):
    windows = observed["dialogs"]
    if (
        not live
        or live.reason
        or not live.digest
        or len(windows) != 1
        or windows[0]["kind"] != "netlist_compiler"
    ):
        return None
    return fingerprint([live.describe(), windows])


def recover(con, live, pending, job_id, confirm=False, expected_sha256=None):
    if con.settings.read_only and confirm:
        raise ValueError("dialog recovery disabled in read-only mode")
    observed = inspect_failure(con)
    signature = ticket(live, observed)
    if not signature or pending.get(job_id) != signature:
        raise ControllerError(
            "Dialog absent, changed or unsupported. No input sent.",
            hint="Inspect the active window. Unknown dialogs require manual review.",
            details=observed,
        )
    item = observed["dialogs"][0]
    if not confirm:
        return dict(
            preview=True,
            action="cancel_netlist_compiler",
            dialog=item,
            dialog_sha256=signature,
        )
    if expected_sha256 != signature:
        raise ControllerError("Dialog preview hash mismatch. No input sent.")
    target = con._require_target()
    if (
        not target.owned
        or target is not live.target
        or not target.project_verified
        or target.project_path != live.path
        or sha256_file(live.path) != live.digest
        or ui.window_info(target.hwnd).enabled
        or ui.find_child_button(item["hwnd"], 2) != item["cancel"]
        or ticket(live, inspect_failure(con)) != signature
    ):
        raise ControllerError("Dialog owner or controls changed. No input sent.")
    pending.pop(job_id)
    live.invalidate(con, live.dirty)
    ui.click_window_message(item["cancel"])
    if not ui.wait_until(
        lambda: (
            (not ui.window_exists(item["hwnd"]) or not ui.is_visible(item["hwnd"]))
            and ui.window_info(target.hwnd).enabled
        ),
        4,
    ):
        raise ControllerError(
            "Cancel dispatched but recovery timed out.",
            hint="Inspect the target. Do not repeat the click.",
        )
    con._require_unblocked_main()
    if dialogs(con):
        raise ControllerError("A new dialog appeared after cancel.")
    return dict(
        preview=False, recovered=True, action="cancel_netlist_compiler", retried=False
    )


def bundle(cfg, task, fields, error, observed):
    """Package only known diagnostic files. Do not copy firmware or arbitrary input."""
    root = cfg.ensure_artifact_dir("failures")
    dest = root / (task["job_id"] + ".zip")
    details = error.get("details") or {}
    sources = {}
    if "simulation_log" in details:
        log = Path(details["simulation_log"])
        sources.update(
            {
                "simulation.json": log,
                "native.SDF": log.with_name("native.SDF"),
                "graph.png": log.with_name("graph.png"),
            }
        )
    if "native_job" in details:
        folder = Path(details["native_job"])
        for name in ("simulation.json", "native.SDF", "graph.png", "selected.txt"):
            sources[name] = folder / name
    for key, label in [
        ("baseline_netlist_path", "before.sdf.txt"),
        ("adi_path", "update.adi"),
    ]:
        if details.get(key):
            sources[label] = Path(details[key])
    for key in ("verification", "rollback"):
        item = details.get(key)
        if isinstance(item, dict) and item.get("netlist_path"):
            sources[key + ".sdf.txt"] = Path(item["netlist_path"])
    files = {}
    skipped = []
    with zipfile.ZipFile(dest, "x", compression=zipfile.ZIP_DEFLATED) as z:
        for name, path in sources.items():
            try:
                if (
                    cfg.resolve(path) != path
                    or not path.is_relative_to(cfg.artifact_dir)
                    or not path.is_file()
                    or path.stat().st_size > 16 * 1024**2
                ):
                    skipped.append(name)
                    continue
                data = path.read_bytes()
            except (ValueError, OSError):
                skipped.append(name)
                continue
            z.writestr(name, data)
            files[name] = hashlib.sha256(data).hexdigest()
        report = dict(
            schema="proteus89.failure.v1",
            task=task,
            outcome=fields,
            error=error,
            desktop=observed,
            files=files,
            omitted=skipped,
        )
        z.writestr(
            "failure.json",
            json.dumps(report, ensure_ascii=False, indent=2, default=str).encode(),
        )
    return dict(path=str(dest), sha256=sha256_file(dest), files=list(files))
