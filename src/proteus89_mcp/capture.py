"""Offline graph inventory, per-curve cache reads and verified native captures."""

from __future__ import annotations

import hashlib
import io
import json
import math
import struct
import tempfile
import zipfile
from dataclasses import replace
from pathlib import Path

from . import mcu, p2_results
from .drawing.time_charts import duration
from .graph_native import _offline, native
from .graph_records import _members, catalog, isolated
from .pdsprj_reader import _read_circuit_bytes
from .project import sha256_file
from .sdf import read_sdf_file
from .validation import _lint
from .waveform import LEVEL, _number, _records
from .writer import writer


def _index(items, number):
    if type(number) != int or not 1 <= number <= len(items):
        raise ValueError("graph or channel number out of range (1-based)")
    return items[number - 1]


def _page(offset, limit):
    if type(offset) != int or offset < 0 or type(limit) != int or not 1 <= limit <= 500:
        raise ValueError("offset must be nonnegative and limit must be 1..500")


def _load(cfg, project):
    path = cfg.resolve(project, must_exist=True)
    if path.suffix.lower() != ".pdsprj" or path.stat().st_size > 32 * 1024**2:
        raise ValueError("expected a .pdsprj up to 32 MiB")
    blob = path.read_bytes()
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        infos = z.infolist()
        if len(infos) > 256 or sum(i.file_size for i in infos) > 64 * 1024**2:
            raise ValueError("project archive too large")
        names = [i.filename.replace("\\", "/").casefold() for i in infos]
        if len(set(names)) != len(names) or any(
            ".." in n.split("/") or n.startswith("/") or ":" in n for n in names
        ):
            raise ValueError("unsafe project member")
    ir = _read_circuit_bytes(blob, path)
    d, _ = _members(blob)
    return path, blob, ir, d, catalog(d)


_NATIVE_CONTROLS = {
    ("audio", 2): "5cd7fca78b8e12d061ef483fa94a5831f480b74aaa264c1e9b2a7dc8800ee401",
    ("noise", 3): "01b6541418d145709663b327871200acd276b6b19ddc74408755e90c25d1a2ec",
    (
        "distortion",
        4,
    ): "01b6541418d145709663b327871200acd276b6b19ddc74408755e90c25d1a2ec",
}


def _allowed(records, number, digest):
    g = _index(records, number)
    if g.analysis in ("audio", "noise", "distortion"):
        if _NATIVE_CONTROLS.get((g.analysis, number)) != digest:
            return False
    if g.analysis == "fft" and len(records) == 1:
        return False

    # An identical tab title AND exported header cannot attest which dataset
    # was selected. Duplicate titles with distinct channels remain verifiable.
    def identity(r):
        return r.title, r.axis, [c.column for c in r.curves]

    return bool(g.title) and sum(identity(r) == identity(g) for r in records) == 1


def _export_graph(g):
    """741 has one cached trace with two blocks but two native harmonic columns."""
    if g.analysis != "distortion":
        return g
    if (
        len(g.curves) != 1
        or g.curves[0].column != "OUTPUT"
        or [n for _, n in g.curves[0].blocks] != [52, 52]
    ):
        raise ValueError("uncalibrated distortion channels")
    c = g.curves[0]
    return replace(
        g,
        curves=[
            replace(c, column=f"OUTPUT[{order}F1]", blocks=[block])
            for order, block in enumerate(c.blocks, 2)
        ],
    )


def inventory(cfg, project):
    _, _, ir, _, records = _load(cfg, project)
    return dict(
        project_sha256=ir.project_hash,
        graphs=[
            dict(
                **r.describe(i), native_candidate=_allowed(records, i, ir.project_hash)
            )
            for i, r in enumerate(records, 1)
        ],
        parameters=[
            {
                k: p[k]
                for k in (
                    "reference",
                    "raw_value",
                    "effective_value",
                    "value_source",
                    "instance_path",
                )
                if k in p
            }
            for p in ir.flat_parts
            if p.get("value_source", "literal") != "literal"
        ],
        parameter_groups=[
            dict(path=h["instance_path"], parameters=h["parameters"])
            for h in ir.hierarchy
            if h.get("parameters")
        ],
        diagnostics=ir.diagnostics[:16],
    )


def cached(cfg, project, graph, channel, offset, limit):
    _page(offset, limit)
    _, _, ir, d, records = _load(cfg, project)
    g = _index(records, graph)
    c = _index(g.curves, channel)
    total = sum(n for _, n in c.blocks)
    if not total:
        raise ValueError("no stored data for this curve")
    if offset >= total:
        raise ValueError("offset outside cache")
    rows = []
    base = 0
    for block, (start, n) in enumerate(c.blocks, 1):
        for j in range(max(0, offset - base), min(n, offset + limit - base)):
            x, y = struct.unpack_from(
                "<dI" if c.digital else "<dd", d, start + j * (12 if c.digital else 16)
            )
            if not (math.isfinite(x) and math.isfinite(y)):
                raise ValueError("nonfinite cached point")
            if c.digital:
                rows.append(
                    dict(
                        block=block, x=x, native_code=y, level={21: "0", 23: "1"}.get(y)
                    )
                )
            else:
                rows.append(dict(block=block, x=x, value=y))
        base += n
    return dict(
        source="stored_cache",
        fresh=False,
        project_sha256=ir.project_hash,
        graph=graph,
        axis=g.axis,
        axis_unit="Hz" if g.axis == "FREQ" else "s",
        channel=channel,
        curve=g.describe(graph)["curves"][channel - 1],
        offset=offset,
        total=total,
        rows=rows,
    )


def _columns(d, ir, g):
    names = [c.column for c in g.curves]
    if not any(h.get("binding_method") == "subckt_rectangle_cdb" for h in ir.hierarchy):
        return names
    from .drawing.scoped_trace import physical
    from .pdsprj_reader import _parse_dsn

    t = _parse_dsn(d)
    labels = {}
    for term in ir.terminals:
        if term["kind"] == "vprobe":
            _, key, _ = physical(d, t, ir, term)
            if key in labels:
                raise ValueError("ambiguous physical probe")
            labels[key] = term["label"]
    ids = []
    for i, c in enumerate(g.curves):
        if c.expression == "P1" and len(c.inputs) == 1:
            ref = c.inputs[0]
            ids.append(ref["id"])
            if c.column == ref["ref"] and ref["id"] in labels:
                names[i] = labels[ref["id"]]
    if len(set(names)) != len(names) and (
        len(set(ids)) != len(names) or len(ids) != len(names)
    ):
        raise ValueError("ambiguous graph column identities")
    return names


def parse_export(raw, g, columns=None):
    if not raw.endswith(b"\n") or b"\0" in raw or len(raw) > 16 * 1024**2:
        raise ValueError("invalid or incomplete Graph Data")
    it = _records(raw)
    if next(it, []) != [g.axis, *(columns or [c.column for c in g.curves])]:
        raise ValueError("Graph Data columns do not match selected native graph")
    rows = []
    transitions = [0] * len(g.curves)
    previous = None
    for fields in it:
        if (
            len(fields) != 1 + len(g.curves)
            or len(rows) >= 100000
            or (len(rows) + 1) * len(g.curves) > 1000000
        ):
            raise ValueError("oversized or malformed graph")
        x = _number(fields[0])
        if x < 0 or previous is not None and x < previous:
            raise ValueError("negative or decreasing graph coordinate")
        previous = x
        values = []
        for j, (token, c) in enumerate(zip(fields[1:], g.curves, strict=True)):
            if c.digital:
                if token not in LEVEL:
                    raise ValueError("unsupported logic code")
                v = {"native": token, "level": LEVEL[token]}
                if rows and rows[-1]["values"][j]["level"] != v["level"]:
                    transitions[j] += 1
            else:
                v = float(_number(token))
            values.append(v)
        rows.append(dict(x=fields[0], values=values))
    if len(rows) < 2:
        raise ValueError("insufficient Graph Data")
    # These profiles are gated by the source digest. Native counts differ from
    # stored cache lengths, so two identical, truncated exports must not pass.
    profile = {
        "audio": (216, 0, 0.001),
        "noise": (51, 10, 1e6),
        "distortion": (51, 10, 1e6),
    }.get(g.analysis)
    if profile and (len(rows), float(rows[0]["x"]), float(rows[-1]["x"])) != profile:
        raise ValueError("incomplete calibrated graph sweep")
    summary = []
    for j, c in enumerate(g.curves):
        if c.digital:
            summary.append(dict(transitions=transitions[j]))
        else:
            series = [r["values"][j] for r in rows]
            summary.append(dict(min=min(series), max=max(series)))
    return rows, summary


def _validate(sdf, params):
    issues = []
    _lint(sdf, issues)
    if issues:
        raise ValueError(f"native netlist preflight failed: {issues[:3]}")
    for p in params:
        if p.get("value_source", "literal") != "literal":
            part = sdf.parts.get(p["reference"])
            if (
                not part
                or not p.get("effective_value")
                or part.value != p["effective_value"]
            ):
                raise ValueError(f"effective parameter mismatch at {p['reference']}")
    return canonical(sdf)


def _program(cfg, path, ir, g, report, blob, *, replay=False):
    info = mcu.identify(ir, blob=blob)
    if replay and report.get("firmware") != info:
        raise ValueError("firmware metadata mismatch")
    if not info:
        return None, False
    raw = mcu.firmware(
        cfg, path.with_name(info["file"]), info["file"], info.get("device", "AT89C51")
    )
    report["firmware"] = info
    from .drawing.chaser import port_pins

    ports = len(g.curves) in (32, 33)
    pins = port_pins(info.get("device", "AT89C51")) if ports else mcu.PINS
    chaser = (
        g.analysis == "digital"
        and [c.column for c in g.curves]
        == [n for n, _ in pins] + (["RST"] if info.get("reset_half_ms") else [])
        and all(
            c.expression == "P1"
            and len(c.inputs) == 1
            and c.inputs[0]["ref"] == c.column
            for c in g.curves
        )
        and any(p["device"] == "CLOCK" for p in ir.components)
    )
    return raw, ("ports" if ports else "led") if chaser else None


def _netlist(file, ir, report, chaser):
    sdf = read_sdf_file(file)
    if chaser:
        mcu.verify_chaser(ir, sdf, report["firmware"], ports=chaser == "ports")
    elif "firmware" in report:
        mcu.verify_program(sdf, report["firmware"])
    return _validate(sdf, ir.flat_parts)


def _profile(blob, graph, report, bank, check):
    if not bank:
        if check:
            raise ValueError("P2 expectations need a complete AT89C51 P2 bank")
        return None, False
    info = report["firmware"]
    span = duration(blob, "digital", graph)
    clock = float(info["clock"][:-3])
    width = info.get("reset_half_ms")
    if not 0 < span * clock <= 54.000001 or (width and span * 1000 < 2.5 * width):
        raise ValueError("invalid MCU graph duration")
    if check:
        check.preflight(span, width)
    return span, bank == "led" and info[
        "file"
    ] == mcu.NAME and not width and math.isclose(span, 54 / clock, rel_tol=1e-12)


def _checks(bank, checks, span, info):
    if checks is None:
        return
    if bank != "ports" or not checks or not set(checks) <= {"P0", "P1", "P2", "P3"}:
        raise ValueError("port_checks require the full P0..P3 graph")
    for check in checks.values():
        check.preflight(span, info.get("reset_half_ms"))


def _evaluate(rows, bank, span, info, check, checks):
    width = info.get("reset_half_ms")
    single = info.get("single", False)
    if bank == "ports":
        _checks(bank, checks, span, info)
        if check and checks and "P2" in checks:
            raise ValueError("duplicate P2 expectation")
        results = {}
        for i in range(4):
            port = f"P{i}"
            part = [
                dict(
                    x=row["x"],
                    values=row["values"][8 * i : 8 * i + 8] + row["values"][32:],
                )
                for row in rows
            ]
            expected = check if i == 2 and check else (checks or {}).get(port)
            results[port] = p2_results.evaluate(
                part, span, width, expected, single=single, port=port
            )
        return results["P2"], results
    return p2_results.evaluate(rows, span, width, check, single=single), None


def capture(
    controller,
    project,
    graph,
    confirm,
    expected_sha256,
    p2_check=None,
    port_checks=None,
):
    cfg = controller.settings
    if confirm and cfg.read_only:
        raise ValueError("native capture disabled in read-only mode")
    path, blob, ir, d, records = _load(cfg, project)
    g = _index(records, graph)
    if not _allowed(records, graph, ir.project_hash):
        raise ValueError("unsupported native projection. Use proteus_read_graph_cache")
    if ir.diagnostics:
        raise ValueError("circuit diagnostics prevent native capture")
    # Current captures keep all native graph records. Legacy v1 projections
    # remain replayable but no new graph is removed or relocated here.
    from .graph_records import _references
    from .pdsprj_reader import _parse_dsn

    _references(d, _parse_dsn(d))
    selection = ([r.title for r in records], graph) if graph != 1 else None
    exported = _export_graph(g)
    report = dict(
        schema="proteus89.capture.v1",
        project_sha256=ir.project_hash,
        graph=g.describe(graph),
        native_columns=_columns(d, ir, exported),
        projected=False,
        selection="native_menu" if selection else "default",
        verified=False,
    )
    program, chaser = _program(cfg, path, ir, g, report, blob)
    span, demo = _profile(blob, graph, report, chaser, p2_check)
    _checks(chaser, port_checks, span, report.get("firmware"))
    if port_checks:
        if p2_check and "P2" in port_checks:
            raise ValueError("duplicate P2 expectation")
        report["port_checks"] = {k: v.model_dump() for k, v in port_checks.items()}
    if program:
        device = report["firmware"].get("device", "AT89C51")
        filename = report["firmware"]["file"]
    if p2_check:
        report["p2_check"] = p2_check.model_dump()
    if not confirm:
        return dict(report, preview=True)
    if expected_sha256 != ir.project_hash:
        raise ValueError("expected_sha256 must match the reviewed project")
    with controller._lock, writer():
        root = cfg.ensure_artifact_dir("waveforms")
        if (root / "capture.lock").exists():
            raise FileExistsError("legacy capture.lock present")
        if controller.target:
            raise ValueError("capture needs a free Proteus session")
        _offline()
        if sha256_file(path) != ir.project_hash:
            raise ValueError("project changed before capture")
        folder = Path(tempfile.mkdtemp(prefix="capture-", dir=root))
        reference = None
        raw = None
        for name in ("first", "repeat"):
            _offline()
            job = folder / name
            job.mkdir()
            candidate = blob
            copy = job / "Circuit.pdsprj"
            copy.write_bytes(candidate)
            if program:
                with (job / filename).open("xb") as stream:
                    stream.write(program)

            def preflight(sdf_path):
                nonlocal reference
                if program:
                    mcu.firmware(cfg, job / filename, filename, device)
                current = _netlist(sdf_path, ir, report, chaser)
                if reference is not None and current != reference:
                    raise ValueError("native netlist changed")
                reference = current

            native(
                job,
                cfg,
                False,
                net_only=False,
                preflight=preflight,
                **({"selection": selection} if selection else {}),
            )
            if selection:
                tab = (job / "selected.txt").read_text("utf8")
                if not tab.endswith(" - " + g.title) or tab != report.setdefault(
                    "native_tab", tab
                ):
                    raise ValueError("inconsistent graph tab")
            if (
                reference is None
                or copy.read_bytes() != candidate
                or sha256_file(path) != ir.project_hash
            ):
                raise ValueError("project changed during capture")
            if program:
                mcu.firmware(cfg, path.with_name(filename), filename, device)
                mcu.firmware(cfg, job / filename, filename, device)
            output = job / "wave.txt"
            if output.stat().st_size > 16 * 1024**2:
                raise ValueError("oversized export")
            data = output.read_bytes()
            if raw is not None and data != raw:
                raise ValueError("repeat Graph Data differs")
            raw = data
            rows, summary = parse_export(raw, exported, report["native_columns"])
        if chaser:
            report["p2"], ports = _evaluate(
                rows, chaser, span, report["firmware"], p2_check, port_checks
            )
            if ports:
                report["ports"] = ports
        if demo:
            report["chaser"] = mcu.timing(rows, report["firmware"]["clock"])
        report.update(
            verified=True,
            source="native_graph_data",
            total=len(rows),
            summary=summary,
            first=rows[0]["x"],
            last=rows[-1]["x"],
            raw_sha256=hashlib.sha256(raw).hexdigest(),
            copy_sha256=ir.project_hash,
        )
        with (folder / "capture.json").open("x", encoding="utf8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        return dict(report, directory=str(folder))


def replay(cfg, directory, offset, limit, channel, p2_check=None, port_checks=None):
    _page(offset, limit)
    folder = cfg.resolve(directory, must_exist=True)

    def artifact(name, maximum):
        file = cfg.resolve(folder / name, must_exist=True)
        if file != folder / name or file.stat().st_size > maximum:
            raise ValueError("invalid capture artifact")
        return file

    report = json.loads(artifact("capture.json", 1024**2).read_text("utf8"))
    if (
        report.get("schema") != "proteus89.capture.v1"
        or report.get("verified") is not True
    ):
        raise ValueError("incomplete capture")
    raw = artifact("first/wave.txt", 16 * 1024**2).read_bytes()
    if (
        hashlib.sha256(raw).hexdigest() != report["raw_sha256"]
        or raw != artifact("repeat/wave.txt", 16 * 1024**2).read_bytes()
    ):
        raise ValueError("capture checksum mismatch")
    copy = artifact("first/Circuit.pdsprj", 32 * 1024**2)
    if sha256_file(copy) != report["copy_sha256"]:
        raise ValueError("capture project mismatch")
    original = (
        artifact("baseline/Circuit.pdsprj", 32 * 1024**2)
        if report["projected"]
        else copy
    )
    _, blob, ir, d, graphs = _load(cfg, original)
    info = report["graph"]
    g = _index(graphs, info["number"])
    if g.analysis in ("noise", "audio", "distortion") and (
        not _allowed(graphs, info["number"], ir.project_hash)
        or report.get("selection") != "native_menu"
    ):
        raise ValueError("unverified native graph selection")
    if report.get("selection") == "native_menu":
        tab = report["native_tab"]
        if (
            report["projected"]
            or not tab.endswith(" - " + g.title)
            or any(
                artifact(f"{job}/selected.txt", 4096).read_text("utf8") != tab
                for job in ("first", "repeat")
            )
        ):
            raise ValueError("native tab evidence mismatch")
    elif info["number"] != 1 and not report["projected"]:
        raise ValueError("missing native selection evidence")
    if (
        ir.project_hash != report["project_sha256"]
        or info != g.describe(info["number"])
        or (isolated(blob, info["number"]) if report["projected"] else blob)
        != copy.read_bytes()
        or sha256_file(artifact("repeat/Circuit.pdsprj", 32 * 1024**2))
        != report["copy_sha256"]
    ):
        raise ValueError("captured graph metadata mismatch")
    program, chaser = _program(cfg, original, ir, g, report, blob, replay=True)
    stored = (
        p2_results.P2Check.model_validate(report["p2_check"])
        if "p2_check" in report
        else None
    )
    span, demo = _profile(blob, info["number"], report, chaser, stored)
    if p2_check and not chaser:
        raise ValueError("P2 expectations need a complete AT89C51 P2 bank")
    reference = None
    for job in (
        ["baseline", "first", "repeat"] if report["projected"] else ["first", "repeat"]
    ):
        if program:
            filename = report["firmware"]["file"]
            mcu.firmware(
                cfg,
                folder / job / filename,
                filename,
                report["firmware"].get("device", "AT89C51"),
            )
        current = _netlist(
            artifact(f"{job}/native.SDF", 16 * 1024**2), ir, report, chaser
        )
        if reference is not None and current != reference:
            raise ValueError("capture netlist mismatch")
        reference = current
    exported = _export_graph(g)
    columns = _columns(d, ir, exported)
    if report.get("native_columns", columns) != columns:
        raise ValueError("native column metadata mismatch")
    rows, summary = parse_export(raw, exported, columns)
    measured = mcu.timing(rows, report["firmware"]["clock"]) if demo else None
    p2 = ports = None
    stored_ports = {
        k: p2_results.P2Check.model_validate(v)
        for k, v in report.get("port_checks", {}).items()
    } or None
    _checks(chaser, port_checks, span, report.get("firmware"))
    _checks(chaser, stored_ports, span, report.get("firmware"))
    if chaser:
        p2, ports = _evaluate(
            rows, chaser, span, report["firmware"], stored, stored_ports
        )
        if (
            ("p2" in report or not demo or stored) and report.get("p2") != p2
        ) or report.get("ports") != ports:
            raise ValueError("P2 evidence mismatch")
        if p2_check or port_checks:
            p2, ports = _evaluate(
                rows, chaser, span, report["firmware"], p2_check, port_checks
            )
    if report.get("chaser") != measured:
        raise ValueError("chaser evidence mismatch")
    if (
        rows[0]["x"] != report["first"]
        or rows[-1]["x"] != report["last"]
        or len(rows) != report["total"]
        or summary != report["summary"]
        or offset >= len(rows)
    ):
        raise ValueError("invalid capture or offset")
    channels = exported.describe(info["number"])["curves"]
    if channel is not None:
        _index(channels, channel)
    indices = [channel - 1] if channel else list(range(len(channels)))
    if limit * len(indices) > 4000:
        raise ValueError("reduce limit or select one channel")
    return dict(
        source="native_graph_data",
        axis=g.axis,
        **({"chaser": measured} if measured else {}),
        **({"ports": ports} if ports else {}),
        **({"p2": p2} if p2 else {}),
        axis_unit=info["axis_unit"],
        channels=[
            dict(number=j + 1, native_column=columns[j], **channels[j]) for j in indices
        ],
        offset=offset,
        total=len(rows),
        rows=[
            dict(x=row["x"], values=[row["values"][j] for j in indices])
            for row in rows[offset : offset + limit]
        ],
    )


def canonical(sdf):
    return (
        sdf.parts,
        sdf.properties,
        sdf.modeldefs,
        sdf.script_sha256,
        sorted(
            (
                n.name if not n.name.startswith("#") else "",
                sorted(p.display for p in n.pins),
                json.dumps(n.properties, sort_keys=True),
                sorted(json.dumps(t, sort_keys=True) for t in n.terminals),
            )
            for n in sdf.nets
        ),
    )
