"""Build a private 8.9 schematic from complete, locally measured templates."""

from dataclasses import asdict, dataclass, replace
from pathlib import Path

from . import placement_records
from .circuit_builder import (
    checked_layout,
    endpoint_names,
    grid_point,
    plan_ir,
    restore_ir,
)
from .circuit_ir import CircuitIR
from .device_definitions import embedded_definition
from .device_index import _digest
from .drawing.base import EMPTY, GRID, HASHES, PAIR, WIRE_HEADER, _marker, _pstr
from .drawing.gate_records import Device, Sheet, _tables, library
from .graph_records import _members, _pack
from .offline_controls import read_input, verify_local_control
from .offline_devices import INVERTER, LED, MCU, PROFILES, Pin, native_angle
from .offline_layout import Part
from .offline_library import LibraryFiles, LibraryRecord, LibrarySnapshot, build_control
from .offline_orientation import check_labels, oriented_device
from .pdsprj_reader import _parse_dsn, _parse_label_forward, _read_circuit_bytes
from .picker import require
from .placement import same_native_save

BLANK = "roadmap-0.3.0-gate/controls/empty.pdsprj"
LED_PAIR = "roadmap-0.3.0-gate/controls/pair.pdsprj"
LED_DEFINITION = "3c92f6a92456941d24909327ff58fb54db8d6b022ba856d6289e65535867b37f"
MCU_SINGLE = "roadmap-0.3.0-gate/controls/RunningLight51.pdsprj"
MCU_SHA256 = "4ef98fc4956543bd3474ae2135cafef4cc394cfdfb99dda4cc89fb48f392855c"
MCU_DEFINITION = "6210d1ad3754df4c7d128e6138f7dac64430676331e7251f8cbde78b03e3416b"
NOT_PARTS = "roadmap-0.5.0b/palette/LogicParts.pdsprj"
NOT_SHA256 = "89634ebbfdc62d8137664c55610a8fbeff8a109eae658aab07606a1bc80eea16"
NOT_DEFINITION = "1b4d546f4964cc6a72d32cb300fa5f28bb6cf57a34587b653f9b930f42d65e69"


@dataclass(frozen=True)
class Control:
    single: str
    single_sha256: str
    pair: str
    pair_sha256: str
    library_definition_sha256: str
    definition_sha256: str


# Only fingerprints and paths to private controls, never embedded library bytes.
CONTROLS = {
    "RES": Control(
        "res/single",
        "d7fdf4e75f777c9bcbd12d6a19cafba9ea155f045bcb04123abe631b140bc255",
        "res/pair",
        "0eb30d5d2a9e7d0824b1a69ad83de5a9b82505ba32dbde7216ff2ab9e5be111d",
        "e086a12db585e8dafb1ae210ecfc5e4abce1cd3d8a9d82f131f856ab62d59fbf",
        "fd0e5c3b0906944b2a5f8ed472f8577f52777b1db16aae51f12118f36c5b1889",
    ),
    "CAP": Control(
        "cap/single",
        "4346f26d6854eea7664fb80357833ed97c076c3d065bf26032641537d35b97e6",
        "cap/pair",
        "7b7e6131c8f06ee3d7414c4e668cf32e97afbf5bdf6881bbd06963117176d9d7",
        "460c1355449bea79a5d6b80f7639caeec8b5b776b8e11eb683f097e89b08961b",
        "3fafa87612fbea821667d0567110487b95fbc1028801bfb2b51f7e2b153555a6",
    ),
}


# The installed service resolves only these fixed names. The original paths
# remain available explicitly for existing development workspaces.
CONTROL_FILES = {
    BLANK: ("empty.pdsprj", HASHES[EMPTY], None),
    LED_PAIR: ("led-res.pdsprj", HASHES[PAIR], LED),
    MCU_SINGLE: ("at89c51.pdsprj", MCU_SHA256, MCU),
    NOT_PARTS: ("not.pdsprj", NOT_SHA256, INVERTER),
    **{
        folder + "/Circuit.pdsprj": (f"{model.lower()}-{kind}.pdsprj", digest, model)
        for model, control in CONTROLS.items()
        for kind, folder, digest in (
            ("single", control.single, control.single_sha256),
            ("pair", control.pair, control.pair_sha256),
        )
    },
}


@dataclass(frozen=True)
class ControlFiles:
    directory: Path
    portable: bool = True
    local: bool = False

    def __post_init__(self):
        require(
            self.portable or not self.local, "local controls require fixed filenames"
        )
        path = self.directory.absolute()
        require(path.resolve() == path and path.is_dir(), "expected local controls")
        object.__setattr__(self, "directory", path)

    def read(self, key, *, blank=None):
        filename, digest, _ = CONTROL_FILES[key]
        name = filename if self.portable else key
        path = self.directory / name
        blob = read_input(path, f"control {name}")
        if self.local:
            verify_local_control(filename, blob, blank=blank)
        else:
            require(_digest(blob) == digest, f"changed control {name}")
        return path, blob

    def inventory(self):
        """Report all file requirements even when the blank itself is missing."""
        results = {}
        for key, (filename, digest, model) in CONTROL_FILES.items():
            item = {"model": model, "sha256": digest}
            if self.local:
                item = {"model": model, "sha256": None, "verification": "local_content"}
            try:
                _, blob = self.read(key)
                item["sha256"] = _digest(blob)
            except (OSError, ValueError) as exc:
                item["error"] = str(exc)
            results[filename if self.portable else key] = item
        return results


@dataclass(frozen=True)
class Template:
    device: Device
    first_row: bytes
    blank_sha256: str
    sources: tuple[str, ...]
    library_records: tuple[LibraryRecord, ...] = ()


def _with_value(device, value):
    """Reuse the measured RC value-label resize before Sheet translates labels."""
    if value == PROFILES[device.kind].value:
        return device
    raw = device.template
    start = _parse_label_forward(raw, 1)["end"]
    label = _parse_label_forward(raw, start)
    require(
        label
        and label["kind"] == "COMPONENT VALUE"
        and label["text"] == PROFILES[device.kind].value,
        "unverified value label",
    )
    end = start + 2 + len(label["text"])
    return replace(device, template=raw[: start + 1] + _pstr(value) + raw[end:])


def _wire_groups(ir: CircuitIR):
    """Group native records by the object containing their second reference.

    The 8.9 routing controls store a lead immediately after that object, in
    slot order (CAP has pin 2 first). Keep logical IDs and tap paths intact.
    """
    slots = {}
    groups = {}
    for i, obj in enumerate([*ir.components, *ir.junctions, *ir.terminals]):
        owner = obj["id"]
        groups[owner] = []
        for slot, contact in enumerate(obj.get("pin_ids", [owner])):
            slots[contact] = (i, slot, owner)
    for wire in ir.wires:
        a, b = wire["endpoint_ids"]
        if slots[a] > slots[b]:
            a, b = b, a
            wire = dict(wire, endpoint_ids=[a, b], points_mm=wire["points_mm"][::-1])
        groups[slots[b][2]].append(wire)
    for leads in groups.values():
        # Equal keys are arms of one junction. Preserve their relative order.
        leads.sort(key=lambda wire: slots[wire["endpoint_ids"][1]][1])
    return groups


def _build(
    blank, templates, ir: CircuitIR, *, replay_legacy=False, replay_definitions=False
):
    """Translate named IR objects to the measured Sheet writer, never file offsets."""
    devices = {p["device"]: templates[p["device"]].device for p in ir.components}
    if (
        not (replay_legacy or replay_definitions)
        or MCU in devices
        or INVERTER in devices
        or any(p["rotation_deg"] for p in ir.components)
    ):
        # Native saves sort the definition table even for unrotated RC.
        # Component records, pin slots and EIDs retain their planned order.
        devices = dict(sorted(devices.items()))
    sheet = Sheet(blank, devices)
    names = endpoint_names(ir)
    groups = {} if replay_legacy else _wire_groups(ir)

    def lead(r):
        a, b = (names[pid] for pid in r["endpoint_ids"])
        pts = [grid_point(p) for p in r["points_mm"]]
        require(
            sheet.points[a] == pts[0] and sheet.points[b] == pts[-1],
            "planned wire does not reach the expected endpoints",
        )
        sheet.wire(a, b, pts[1:-1])

    for i, p in enumerate(ir.components):
        kind, ref = p["device"], p["reference"]
        x, y = grid_point(p["position_mm"])
        device = oriented_device(templates[kind].device, p["rotation_deg"])
        sheet.devices[kind] = _with_value(device, p["value"])
        sheet.part(ref, kind, p["value"], x // GRID, y // GRID)
        if i == 0:
            # Preserve the entire measured first CDB row, including the CAP10
            # variant. Only the measured equal-length reference may change.
            row = templates[kind].first_row
            label = _pstr(PROFILES[kind].reference)
            require(
                len(_pstr(ref)) == len(label) and row.count(label) == 1,
                "ambiguous native reference",
            )
            sheet.rows[0] = row.replace(label, _pstr(ref))
        for wire in groups.get(p["id"], ()):
            lead(wire)
    for node in ir.junctions:
        sheet.tee(node["id"], grid_point(node["position_mm"]))
        for wire in groups.get(node["id"], ()):
            lead(wire)
    terminals = {t["id"]: t for t in ir.terminals}
    for r in ir.wires:
        b = r["endpoint_ids"][1]
        if b in terminals:
            terminal = terminals[b]
            x, y = grid_point(terminal["position_mm"])
            sheet.terminal(b, terminal["symbol"], x // GRID, y // GRID)
        elif not replay_legacy:
            continue
        lead(r)
    return sheet.build()


def _check_device(device, spec):
    require(
        (device.package or None) == spec.package
        and tuple(Pin(p.name, p.number, *p.position, p.direction) for p in device.pins)
        == spec.pins,
        f"unexpected {device.kind} package or pin list",
    )
    oriented_device(device, spec.default_angle)


def _not_template(root, blank):
    """Reproduce all three unconnected instances using a single measured style."""
    from .drawing.trace_records import insert_symbol, symbols

    path, control = root.read(NOT_PARTS, blank=blank)
    devices = library(control, path)
    require(list(devices) == [INVERTER], "unexpected logic parts control")
    device = devices[INVERTER]
    _check_device(device, PROFILES[INVERTER])
    require(
        _digest(embedded_definition(device.library, INVERTER).body) == NOT_DEFINITION,
        "unexpected NOT definition",
    )
    sheet = Sheet(blank, devices)
    for i, x in enumerate((-18, 2, 22), 1):
        sheet.part(f"U{i}", INVERTER, INVERTER, x, 18)

    template = Template(device, sheet.rows[0], _digest(blank), (_digest(control),))
    if same_native_save(sheet.build(), control):
        return template

    # Like drawing.logic_records.Logic, account for two built-in source
    # symbols in the control's sorted directory. Neither is an instance or
    # part of the returned template. New drawings only import the NOT device.
    native, _ = _members(control)
    entries, _ = symbols(native)
    require(
        {"$DCGEN", "$DCLOCK0", "$MKRBUSNODE"} <= entries.keys(),
        "cannot reproduce native NOT control",
    )
    dc = native[entries["$DCGEN"] : entries["$DCLOCK0"]]
    clock = native[entries["$DCLOCK0"] : entries["$MKRBUSNODE"]]
    base, _ = _members(blank)
    prefix = base[: _parse_dsn(base).sections[0]["offset"] - 5]
    prefix = insert_symbol(prefix, "$DCGEN", dc)
    prefix = insert_symbol(prefix, "$DCLOCK0", clock)
    sheet.definitions = dc + clock + sheet.definitions
    rebuilt = sheet.build()
    dsn, cdb = _members(rebuilt)
    rebuilt = _pack(rebuilt, prefix + dsn[len(prefix) :], cdb)
    require(same_native_save(rebuilt, control), "cannot reproduce native NOT control")
    return template


def _mcu_template(root, blank):
    """Reproduce the unconnected, firmware-free U1 with its complete native CDB."""
    path, single = root.read(MCU_SINGLE, blank=blank)
    devices = library(single, path)
    require(list(devices) == [MCU], "unexpected MCU control")
    spec = PROFILES[MCU]
    device = devices[MCU]
    _check_device(device, spec)
    ir = _read_circuit_bytes(single, path)
    (part,) = ir.components
    prefix = _members(single)[0][: ir.sheets[0]["offset"] - 5]
    require(
        part["cdb_pin_count"] == len(spec.pins)
        and part["properties"] == spec.properties
        and _digest(embedded_definition(prefix, MCU).body) == MCU_DEFINITION,
        "unexpected MCU control definition or properties",
    )
    sheet = Sheet(blank, devices)
    sheet.part(spec.reference, MCU, spec.value, -41, 18)
    template = Template(device, sheet.rows[0], _digest(blank), (_digest(single),))
    if same_native_save(sheet.build(), single):
        return template

    # This particular native save also retained an unused RES definition.
    # Reproduce it only for the control comparison, never add a phantom R1.
    extra = embedded_definition(prefix, "RES")
    require(
        _digest(extra.body) == CONTROLS["RES"].definition_sha256,
        "unexpected RES definition",
    )
    sheet.definitions += _pstr("RES") + extra.stamp + extra.body
    require(
        same_native_save(sheet.build(), single), "cannot reproduce native MCU control"
    )
    return template


def _led_template(root, blank):
    """Rebuild the complete native D1/R1 pair. The older single LED has no CDB pins."""
    path, pair = root.read(LED_PAIR, blank=blank)
    devices = library(pair, path)
    require(list(devices) == [LED, "RES"], "unexpected LED pair")
    device = devices[LED]
    _check_device(device, PROFILES[LED])
    sheet = Sheet(blank, devices)
    sheet.part("D1", LED, LED, 0, 0)
    sheet.part("R1", "RES", "10k", 12, 0)
    require(same_native_save(sheet.build(), pair), "cannot reproduce native LED pair")
    return Template(device, sheet.rows[0], _digest(blank), (_digest(pair),))


def _template(root, blank, model):
    if model == INVERTER:
        return _not_template(root, blank)
    if model == MCU:
        return _mcu_template(root, blank)
    if model == LED:
        return _led_template(root, blank)
    record = CONTROLS[model]
    spec = PROFILES[model]
    path, one = root.read(record.single + "/Circuit.pdsprj", blank=blank)
    _, pair = root.read(record.pair + "/Circuit.pdsprj", blank=blank)
    comp = placement_records._components(one, path, record.definition_sha256, model)
    require(list(comp) == [spec.reference], "expected single passive control")
    c = comp[spec.reference]
    dsn, cdb = _members(one)
    ir = _read_circuit_bytes(one, path)
    symbol = embedded_definition(dsn[: ir.sheets[0]["offset"] - 5], model)
    # _components already matched *both* CDB numbers, pin order, coordinates
    # and the exact embedded definition. Do not infer pins for compact CDBs.
    require(
        c["cdb_pin_count"] == len(symbol.pins) == 2
        and all(not p.number for p in symbol.pins),
        "expected two complete native passive pins",
    )
    device = Device(
        _pstr(model) + symbol.stamp + symbol.body,
        dsn[c["record_offset"] - 1 : c["record_end"]],
        model,
        spec.package,
        c["properties_raw"].encode("ascii"),
        tuple(replace(p, number=p.name) for p in symbol.pins),
        (c["raw_position"]["x"], c["raw_position"]["y"]),
        c["rotation_raw_s16"],
    )
    # Sheet.build places the first row immediately after the measured count.
    row, _ = _tables(device, 1, spec.reference, spec.value)
    template = Template(
        device, cdb[96 : 96 + len(row)], _digest(blank), (_digest(one), _digest(pair))
    )
    trial = []
    for ref, x, y, native in (
        (spec.reference, 5.08, 10.16, one),
        (spec.reference[0] + "7", 50.80, 25.40, pair),
    ):
        trial.append(Part(model=model, reference=ref, x_mm=x, y_mm=y))
        draft, errors = plan_ir(trial, blank_sha256=template.blank_sha256)
        require(not errors, "invalid template control geometry")
        rebuilt = _build(blank, {model: template}, draft)
        require(
            same_native_save(rebuilt, native), f"cannot reproduce {ref} native control"
        )
    return template


@dataclass(frozen=True)
class _MemoryControls:
    devices: dict[str, Device]

    def read(self, key, *, blank):
        name, _, model = CONTROL_FILES[key]
        blob = build_control(
            blank, self.devices, model, pair=name.endswith("-pair.pdsprj")
        )
        verify_local_control(name, blob, blank=blank)
        # A display name for the in-memory reader, never a file to open.
        return Path(name), blob


def _library_template(snapshot, blank, model):
    devices, records = {}, []
    for kind in (LED, "RES") if model == LED else (model,):
        device, record = snapshot.device(kind, _definition(kind))
        if kind in CONTROLS:
            require(
                record.definition_sha256 == CONTROLS[kind].library_definition_sha256,
                f"unexpected {kind} library definition",
            )
        _check_device(device, PROFILES[kind])
        devices[kind] = device
        records.append(record)
    template = _template(_MemoryControls(devices), blank, model)
    return replace(template, library_records=tuple(records))


def load_templates(root, models):
    """Report every missing or unsupported control before attempting a write."""
    if not isinstance(root, (ControlFiles, LibraryFiles)):
        root = ControlFiles(root, portable=False)
    require(
        root.directory.is_absolute() and root.directory.resolve() == root.directory,
        "expected a local calibration root",
    )
    templates, missing = {}, {}
    snapshot = LibrarySnapshot(root) if isinstance(root, LibraryFiles) else None
    try:
        blank = root.blank() if snapshot else root.read(BLANK)[1]
    except (OSError, ValueError) as exc:
        blank = None
        missing["blank"] = str(exc)
    for model in sorted(set(models)):
        if model not in PROFILES:
            missing[model] = "no verified offline template"
        elif blank is None:
            missing[model] = "blank control required for template verification"
        else:
            try:
                templates[model] = (
                    _library_template(snapshot, blank, model)
                    if snapshot
                    else _template(root, blank, model)
                )
            except (OSError, ValueError) as exc:
                missing[model] = str(exc)
    return blank, templates, missing


def _definition(model):
    if model == INVERTER:
        return NOT_DEFINITION
    if model == MCU:
        return MCU_DEFINITION
    return LED_DEFINITION if model == LED else CONTROLS[model].definition_sha256


def _fingerprint(model, template):
    result = {"embedded_sha256": _definition(model)}
    if template.library_records:
        result["library_records"] = [asdict(r) for r in template.library_records]
    if model == INVERTER:
        return {**result, "unconnected_sha256": template.sources[0]}
    if model == MCU:
        return {**result, "single_sha256": template.sources[0]}
    if model == LED:
        return {**result, "pair_sha256": template.sources[0]}
    control = CONTROLS[model]
    return {
        **result,
        "source_library_sha256": control.library_definition_sha256,
        "single_sha256": template.sources[0],
        "pair_sha256": template.sources[1],
    }


def fingerprints(templates, blank=None):
    digest = (
        next(iter(templates.values())).blank_sha256
        if templates
        else (_digest(blank) if blank is not None else None)
    )
    return {
        "blank_sha256": digest,
        "devices": {m: _fingerprint(m, templates[m]) for m in sorted(templates)},
    }


def _matches(actual, expected, *, skip=()):
    return all(
        k in actual and actual[k] == v for k, v in expected.items() if k not in skip
    )


def _partition(ir):
    """Compare all flattened endpoints, independent of the reader's net numbering."""
    result = []
    for net in ir.nets:
        require(
            not net["hierarchy_instances_expanded"]
            and 0 < len(net["endpoints"]) == net["endpoint_count"],
            "unexpected hierarchy or endpoint count",
        )
        result.append(
            sorted(
                (
                    p["pin_id"],
                    p["reference"],
                    p["pin"],
                    p["component_id"],
                    p["source_pin_id"],
                    net["name"],
                    net["name_source"],
                    net["supply"],
                    net["ground"],
                )
                for p in net["endpoints"]
            )
        )
    return sorted(result)


def _check_record_stream(dsn, ir):
    """Walk the measured root sequentially, independent of the routing plan.

    A scan for WIRE signatures alone accepts dangling gaps and delayed leads.
    At the second slot referencing a wire the next record must be that wire.
    """
    sheet = ir.sheets[0]
    cursor = sheet["object_start"]
    pending = set()
    wires = {w["offset"]: w for w in ir.wires}

    def consume(kind, start, end, refs):
        nonlocal cursor
        require(start == cursor, f"unexpected DSN object at {start}, expected {cursor}")
        cursor = end
        for target in refs:
            if not target:
                continue
            require(target in wires, f"unknown or repeated wire at {target}")
            if target not in pending:
                pending.add(target)
                continue
            pending.remove(target)
            require(
                target == cursor,
                f"{kind} wire at {target} must follow its second reference at {cursor}",
            )
            wire = wires.pop(target)
            count = len(wire["raw_points"])
            header = WIRE_HEADER + count.to_bytes(2, "little")
            require(dsn.startswith(header, cursor), "unexpected DSN wire header")
            cursor += len(header) + 8 * count

    for part in ir.components:
        consume("pin", part["record_offset"] - 1, part["record_end"], part["pin_refs"])
    for node in ir.junctions:
        consume("junction", node["offset"], node["offset"] + 25, node["wire_refs"])
    for terminal in ir.terminals:
        marker = _marker(terminal["symbol"], grid_point(terminal["position_mm"]))
        (target,) = terminal["wire_refs"]
        require(
            dsn.startswith(marker[:-4] + target.to_bytes(4, "little"), cursor),
            "unexpected DSN terminal record",
        )
        consume("terminal", cursor, cursor + len(marker), [target])
    require(
        not wires
        and not pending
        and cursor + 1 == sheet["object_end"]
        and dsn[cursor] == 255,
        "unconsumed wires or unexpected DSN sheet boundary",
    )


def _readback(blob, expected: CircuitIR):
    """Verify logical identities against the draft and physical references against the file."""
    ir = _read_circuit_bytes(blob, Path("Circuit.pdsprj"))
    require(
        ir.schema_version == expected.schema_version
        and ir.source_format_version == expected.source_format_version
        and len(ir.sheets) == len(expected.sheets)
        and all(_matches(a, e) for a, e in zip(ir.sheets, expected.sheets, strict=True))
        and not (ir.diagnostics or ir.unknown_records or ir.hierarchy or ir.annotations)
        and len(ir.components) == len(expected.components)
        and ir.flat_parts == expected.flat_parts
        and len(ir.pins) == len(expected.pins)
        and len(ir.wires) == len(expected.wires)
        and len(ir.junctions) == len(expected.junctions)
        and len(ir.terminals) == len(expected.terminals)
        and len(ir.nets) == len(ir.sheet_nets) == len(expected.nets),
        "unexpected project structure or values",
    )
    dsn, _ = _members(blob)
    prefix = dsn[: ir.sheets[0]["offset"] - 5]
    for model in {c["device"] for c in expected.components}:
        require(
            _digest(embedded_definition(prefix, model).body) == _definition(model),
            "wrong embedded definition",
        )

    # Map physical order back to the original, stable IR IDs.
    _check_record_stream(dsn, ir)
    physical = (wire for group in _wire_groups(expected).values() for wire in group)
    refs = {}
    wires = {}
    joints = {j["id"] for j in expected.junctions}
    for wire, planned in zip(ir.wires, physical, strict=True):
        require(
            _matches(wire, planned, skip={"id", "net_id", "endpoint_ids"})
            and [tuple(p) for p in wire["raw_points"]]
            == [grid_point(p) for p in planned["points_mm"]],
            "wire geometry changed",
        )
        wires[planned["id"]] = wire
        for pid in planned["endpoint_ids"]:
            if pid in joints:
                continue
            require(pid not in refs, "implicit junction")
            refs[pid] = wire
    for terminal, planned in zip(ir.terminals, expected.terminals, strict=True):
        wire = refs.get(planned["id"])
        require(
            wire
            and _matches(terminal, planned, skip={"net_id"})
            and terminal["wire_refs"] == [wire["offset"]]
            and wire["net_id"] == terminal["net_id"],
            "terminal symbol, position or wire changed",
        )
    for node, planned in zip(ir.junctions, expected.junctions, strict=True):
        x, y = grid_point(planned["position_mm"])
        arms = [wires[wid] for wid in planned["wire_ids"]]
        require(
            _matches(node, planned, skip={"net_id", "wire_ids"})
            and node["raw_position"] == {"x": x, "y": y}
            and len(arms) == 3
            and node["wire_refs"] == sorted(w["offset"] for w in arms) + [0]
            and all(
                w["net_id"] == node["net_id"]
                and [x, y] in (w["raw_points"][0], w["raw_points"][-1])
                for w in arms
            ),
            "junction position, wire references or net changed",
        )
    for i, (c, planned) in enumerate(
        zip(ir.components, expected.components, strict=True), 1
    ):
        # The reader exposes the measured package through the properties block.
        x, y = grid_point(planned["position_mm"])
        signed = native_angle(planned["device"], planned["rotation_deg"])
        require(
            _matches(c, planned, skip={"package", "rotation_deg"})
            and c["properties"].get("PACKAGE") == planned["package"]
            and c["object_index"] == i
            and c["rotation_deg"] == signed
            and c["rotation_raw_s16"] == signed * 10
            and c["orientation_status"] == "calibrated_orthogonal_89"
            and c["raw_position"] == {"x": x, "y": y, "unit": "10nm"}
            and c["cdb_pin_count"] == len(c["pin_refs"]) == len(planned["pin_ids"])
            and c["pin_refs"]
            == [
                refs[pid]["offset"] if pid in refs else 0 for pid in planned["pin_ids"]
            ],
            "component identity, properties, position or pin slots changed",
        )
        check_labels(
            dsn, c["record_offset"], planned["device"], planned["rotation_deg"], (x, y)
        )
    pins = {p["id"]: p for p in ir.pins}
    require(set(pins) == {p["id"] for p in expected.pins}, "missing or duplicate pin")
    for planned in expected.pins:
        pid = planned["id"]
        p = pins[pid]
        wire = refs.get(pid)
        status = "symbol_wire_checked" if wire else "symbol_only"
        if planned["hidden"]:
            require(wire is None, "wire attached to a hidden supply")
            status = "unresolved"
        require(
            _matches(p, planned, skip={"sheet_net_id", "position_status"})
            and p["wire_ref"] == (wire["offset"] if wire else 0)
            and p["position_status"] == status
            and (not wire or wire["net_id"] == p["sheet_net_id"]),
            "pin identity or wire reference changed",
        )

    require(_partition(ir) == _partition(expected), "unexpected flattened networks")
    remaining = {n["id"]: n for n in ir.sheet_nets}
    for group in expected.sheet_nets:
        ids = group["endpoint_ids"]
        net = remaining.pop(pins[ids[0]]["sheet_net_id"], None)
        # Bridges between two junctions have no direct pin slot at either end.
        members = [wires[w["id"]] for w in expected.wires if w["net_id"] == group["id"]]
        require(
            net
            and _matches(net, group, skip={"id", "endpoint_ids"})
            and all(pins[k]["sheet_net_id"] == net["id"] for k in ids)
            and sorted(net["endpoint_ids"]) == sorted(ids)
            and all(w["net_id"] == net["id"] for w in members)
            and net["wire_offsets"] == sorted(w["offset"] for w in members),
            "unexpected sheet network",
        )
    require(not remaining, "unplanned sheet network")
    counts = {
        "parts": len(ir.components),
        "pins": len(ir.pins),
        "wires": len(ir.wires),
        "nets": len(ir.nets),
    }
    if ir.junctions:
        counts["junctions"] = len(ir.junctions)
    if ir.terminals:
        counts["terminals"] = len(ir.terminals)
    return counts


def check_project(blob, layout):
    """Check the staged file against the saved v1 receipt, without trusting an in-memory draft."""
    return _readback(blob, restore_ir(layout))


def legacy_digest(blank, templates, ir):
    """Identify old receipts in memory only. Never return an obsolete project for delivery."""
    return _digest(_build(blank, templates, ir, replay_legacy=True))


def previous_definition_order(blank, templates, ir):
    """Reproduce only the prior RES-before-CAP directory with current wires."""
    order = list(dict.fromkeys(c["device"] for c in ir.components))
    if order == ["RES", "CAP"] and not any(c["rotation_deg"] for c in ir.components):
        return _build(blank, templates, ir, replay_definitions=True)
    return None


def encode_ir(blank, templates, ir: CircuitIR):
    """Encode a canonical offline draft and independently read the entire result."""
    digest = _digest(blank)
    require(
        templates and all(t.blank_sha256 == digest for t in templates.values()),
        "changed blank template",
    )
    if digest != HASHES[EMPTY]:
        verify_local_control(CONTROL_FILES[BLANK][0], blank)
    checked_layout(ir, blank_sha256=digest)
    blob = _build(blank, templates, ir)
    return blob, _readback(blob, ir)


def render(blank, templates, layout):
    """Compatibility adapter for the original offline_layout.v1 receipt format."""
    return encode_ir(blank, templates, restore_ir(layout, blank_sha256=_digest(blank)))
