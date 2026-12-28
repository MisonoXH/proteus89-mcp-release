"""Offline evidence from 8.9 projects. Nothing here authorizes a placement."""

from __future__ import annotations

import io
import re
import struct
import zipfile
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path

from .device_index import MAX_FILE, _digest, _encode, _read_source
from .device_library import selected_records
from .drawing.gate_records import library
from .graph_records import _members
from .pdsprj_reader import _parse_properties, _read_circuit_bytes
from .sdf import read_sdf_file
from .symbols import symbol_pins

EXTRACTOR = 1


@dataclass(frozen=True)
class Definition:
    model: str
    stamp: bytes
    body: bytes
    text: bytes
    pins: tuple
    variants: int
    device: dict
    defaults: dict


def _sections(text):
    sections = defaultdict(dict)
    active = None
    for line in text.decode("latin1").splitlines():
        if line.startswith(("{*", "*")):
            active = line
        elif active in ("{*COMPONENT}", "{*DEVICE}"):
            sections[active].update(_parse_properties(line))
    return sections["{*DEVICE}"], sections["{*COMPONENT}"]


def decode_definition(model, stamp, body):
    if len(body) < 24 or len(stamp) != 4:
        raise ValueError("truncated_definition")
    size, extent, count, variants = struct.unpack_from("<IIHH", body)
    if (
        size != len(body)
        or not 20 <= extent <= size - 5
        or struct.unpack_from("<I", body, extent)[0] != size - extent - 4
    ):
        raise ValueError("invalid_definition_span")
    text = body[extent + 4 : -1]
    if body[-1] or b"\0" in text or b"{*DEVICE}" not in text.splitlines():
        raise ValueError("invalid_device_text")
    device, defaults = _sections(text)
    key = model.encode("latin1")
    record = bytes([len(key)]) + key + stamp + body
    pins = symbol_pins(record, model, count)
    return Definition(
        model, stamp, body, text, tuple(pins or ()), variants, device, defaults
    )


def embedded_definition(prefix, model):
    key = model.encode("latin1")
    if not 0 < len(key) <= 255:
        raise ValueError("invalid_device_name")
    marker = bytes([len(key)]) + key
    if prefix.count(marker) != 1:
        raise ValueError(
            "ambiguous_definition" if marker in prefix else "missing_definition"
        )
    pos = prefix.index(marker) + len(marker)
    if pos + 8 > len(prefix):
        raise ValueError("truncated_definition")
    size = struct.unpack_from("<I", prefix, pos + 4)[0]
    return decode_definition(
        model, prefix[pos : pos + 4], prefix[pos + 4 : pos + 4 + size]
    )


def _candidates(settings, catalog, models):
    """Re-read indexed bytes under the same authorization, never trust a cached row alone."""
    by_file = defaultdict(dict)
    for model in sorted(models):
        for hit in catalog.search(model)["matches"]:
            by_file[hit["library"]][hit["row"]] = hit
    result = defaultdict(list)
    files = catalog.manifest["files"]
    for path, hits in by_file.items():

        def source(name):
            p = Path(name)
            if (
                not settings.is_allowed(p)
                or str(p.parent) not in catalog.manifest["roots"]
            ):
                raise ValueError("library outside authorized directories")
            return _read_source(p, files)

        idx = catalog.libraries[path]["idx"]
        requested = {row: hit["model"] for row, hit in hits.items()}
        records = selected_records(
            source(path), source(idx) if idx else None, requested
        )
        for row, stamp, body in records:
            hit = hits[row]
            model = hit["model"]
            result[model.strip().casefold()].append(
                (hit, decode_definition(model, stamp, body))
            )
    return result


def compare_definition(project, candidate):
    """Separate exact bytes, corroborating evidence and unconfirmed legacy leads."""
    same_name = project.model.strip().casefold() == candidate.model.strip().casefold()
    pins_equal = bool(project.pins) and project.pins == candidate.pins
    text_equal = project.text == candidate.text
    stamp_equal = project.stamp == candidate.stamp
    identical = project.body == candidate.body
    level = "name_only" if same_name else "different"
    if same_name and identical:
        level = "identical"
    elif (
        same_name
        and stamp_equal
        and text_equal
        and pins_equal
        and project.variants == candidate.variants
    ):
        level = "corroborated"
    elif (
        project.model == "7SEG"
        and candidate.model.startswith("7SEG-")
        and project.device.get("ACTIVE") == candidate.device.get("ACTIVE") == "7SEG,16"
        and project.defaults.get("PRIMITIVE")
        == candidate.defaults.get("PRIMITIVE")
        == "DIGITAL,RTDPROBE"
        and project.variants == candidate.variants == 17
        and pins_equal
        and [p.name for p in project.pins] == ["D3", "D2", "D1", "D0"]
    ):
        level = "legacy_lead"
    return {
        "level": level,
        "body_equal": identical,
        "pins_equal": pins_equal,
        "text_equal": text_equal,
        "stamp_equal": stamp_equal,
    }


def _match(project, candidates, partial, packages=()):
    rows = []
    for hit, definition in candidates:
        comparison = compare_definition(project, definition)
        if comparison["level"] == "different":
            continue
        declared = {name.casefold() for name in hit["packages"]}
        conflict = bool(
            declared and any(p.casefold() not in declared for p in packages)
        )
        rows.append(
            {
                "model": definition.model,
                "library": Path(hit["library"]).name,
                "candidate_id": hit["candidate_id"],
                "package_conflict": conflict,
                "index": hit["index"],
                "library_sha256": hit["sha256"],
                "row": hit["row"],
                "definition_sha256": _digest(definition.body),
                **comparison,
            }
        )
    strong = [
        r
        for r in rows
        if not r["package_conflict"] and r["level"] in ("identical", "corroborated")
    ]
    if partial:
        state = "partial"
    elif len(strong) == 1:
        state = strong[0]["level"]
    elif len(strong) > 1 or len(rows) > 1:
        state = "ambiguous"
    elif rows and rows[0]["package_conflict"]:
        state = "package_conflict"
    else:
        state = rows[0]["level"] if rows else "project_only"
    return {"state": state, "candidates": rows}


def _unit_map(prefix, model, component):
    """Parse numbered columns in the embedded PINOUT, independently of symbol labels."""
    source = component["device_definition_source"]
    elements = source.get("elements")
    if not elements or elements <= 1:
        return None
    if elements > 26 or not 1 <= (source.get("pins") or 0) <= 4096:
        raise ValueError("unsupported_unit_count")
    start = source["pinout_offset"]
    marker = rb"\*PINOUT " + re.escape(model.encode("latin1")) + rb"\r?\n"
    starts = [m.start() for m in re.finditer(marker, prefix)]
    if starts != [start]:
        raise ValueError("ambiguous_unit_map")
    block = prefix[start:].split(b"\0", 1)[0].decode("latin1")
    columns = [{} for _ in range(elements)]
    numbers = set()
    for line in block.splitlines():
        match = re.fullmatch(r"(IP|OP|IO|PP)\s+(\S+)\s*=\s*([\d, ]+)", line.strip())
        if not match:
            continue
        kind, label, values = match.groups()
        label = label.strip("()")
        nums = [v.strip() for v in values.split(",")]
        shared = kind == "PP"
        if len(nums) != (1 if shared else elements) or label in columns[0]:
            raise ValueError("invalid_unit_columns")
        for i, col in enumerate(columns):
            col[label] = (nums[0 if shared else i], shared)
        numbers.update(nums)
    if (
        not source["pins"]
        or numbers != {str(n + 1) for n in range(source["pins"])}
        or sum(elements if not h else 1 for _, h in columns[0].values()) != len(numbers)
    ):
        raise ValueError("incomplete_unit_map")
    return columns


def _pin_check(component, rows, definition, columns):
    """Verify each unit against its CDB and column, including shared supplies."""
    ref = component["effective_reference"]
    unit = None
    names = [p.name for p in definition.pins]
    if columns:
        base, _, unit = ref.rpartition(":")
        if (
            not base
            or not re.fullmatch("[A-Z]", unit)
            or ord(unit) - 65 >= len(columns)
        ):
            return False, unit
        actual = {p["name"]: (p["number"], p["hidden"]) for p in rows}
        visible = [p["name"] for p in rows if not p["hidden"]]
        valid = (
            len(actual) == len(rows)
            and actual == columns[ord(unit) - 65]
            and names == visible
            and all(
                columns[0].get(p.name) == (p.number, False) for p in definition.pins
            )
        )
        return valid, unit
    if (
        re.search(r":[A-Z]$", ref)
        or definition.device.get("PINOUT")
        and not component["device_definition_source"].get("elements")
    ):
        return False, None
    if not names or len(names) != len(rows):
        return False, None
    for pin, row in zip(definition.pins, rows):
        number = pin.number
        if (
            definition.model in ("RES", "CAP")
            and not number
            and pin.name in ("1", "2")
            and row["number"]
        ):
            number = pin.name
        if (pin.name, number, pin.direction == "power") != (
            row["name"],
            row["number"],
            row["hidden"],
        ):
            return False, None
    return True, unit


def _sdf_part(netlist, component, pins, flat):
    ref = flat["reference"]
    part = netlist.parts.get(ref)
    if part is None:
        return {"reference": ref, "state": "absent"}
    endpoints = [
        (e, net.name) for net in netlist.nets for e in net.pins if e.reference == ref
    ]
    rails = {e.pin: net for e, net in endpoints if e.section == "PP"}
    package = component["properties"].get("PACKAGE")
    ok = (
        part.device == component["device"]
        and part.value == flat["effective_value"]
        and (not package or package == part.properties.get("PACKAGE"))
        and Counter(e.pin for e, _ in endpoints) == Counter(p["name"] for p in pins)
        and set(rails) == {p["name"] for p in pins if p["hidden"]}
    )
    return {
        "reference": ref,
        "state": "checked" if ok else "different",
        "power_nets": rails,
    }


def _sdf_check(netlist, component, pins, flat_parts):
    if netlist is None:
        return None
    # A subcircuit can have several flattened instances or no SDF part of its own.
    matches = [
        _sdf_part(netlist, component, pins, f)
        for f in flat_parts
        if f["component_id"] == component["id"]
    ]
    if not matches:
        return {"state": "not_flat_part", "parts": []}
    ok = all(m["state"] == "checked" for m in matches)
    return {"state": "checked" if ok else "different", "parts": matches}


def _instances(prefix, ir, definition, parts, sdf):
    instances = []
    for part in parts:
        rows = [p for p in ir.pins if p["component_id"] == part["id"]]
        try:
            columns = _unit_map(prefix, definition.model, part)
            checked, unit = _pin_check(part, rows, definition, columns)
            reason = None if checked else "pin_map_unverified"
        except ValueError as exc:
            checked, unit, reason = False, None, str(exc)
        pins = [
            {
                key: p[key]
                for key in ("name", "number", "direction", "hidden", "sheet_position")
            }
            for p in rows
        ]
        instances.append(
            {
                "id": part["id"],
                "sheet": part["sheet_index"],
                "reference": part["effective_reference"],
                "unit": unit,
                "elements": part["device_definition_source"].get("elements"),
                "package": part["properties"].get("PACKAGE"),
                "value": part["value"],
                "properties_sha256": _digest(part["properties_raw"].encode()),
                "anchor": part["raw_position"],
                "angle": part["rotation_deg"],
                "mirror": part["mirror"],
                "pins": pins,
                "pins_checked": checked,
                "pin_error": reason,
                "sdf": _sdf_check(sdf, part, pins, ir.flat_parts),
            }
        )
    return instances


def _packages(instances):
    """Count shared rails once per physical package, retaining per-unit evidence."""
    groups = defaultdict(list)
    for item in instances:
        if item["unit"]:
            groups[item["sheet"], item["reference"].rpartition(":")[0]].append(item)
    result = []
    for (sheet, ref), items in groups.items():
        units = sorted(i["unit"] for i in items)
        packages = {i["package"] for i in items}
        power = [
            {p["name"]: p["number"] for p in i["pins"] if p["hidden"]} for i in items
        ]
        nets = [
            part["power_nets"]
            for i in items
            if i["sdf"]
            for part in i["sdf"]["parts"]
            if "power_nets" in part
        ]
        consistent = (
            bool(ref)
            and len(set(units)) == len(units)
            and len(packages) == 1
            and all(row == power[0] for row in power)
            and all(row == nets[0] for row in nets)
            and all(i["pins_checked"] for i in items)
        )
        numbers = {p["number"] for i in items for p in i["pins"]}
        result.append(
            {
                "sheet": sheet,
                "reference": ref,
                "units": units,
                "consistent": consistent,
                "complete": consistent and len(units) == items[0]["elements"],
                "shared_power": power[0] if consistent else None,
                "distinct_pins": len(numbers),
            }
        )
    return result


def _snapshot(settings, source):
    path = settings.resolve(source, must_exist=True)
    if (
        path.suffix.lower() != ".pdsprj"
        or ".invalid" in path.name.lower()
        or not path.is_file()
    ):
        raise ValueError("expected an authorized .pdsprj")
    with path.open("rb") as file:
        blob = file.read(MAX_FILE + 1)
    if len(blob) > MAX_FILE:
        raise ValueError("project size exceeds limit")
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        if sum(i.file_size for i in archive.infolist()) > MAX_FILE:
            raise ValueError("uncompressed project exceeds limit")
    return path, blob


def _template_check(blob, path, ir):
    reasons = []
    if ir.diagnostics or ir.unknown_records:
        reasons.append("unresolved_records")
    if ir.terminals:
        reasons.append("terminals")
    if ir.wires:
        reasons.append("wired")
    if len([s for s in ir.sheets if s["name"] != "__DEFAULT__"]) != 1 or any(
        p["sheet_index"] != 0 for p in ir.components
    ):
        reasons.append("multiple_sheets")
    if reasons:
        return {}, reasons
    try:
        return library(blob, path), []
    except (ValueError, struct.error):
        return {}, ["template_unverified"]


def extract_project(settings, source, catalog, *, sdf_path=None):
    """Produce local diagnostics, never copy DSN bodies or promote write permissions."""
    path, blob = _snapshot(settings, source)
    sdf = None
    if sdf_path is not None:
        sdf_file = settings.resolve(sdf_path, must_exist=True)
        if (
            not sdf_file.name.lower().endswith((".sdf", ".sdf.txt"))
            or sdf_file.stat().st_size > MAX_FILE
        ):
            raise ValueError("expected a logical SDF")
        sdf = read_sdf_file(sdf_file)
    ir = _read_circuit_bytes(blob, path)
    dsn, _ = _members(blob)
    prefix = dsn[: ir.sheets[0]["offset"] - 5]
    templates, blocked = _template_check(blob, path, ir)
    groups = defaultdict(list)
    for part in ir.components:
        groups[part["device"]].append(part)
    models = set(groups)
    legacy = "7SEG" in models and catalog.search("7SEG")["state"] == "not_found"
    family = set()
    if legacy:
        family = {name for name in catalog._by_name if name.startswith("7seg-")}
    candidates = _candidates(settings, catalog, models | family)
    records = {}
    for model, parts in sorted(groups.items()):
        key = model.strip().casefold()
        record = {
            "count": len(parts),
            "capabilities": ["identify"],
            "limitations": list(blocked),
        }
        records[model] = record
        try:
            definition = embedded_definition(prefix, model)
        except ValueError as exc:
            record["limitations"].append(str(exc))
            record["match"] = {"state": "unresolved", "candidates": []}
            continue
        pool = candidates[key]
        if model == "7SEG" and legacy:
            pool = [entry for name in sorted(family) for entry in candidates[name]]
        instances = _instances(prefix, ir, definition, parts, sdf)
        actual_packages = sorted(
            {item["package"] for item in instances if item["package"]}
        )
        match = _match(definition, pool, bool(catalog.errors), actual_packages)
        packages = _packages(instances)
        record.update(
            definition_sha256=_digest(definition.body),
            attributes_sha256=_digest(definition.text),
            defaults=definition.defaults,
            device_attributes=definition.device,
            symbol_pins=[asdict(p) for p in definition.pins],
            match=match,
            packages=packages,
            instances=instances,
        )
        capabilities = record["capabilities"]
        limitations = record["limitations"]
        capabilities.append("read_definition")
        if match["state"] not in ("identical", "corroborated"):
            limitations.append(match["state"])
        if all(i["pins_checked"] for i in instances) and all(
            p["consistent"] for p in packages
        ):
            capabilities.append("check_pins")
        else:
            limitations.append("pin_map_unverified")
        if any(i["unit"] or (i["elements"] or 0) > 1 for i in instances):
            limitations.append("multi_unit")
            if not packages or not all(p["complete"] for p in packages):
                limitations.append("incomplete_or_conflicting_units")
        if any(p["hidden"] for i in instances for p in i["pins"]):
            limitations.append("hidden_power")
        if sdf is not None:
            if all(i["sdf"]["state"] == "checked" for i in instances):
                capabilities.append("sdf_endpoints")
            else:
                limitations.append("sdf_not_confirmed")
        if model in templates and "check_pins" in capabilities:
            capabilities.append("read_clean_template")
    identity = {
        "project_sha256": _digest(blob),
        "sdf_sha256": sdf.source_sha256 if sdf else None,
        "inventory_sha256": _digest(_encode(catalog.manifest)),
        "extractor": EXTRACTOR,
    }
    return {
        "source": path.name,
        **identity,
        "evidence_id": _digest(_encode(identity)),
        "unknown_records": len(ir.unknown_records),
        "diagnostics": len(ir.diagnostics),
        "devices": records,
    }
