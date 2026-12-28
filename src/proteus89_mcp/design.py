"""Offline, preview-first circuit and probe builders for the MCP service."""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import mcu
from .capture import _index, _load
from .drawing import chaser, counter, time_charts
from .drawing import graph_records as ladder
from .drawing import trace_records as traces
from .drawing.logic_records import CLOCK_PARTS, Logic
from .graph_records import _members, catalog
from .pdsprj_reader import _read_circuit_bytes
from .project import sha256_file
from .writer import writer


class _Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ChaserPlan(_Plan):
    kind: Literal["at89c51", "at89c52"]
    ports: bool = False
    single_reset_ms: Literal[1, 5, 10, 50, 100] | None = None
    clock_mhz: Literal[6, 11.0592, 12, 24] = 12
    hex_path: str | None = Field(default=None, min_length=1, max_length=1024)
    reset_half_ms: Literal[1, 5, 10, 50, 100] | None = None
    seconds: float | None = Field(default=None, ge=0.0001, le=10, allow_inf_nan=False)

    @field_validator("reset_half_ms", "single_reset_ms", mode="before")
    @classmethod
    def _width(cls, value):
        if value is not None and type(value) != int:
            raise ValueError("expected an integer reset half-period")
        return value


class RCPlan(_Plan):
    kind: Literal["rc"]
    ohms: int = 10000
    nf: int = 1000
    volts: int = 5


class CounterPlan(_Plan):
    kind: Literal["counter"]
    swap_q1_q2: bool = False


class DividerPlan(_Plan):
    kind: Literal["divider"]
    resistors: list[int] = Field(
        default_factory=lambda: [10000, 10000], min_length=2, max_length=5
    )
    frequency: int = 2
    amplitude: int = 1
    cycles: int = 2
    taps: list[int] | None = None


class LogicPlan(_Plan):
    kind: Literal["NOT", "NAND_2", "NAND_3"]
    gates: int = 3
    hz: int = 10
    cycles: int = 4
    clock_gap_mil: int | None = None


def _assets(cfg, extras=(), *, timing=True):
    # Only local pin-checked calibrations. The client cannot supply a module or style.
    files = [
        ladder.STYLES
        if ladder.STYLES.is_file()
        else ladder.STYLES.parent / "GraphCal.pdsprj",
        *extras,
    ]
    if timing:
        files.extend(
            [traces.PALETTE]
            if traces.PALETTE.is_file()
            else [traces.TIMING, traces.AREA / "palette/RcParts.pdsprj"]
        )
    for file in files:
        if not cfg.is_allowed(file) or not file.is_file() or cfg.resolve(file, must_exist=True) != file:
            raise ValueError(
                f"Missing or disallowed calibration asset {file.name}. Set PROTEUS89_CALIBRATION_ROOT "
                "to the trusted calibration workspace inside allowed roots and restart."
            )


def _publish(
    cfg, blob, details, confirm, expected, original=None, firmware_source=None
):
    digest = hashlib.sha256(blob).hexdigest()
    ir = _read_circuit_bytes(blob, Path("Circuit.pdsprj"))
    if ir.diagnostics:
        raise ValueError(f"unverified drawing: {ir.diagnostics[:2]}")
    program = mcu.identify(ir, blob=blob, drawing=original is not None)
    if program:
        name = program["file"]
        source = firmware_source or (
            original.with_name(name) if original else chaser.HEX
        )
        device = program.get("device", "AT89C51")
        raw = mcu.firmware(cfg, source, name, device)
        details["hex_info"] = mcu.describe(raw, device)
        details["firmware"] = program
    graphs = catalog(_members(blob)[0])
    report = dict(
        **details,
        project_sha256=digest,
        preview=not confirm,
        native_verified=False,
        parts=len(ir.flat_parts),
        nets=len(ir.nets),
        graphs=[g.describe(n) for n, g in enumerate(graphs, 1)],
    )
    if not confirm:
        return report
    if cfg.read_only:
        raise ValueError("drawing disabled in read-only mode")
    if expected != digest:
        raise ValueError("expected_sha256 must match the preview project_sha256")
    with writer():
        return _commit(cfg, blob, report, original, program, source if program else None)


def _commit(cfg, blob, report, original, program, source):
    digest = report["project_sha256"]
    if original and sha256_file(original) != report["source_sha256"]:
        raise ValueError("input changed before publication")
    if program:
        name = program["file"]
        device = program.get("device", "AT89C51")
        raw = mcu.firmware(cfg, source, name, device)
    root = cfg.ensure_artifact_dir("designs")
    folder = Path(tempfile.mkdtemp(dir=root, prefix="design-"))
    target = folder / "Circuit.pdsprj"
    candidate = folder / "candidate.tmp"
    with candidate.open("xb") as stream:
        stream.write(blob)
    if sha256_file(candidate) != digest or (
        original and sha256_file(original) != report["source_sha256"]
    ):
        raise ValueError("drawing or input changed before publication")
    if program:
        with (folder / name).open("xb") as stream:
            stream.write(raw)
        mcu.firmware(cfg, folder / name, name, device)
        mcu.firmware(cfg, source, name, device)
    with (folder / "design.json").open("x", encoding="utf8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
    candidate.rename(target)
    return dict(report, project_path=str(target))


def generate(cfg, plan, confirm=False, expected=None):
    firmware_source = None
    args = plan.model_dump(exclude={"kind"})
    details = dict(circuit=plan.model_dump(), graph=1)
    if isinstance(plan, CounterPlan):
        _assets(cfg, [counter.SOURCE])
        output, bindings = counter.drawing(plan.swap_q1_q2)
        details.update(
            template=dict(path=str(counter.SOURCE), sha256=counter.SOURCE_SHA),
            pins={b["alias"]: b["pin"] for b in bindings}, bindings=bindings, seconds=1.0,
            placement=dict(parts=25, wires_before_probes=70, junctions=26),
            fault="swapped_q1_q2" if plan.swap_q1_q2 else None,
        )
    elif isinstance(plan, DividerPlan):
        _assets(cfg, [traces.EMPTY, traces.PAIR], timing=False)
        spec = ladder.Plan(**args)
        output = ladder.draw(spec)
        ladder.validate_drawing(output, spec)
        details["pins"] = {s.signal_name: s.pin for s in spec.signals}
    elif isinstance(plan, ChaserPlan):
        device = plan.kind.upper()
        details["template"] = dict(
            path=str(chaser.EMPTY), sha256=chaser.HASHES[chaser.EMPTY], parts=0
        )
        if plan.reset_half_ms and plan.single_reset_ms:
            raise ValueError("choose a single or periodic reset")
        single = bool(plan.single_reset_ms)
        _assets(
            cfg,
            [
                *chaser.SOURCES,
                *([chaser.MCU52] if device == "AT89C52" else []),
                *([chaser.PULSE] if single else []),
            ],
        )
        name = mcu.NAME
        if plan.hex_path:
            firmware_source = cfg.resolve(plan.hex_path, must_exist=True)
            info = mcu.inspect_hex(cfg, firmware_source, device)
            name = "F" + info["sha256"] + ".hex"
        width = plan.reset_half_ms or plan.single_reset_ms
        pins = (chaser.port_pins(device) if plan.ports else mcu.PINS) + (
            [mcu.RESET_PIN] if width else []
        )
        default_span = 0.05 if plan.hex_path else 54.0 / plan.clock_mhz
        if width:
            default_span = 4.5 * width / 1000
        span = plan.seconds or default_span
        if span * plan.clock_mhz > 54.000001 or (width and span * 1000 < 2.5 * width):
            raise ValueError(
                "allow at least 2.5 reset half-periods and at most 54 million clock cycles"
            )
        output, bindings, _ = traces.instrument(
            chaser.drawing(
                plan.clock_mhz,
                name,
                width,
                device=device,
                ports=plan.ports,
                single=single,
            ),
            pins,
            "digital",
            span,
        )
        details.update(pins=dict(pins), bindings=bindings, seconds=span)
    else:
        if isinstance(plan, RCPlan):
            _assets(cfg, [traces.EMPTY, traces.PAIR])
            spec = traces.RC(**args)
            mode = "voltage"
            pins = [("VIN", "R1.1"), ("VC", "C1.1")]
        else:
            _assets(
                cfg,
                [traces.EMPTY, CLOCK_PARTS]
                + ([traces.FX / "555.pdsprj"] if plan.kind != "NOT" else []),
            )
            spec = Logic(**args, gate=plan.kind)
            mode = "digital"
            pins = spec.pins
        output, bindings, _ = traces.instrument(spec.drawing(), pins, mode, spec.span)
        details.update(pins=dict(pins), bindings=bindings)
    return _publish(
        cfg, output, details, confirm, expected, firmware_source=firmware_source
    )


def place(cfg, project_path, pins, mode, seconds, graph, append, confirm, expected):
    _assets(cfg)
    path, blob, ir, d, charts = _load(cfg, project_path)
    if ir.diagnostics or not 1 <= len(pins) <= 8:
        raise ValueError("require a verified circuit and 1..8 unique aliases")
    if any(g.analysis not in ("digital", "transient") for g in charts):
        raise ValueError("probe edits require standard TIME layouts only")
    if graph is not None:
        g = _index(charts, graph)
        if g.analysis != ("digital" if mode == "digital" else "transient"):
            raise ValueError("incompatible graph mode")
        if seconds is None:
            seconds = time_charts.duration(blob, mode, graph)
    elif charts or append:
        raise ValueError("specify an existing TIME graph to reuse or append")
    if seconds is None:
        seconds = 1.0
    number = graph or 1
    output, bindings, _ = traces.instrument(
        blob,
        list(pins.items()),
        mode,
        seconds,
        reuse=graph is not None,
        number=number,
        append=append,
    )
    if append:
        time_charts.verify_retained(blob, output, mode, number)
    if charts and time_charts.preserved(blob, True, number) != time_charts.preserved(
        output, True, number
    ):
        raise ValueError("unrelated graph or retained settings changed")
    return _publish(
        cfg,
        output,
        dict(
            source_sha256=ir.project_hash,
            bindings=bindings,
            pins=pins,
            graph=number,
            append=append,
            seconds=seconds,
        ),
        confirm,
        expected,
        path,
    )


def append_expressions(cfg, project_path, graph, expressions, confirm, expected):
    from .drawing.expressions import append

    path, blob, ir, _, _ = _load(cfg, project_path)
    output, bindings = append(blob, graph, expressions)
    return _publish(
        cfg,
        output,
        dict(source_sha256=ir.project_hash, graph=graph, bindings=bindings),
        confirm,
        expected,
        path,
    )


def swap(cfg, project_path, hex_path, reference, confirm, expected):
    from .drawing.program import replace_program

    path, blob, ir, _, graphs = _load(cfg, project_path)
    parts = [
        p
        for p in ir.components
        if p["device"] in mcu.ROMS and p["reference"] == reference
    ]
    if len(parts) != 1:
        raise ValueError("expected one supported MCU reference")
    source = cfg.resolve(hex_path, must_exist=True)
    info = mcu.inspect_hex(cfg, source, parts[0]["device"])
    name = "F" + info["sha256"] + ".hex"
    out, detached = replace_program(path, blob, ir, graphs, reference, name)
    return _publish(
        cfg,
        out,
        dict(
            source_sha256=ir.project_hash,
            reference=reference,
            detached_studio_members=detached,
        ),
        confirm,
        expected,
        path,
        source,
    )
