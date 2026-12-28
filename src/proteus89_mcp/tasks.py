"""Small atomic task journals, independent of the lifetime of an MCP transport."""

import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

import psutil

from .evidence import check_snapshot, snapshot
from .project import sha256_file


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _task_path(cfg, job_id):
    if not re.fullmatch("[0-9a-f]{32}", job_id):
        raise ValueError("invalid job_id")
    path = cfg.artifact_dir / "tasks" / (job_id + ".json")
    if cfg.resolve(path) != path.absolute():
        raise ValueError("redirected task journal")
    return path


def _persist(cfg, record):
    if cfg.read_only:
        return
    path = _task_path(cfg, record["job_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
    with temp.open("x", encoding="utf8") as f:
        json.dump(record, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


def _evidence(cfg, tool, result, params):
    """Only hash known files, never arbitrary directories or command arguments."""
    files = {}
    product = None
    if tool == "proteus_export_netlist":
        files[Path(result["output"])] = result["sha256"]
    if tool == "proteus_rollback":
        files[Path(result["plan"]["project"])] = result["plan"]["restore"]
        if result.get("backup"):
            files[Path(result["backup"])] = result["plan"]["current"]
    elif "project_path" in params:
        src = cfg.resolve(params["project_path"])
        files[src] = result.get("source_sha256", result.get("project_sha256"))
    if "hex_info" in result:
        hexf = params.get("hex_path") or getattr(params.get("plan"), "hex_path", None)
        if hexf:
            files[cfg.resolve(hexf)] = result["hex_info"]["sha256"]
    if "directory" in result and tool == "proteus_capture_waveform":
        folder = Path(result["directory"])
        product = folder / "capture.json"
        files[folder / "capture.json"] = None
        for stage in ("first", "repeat"):
            step = folder / stage
            files[step / "Circuit.pdsprj"] = result["copy_sha256"]
            files[step / "wave.txt"] = result["raw_sha256"]
            files[step / "native.SDF"] = None
            if result.get("selection") == "native_menu":
                files[step / "selected.txt"] = None
            if "firmware" in result:
                files[step / result["firmware"]["file"]] = result["firmware"]["sha256"]
        if "firmware" in result:
            files[src.with_name(result["firmware"]["file"])] = result["firmware"][
                "sha256"
            ]
    elif result.get("project_path") and "project_sha256" in result:
        project = Path(result["project_path"])
        product = project
        files[project] = result["project_sha256"]
        files[project.with_name("design.json")] = None
        if "firmware" in result:
            files[project.with_name(result["firmware"]["file"])] = result["hex_info"][
                "sha256"
            ]
    root = cfg.workspace.resolve()
    local = [p for p in files if p.is_relative_to(root)]
    hashes = snapshot(cfg, local) if local else {}
    for path in local:
        key = path.relative_to(root).as_posix()
        if files[path] and hashes.get(key) != files[path]:
            raise ValueError("task evidence changed during publication")
    return dict(
        files=hashes,
        outside_workspace=len(files) - len(local),
        product=product.relative_to(root).as_posix() if product in local else None,
    )


class Journal:
    def __init__(self, cfg):
        self.cfg = cfg
        self.current = None

    def start(self, tool):
        if self.current and self.current["state"] == "running":
            raise ValueError("task already running")
        record = dict(
            schema="proteus89.task.v1",
            workspace=str(self.cfg.workspace.resolve()),
            job_id=uuid.uuid4().hex,
            tool=tool,
            pid=os.getpid(),
            process_started=psutil.Process().create_time(),
            state="running",
            started_at=_now(),
        )
        _persist(self.cfg, record)
        self.current = record
        return record

    def finish(self, record, state, **fields):
        if (
            self.current is not record
            or record["state"] != "running"
            or state not in {"succeeded", "failed", "interrupted", "stale", "rejected"}
        ):
            raise ValueError("invalid task transition")
        final = dict(record, state=state, ended_at=_now(), **fields)
        self.current = final
        _persist(self.cfg, final)
        return final

    def mark(self, record, **fields):
        if self.current is not record or record["state"] != "running":
            raise ValueError("invalid checkpoint transition")
        record.update(fields)
        _persist(self.cfg, record)

    def evidence(self, tool, result, params):
        return _evidence(self.cfg, tool, result, params)

    def read(self, job_id):
        if job_id is not None and not re.fullmatch("[0-9a-f]{32}", job_id):
            raise ValueError("invalid job_id")
        record = self.current
        if not record or (job_id and job_id != record["job_id"]):
            if job_id is None:
                return None
            path = _task_path(self.cfg, job_id)
            if not path.is_file() or path.stat().st_size > 65536:
                raise ValueError("unknown or oversized task journal")
            record = json.loads(path.read_text("utf8"))
            if record["schema"] != "proteus89.task.v1" or record["job_id"] != job_id:
                raise ValueError("invalid task journal")
            if Path(record["workspace"]) != self.cfg.workspace.resolve():
                raise ValueError("task was created in another workspace")
        if record["state"] == "running":
            try:
                running = (
                    psutil.Process(record["pid"]).create_time()
                    == record["process_started"]
                )
            except psutil.NoSuchProcess:
                running = False
            if not running:
                return dict(record, state="interrupted", reason="owner_exited")
        return record

    def check(self, record):
        files = dict(record.get("files", {}))
        point = record.get("checkpoint")
        if point:
            project = Path(point["project"])
            if project.is_relative_to(self.cfg.workspace):
                files[project.relative_to(self.cfg.workspace).as_posix()] = point.get(
                    "after", point["before"]
                )
        status = (
            check_snapshot(self.cfg, files)
            if files
            else {"state": "not_applicable"}
        )
        for key, path_key, hash_key in (
            ("checkpoint", "snapshot", "before"),
            ("failure_bundle", "path", "sha256"),
        ):
            if key not in record:
                continue
            item = record[key]
            path = Path(item[path_key])
            if self.cfg.resolve(path) != path or not path.is_relative_to(
                self.cfg.artifact_dir
            ):
                raise ValueError("invalid task artifact path")
            if status["state"] == "not_applicable":
                status = dict(state="current", changed=[], missing=[])
            if not path.is_file():
                status["missing"].append(str(path))
                status["state"] = "stale"
            elif sha256_file(path) != item[hash_key]:
                status["changed"].append(str(path))
                status["state"] = "stale"
        if record.get("outside_workspace") and status["state"] != "stale":
            return {"state": "untracked", "reason": "outside_workspace"}
        return status
