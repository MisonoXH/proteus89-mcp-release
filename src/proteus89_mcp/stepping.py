"""Preview and verify a short, isolated native STEP sequence on calibrated fixtures."""

import hashlib
import json
import shutil
import tempfile
from decimal import Decimal
from pathlib import Path

from . import mcu, reopened, winapi
from .config import Settings
from .controller import Controller, ControllerError
from .discovery import discover_proteus
from .drawing.counter import SOURCE_SHA
from .evidence import snapshot
from .graph_native import _offline, _wait_for_export
from .project import sha256_file
from .step_native import Trial, _write_json, require
from .writer import writer

CASES = {
    "331a5a2f696b917af0aeb3fb5e6a1772acd71f340a85636924bc80bb5240f79b": "555",
    SOURCE_SHA: "Counter",
    reopened.INPUT: "AT89C51",
}


def _plan(cfg, project_path, duration_us, steps):
    if type(duration_us) is not int or duration_us not in (100, 1000):
        raise ValueError("Only 100 or 1000 microseconds are calibrated")
    if type(steps) is not int or not 1 <= steps <= 3:
        raise ValueError("Expected 1 to 3 steps")
    src = cfg.resolve(project_path, must_exist=True)
    if (
        not src.is_relative_to(cfg.workspace)
        or not src.is_file()
        or src.suffix.lower() != ".pdsprj"
        or cfg.workspace / project_path != src
    ):
        raise ValueError("Expected an unredirected workspace .pdsprj")
    digest = sha256_file(src)
    if digest not in CASES:
        raise ValueError(
            "Unsupported project hash. Only calibrated 555, Counter and AT89C51 copies are supported"
        )
    plan = dict(
        case=CASES[digest],
        project_path=str(src),
        project_sha256=digest,
        duration_us=duration_us,
        steps=steps,
        fresh_copy=True,
    )
    inputs = [(src, "Circuit.pdsprj", digest)]
    if digest == reopened.INPUT:
        firmware = src.with_name(mcu.NAME)
        if (
            cfg.resolve(firmware, must_exist=True) != firmware
            or not firmware.is_file()
            or sha256_file(firmware) != mcu.SHA256
        ):
            raise ValueError("Expected calibrated adjacent P2.hex")
        plan.update(firmware_sha256=mcu.SHA256)
        inputs.append((firmware, mcu.NAME, mcu.SHA256))
    plan["plan_sha256"] = hashlib.sha256(
        json.dumps(plan, sort_keys=True).encode()
    ).hexdigest()
    return plan, inputs


def _desktop(cfg):
    _offline()
    install = discover_proteus(cfg.executable)
    if not install or not install.validated or install.file_version != "8.9.28501.0":
        raise ControllerError("STEP requires Proteus 8.9.28501.0")
    if winapi.dpi_info()["system_dpi"] != 120:
        raise ControllerError("STEP requires the calibrated 125% desktop")
    return install.executable


def _session(executable, project, report):
    folder = project.parent
    con = Controller(
        Settings(folder, (folder,), folder / "artifacts", executable=executable)
    )
    try:
        opened = con.open_project(str(project))
        require(
            opened["owned"]
            and opened["project_verified"]
            and opened["project_path"] == str(project),
            "Unverified STEP copy",
        )
        report.update(pid=opened["pid"], hwnd=opened["hwnd"])
        _wait_for_export(con)
        require(
            winapi.dpi_info(opened["hwnd"])["window_dpi"] == 120,
            "Unexpected window DPI",
        )
        begin = [
            e for e in winapi.list_menu_items(opened["hwnd"]) if e.command_id == 563
        ]
        require(
            len(begin) == 1 and begin[0].enabled and begin[0].label == "开始仿真",
            "Unexpected Debug menu, calibrated Chinese UI required",
        )
        plan = report["plan"]
        Trial(con, project, report).execute(
            Decimal(plan["duration_us"]).scaleb(-6).normalize(), plan["steps"]
        )
    finally:
        if con.target and con.target.owned and con.target.project_path == project:
            closed = report["close_result"] = con.close(discard_unsaved=True)
            report["closed"] = (
                closed["closed"]
                and not closed["forced"]
                and not closed["detached"]
                and closed["pid"] == report.get("pid")
            )
    require(
        report["closed"] and report["restored"] and report["steps_passed"],
        "STEP cleanup incomplete",
    )


def _execute(cfg, plan, inputs, exe):
    parent = cfg.artifact_dir / "steps"
    if cfg.resolve(parent) != parent or not parent.is_relative_to(cfg.workspace):
        raise ValueError("STEP evidence must stay in the workspace")
    folder = Path(
        tempfile.mkdtemp(prefix="step-", dir=cfg.ensure_artifact_dir("steps"))
    )
    report = dict(
        plan=plan,
        options={},
        samples=[],
        delta_s=[],
        steps_passed=False,
        restored=False,
        closed=False,
        verified=False,
    )
    paths = []
    try:
        for src, name, digest in inputs:
            copy = folder / name
            with src.open("rb") as source, copy.open("xb") as output:
                shutil.copyfileobj(source, output)
            require(sha256_file(copy) == digest, "STEP input changed during copy")
            paths.extend([src, copy])
        _offline()
        _session(exe, folder / "Circuit.pdsprj", report)
        _offline()
        for src, name, digest in inputs:
            require(
                sha256_file(src) == sha256_file(folder / name) == digest,
                "STEP input changed",
            )
        for sample in report["samples"]:
            frame = folder / (sample["label"] + ".png")
            require(sha256_file(frame) == sample["sha256"], "STEP frame changed")
        report["verified"] = True
    except Exception as exc:
        report["error"] = str(exc)
        if exc.__context__:
            report["prior_error"] = str(exc.__context__)
    finally:
        _write_json(folder / "report.json", report)

    result = dict(
        **plan,
        preview=False,
        directory=str(folder),
        verified=report["verified"],
        restored=report["restored"],
        closed=report["closed"],
        start_ns=report.get("start_ns"),
        end_ns=report.get("end_ns"),
        deltas_ns=[int(Decimal(d).scaleb(9)) for d in report["delta_s"]],
    )
    evidence = [folder / "report.json", *folder.glob("*.png")]
    if (folder / "original.json").is_file():
        evidence.append(folder / "original.json")
    if not report["verified"]:
        result["files"] = snapshot(cfg, evidence)
        raise ControllerError(
            report["error"],
            details=result,
            hint="Check report.json, original.json and the desktop. Do not retry automatically.",
        )
    result["_files"] = snapshot(cfg, [*paths, *evidence])
    return result


def run(
    cfg,
    project_path,
    duration_us=1000,
    steps=1,
    confirm=False,
    expected_plan_sha256=None,
):
    plan, inputs = _plan(cfg, project_path, duration_us, steps)
    if confirm is False:
        return dict(**plan, preview=True)
    if cfg.read_only or confirm is not True:
        raise ControllerError("STEP requires writable mode and explicit confirmation")
    if expected_plan_sha256 != plan["plan_sha256"]:
        raise ValueError("Preview again and confirm the exact plan_sha256")
    with writer():
        try:
            exe = _desktop(cfg)
        except RuntimeError as exc:
            raise ControllerError(str(exc)) from exc
        return _execute(cfg, plan, inputs, exe)
