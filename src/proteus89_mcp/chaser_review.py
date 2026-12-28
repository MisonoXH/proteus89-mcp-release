"""Tie a generated AT89C51 LED board to existing 8.9 captures without running PDS."""

import hashlib
import json
from dataclasses import dataclass

from . import capture, mcu
from .controller import ControllerError
from .drawing.base import EMPTY, HASHES, WORK
from .drawing.chaser import HEX
from .erc import read_erc_file
from .evidence import check_snapshot, snapshot
from .pdsprj_reader import read_circuit_ir
from .project import sha256_file
from .sdf import read_sdf_file
from .validation import validate_circuit


@dataclass(frozen=True)
class Archive:
    mhz: int
    capture: str
    erc: str
    save: str
    reopen: str
    fingerprint: str


# Pin both the generated container and the complete, independently stored evidence.
ARCHIVES = {
    "dbeccaf435fd55304bba122d814f4f55fe03f64dc2bd600e53708389d63c47bd": Archive(
        12,
        "capture-tkx3w2sh",
        "ercmh91n3_b",
        "save-9jo73uq4",
        "reopen-rgwjni39",
        "268e2438343d64d60bbf34e2f26ae55e57e9003d1d84ab34e1275f7938f732ea",
    ),
    "06b5618aff4dc2300c94c87c81655078106609da6336308188f0d8fc5d5d491c": Archive(
        6,
        "capture-xtm8kiya",
        "ercdh0s6w4t",
        "save-dddy7twx",
        "reopen-gidq561_",
        "14696f8f8366b7e2a9d2ee081527264524786c3f1ce4e02b4214ea7e5a8350aa",
    ),
}
HINTS = {
    "input": "Generate the default at89c51 LED board at 12 or 6 MHz with no custom firmware, reset or duration.",
    "archive": "Check the local 0.5.0c evidence and workspace paths. Do not substitute another board's reports.",
    "firmware": "Compare P2.hex with RunningLight51.hex and verify U1 PROGRAM and CLOCK.",
    "netlist": "Check branch, supply, XTAL1 and RST connections against the native SDF.",
    "erc": "Check the ERC project path, diagnostics and completion markers.",
    "waveform": "Inspect P2 bit order, active-low levels and the native TIME values.",
    "reopen": "Check the pre-save backup, saved and reopened projects, SDF and graph exports.",
}


def _reject(stage, reason, **details):
    raise ControllerError(
        f"Chaser verification failed at {stage}: {reason}",
        hint=HINTS[stage],
        details=dict(stage=stage, **details),
    )


def _compare(ir, sdf, firmware):
    comparison = validate_circuit(ir, sdf)
    if not comparison["verified"]:
        diff = comparison["comparison"]
        _reject(
            "netlist",
            "native SDF mismatch",
            issues=comparison["issues"][:16],
            missing=diff["missing"],
            extra=diff["extra"],
            changed=diff["changed"][:32],
        )
    mcu.verify_chaser(ir, sdf, firmware)
    return comparison["counts"]


def verify(cfg, project_path, parent, p2_check=None):
    stage = "input"
    try:
        project = cfg.resolve(project_path, must_exist=True)
        digest = sha256_file(project)
        spec = ARCHIVES.get(digest)
        if not spec:
            _reject(stage, "unsupported board", unsupported=True, project_sha256=digest)
        if (
            parent["tool"] != "proteus_generate_circuit"
            or parent["state"] != "succeeded"
            or not parent.get("product")
            or project != cfg.workspace / parent["product"]
            or parent["files"].get(parent["product"]) != digest
        ):
            _reject(stage, "wrong drawing job")
        root = WORK / "roadmap-0.5.0c"
        folder = root / "waveforms" / spec.capture
        erc = root / spec.erc / "10"
        first = folder / "first"
        saved, reopened = root / spec.save, root / spec.reopen
        backup = saved / "Last Loaded Circuit.pdsbak"
        stage = "archive"
        archived = [
            folder / "capture.json",
            backup,
            erc / "Circuit1.pdsprj",
            erc / "report.txt",
            erc / mcu.NAME,
        ]
        for d in (first, folder / "repeat", saved, reopened):
            archived.extend(
                d / name
                for name in (
                    "Circuit.pdsprj",
                    mcu.NAME,
                    "native.SDF",
                    "wave.txt",
                    "graph.png",
                )
            )
        inputs = [
            EMPTY,
            HEX,
            project,
            project.with_name(mcu.NAME),
            project.with_name("design.json"),
        ]
        for path in inputs + archived:
            if cfg.resolve(path, must_exist=True) != path:
                _reject(stage, "redirected evidence", path=str(path))
        files = snapshot(cfg, inputs + archived)

        def sha(path):
            return files[path.relative_to(cfg.workspace).as_posix()]

        if any(files.get(k) != v for k, v in parent["files"].items()):
            _reject(stage, "drawing artifacts no longer match their job")
        manifest = {p.relative_to(root).as_posix(): sha(p) for p in archived}
        fingerprint = hashlib.sha256(
            json.dumps(manifest, sort_keys=True).encode()
        ).hexdigest()
        if fingerprint != spec.fingerprint:
            _reject(
                stage,
                "archived files changed",
                actual=fingerprint,
                expected=spec.fingerprint,
            )
        if any(
            sha(p) != digest
            for p in (first / "Circuit.pdsprj", erc / "Circuit1.pdsprj", backup)
        ):
            _reject(stage, "project not identical to native input")

        stage = "input"
        blank = read_circuit_ir(EMPTY)
        if (
            sha(EMPTY) != HASHES[EMPTY]
            or blank.components
            or blank.nets
            or blank.terminals
            or blank.diagnostics
        ):
            _reject(stage, "invalid blank template")
        stage = "firmware"
        path, blob, ir, _, _ = capture._load(cfg, project)
        firmware = mcu.identify(ir, blob=blob)
        if (
            ir.project_hash != digest
            or not firmware
            or firmware["file"] != mcu.NAME
            or firmware["clock"] != f"{spec.mhz}MHz"
            or sha(HEX) != mcu.SHA256
        ):
            _reject(stage, "firmware or clock mismatch")
        for d in (path.parent, erc, saved, reopened):
            mcu.firmware(cfg, d / mcu.NAME)

        stage = "netlist"
        sdf = read_sdf_file(first / "native.SDF")
        counts = _compare(ir, sdf, firmware)
        stage = "erc"
        rules = read_erc_file(erc / "report.txt", project=erc / "Circuit1.pdsprj")
        if not rules["passed"]:
            _reject(stage, rules["status"], erc=rules)

        stage = "waveform"
        wave = capture.replay(cfg, folder, 0, 100, None, p2_check)
        # The native graph records all-high handoffs between low assertions.
        sequence = [value for i in range(21) for value in (255, 255 ^ (1 << (i % 8)))]
        if (
            wave["axis"] != "TIME"
            or wave["axis_unit"] != "s"
            or "chaser" not in wave
            or wave["p2"]["sequence"] != sequence
            or wave["p2"]["issues"]
            or wave["total"] != len(wave["rows"])
        ):
            _reject(stage, "P2 assertions failed", p2=wave["p2"], directory=str(folder))
        stage = "reopen"
        if sha(saved / "Circuit.pdsprj") != sha(reopened / "Circuit.pdsprj"):
            _reject(stage, "reopened file differs from saved project")
        for d in (saved, reopened):
            native = read_sdf_file(d / "native.SDF")
            if capture.canonical(native) != capture.canonical(sdf) or sha(
                d / "wave.txt"
            ) != sha(first / "wave.txt"):
                _reject(stage, "netlist or waveform changed", directory=str(d))
            _compare(read_circuit_ir(d / "Circuit.pdsprj"), native, firmware)

        stage = "archive"
        status = check_snapshot(cfg, files)
        if status["state"] != "current":
            _reject(stage, "evidence changed during verification", status=status)
        return dict(
            verified=True,
            source="archived_native",
            launched_proteus=False,
            project_sha256=digest,
            drawing_job_id=parent["job_id"],
            template=dict(path=str(EMPTY), sha256=sha(EMPTY), parts=0),
            firmware=firmware,
            counts=counts,
            sdf=str(first / "native.SDF"),
            erc=rules,
            directory=str(folder),
            screenshot=str(first / "graph.png"),
            rows=wave["total"],
            raw_sha256=sha(first / "wave.txt"),
            span_s=float(wave["rows"][-1]["x"]),
            chaser=wave["chaser"],
            p2_sequence_verified=True,
            additional_check=p2_check.model_dump() if p2_check else None,
            reopened=dict(
                verified=True,
                project=str(reopened / "Circuit.pdsprj"),
                sha256=sha(reopened / "Circuit.pdsprj"),
            ),
            archive_sha256=fingerprint,
            evidence_count=len(files),
            _files=files,
        )
    except (ValueError, OSError, KeyError, IndexError) as exc:
        _reject(stage, str(exc))
