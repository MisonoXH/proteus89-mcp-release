"""One fresh native SDF, ERC and graph from the same reopened 12 MHz chaser."""

from pathlib import Path

from . import capture, graph_native, mcu
from .chaser_review import ARCHIVES, _compare
from .controller import ControllerError
from .drawing.base import WORK
from .erc import read_erc_file
from .evidence import check_snapshot, snapshot
from .native_erc import run_erc
from .project import inspect_project, sha256_file
from .sdf import read_sdf_file

INPUT = next(k for k, v in ARCHIVES.items() if v.mhz == 12)
CONTROL = WORK / "roadmap-0.5.0c" / ARCHIVES[INPUT].reopen
SDF_SHA = "34d73a7f0101e0074a2420457ed4fe5f471d51fdbf887df52c21ab51c2fffdcf"
OUTPUTS = ("native.SDF", "report.txt", "graph.png", "wave.txt")


def _board(cfg, project):
    path, blob, ir, _, graphs = capture._load(cfg, project)
    (graph,) = graphs
    info = {}
    _, kind = capture._program(cfg, path, ir, graph, info, blob)
    if (
        kind != "led"
        or graph.axis != "TIME"
        or info["firmware"]["clock"] != "12MHz"
        or info["firmware"]["sha256"] != mcu.SHA256
    ):
        raise ValueError("expected the 12 MHz P2.hex board")
    return ir, graph, info["firmware"]


def _netlist(cfg, project):
    ir, graph, firmware = _board(cfg, project)
    actual = read_sdf_file(project.parent / "native.SDF")
    reference = read_sdf_file(cfg.resolve(CONTROL / "native.SDF", must_exist=True))
    counts = _compare(ir, actual, firmware)
    if reference.source_sha256 != SDF_SHA or capture.canonical(
        actual
    ) != capture.canonical(reference):
        raise ValueError("native chaser SDF differs from the 12 MHz control")
    return graph, counts


def score(cfg, project):
    job = project.parent
    graph, counts = _netlist(cfg, project)
    rules = read_erc_file(
        job / "report.txt",
        project=project,
        design_title=inspect_project(project)["title"],
    )
    if not rules["passed"]:
        raise ControllerError(
            "Reopened ERC failed", details=dict(stage="erc", erc=rules)
        )
    rows, _ = capture.parse_export((job / "wave.txt").read_bytes(), graph)
    timing = mcu.timing(rows, "12MHz")
    sequence = [
        sum((v["level"] == "1") << i for i, v in enumerate(r["values"])) for r in rows
    ]
    changes = [v for i, v in enumerate(sequence) if not i or v != sequence[i - 1]]
    if changes != [val for i in range(21) for val in (255, 255 ^ (1 << (i % 8)))]:
        raise ValueError("wrong P2 handoff sequence")
    return dict(
        counts=counts,
        erc=rules,
        chaser=timing,
        rows=len(rows),
        raw_sha256=sha256_file(job / "wave.txt"),
        sdf_sha256=sha256_file(job / "native.SDF"),
        screenshot=str(job / "graph.png"),
    )


def run(con, journal, opened, saved):
    cfg = con.settings
    target = con._assert_write_access()
    point = saved.get("checkpoint", {})
    session = opened.get("live_session", {})
    project = target.project_path
    if (
        cfg.read_only
        or not target.owned
        or not target.project_verified
        or not project
        or opened["tool"] != "proteus_open"
        or opened["state"] != "succeeded"
        or session.get("pid") != target.pid
        or session.get("hwnd") != target.hwnd
        or session.get("live_dirty") is not False
        or saved["tool"] != "proteus_save"
        or saved["state"] != "succeeded"
        or not point.get("owned")
        or point.get("before") != INPUT
        or session.get("session_id") == point["session_id"]
        or Path(point["project"]) != project
        or point["after"] != session["project_sha256"]
        or journal.check(saved)["state"] != "current"
        or not project.is_relative_to(cfg.artifact_dir / "designs")
    ):
        raise ValueError("requires a clean reopened copy of the confirmed 12 MHz save")
    job = project.parent
    paths = [job / name for name in OUTPUTS]
    if any(cfg.resolve(p) != p or p.exists() for p in paths):
        raise ValueError("reopened evidence needs fresh output paths")
    inputs = [project, job / mcu.NAME, Path(point["snapshot"]), CONTROL / "native.SDF"]
    files = snapshot(cfg, inputs)
    if sha256_file(project) != point["after"]:
        raise ValueError("saved project changed")
    ir, _, firmware = _board(cfg, project)
    reference = read_sdf_file(CONTROL / "native.SDF")
    if reference.source_sha256 != SDF_SHA:
        raise ValueError("changed 12 MHz reference")
    _compare(ir, reference, firmware)

    def guard():
        graph_native._wait_for_export(con)
        if con._revision_guard:
            con._revision_guard()
        if check_snapshot(cfg, files)["state"] != "current":
            raise ValueError("reopened evidence changed")

    guard()
    rules = run_erc(con, project)
    if not rules["passed"]:
        raise ControllerError(
            "ERC failed before simulation",
            hint="Preserve this raw report. For binary or undecodable text, use a fresh short-path copy.",
            details=dict(stage="erc", erc=rules),
        )
    guard()
    con.export_netlist(str(paths[0]), direct_file=True)
    _netlist(cfg, project)
    guard()
    graph_native._export(con, job)
    con.screenshot("main", str(job / "graph.png"))
    files.update(snapshot(cfg, paths))
    result = score(cfg, project)
    if check_snapshot(cfg, files)["state"] != "current":
        raise ValueError("reopened evidence changed during export")
    return dict(
        verified=True,
        source="native_reopen",
        pid=target.pid,
        save_job_id=saved["job_id"],
        project_sha256=point["after"],
        project_path=str(project),
        **result,
        _files=files,
    )
