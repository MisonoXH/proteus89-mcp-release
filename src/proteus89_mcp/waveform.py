"""Read native, time-domain Graph Data with explicit, independently checked pin bindings."""

from __future__ import annotations

import csv
import hashlib
import io
import math
import re
from collections import Counter
from dataclasses import asdict, dataclass
from decimal import Decimal

from .circuit_ir import CircuitIR
from .sdf import SdfNetlist

SOURCE = "proteus_8.9_graph_data"
LEVEL = {"SLO": "0", "SHI": "1", "WLO": "0", "WHI": "1", "FLT": "Z", "CON": "X", "WUD": "X"}
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?")


@dataclass(frozen=True)
class Signal:
    probe_ref: str
    column: str
    pin: str
    signal_name: str
    kind: str  # digital or voltage
    attachment: str = "vprobe"


def live_probe_status() -> dict:
    """Graph exports and the standalone x86 transport cannot attest a live VSM model."""
    return {"available": False, "error": "probe_data_unavailable", "source": "vsm_live",
            "reason": "No verified 8.9 SDK model loaded with a bound signal and a simulator timestamp.",
            "hint": "Use a verified graph export or supply the local, licensed 8.9 model SDK."}


def _unique(rows, what):
    if len(rows) != 1:
        raise ValueError(f"missing or ambiguous {what}")
    return rows[0]


def bind_signals(ir: CircuitIR, sdf: SdfNetlist, signals: list[Signal], *, bindings=None) -> list[dict]:
    """Check attachment -> sheet wire -> target pin -> flattened partition -> native SDF."""
    if not signals or ir.diagnostics or ir.unknown_records or (ir.hierarchy and not bindings):
        raise ValueError("incomplete or unsupported project for graph mapping")
    if bindings and (len(bindings) != len(signals) or len({r["ident"] for r in bindings}) != len(signals)):
        raise ValueError("ambiguous instance bindings")
    for field in (("column", "signal_name") if bindings else ("probe_ref", "column", "signal_name")):
        names = [getattr(s, field).strip().casefold() for s in signals]
        if "" in names or len(set(names)) != len(names):
            raise ValueError(f"invalid or duplicate {field}")
    labels = Counter(t["label"].casefold() for t in ir.terminals if t["api"] == "attachment")
    devices = {p["reference"]: p["device"] for p in ir.flat_parts}
    if (len(devices) != len(ir.flat_parts) or devices != {k: v.device for k, v in sdf.parts.items()}
            or any(p["effective_value"] != sdf.parts[p["reference"]].value for p in ir.flat_parts)):
        raise ValueError("project and native components disagree")
    native_counts = Counter((p.reference, p.pin) for n in sdf.nets for p in n.pins)
    flat_counts = Counter((e["reference"], e["pin"]) for n in ir.nets for e in n["endpoints"])
    bound = []
    for j, s in enumerate(signals):
        binding = bindings[j] if bindings else None
        label = binding["label"] if binding else s.column
        if s.kind not in ("digital", "voltage") or s.attachment not in ("vprobe", "generator"):
            raise ValueError("unsupported trace type")
        term = _unique([t for t in ir.terminals if t["id"] == s.probe_ref], "probe reference")
        if (term["api"] != "attachment" or term["kind"] != s.attachment
                or term["label"] != label or (not binding and labels[s.column.casefold()] != 1)):
            raise ValueError(f"probe label or kind mismatch for {s.signal_name}")
        net = _unique([n for n in ir.sheet_nets if n["id"] == term["net_id"]], "sheet net")
        refs = [v for v in term["wire_refs"] if v]
        if (net["sheet_index"] != term["sheet_index"] or s.probe_ref not in net["terminal_ids"] or not refs or len(refs) != len(set(refs))
                or not set(refs) <= set(net["wire_offsets"])):
            raise ValueError(f"detached probe {s.probe_ref}")
        for offset in refs:
            wire = _unique([w for w in ir.wires if w["offset"] == offset], "attachment wire")
            if wire["net_id"] != net["id"] or wire["sheet_index"] != term["sheet_index"]:
                raise ValueError("probe attached to another net")
        flat, ep = _unique([(n, e) for n in ir.nets for e in n["endpoints"]
                            if e["pin_id"] == s.pin], f"target pin {s.pin}")
        if binding and (binding["scope"]["path"] != ep.get("instance_path", [])
                        or binding["scope"]["sheet"] != term["sheet_index"]
                        or binding["pin"] != s.pin or binding["alias"] != s.column):
            raise ValueError("instance path or trace mismatch")
        pin = _unique([p for p in ir.pins if p["id"] == ep["source_pin_id"]], "source pin")
        pin_wire = _unique([w for w in ir.wires if w["offset"] == pin["wire_ref"]], "target wire")
        if (pin_wire["net_id"] != net["id"] or pin_wire["sheet_index"] != net["sheet_index"]
                or pin["position_status"] != "symbol_wire_checked"
                or pin["id"] not in net["endpoint_ids"] or pin["sheet_net_id"] != net["id"]
                or pin["name"] != ep["pin"] or pin["component_id"] != ep["component_id"]
                or pin["wire_ref"] not in net["wire_offsets"]):
            raise ValueError(f"target {s.pin} is not on the probe net")
        expected = Counter((e["reference"], e["pin"]) for e in flat["endpoints"])
        native = _unique([n for n in sdf.nets for p in n.pins
                          if (p.reference, p.pin) == (ep["reference"], ep["pin"])], "native pin")
        if (expected != Counter((p.reference, p.pin) for p in native.pins)
                or any(expected[k] != 1 or flat_counts[k] != 1 or native_counts[k] != 1 for k in expected)):
            raise ValueError(f"native partition mismatch for {s.pin}")
        bound.append({**asdict(s), "pin_number": ep.get("pin_number",pin["number"]) or None, "sheet_net": net["id"],
                      "native_net": native.name, "net_pins": sorted(f"{a}.{b}" for a, b in expected),
                      "unit": "V" if s.kind == "voltage" else "logic"})
        if binding:
            bound[-1].update(scope=binding["scope"], curve_ref=binding["ident"], physical_label=label)
    return bound


def _number(value):
    if len(value) > 48 or not _NUMBER.fullmatch(value):
        raise ValueError(f"bad numeric field {value[:48]!r}")
    number = Decimal(value)
    if not math.isfinite(float(number)) or (number != 0 and float(number) == 0):
        raise ValueError("unsupported numeric range")
    return number


def _records(raw):
    try:
        yield from csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    except csv.Error as exc:
        raise ValueError("invalid Graph Data CSV") from exc


def parse_graph(raw: bytes, signals: list[Signal], *, retained_refs=()) -> dict:
    """Keep native ordering even for equal TIME values. Never turn FREQ into seconds."""
    if not raw.endswith(b"\n") or b"\0" in raw or len(raw) > 16*1024*1024:
        raise ValueError("incomplete, binary or oversized Graph Data")
    reader = _records(raw)
    header = next(reader, [])
    # Only a verified prefix of retained native curves can have repeated captions.
    if retained_refs and (len(set(retained_refs)) != len(retained_refs)
            or list(retained_refs) != [s.probe_ref for s in signals[:len(retained_refs)]]
            or any(s.attachment != "existing_curve" for s in signals[:len(retained_refs)])):
        raise ValueError("unverified retained curve order")
    names = [h.strip().casefold() for h in header]
    if (not signals or header != ["TIME", *(s.column for s in signals)]
            or "time" in names[1:]
            or any(h in names[:j] for j,h in enumerate(names) if j>len(retained_refs))):
        raise ValueError("expected TIME and unique explicitly mapped columns in native order")
    if any(not s.column.strip() or not s.signal_name.strip() for s in signals):
        raise ValueError("blank column or signal name")
    if len({s.signal_name.strip().casefold() for s in signals}) != len(signals):
        raise ValueError("duplicate signal names")
    rows, events = [], []
    previous_time = None
    for fields in reader:
        if len(fields) != len(header) or len(rows) >= 100000:
            raise ValueError(f"invalid sample row {len(rows)+2}")
        stamp = _number(fields[0])
        if stamp < 0 or (previous_time is not None and stamp < previous_time):
            raise ValueError("negative or decreasing simulation time")
        previous_time = stamp
        values, codes = {}, {}
        index = len(rows)
        for signal, token in zip(signals, fields[1:], strict=True):
            name = signal.signal_name
            if signal.kind == "voltage":
                values[name] = float(_number(token))
            elif signal.kind == "digital" and token in LEVEL:
                codes[name] = token
                level = values[name] = LEVEL[token]
                if rows and rows[-1]["values"][name] != level:
                    old = rows[-1]["values"][name]
                    edge = {("0", "1"): "rising", ("1", "0"): "falling"}.get((old, level), "transition")
                    events.append(dict(index=index, sample_time=fields[0], signal_name=name, edge=edge,
                                       before=old, after=level, pin=signal.pin, probe_ref=signal.probe_ref,
                                       source=SOURCE))
            else:
                raise ValueError(f"unknown logic code or trace type at row {index + 2}, {name}")
        rows.append(dict(index=index, sample_time=fields[0], values=values, native_logic=codes))
    if len(rows) < 2 or previous_time <= Decimal(rows[0]["sample_time"]):
        raise ValueError("insufficient simulation span")
    return dict(source=SOURCE, time_unit="s", raw_sha256=hashlib.sha256(raw).hexdigest(),
                samples=rows, events=events)


def acquire_graph(ir: CircuitIR, sdf: SdfNetlist, signals: list[Signal], raw: bytes, *, bindings=None) -> dict:
    channels = bind_signals(ir, sdf, signals, bindings=bindings)
    return dict(parse_graph(raw, signals), schema=1, channels=channels, project_sha256=ir.project_hash,
                sdf_sha256=sdf.source_sha256, mode="offline_graph", live=False)


def series(wave: dict, signal_name: str) -> list[dict]:
    channel = _unique([s for s in wave["channels"] if s["signal_name"] == signal_name], "signal")
    return [dict(index=r["index"], signal_name=signal_name, pin=channel["pin"],
                 probe_ref=channel["probe_ref"], sample_time=r["sample_time"], time_unit="s",
                 source=wave["source"], value=r["values"][signal_name], unit=channel["unit"],
                 native_logic=r["native_logic"].get(signal_name)) for r in wave["samples"]]
