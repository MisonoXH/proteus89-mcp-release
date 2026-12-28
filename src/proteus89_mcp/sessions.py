"""Coordinate MCP writes, live document revisions and task evidence."""

import threading
import uuid

from . import checkpoints, recovery, winapi
from .controller import ControllerError
from .project import sha256_file
from .tasks import Journal
from .writer import Lease, WriterBusy, writer

OFFLINE = {
    "proteus_step",
    "proteus_generate_circuit",
    "proteus_replace_firmware",
    "proteus_place_probes",
    "proteus_append_graph_expressions",
    "proteus_capture_waveform",
    "proteus_rollback",
}
INPUT = {"proteus_click", "proteus_type", "proteus_keys", "proteus_menu"}
EDIT = INPUT | {"proteus_set_properties", "proteus_save"}


class Stale(ControllerError):
    def __init__(self, reason):
        super().__init__(
            f"Stale document: {reason}",
            hint="Check proteus_status. Preserve edits separately and reopen the intended copy before writing.",
            details={"state": "stale", "reason": reason},
        )


def _disk(cfg, path):
    if not path or not cfg.is_allowed(path):
        return None
    try:
        if cfg.resolve(path) != path or not path.is_file():
            return None
        return sha256_file(path)
    except OSError:
        return None


class Live:
    def __init__(self, target, path, digest, dirty):
        self.target = target
        self.path = path
        self.digest = digest
        self.dirty = dirty
        self.session_id = uuid.uuid4().hex
        self.revision = 0
        self.reason = None

    def invalidate(self, con, dirty):
        self.revision += 1
        con._snapshots.clear()
        self.dirty = dirty

    def describe(self):
        return dict(
            session_id=self.session_id,
            revision=self.revision,
            state="stale"
            if self.reason
            else ("bound" if self.digest else "unverified"),
            reason=self.reason,
            live_dirty=self.dirty,
            project_sha256=self.digest,
            pid=self.target.pid,
            hwnd=self.target.hwnd,
        )


class Coordinator:
    def __init__(self, controller):
        self.con = controller
        self.cfg = controller.settings
        self.journal = Journal(self.cfg)
        self.lease = None
        self.live = None
        self.gate = threading.Lock()
        self.pending = {}

    def _release_if_detached(self):
        if self.con.target is None:
            self.live = None
            self.pending.clear()
            if self.lease:
                self.lease.close()
                self.lease = None

    def observe(self, *, rebind=False, opened=None):
        con = self.con
        if not con.target:
            self.live = None
            return None
        try:
            target = con._require_target()
            path, verified = con._process_project(target)
            marked = winapi.window_info(target.hwnd).title.startswith("*")
        except ControllerError as exc:
            if not con.target:
                self.live = None
                return None
            raise Stale("target_changed") from exc
        digest = _disk(self.cfg, path) if verified else None
        old = self.live
        if (
            old is None
            or old.target is not target
            or (
                rebind
                and verified
                and digest
                and (
                    not old.path
                    or not old.digest
                    or path.stem.casefold() != old.path.stem.casefold()
                )
            )
        ):
            con._snapshots.clear()
            self.live = Live(
                target, path, digest, True if marked else (False if opened else None)
            )
            if opened:
                self.live.path, self.live.digest = opened
        live = self.live
        reason = None
        if path != live.path:
            reason = "document_switched"
        elif live.digest and not digest:
            reason = "file_missing_or_unverified"
        elif digest != live.digest:
            reason = "file_changed"
        if reason and not live.reason:
            live.reason = reason
            live.invalidate(con, live.dirty)
        if marked and live.dirty is not True:
            live.invalidate(con, True)
        return live.describe()

    def status(self, job_id):
        task = self.journal.read(job_id)
        if not task:
            return {"task": None}
        files = self.journal.check(task)
        session = "not_applicable"
        if prior := task.get("live_session"):
            with self.con._lock:
                current = self.observe()
                self._release_if_detached()
                session = (
                    "current"
                    if (
                        current
                        and current["state"] == "bound"
                        and current["session_id"] == prior["session_id"]
                        and current["revision"] == prior["revision"]
                    )
                    else "stale"
                )
        return dict(task=task, evidence=files, session=session)

    def _guard(self, name, params, before=None):
        expected = params.get("expected_job_id")
        if expected is None:
            return
        prior = self.journal.read(expected)
        if prior["state"] != "succeeded":
            raise Stale("task_not_successful")
        if name in {"proteus_save", "proteus_set_properties", "proteus_verify_reopened_chaser"}:
            bound = prior.get("live_session")
            if not before or before["state"] != "bound" or bound != before:
                raise Stale("session_revision_changed")
            if self.journal.check(prior)["state"] in {"stale", "untracked"}:
                raise Stale("task_evidence_not_current")
            return
        if name == "proteus_read_waveform":
            path = self.cfg.resolve(params["directory"]) / "capture.json"
        else:
            key = "project" if name == "proteus_open" else "project_path"
            path = self.cfg.resolve(params[key])
        product = prior.get("product")
        if (
            not product
            or product not in prior["files"]
            or path != self.cfg.workspace / product
        ):
            raise Stale("different_task_output")
        if self.journal.check(prior)["state"] != "current":
            raise Stale("task_evidence_not_current")

    def call(self, name, read_only, params, invoke, error):
        if name == "proteus_task_status":
            return invoke()
        if name == "proteus_recover_dialog" and not params.get("confirm"):
            with self.con._lock:
                try:
                    self.observe()
                    return invoke()
                finally:
                    self._release_if_detached()
        if (
            read_only
            or (name in OFFLINE and not params.get("confirm"))
            or (name == "proteus_simulation" and params.get("action") == "status")
        ):
            self._guard(name, params)
            if name in {
                "proteus_status",
                "proteus_inspect",
                "proteus_screenshot",
                "proteus_simulation",
            }:
                with self.con._lock:
                    try:
                        if name == "proteus_screenshot":
                            self.observe(rebind=True)
                        result = invoke()
                        if isinstance(result, dict):
                            result["live_session"] = self.observe(
                                rebind=name != "proteus_simulation"
                            )
                        return result
                    finally:
                        self._release_if_detached()
            return invoke()
        if not self.gate.acquire(blocking=False):
            raise WriterBusy("A write is already running on this server")
        try:
            with self.con._lock:
                if not self.lease:
                    self.lease = Lease()
                try:
                    with writer(self.lease):
                        return self._run(name, params, invoke, error)
                finally:
                    self._release_if_detached()
        finally:
            self.gate.release()

    def _failed(self, task, state, fields, result):
        if self.cfg.read_only:
            return
        try:
            observed = recovery.inspect_failure(self.con)
            if self.live:
                fields["live_session"] = self.live.describe()
            signature = recovery.ticket(self.live, observed)
            if (
                signature
                and task["tool"] != "proteus_recover_dialog"
                and state == "failed"
            ):
                self.pending = {task["job_id"]: signature}
                fields["recovery"] = "preview_cancel_netlist_compiler"
            elif observed["dialogs"]:
                fields["recovery"] = "manual_review"
            fields["failure_bundle"] = recovery.bundle(
                self.cfg, task, dict(fields, state=state), result, observed
            )
        except Exception as exc:
            fields["bundle_error"] = str(exc)[:512]

    def _run(self, name, params, invoke, error):
        task = self.journal.start(name)
        fields = {}
        try:
            had_target = self.con.target is not None
            before = self.observe()
            if had_target and not before:
                raise Stale("target_lost")
            if name in OFFLINE and self.con.target:
                raise WriterBusy(
                    "Close or detach the live session before offline publication"
                )
            self._guard(name, params, before)
            if parent := params.get("expected_job_id") or params.get("job_id"):
                self.journal.mark(task, parent_job_id=parent)
            recovery = (name == "proteus_close" and not params.get("save_first")) or (
                name == "proteus_simulation" and params.get("action") == "stop"
            )
            if before and before["state"] == "stale" and not recovery:
                raise Stale(before["reason"])
            if (
                before
                and before["state"] == "unverified"
                and (
                    name in {"proteus_save", "proteus_set_properties"}
                    or params.get("save_first")
                )
            ):
                raise Stale("unverified_project")
            opened = None
            if name == "proteus_open":
                path = self.cfg.resolve(params["project"], must_exist=True)
                if path.suffix.lower() == ".pdsprj" and path.is_file():
                    opened = (path, sha256_file(path))

            def check_revision():
                # SDF export and other preparation can outlast the initial check.
                if self.observe() != before:
                    raise Stale("session_changed_before_dispatch")

            def saved(digest):
                point = dict(task["checkpoint"], after=digest)
                self.live.digest = digest
                self.live.dirty = False
                self.journal.mark(task, checkpoint=point)

            try:
                if before and before["state"] == "bound":
                    self.con._revision_guard = check_revision
                    if not self.cfg.read_only and (
                        name in {"proteus_save", "proteus_set_properties"}
                        or params.get("save_first")
                    ):
                        point = checkpoints.checkpoint(self.cfg, self.live)
                        self.journal.mark(task, checkpoint=point)
                        self.con._save_receipt = saved
                result = invoke()
                if (
                    name == "proteus_save"
                    and self.con._save_receipt
                    and "after" not in task["checkpoint"]
                ):
                    saved(result["project"]["sha256"])
            finally:
                self.con._revision_guard = None
                self.con._save_receipt = None
                if self.live and name in EDIT:
                    # A failed dispatch may have reached the application.
                    dirty = (
                        True
                        if self.live.dirty or name == "proteus_set_properties"
                        else None
                    )
                    self.live.invalidate(self.con, dirty)
            if name == "proteus_save" and self.live:
                self.live.digest = result["project"]["sha256"]
                self.live.dirty = False
            if task.get("checkpoint", {}).get("after"):
                point = task["checkpoint"]
                if sha256_file(point["project"]) != point["after"]:
                    raise Stale("project_changed_after_save")
            after = self.observe(opened=opened)
            if (
                (before or name in {"proteus_open", "proteus_attach"})
                and not after
                and (name != "proteus_close" and not result.get("target_closed"))
            ):
                raise Stale("target_lost")
            if after:
                fields["live_session"] = after
                if after["state"] == "stale" and not recovery:
                    raise Stale(after["reason"])
            if name in {"proteus_validate_circuit", "proteus_verify_reopened_chaser", "proteus_step"}:
                fields.update(files=result.pop("_files"), verification=dict(result))
            elif name in {"proteus_verify_chaser", "proteus_verify_rc"}:
                files = result.pop("_files")
                manifest = self.cfg.resolve(result["directory"]) / "capture.json"
                fields.update(
                    files=files,
                    product=manifest.relative_to(self.cfg.workspace).as_posix(),
                    verification=dict(result),
                )
            else:
                fields.update(self.journal.evidence(name, result, params))
            state = "succeeded"
        except BaseException as exc:
            if not isinstance(exc, Exception):
                self._failed(
                    task, "interrupted", fields, {"error_type": type(exc).__name__}
                )
                self.journal.finish(task, "interrupted", **fields)
                raise
            state = (
                "stale"
                if isinstance(exc, (Stale, checkpoints.Conflict))
                else ("rejected" if isinstance(exc, WriterBusy) else "failed")
            )
            result = error(exc)
            if name in {"proteus_validate_circuit", "proteus_step"} and state == "failed":
                evidence = (result.get("details") or {}).get("files")
                if evidence:
                    fields["files"] = evidence
            fields["error_type"] = type(exc).__name__
            self._failed(task, state, fields, result)
        try:
            final = self.journal.finish(task, state, **fields)
        except OSError as exc:
            raise ControllerError(
                "Could not persist task outcome. The operation may already have run.",
                hint="Inspect the project before retrying.",
                details={"job_id": task["job_id"]},
            ) from exc
        result["job_id"] = final["job_id"]
        result["task_state"] = final["state"]
        for key in (
            "live_session",
            "checkpoint",
            "failure_bundle",
            "bundle_error",
            "recovery",
        ):
            if key in final:
                result[key] = final[key]
        return result
