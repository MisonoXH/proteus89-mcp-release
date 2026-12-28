"""Disk checkpoints for native edits. Only a confirmed save authorizes restoration."""

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

import win32file

from .controller import Controller, ControllerError
from .project import inspect_project, sha256_file


class Conflict(ControllerError):
    def __init__(self, reason, **extra):
        super().__init__(
            "Rollback conflict: " + reason,
            hint="Preserve the current project and checkpoint. Inspect both before continuing.",
            details=dict(reason=reason, **extra),
        )


def _snapshot(cfg, digest):
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise Conflict("invalid snapshot hash")
    path = cfg.artifact_dir / "checkpoints" / (digest + ".pdsprj")
    if cfg.resolve(path) != path:
        raise Conflict("redirected checkpoint")
    return path


def _check(path, digest):
    if path.resolve() != path or not path.is_file() or sha256_file(path) != digest:
        raise Conflict("file changed or missing", file=str(path))


def _stage(source, folder, digest):
    import shutil

    with tempfile.NamedTemporaryFile(dir=folder, suffix=".pdsprj", delete=False) as f:
        path = Path(f.name)
        with source.open("rb") as src:
            shutil.copyfileobj(src, f)
        f.flush()
        os.fsync(f.fileno())
    _check(path, digest)
    return path


def checkpoint(cfg, live):
    path = cfg.resolve(live.path, must_exist=True)
    if path != live.path or path.suffix.lower() != ".pdsprj":
        raise Conflict("unverified checkpoint source")
    snap = _snapshot(cfg, live.digest)
    if not snap.exists():
        snap.parent.mkdir(parents=True, exist_ok=True)
        _stage(path, snap.parent, live.digest).rename(snap)
    _check(snap, live.digest)
    _check(path, live.digest)
    return dict(
        project=str(path),
        snapshot=str(snap),
        before=live.digest,
        session_id=live.session_id,
        owned=live.target.owned,
    )


def restore(
    cfg, journal, job_id, project_path, confirm=False, expected_plan_sha256=None
):
    record = journal.read(job_id)
    point = record.get("checkpoint", {})
    if (
        record["tool"] not in {"proteus_save", "proteus_close"}
        or not point.get("after")
        or not point.get("owned")
    ):
        raise Conflict("no confirmed save of an owned project")
    path = cfg.resolve(project_path)
    snap = _snapshot(cfg, point["before"])
    if (
        path != Path(point["project"])
        or path.suffix.lower() != ".pdsprj"
        or not path.is_relative_to(cfg.workspace)
        or path.is_relative_to(snap.parent)
        or snap != Path(point["snapshot"])
    ):
        raise Conflict("project or snapshot path mismatch")
    _check(path, point["after"])
    _check(snap, point["before"])
    inspect_project(snap)
    plan = dict(
        job_id=job_id,
        project=str(path),
        current=point["after"],
        restore=point["before"],
    )
    token = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
    result = dict(plan=plan, plan_sha256=token, preview=not confirm)
    if not confirm:
        return result
    if cfg.read_only:
        raise ValueError("rollback disabled in read-only mode")
    if expected_plan_sha256 != token:
        raise Conflict("preview hash mismatch")
    if Controller._open_proteus_processes():
        raise Conflict("close Proteus before restoring")
    if point["after"] == point["before"]:
        return dict(result, restored=False, unchanged=True)
    if path.stat().st_nlink != 1:
        raise Conflict("project is hard-linked")
    # The replacement and the displaced file must remain on the same volume.
    directory = Path(tempfile.mkdtemp(dir=path.parent, prefix=".proteus-rollback-"))
    candidate = _stage(snap, directory, point["before"])
    backup = directory / "displaced.pdsprj"
    inspect_project(candidate)
    if Controller._open_proteus_processes():
        raise Conflict("Proteus started during rollback")
    _check(snap, point["before"])
    _check(candidate, point["before"])
    _check(path, point["after"])
    try:
        # pywin32 takes the replacement first, unlike the Win32 API.
        win32file.ReplaceFile(str(candidate), str(path), str(backup), 0, None, None)
        _check(backup, point["after"])
        _check(path, point["before"])
        inspect_project(path)
    except Exception as exc:
        raise Conflict(
            "replacement or readback failed",
            backup=str(backup),
            candidate=str(candidate),
            cause=str(exc),
        ) from exc
    return dict(
        result, restored=True, backup=str(backup), restored_sha256=point["before"]
    )
