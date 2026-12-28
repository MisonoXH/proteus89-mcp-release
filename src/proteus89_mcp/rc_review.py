"""Bounded RC acceptance using archived native exports and simulation time."""

import hashlib
import json
import math

from . import capture
from .controller import ControllerError
from .drawing.trace_records import AREA, RC
from .evidence import check_snapshot, snapshot
from .pdsprj_reader import read_circuit_ir
from .project import sha256_file
from .sdf import read_sdf_file
from .validation import validate_circuit

INPUT = "f4a445bc4108a3cd0f59d8b4f23b1a9874abc930a72ea9fa58aad56678fd723d"
ARCHIVE = "a30a53c30a63094c12f52a0fdff9d8999ea37fc69e311db23fc40a57ef8dd2cf"
PLAN = RC(1000, 10000, 5)


def crossing(pairs, level, rising):
    hits = []
    for (t, a), (u, b) in zip(pairs, pairs[1:]):
        if a < level <= b if rising else a > level >= b:
            hits.append(t + (u - t) * (level - a) / (b - a))
    if len(hits) != 1:
        raise ValueError("expected exactly one threshold crossing")
    return hits[0]


def evaluate(rc, wave):
    samples = wave["samples"]
    a = rc.volts
    tau = rc.tau
    vin = [(float(r["sample_time"]), r["values"]["VIN"]) for r in samples]
    vc = [(float(r["sample_time"]), r["values"]["VC"]) for r in samples]
    rise = crossing(vin, a / 2, True)
    fall = crossing(vin, a / 2, False)
    peak = max(y for _, y in vc)
    charge = crossing(vc, a * (1 - math.exp(-1)), True) - rise
    discharge = crossing(vc, peak / math.e, False) - fall

    def step(t):
        return -math.expm1(-max(0, t) / tau)

    err = max(abs(v - a * (step(t - rise) - step(t - fall))) for t, v in vc)
    failed = (
        abs(rise / tau - 0.1) > 0.005
        or abs(fall / tau - 6.1) > 0.005
        or any(not 0 <= v <= a * 1.00001 for _, v in vin)
        or not 0.99 * a < peak <= a * 1.001
        or vc[-1][1] > 0.01 * a
        or max(abs(charge / tau - 1), abs(discharge / tau - 1)) > 0.03
        or err > 0.02 * a
    )
    return dict(
        passed=not failed,
        expected_s=tau,
        charge_s=charge,
        discharge_s=discharge,
        step_up_s=rise,
        step_down_s=fall,
        peak_V=peak,
        max_error_V=err,
        final_V=vc[-1][1],
    )


def measure_rc(rc, wave):
    result = evaluate(rc, wave)
    if not result.pop("passed"):
        raise ValueError("RC waveform differs from the specified circuit")
    return result


def evaluate_page(page):
    rows = page["rows"]
    if (
        page["axis"] != "TIME"
        or page["axis_unit"] != "s"
        or [(c["column"], c["unit"]) for c in page["channels"]]
        != [("VIN", "V"), ("VC", "V")]
        or page["offset"] != 0
        or len(rows) != page["total"]
        or not rows
        or float(rows[0]["x"]) != 0
        or not math.isclose(float(rows[-1]["x"]), PLAN.span)
        or any(float(a["x"]) >= float(b["x"]) for a, b in zip(rows, rows[1:]))
    ):
        raise ValueError("expected a complete RC TIME export")
    samples = []
    for row in rows:
        vin, vc = row["values"]
        if not all(math.isfinite(x) for x in (float(row["x"]), vin, vc)):
            raise ValueError("non-finite RC sample")
        samples.append(dict(sample_time=row["x"], values=dict(VIN=vin, VC=vc)))
    return evaluate(PLAN, dict(samples=samples))


def verify(cfg, project_path, parent):
    project = cfg.resolve(project_path, must_exist=True)
    design = project.with_name("design.json")
    if (
        parent["tool"] != "proteus_generate_circuit"
        or parent["state"] != "succeeded"
        or project != cfg.workspace / parent["product"]
        or parent["files"].get(parent["product"]) != INPUT
        or sha256_file(project) != INPUT
    ):
        raise ControllerError(
            "Unsupported RC input",
            hint="Generate the 1000 ohm, 10000 nF, 5 V RC plan.",
            details=dict(stage="input", unsupported=True),
        )
    folder = AREA / "waveforms/capture-rrro7n0s"
    saved = AREA / "trace-n53jv58l"
    first = folder / "first"
    reopen = saved / "reopen"
    stages = (first, folder / "repeat", saved, reopen)
    archived = [folder / "capture.json", saved / "report.json"]
    for step in stages:
        archived.extend(
            step / n for n in ("Circuit.pdsprj", "native.SDF", "wave.txt", "graph.png")
        )
    for path in [project, design, *archived]:
        if cfg.resolve(path, must_exist=True) != path:
            raise ValueError("redirected RC evidence")
    files = snapshot(cfg, [project, design, *archived])

    def sha(path):
        return files[path.relative_to(cfg.workspace).as_posix()]

    manifest = {p.relative_to(AREA).as_posix(): sha(p) for p in archived}
    fingerprint = hashlib.sha256(
        json.dumps(manifest, sort_keys=True).encode()
    ).hexdigest()
    if (
        fingerprint != ARCHIVE
        or any(files.get(k) != v for k, v in parent["files"].items())
        or json.loads(design.read_bytes())["circuit"]
        != dict(kind="rc", ohms=1000, nf=10000, volts=5)
        or json.loads((saved / "report.json").read_bytes())["generated_sha256"] != INPUT
    ):
        raise ValueError("RC drawing or archived controls changed")
    native = read_sdf_file(first / "native.SDF")
    counts = validate_circuit(read_circuit_ir(project), native)
    if not counts["verified"]:
        raise ValueError("RC input differs from native SDF")
    for step in stages:
        expected = INPUT if step in stages[:2] else sha(saved / "Circuit.pdsprj")
        sdf = read_sdf_file(step / "native.SDF")
        if (
            sha(step / "Circuit.pdsprj") != expected
            or sha(step / "wave.txt") != sha(first / "wave.txt")
            or capture.canonical(sdf) != capture.canonical(native)
            or not validate_circuit(read_circuit_ir(step / "Circuit.pdsprj"), sdf)[
                "verified"
            ]
        ):
            raise ValueError("RC project, SDF or waveform differs across runs")
    page = capture.replay(cfg, folder, 0, 500, None)
    metrics = evaluate_page(page)
    if not metrics["passed"] or check_snapshot(cfg, files)["state"] != "current":
        raise ValueError("RC measurements failed or evidence changed")
    return dict(
        verified=True,
        source="archived_native",
        launched_proteus=False,
        drawing_job_id=parent["job_id"],
        project_sha256=INPUT,
        directory=str(folder),
        counts=counts["counts"],
        sdf=str(first / "native.SDF"),
        screenshot=str(first / "graph.png"),
        raw_sha256=sha(first / "wave.txt"),
        rows=page["total"],
        metrics=metrics,
        archive_sha256=fingerprint,
        reopened=dict(
            verified=True,
            project=str(reopen / "Circuit.pdsprj"),
            sha256=sha(reopen / "Circuit.pdsprj"),
        ),
        evidence_count=len(files),
        _files=files,
    )
