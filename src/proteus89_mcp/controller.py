"""Stateful Proteus 8.9 SP2 automation controller.

All public methods are serialized by one re-entrant lock.  The controller keeps
only one target, deliberately uses native menus/control IDs, and treats every
low-level input as unsafe until a fresh screenshot token has been validated.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
import re
import secrets
import subprocess
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

import psutil

from . import __version__, winapi
from .config import ConfigurationError, Settings
from .discovery import InstallInfo, discover_proteus
from .isolation import (
    IsolationPlanError,
    build_adi_script,
    compare_exports,
    has_export_difference,
)
from .project import ProjectFormatError, describe_format, inspect_project, sha256_file
from .sdf import SdfFormatError, SdfNetlist, read_sdf_file
from .simulation import read_animation


class ControllerError(RuntimeError):
    """An actionable automation error (shown to the MCP caller)."""

    def __init__(self, message: str, *, hint: str | None = None, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.hint = hint
        self.details = details


@dataclass
class Target:
    pid: int
    hwnd: int
    exe: Path | None
    owned: bool
    project_path: Path | None
    project_verified: bool
    attached_at: float
    topmost_originally: bool = False
    process: subprocess.Popen | None = None
    project_source: str = "command_line"
    process_started: float | None = None


@dataclass
class Snapshot:
    snapshot_id: str
    hwnd: int
    pid: int
    title: str
    window_class: str
    scope: str
    rect: winapi.Rect
    width: int
    height: int
    image_path: Path
    image_sha256: str
    created_monotonic: float
    expires_monotonic: float
    enabled: bool
    consumed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "hwnd": self.hwnd,
            "pid": self.pid,
            "title": self.title,
            "window_class": self.window_class,
            "scope": self.scope,
            "width": self.width,
            "height": self.height,
            "window_rect": self.rect.to_dict(),
            "image_path": str(self.image_path),
            "image_sha256": self.image_sha256,
            "ttl_remaining_s": round(max(0.0, self.expires_monotonic - time.monotonic()), 1),
        }


def _process_start(pid: int) -> float | None:
    try:
        return psutil.Process(pid).create_time()
    except psutil.Error:
        return None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _safe_stem(stem: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", stem).strip("._")
    return cleaned[:60] or "project"


def _title_matches_project(title: str, path: Path | None) -> bool:
    if path is None:
        return False
    return title.lstrip("* ").startswith(path.stem + " - ")


def _title_project_stem(title: str) -> str | None:
    """Extract the project stem from a Proteus document window title."""
    cleaned = title.lstrip("* ").strip()
    if " - " not in cleaned:
        return None
    stem = cleaned.split(" - ", 1)[0].strip()
    return stem or None


def _read_mru_paths() -> list[Path]:
    """Read Proteus' most-recently-used project paths (newest first)."""
    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"SOFTWARE\Labcenter Electronics\Proteus 8 Professional\MRU Files",
        )
    except (OSError, ImportError):
        return []
    entries: list[tuple[int, str]] = []
    try:
        index = 0
        while True:
            try:
                name, value, _ = winreg.EnumValue(key, index)
            except OSError:
                break
            index += 1
            if isinstance(value, str) and value.strip():
                try:
                    entries.append((int(name), value.strip()))
                except ValueError:
                    entries.append((index, value.strip()))
    finally:
        winreg.CloseKey(key)
    entries.sort(key=lambda item: item[0])
    return [Path(value) for _, value in entries]


def discover_project_path_for_title(
    title: str,
    *,
    near_dir: Path | None = None,
    allowed_roots: Iterable[Path] = (),
    mru_paths: Iterable[Path] | None = None,
    max_dirs: int = 2000,
) -> tuple[Path | None, str | None]:
    """Find the .pdsprj matching the current document title.

    Priority: Proteus MRU registry -> same directory as the previous binding
    -> unique exact-stem match under allowed roots.  Never guesses by newest
    mtime and never changes allowed-root policy.
    """
    stem = _title_project_stem(title)
    if not stem or stem.upper() == "UNTITLED":
        return None, None
    wanted = f"{stem}.pdsprj".lower()

    sources = list(mru_paths) if mru_paths is not None else _read_mru_paths()
    for candidate in sources:
        try:
            p = candidate.expanduser().resolve()
        except OSError:
            continue
        if p.name.lower() == wanted and p.is_file():
            return p, "mru"

    if near_dir is not None:
        try:
            near = near_dir.resolve()
            if near.is_dir():
                matches = [p.resolve() for p in near.iterdir() if p.is_file() and p.name.lower() == wanted]
                if len(matches) == 1:
                    return matches[0], "previous_directory"
        except OSError:
            pass

    matches: list[Path] = []
    seen: set[str] = set()
    directories_seen = 0
    for root in allowed_roots:
        try:
            root = Path(root).resolve()
        except OSError:
            continue
        if not root.is_dir():
            continue
        try:
            for dirpath, dirnames, filenames in os.walk(root):
                directories_seen += 1
                # Keep scans bounded and skip large/internal trees.
                dirnames[:] = [
                    name for name in dirnames
                    if name not in {".git", ".venv", "__pycache__", ".proteus-mcp", "node_modules"}
                ]
                for name in filenames:
                    if name.lower() == wanted:
                        candidate = (Path(dirpath) / name).resolve()
                        key = str(candidate).lower()
                        if key not in seen:
                            seen.add(key)
                            matches.append(candidate)
                if directories_seen >= max_dirs:
                    break
        except OSError:
            continue
        if directories_seen >= max_dirs:
            break
    if len(matches) == 1:
        return matches[0], "allowed_root_scan"
    return None, None


def _dialog_controls(dialog_hwnd: int) -> list[dict[str, Any]]:
    return [control.to_dict() for control in winapi.list_controls(dialog_hwnd)]


def _dialog_text(dialog_hwnd: int) -> str:
    return "\n".join(control.text for control in winapi.list_controls(dialog_hwnd, visible_only=True))


def _startup_alert(pid: int) -> str | None:
    """Only recognize the measured errors in an isolated, owned startup."""
    for dialog in winapi.list_dialogs(pid):
        if dialog.pid != pid or not dialog.visible or dialog.cls != "#32770":
            continue
        labels = winapi.dialog_labels(dialog.hwnd, pid)
        if dialog.title == "原理图绘制" and "损坏文件记录 电路数据丢失" in labels:
            return "corrupt_schematic_record"
        if any("$MKRORIGIN" in label for label in labels):
            return "missing_symbol"
    return None


def _startup_windows(pid: int, *, include_labels: bool) -> list[dict[str, Any]]:
    """Take a last view of this child before cleanup. Only private trials need text."""
    result = []
    with contextlib.suppress(Exception):
        for window in winapi.list_top_windows(pid):
            if window.pid != pid or not window.visible:
                continue
            item = window.to_dict()
            result.append(item)
            if include_labels and window.cls == "#32770":
                with contextlib.suppress(Exception):
                    item["labels"] = winapi.dialog_labels(window.hwnd, pid)
    return result


def _sim_state(flags: dict[str, bool | None] | None, pane_state: str | None) -> str:
    """Infer a conservative menu state. Only a current pane observation can resolve ambiguity."""
    if pane_state in {"running", "paused"}:
        return "unknown" if flags and flags.get("stop") is False else pane_state
    if not flags:
        return "unknown"
    run = flags.get("run")
    pause = flags.get("pause")
    stop = flags.get("stop")
    step = flags.get("step")
    # A freshly opened 8.9 SP2 document exposes every debug/edit command.
    if run is True and pause is True and stop is True and step is True:
        return "ready"
    if run is True and stop is False and pause is False:
        return "idle"
    # Debug enable flags can lag behind the animation pane after pause/resume.
    if stop is True and (
        (step is True and pause is False and run is True)
        or (run is False and pause is True and step is False)
    ):
        return "running_or_paused"
    return "unknown"


class Controller:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._lock = threading.RLock()
        self._revision_guard: Callable[[], None] | None = None
        self._save_receipt: Callable[[str], None] | None = None
        self.target: Target | None = None
        self._snapshots: "OrderedDict[str, Snapshot]" = OrderedDict()
        self._last_sim_action: str | None = None
        self._last_clock: tuple[int, str, float] | None = None
        self._install: InstallInfo | None = discover_proteus(settings.executable)
        self._target_became_topmost = False

    # ------------------------------------------------------------------ install / target

    def install(self) -> InstallInfo | None:
        self._install = discover_proteus(self.settings.executable)
        return self._install

    def _require_install(self) -> InstallInfo:
        install = self.install()
        if install is None or not Path(install.executable).is_file():
            raise ControllerError(
                "Proteus 8.9 SP2 (PDS.EXE) was not found.",
                hint="Install Proteus 8 Professional 8.9 SP2, or set PROTEUS_MCP_EXE to ...\\BIN\\PDS.EXE.",
            )
        return install

    @staticmethod
    def _open_proteus_processes() -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                if (proc.info.get("name") or "").lower() == "pds.exe":
                    rows.append({"pid": proc.info["pid"], "name": proc.info["name"]})
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return rows

    def _process_project(self, target: Target) -> tuple[Path | None, bool]:
        path = target.project_path
        try:
            info = winapi.window_info(target.hwnd)
        except winapi.WinApiError:
            return path, False
        if path is not None:
            try:
                path = path.resolve()
            except OSError:
                pass
            if _title_matches_project(info.title, path) and path.is_file():
                target.project_verified = True
                return path, True
        # New Project / File -> Open can change the document title while the
        # PDS.EXE command line still contains the seed project.  Re-discover the
        # actual current .pdsprj from Proteus' MRU, the previous directory, or
        # a unique exact-stem file under allowed roots.
        discovered, source = discover_project_path_for_title(
            info.title,
            near_dir=path.parent if path is not None else None,
            allowed_roots=self.settings.allowed_roots,
        )
        if discovered is not None:
            target.project_path = discovered
            target.project_source = source or "discovered"
            target.project_verified = True
            return discovered, True
        target.project_verified = False
        return path, False

    def _target_summary(self) -> dict[str, Any]:
        target = self._require_target()
        info = winapi.window_info(target.hwnd)
        path, verified = self._process_project(target)
        return {
            "pid": target.pid,
            "hwnd": target.hwnd,
            "exe": str(target.exe) if target.exe else None,
            "owned": target.owned,
            "title": info.title,
            "window_class": info.cls,
            "rect": info.rect.to_dict(),
            "minimized": info.iconic,
            "enabled": info.enabled,
            "project_path": str(path) if path else None,
            "project_verified": verified,
            "project_in_allowed_roots": bool(path and self.settings.is_allowed(path)),
            "project_path_source": target.project_source,
            "simulation": self._observe_simulation(target, info),
        }

    def _require_target(self) -> Target:
        if self.target is None:
            raise ControllerError(
                "No Proteus target is attached.",
                hint="Call proteus_attach to use a running instance, or proteus_open to launch a disposable copy.",
            )
        start = self.target.process_started
        if (self.target.process is not None and self.target.process.poll() is not None
                or start is not None and _process_start(self.target.pid) != start
                or not winapi.window_exists(self.target.hwnd)
                or winapi.window_info(self.target.hwnd).pid != self.target.pid):
            self._forget_target(restore_topmost=False)
            raise ControllerError(
                "The attached Proteus main window no longer exists or changed owner.",
                hint="Call proteus_open or proteus_attach again.",
            )
        return self.target

    def _require_main(self) -> tuple[Target, winapi.WindowInfo]:
        target = self._require_target()
        info = winapi.window_info(target.hwnd)
        if not info.visible:
            raise ControllerError("The target Proteus window is hidden.",
                                  hint="Restore it on the interactive desktop.")
        return target, info

    def _require_unblocked_main(self) -> tuple[Target, winapi.WindowInfo]:
        target, info = self._require_main()
        if not info.enabled:
            raise ControllerError(
                "The Proteus main window is disabled by a modal dialog.",
                hint="Call proteus_inspect, handle the dialog explicitly (for example screenshot → click), then retry.",
            )
        return target, info

    def _assert_write_access(self, *, require_project: bool = True) -> Target:
        if self.settings.read_only:
            raise ControllerError(
                "The server is in read-only mode.",
                hint="Unset PROTEUS_MCP_READ_ONLY and restart the MCP server to allow project changes or input.",
            )
        target = self._require_target()
        if require_project:
            path, verified = self._process_project(target)
            if path is None or not verified:
                raise ControllerError(
                    "The current project path is unknown or no longer matches the window title.",
                    hint=(
                        "Could not bind the current window title to a .pdsprj (checked command line, "
                        "Proteus MRU Files, previous directory and allowed roots). Save a new project to "
                        "disk or put it under PROTEUS_MCP_ALLOWED_ROOTS."
                    ),
                )
            if not self.settings.is_allowed(path):
                raise ControllerError(
                    f"The current project is outside the allowed roots: {path}",
                    hint="Add its directory to PROTEUS_MCP_ALLOWED_ROOTS and restart.",
                )
        return target

    def _assert_ui_access(self) -> Target:
        """Guard low-level keyboard/mouse input.

        Low-level UI input can move through an unsaved New Project wizard,
        where no current .pdsprj title binding exists yet.  Path verification
        therefore applies to file-changing validated tools (save, ADI, ...),
        not to this ephemeral UI input; the caller explicitly opted into
        interacting with the attached desktop application.
        """
        target = self._require_target()
        if self.settings.read_only:
            raise ControllerError(
                "The server is in read-only mode.",
                hint="Unset PROTEUS_MCP_READ_ONLY and restart the MCP server to allow input.",
            )
        return target

    def _refresh_edit_mode_after_stop(self, target: Target) -> dict[str, bool | None]:
        """8.9 SP2 leaves most editing commands greyed after PostMessage Stop.

        Sending Escape to the active schematic (after giving it foreground) makes
        Proteus revalidate its editing UI.  This is not an edit and is safe at
        idle; callers re-read the menu flags afterwards.
        """
        info = winapi.window_info(target.hwnd)
        if not info.enabled:
            return winapi.read_simulation_menu(target.hwnd)["enabled"]
        try:
            winapi.activate_window(target.hwnd)
            if winapi.foreground_root() == target.hwnd and winapi.window_info(target.hwnd).enabled:
                winapi.press_key_combo("Escape")
            time.sleep(0.16)
        except winapi.WinApiError:
            pass
        return winapi.read_simulation_menu(target.hwnd)["enabled"]

    @staticmethod
    def _restore_topmost(target: Target) -> None:
        if winapi.window_exists(target.hwnd) and not target.topmost_originally:
            winapi.clear_topmost(target.hwnd)

    def _forget_target(self, *, restore_topmost: bool = True) -> None:
        if self.target is not None and restore_topmost:
            self._restore_topmost(self.target)
        self.target = None
        self._snapshots.clear()
        self._last_sim_action = None
        self._last_clock = None

    def attach(self, pid: int | None = None) -> dict[str, Any]:
        with self._lock:
            if self.target is not None and winapi.window_exists(self.target.hwnd):
                if pid is None or pid == self.target.pid:
                    return self._target_summary()
                raise ControllerError(
                    f"Already attached to PID {self.target.pid}. Call proteus_close to detach first.",
                )
            self.target = None
            candidates: list[tuple[int, winapi.WindowInfo]] = []
            processes = self._open_proteus_processes()
            for proc in processes:
                if pid is not None and proc["pid"] != pid:
                    continue
                try:
                    windows = winapi.list_main_windows(proc["pid"])
                except Exception:
                    windows = []
                for window in windows:
                    candidates.append((proc["pid"], window))
            if not candidates:
                if pid is not None:
                    raise ControllerError(
                        f"No visible Proteus document window was found for PID {pid}.",
                        hint="Open a .pdsprj project in Proteus and keep the desktop unlocked.",
                    )
                raise ControllerError(
                    "No running Proteus document window was found.",
                    hint="Open a project manually and retry, or call proteus_open with a project inside your workspace.",
                )
            if pid is None and len(candidates) != 1:
                listing = ", ".join(f"PID {p}: {w.title}" for p, w in candidates)
                raise ControllerError(
                    f"Multiple Proteus main windows are running ({listing}). Pass pid explicitly.",
                )
            proc_pid, window = candidates[0]
            try:
                process = psutil.Process(proc_pid)
                exe = Path(process.exe())
                cmdline = process.cmdline()
            except (psutil.Error, OSError):
                exe, cmdline = None, []
            project_path: Path | None = None
            for arg in cmdline[1:]:
                value = arg.strip('"')
                if value.lower().endswith(".pdsprj"):
                    try:
                        candidate = Path(value).expanduser().resolve()
                    except OSError:
                        continue
                    if candidate.is_file():
                        project_path = candidate
                        break
            self.target = Target(
                pid=proc_pid,
                hwnd=window.hwnd,
                exe=exe,
                owned=False,
                project_path=project_path,
                project_verified=_title_matches_project(window.title, project_path),
                attached_at=time.time(),
                topmost_originally=winapi.is_topmost(window.hwnd),
                project_source="command_line" if project_path else "unresolved",
                process_started=_process_start(proc_pid),
            )
            self._last_sim_action = None
            self._last_clock = None
            self._snapshots.clear()
            return self._target_summary()

    def open_project(self, project: str, timeout_s: float | None = None, *,
                     child_temp: Path | None = None) -> dict[str, Any]:
        with self._lock:
            try:
                path = self.settings.resolve(project, must_exist=True)
            except ConfigurationError as exc:
                raise ControllerError(str(exc), hint="Use a .pdsprj path inside PROTEUS_MCP_ALLOWED_ROOTS.") from exc
            if not path.is_file() or path.suffix.lower() != ".pdsprj":
                raise ControllerError(f"Not a .pdsprj project file: {path}")
            if self.target is not None and winapi.window_exists(self.target.hwnd):
                raise ControllerError(
                    f"Already attached to PID {self.target.pid}.",
                    hint="Call proteus_close first. For an attached user process it only detaches; for an owned process it closes it.",
                )
            self.target = None
            running = []
            for proc in self._open_proteus_processes():
                try:
                    if winapi.list_main_windows(proc["pid"]):
                        running.append(proc["pid"])
                except Exception:
                    pass
            if running:
                raise ControllerError(
                    f"Proteus is already running (PID {', '.join(map(str, running))}).",
                    hint="Call proteus_attach to work with it, or close it before launching a separate instance.",
                )
            install = self._require_install()
            if install.file_version and not install.file_version.startswith("8.9."):
                raise ControllerError(
                    f"Found Proteus {install.file_version}, but this server is for 8.9 SP2.",
                    hint="Set PROTEUS_MCP_EXE to the Proteus 8.9 SP2 BIN\\PDS.EXE if several versions are installed.",
                )
            timeout = float(timeout_s if timeout_s is not None else max(35.0, self.settings.operation_timeout_s + 15))
            if not 5 <= timeout <= 180:
                raise ValueError("timeout_s must be between 5 and 180 seconds")
            try:
                process = subprocess.Popen(
                    [str(install.executable), str(path)],
                    cwd=str(install.executable.parent),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=None if child_temp is None else {
                        **os.environ, "TEMP": str(child_temp), "TMP": str(child_temp),
                    },
                )
            except OSError as exc:
                raise ControllerError(f"Could not start {install.executable}: {exc}") from exc
            deadline = time.monotonic() + timeout
            main_window: winapi.WindowInfo | None = None
            alert = None
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    break
                try:
                    windows = winapi.list_main_windows(process.pid)
                except Exception:
                    windows = []
                if len(windows) == 1:
                    main_window = windows[0]
                    break
                if len(windows) > 1:
                    matching = [window for window in windows if _title_matches_project(window.title, path)]
                    if len(matching) == 1:
                        main_window = matching[0]
                        break
                if child_temp is not None:
                    # A window can disappear between enumeration and inspection.
                    with contextlib.suppress(Exception):
                        alert = _startup_alert(process.pid)
                    if alert:
                        break
                time.sleep(0.12)
            if main_window is None:
                # TerminateProcess can itself produce exit code 1. Preserve the original
                # state and any blocking windows before touching the owned child.
                observed = [] if process.poll() is not None else _startup_windows(
                    process.pid, include_labels=child_temp is not None,
                )
                before = process.poll()
                if before is None:
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        pass
                if alert == "corrupt_schematic_record":
                    reason = alert
                    message = "Proteus reported a corrupt schematic record (损坏文件记录 电路数据丢失). No input dispatched."
                elif alert == "missing_symbol":
                    reason = alert
                    message = "Proteus startup failed to resolve $MKRORIGIN. No input dispatched."
                elif before is not None:
                    reason = "child_exit"
                    message = f"Proteus exited before showing a main window (child return code: {before})."
                else:
                    reason = "main_window_timeout"
                    message = f"Proteus did not show a main window within {timeout:.0f}s. Child was still running."
                titles = "; ".join(f"{w['class']} {w['title']}" for w in observed[:6])
                raise ControllerError(
                    message,
                    hint=("Preserve the failed copy. Do not save or reopen it." if reason == "corrupt_schematic_record"
                          else "Check for a licence prompt or startup error. Windows: " + (titles or "none observed")),
                    details=dict(stage="startup", reason=reason, pid=process.pid, windows=observed,
                                 returncode_before_cleanup=before, termination_requested=before is None,
                                 returncode_after_cleanup=process.poll()),
                )
            time.sleep(0.7)
            self.target = Target(
                pid=process.pid,
                hwnd=main_window.hwnd,
                exe=install.executable,
                owned=True,
                project_path=path,
                project_verified=_title_matches_project(main_window.title, path),
                attached_at=time.time(),
                topmost_originally=winapi.is_topmost(main_window.hwnd),
                process=process,
                project_source="open_argument",
            )
            self._last_sim_action = None
            self._last_clock = None
            self._snapshots.clear()
            summary = self._target_summary()
            summary["dialogs"] = [window.to_dict() for window in winapi.list_dialogs(process.pid) if window.visible]
            return summary

    # ------------------------------------------------------------------ save / dialogs

    def _wait_new_dialog(self, *, timeout: float, exclude: set[int] | None = None,
                         predicate=None) -> winapi.WindowInfo | None:
        target = self._require_target()
        exclude = exclude or set()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for dialog in winapi.list_dialogs(target.pid):
                if dialog.hwnd in exclude or not dialog.enabled or not dialog.visible:
                    continue
                if predicate is None or predicate(dialog):
                    return dialog
            time.sleep(0.08)
        return None

    def _wait_dialog_gone(self, hwnd: int, *, timeout: float = 4.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not winapi.window_exists(hwnd) or not winapi.is_visible(hwnd):
                return True
            time.sleep(0.08)
        return False

    def _fill_file_dialog(self, dialog_hwnd: int, path: Path, *, button_cid: int = 1) -> None:
        edit = winapi.find_file_dialog_edit(dialog_hwnd)
        if edit is None:
            raise ControllerError("The native file dialog has no filename Edit control (id 1148).")
        if not winapi.set_window_text(edit, str(path)):
            raise ControllerError("Could not set the filename in the native file dialog.")
        actual = winapi._message_text(edit).strip()
        if actual != str(path):
            raise ControllerError(
                f"The native filename control did not accept the path (read back {actual!r}).",
                hint="Use a shorter absolute path under PROTEUS_MCP_ALLOWED_ROOTS.",
            )
        button = winapi.find_child_button(dialog_hwnd, button_cid)
        if button is None:
            raise ControllerError(f"The native file dialog has no visible button id {button_cid}.")
        winapi.click_window_message(button)

    @staticmethod
    def _format_warning_match(text: str) -> str | None:
        match = re.search(r"File will be saved in version\s+([0-9.]+)\s+format", text, re.IGNORECASE)
        return match.group(1) if match else None

    @staticmethod
    def _accept_save_format_button(dialog_hwnd: int) -> int | None:
        controls = winapi.list_controls(dialog_hwnd, visible_only=True)
        buttons = [control for control in controls if control.cls == "Button" and control.enabled]
        # Proteus' version warning uses a custom button id 208.  Fall back to
        # the standard default push-button style for other 8.9 themes.
        preferred = next((button for button in buttons if button.cid == 208), None)
        if preferred is None:
            preferred = next((button for button in buttons if (button.style & 0x0F) == 1), None)
        if preferred is None:
            preferred = next(
                (button for button in buttons
                 if button.text.replace("&", "").strip().lower().startswith(("ok", "确定", "是"))),
                None,
            )
        return preferred.hwnd if preferred is not None else None

    def save(self) -> dict[str, Any]:
        with self._lock:
            target = self._assert_write_access()
            target, info = self._require_unblocked_main()
            project = target.project_path
            assert project is not None
            before_sha = sha256_file(project)
            before_stat = project.stat()
            exclude = {dialog.hwnd for dialog in winapi.list_dialogs(target.pid)}
            version_seen: str | None = None
            if self._revision_guard:
                self._revision_guard()
            if not winapi.post_command(target.hwnd, 516):
                raise ControllerError("Could not post the File → Save command to Proteus.")
            deadline = time.monotonic() + self.settings.operation_timeout_s
            changed = False
            while time.monotonic() < deadline:
                dialogs = [dialog for dialog in winapi.list_dialogs(target.pid)
                           if dialog.enabled and dialog.hwnd not in exclude]
                handled_any = False
                for dialog in dialogs:
                    text = _dialog_text(dialog.hwnd)
                    version = self._format_warning_match(text)
                    if version is None:
                        raise ControllerError(
                            "Proteus showed an unexpected dialog during save.",
                            hint="Inspect it with proteus_inspect/screenshot, resolve it, then retry.",
                        )
                    version_seen = version
                    button = self._accept_save_format_button(dialog.hwnd)
                    if button is None:
                        raise ControllerError(
                            "The save-format warning was found but no accept button could be identified.",
                        )
                    winapi.click_window_message(button)
                    exclude.add(dialog.hwnd)
                    handled_any = True
                    time.sleep(0.15)
                try:
                    stat = project.stat()
                except OSError:
                    stat = None
                if stat is not None and (stat.st_mtime_ns != before_stat.st_mtime_ns or stat.st_size != before_stat.st_size):
                    changed = True
                    if not handled_any and not dialogs:
                        # Give the writer a moment to finish flushing the ZIP.
                        time.sleep(0.25)
                        break
                time.sleep(0.08)
            if not changed:
                raise ControllerError(
                    "Save was requested but no project-file update was observed before the timeout.",
                    hint="Inspect for a dialog or write-permission problem, then retry.",
                )
            # Ensure the archive is readable; a short retry handles the final flush.
            parsed: dict[str, Any] | None = None
            last_error: Exception | None = None
            for _ in range(8):
                try:
                    parsed = inspect_project(project, verify_archive=True)
                    break
                except (ProjectFormatError, OSError) as exc:
                    last_error = exc
                    time.sleep(0.15)
            if parsed is None:
                raise ControllerError(f"Project was written but could not be validated: {last_error}")
            target.project_verified = True
            if self._save_receipt:
                self._save_receipt(parsed["sha256"])
            return {
                "saved": True,
                "changed": changed,
                "sha256_before": before_sha,
                "version_warning": version_seen,
                "project": parsed,
                "project_format": describe_format(parsed),
            }

    # ------------------------------------------------------------------ netlist export

    def _find_netlist_window(self, pid: int) -> winapi.WindowInfo | None:
        for window in winapi.list_top_windows(pid):
            if window.cls.startswith("LX_APPLN") and (
                winapi.find_child_button(window.hwnd, 144) is not None
                or "NETLIST" in window.title.upper()
            ):
                return window
        return None

    def _cancel_compiler_dialog(self, dialog_hwnd: int) -> None:
        button = winapi.find_child_button(dialog_hwnd, 2)
        if button is not None:
            try:
                winapi.click_window_message(button)
            except Exception:
                pass

    def _select_compiler_options(self, dialog_hwnd: int, *, direct_file: bool = False) -> None:
        output_mode = 513 if direct_file else 512
        required = {output_mode: "File" if direct_file else "View", 1025: "Logical",
                    1537: "Whole Design", 2049: "Expand", 2560: "SDF"}
        for cid in required:
            button = winapi.find_descendant(dialog_hwnd, cls="Button", cid=cid, visible=True, enabled=True)
            if button is None:
                raise ControllerError(f"Netlist Compiler dialog is missing option id {cid} ({required[cid]}).")
            if winapi.get_check(button) != 1:
                winapi.click_window_message(button)
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline and winapi.get_check(button) != 1:
                    time.sleep(0.04)
            if winapi.get_check(button) != 1:
                raise ControllerError(f"Could not select Netlist Compiler option id {cid} ({required[cid]}).")
        # Mutually exclusive radio groups: verify the paired other option is off.
        for alternative in (512 if direct_file else 513, 1024, 1536, 2048):
            other = winapi.find_descendant(dialog_hwnd, cls="Button", cid=alternative)
            if other is not None and winapi.get_check(other) == 1:
                raise ControllerError("Netlist Compiler radio-button state did not change as expected.")

    def _close_netlist_window(self, netlist_hwnd: int) -> bool:
        if not winapi.window_exists(netlist_hwnd) or not winapi.is_visible(netlist_hwnd):
            return True
        button = winapi.find_child_button(netlist_hwnd, 145)
        if button is not None:
            winapi.click_window_message(button)
        deadline = time.monotonic() + 1.2
        while time.monotonic() < deadline:
            if not winapi.window_exists(netlist_hwnd) or not winapi.is_visible(netlist_hwnd):
                return True
            time.sleep(0.08)
        winapi.post_close(netlist_hwnd)
        deadline = time.monotonic() + 1.8
        while time.monotonic() < deadline:
            if not winapi.window_exists(netlist_hwnd) or not winapi.is_visible(netlist_hwnd):
                return True
            time.sleep(0.08)
        return False

    def _save_compiler_file(self, actual: Path, exclude: set[int]) -> None:
        """Use the compiler's own File dialog, avoiding the 8.9 text viewer."""
        dialog = self._wait_new_dialog(
            timeout=6.0, exclude=exclude,
            predicate=lambda d: winapi.find_file_dialog_edit(d.hwnd) is not None,
        )
        if dialog is None:
            raise ControllerError("The SDF compiler output dialog did not appear.")
        try:
            if actual.exists():
                raise ControllerError("SDF destination changed during compilation.")
            self._fill_file_dialog(dialog.hwnd, actual)
            if not self._wait_dialog_gone(dialog.hwnd, timeout=5.0):
                raise ControllerError("Compiler output dialog did not close.")
        except Exception:
            if winapi.window_exists(dialog.hwnd) and winapi.is_visible(dialog.hwnd):
                self._cancel_compiler_dialog(dialog.hwnd)
            raise
        if not winapi.wait_until(lambda: actual.is_file() and actual.stat().st_size, 5.0, 0.08):
            raise ControllerError("The compiler did not create the SDF file.")

    def export_netlist(self, output: str | None = None, *, include_details: bool = True,
                       direct_file: bool = False) -> dict[str, Any]:
        with self._lock:
            target, info = self._require_unblocked_main()
            state = self._observe_simulation(target, info)["state"]
            if state not in {"idle", "ready"}:
                raise ControllerError(
                    f"Cannot compile an SDF netlist while simulation state hint is {state!r}.",
                    hint="Call proteus_simulation(action='stop'), verify status is idle/ready, then retry export.",
                )
            if self._find_netlist_window(target.pid) is not None:
                raise ControllerError(
                    "A Proteus NETLIST viewer window is already open.",
                    hint="Close that viewer window, then retry export.",
                )
            stem = _safe_stem(target.project_path.stem if target.project_path else "proteus")
            if direct_file and (not output or Path(output).suffix.lower() != ".sdf"):
                raise ControllerError("Direct SDF compilation requires an explicit .sdf path.")
            if output is None:
                out_dir = self.settings.ensure_artifact_dir("exports")
                requested = out_dir / f"{stem}_{_utc_stamp()}_{secrets.token_hex(3)}.sdf.txt"
            else:
                try:
                    requested = self.settings.resolve(output)
                except ConfigurationError as exc:
                    raise ControllerError(str(exc)) from exc
                if requested.exists() and requested.is_dir():
                    raise ControllerError(f"Output path is a directory: {requested}")
                requested.parent.mkdir(parents=True, exist_ok=True)
            # The 8.9.28501 Save Text dialog appends .TXT when no .txt suffix is supplied.
            actual = requested
            if not direct_file and not requested.name.lower().endswith(".txt"):
                actual = requested.with_name(requested.name + ".TXT")
            if actual.exists():
                raise ControllerError(
                    f"Refusing to overwrite an existing netlist export: {actual}",
                    hint="Choose a fresh output path or omit output to use a unique artifact name.",
                )
            before_dialogs = {dialog.hwnd for dialog in winapi.list_dialogs(target.pid)}
            if not winapi.post_command(target.hwnd, 59):
                raise ControllerError("Could not post the Tool → Netlist Compiler command.")
            dialog = self._wait_new_dialog(
                timeout=6.0,
                exclude=before_dialogs,
                predicate=lambda d: winapi.find_descendant(d.hwnd, cls="Button", cid=2560) is not None,
            )
            if dialog is None:
                other = [d for d in winapi.list_dialogs(target.pid) if d.enabled and d.hwnd not in before_dialogs]
                if other:
                    raise ControllerError(
                        "Proteus showed a dialog instead of the Netlist Compiler.",
                        hint="Inspect that dialog with proteus_inspect/screenshot.",
                    )
                raise ControllerError(
                    "The Netlist Compiler dialog did not appear within 6 seconds.",
                    hint="Check for a modal dialog or whether the menu command is enabled.",
                )
            try:
                self._select_compiler_options(dialog.hwnd, direct_file=direct_file)
                ok = winapi.find_child_button(dialog.hwnd, 1)
                if ok is None:
                    raise ControllerError("Netlist Compiler dialog has no OK button.")
                winapi.click_window_message(ok)
                if not self._wait_dialog_gone(dialog.hwnd, timeout=5.0):
                    raise ControllerError("Netlist Compiler dialog did not close after OK.")
            except Exception:
                if winapi.window_exists(dialog.hwnd) and winapi.is_visible(dialog.hwnd):
                    self._cancel_compiler_dialog(dialog.hwnd)
                raise
            if direct_file:
                self._save_compiler_file(actual, before_dialogs)
                return self._export_result(requested, actual, include_details, direct_file=True)
            netlist_window = winapi.wait_until(
                lambda: self._find_netlist_window(target.pid), 8.0, 0.1
            )
            if netlist_window is None:
                extra = [d for d in winapi.list_dialogs(target.pid) if d.enabled]
                hint = "Inspect the main window for a compile error."
                if extra:
                    hint += " Dialog: " + "; ".join(d.title for d in extra)
                raise ControllerError("The NETLIST viewer did not appear after compiling.", hint=hint)
            export_succeeded = False
            try:
                save_as = winapi.find_child_button(netlist_window.hwnd, 144)
                if save_as is None:
                    raise ControllerError("NETLIST viewer has no Save As button (id 144).")
                before_save_dialogs = {d.hwnd for d in winapi.list_dialogs(target.pid)}
                winapi.click_window_message(save_as)
                save_dialog = self._wait_new_dialog(
                    timeout=5.0, exclude=before_save_dialogs,
                    predicate=lambda d: winapi.find_file_dialog_edit(d.hwnd) is not None,
                )
                if save_dialog is None:
                    raise ControllerError(
                        "The NETLIST Save As dialog did not appear.",
                        hint="Inspect for a different dialog and retry the export.",
                    )
                self._fill_file_dialog(save_dialog.hwnd, actual)
                if not self._wait_dialog_gone(save_dialog.hwnd, timeout=5.0):
                    raise ControllerError("The NETLIST Save As dialog did not close after saving.")
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if actual.is_file() and actual.stat().st_size > 0:
                        break
                    time.sleep(0.08)
                if not actual.is_file():
                    extra = [d for d in winapi.list_dialogs(target.pid) if d.enabled]
                    hint = "Check the output path and permissions."
                    if extra:
                        hint += " Dialog: " + "; ".join(d.title for d in extra)
                    raise ControllerError(f"Proteus did not create the requested netlist file: {actual}", hint=hint)
                export_succeeded = True
            finally:
                closed = self._close_netlist_window(netlist_window.hwnd)
                if export_succeeded and not closed:
                    raise ControllerError(
                        f"Netlist was written to {actual}, but the NETLIST viewer window did not close.",
                        hint="Inspect the window with proteus_inspect and close it explicitly before more operations.",
                    )
            return self._export_result(requested, actual, include_details, direct_file=False)

    @staticmethod
    def _export_result(requested, actual, include_details, *, direct_file):
        # The direct compiler backfills *PROPERTIES,XXXXX after creating
        # the file. Require an actual parse, even after the dialog closes.
        deadline = time.monotonic() + 2
        while True:
            try:
                parsed = read_sdf_file(actual)
                break
            except (SdfFormatError, PermissionError):
                if not direct_file or time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
        return {
            "output": str(actual),
            "requested_path": str(requested),
            "sha256": parsed.source_sha256,
            "encoding": parsed.encoding,
            "netlist": parsed.to_dict(include_details=include_details),
            "note": "This is a native Logical/Whole Design/Expand/SDF export from Proteus 8.9 SP2. "
                    + ("Written by the compiler." if direct_file else "The 8.9 Save Text dialog normally writes .TXT."),
        }

    # ------------------------------------------------------------------ ASCII Data Import

    def _validate_updates(self, updates: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
        if not isinstance(updates, dict) or not updates:
            raise ControllerError("updates must be a non-empty mapping of reference → property mapping.")
        if len(updates) > 200:
            raise ControllerError("At most 200 component updates are allowed per call.")
        cleaned: dict[str, dict[str, str]] = {}
        for ref, props in updates.items():
            ref = str(ref).strip()
            if not re.fullmatch(r"[A-Za-z0-9_:+.\-]+", ref) or len(ref) > 64:
                raise ValueError(f"Invalid component reference: {ref!r}")
            if not isinstance(props, dict) or not props:
                raise ValueError(f"Reference {ref}: provide at least one property")
            cleaned_props: dict[str, str] = {}
            for key, value in props.items():
                key = str(key).strip().upper()
                if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", key):
                    raise ValueError(f"Invalid property name {key!r} for {ref}")
                if key in {"REF", "DEVICE"}:
                    raise ValueError(f"{ref}: REF/DEVICE identity changes are not supported by set_properties")
                value = str(value)
                if len(value) > 4000 or any(ord(ch) < 32 or ord(ch) > 126 for ch in value) or '"' in value:
                    raise ValueError(
                        f"{ref}.{key}: value must be printable ASCII without double quotes or line breaks"
                    )
                cleaned_props[key] = value
            cleaned[ref] = cleaned_props
        return cleaned

    def _apply_adi_file(self, target: Target, adi_path: Path) -> None:
        """Drive the native ASCII Data Import file dialog for one ADI file."""
        before_dialogs = {dialog.hwnd for dialog in winapi.list_dialogs(target.pid)}
        if self._revision_guard:
            self._revision_guard()
        if not winapi.post_command(target.hwnd, 56):
            raise ControllerError("Could not post the Tool → ASCII Data Import Tool command.")
        dialog = self._wait_new_dialog(
            timeout=5.0, exclude=before_dialogs,
            predicate=lambda d: winapi.find_file_dialog_edit(d.hwnd) is not None,
        )
        if dialog is None:
            raise ControllerError("The ASCII Data Import file dialog did not appear.")
        self._fill_file_dialog(dialog.hwnd, adi_path)
        if not self._wait_dialog_gone(dialog.hwnd, timeout=5.0):
            raise ControllerError("The ASCII Data Import file dialog did not close.")
        time.sleep(0.35)
        extra = [d for d in winapi.list_dialogs(target.pid) if d.enabled]
        if extra:
            raise ControllerError(
                "Proteus showed a dialog after reading the ADI file.",
                hint="Inspect it with proteus_inspect. The generated ADI file is at " + str(adi_path),
            )
        if not winapi.window_info(target.hwnd).enabled:
            raise ControllerError("Proteus main window stayed disabled after ADI import.")

    def _export_sdf_snapshot(self) -> tuple[dict[str, Any], SdfNetlist]:
        export = self.export_netlist(include_details=True)
        return export, read_sdf_file(export["output"])

    def _write_adi_file(self, adi_dir: Path, text: str, *, stage: str) -> Path:
        adi_path = adi_dir / f"update_{_utc_stamp()}_{secrets.token_hex(4)}_{stage}.adi"
        with adi_path.open("x", encoding="ascii", newline="\n") as stream:
            stream.write(text)
        return adi_path

    def _rollback_last_adi(self, target: Target, baseline: SdfNetlist,
                           baseline_export: dict[str, Any]) -> dict[str, Any]:
        """Undo one ADI import in the native app and verify the baseline is restored."""
        undo_entries = winapi.find_menu_command(target.hwnd, 336)
        if not any(entry.enabled for entry in undo_entries):
            return {
                "status": "failed",
                "attempted": False,
                "restored": False,
                "reason": "the native Undo command (336) is not enabled",
                "baseline_netlist_path": baseline_export["output"],
            }
        if not winapi.post_command(target.hwnd, 336):
            return {
                "status": "failed",
                "attempted": False,
                "restored": False,
                "reason": "could not post the native Undo command",
                "baseline_netlist_path": baseline_export["output"],
            }
        time.sleep(0.6)
        try:
            undo_export, undone = self._export_sdf_snapshot()
            restored = not has_export_difference(baseline, undone)
            return {
                "status": "restored" if restored else "failed",
                "attempted": True,
                "restored": restored,
                "netlist_path": undo_export["output"],
                "counts": undone.counts,
                "baseline_netlist_path": baseline_export["output"],
                "reason": None if restored else "post-Undo SDF still differs from the pre-call baseline",
            }
        except Exception as exc:  # keep the original verification failure as the raised error
            return {
                "status": "failed",
                "attempted": True,
                "restored": False,
                "reason": f"could not verify the result of Undo: {type(exc).__name__}: {exc}",
                "baseline_netlist_path": baseline_export["output"],
            }

    def _rollback_not_needed(self, baseline_export: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": "not_needed",
            "attempted": False,
            "restored": True,
            "reason": "the ADI import produced no engineering-content difference from the baseline",
            "baseline_netlist_path": baseline_export["output"],
        }

    @staticmethod
    def _verification_summary_failure(report: dict[str, Any]) -> tuple[str, list[str]]:
        reasons: list[str] = []
        if report["target_mismatches"]:
            reasons.append(f"{len(report['target_mismatches'])} requested target value(s) did not match")
        if report["unexpected_references"]:
            refs = report["unexpected_references"]
            more = "" if len(refs) <= 8 else f" (+{len(refs) - 8} more)"
            reasons.append("unexpected changes in " + ", ".join(refs[:8]) + more)
        for change in report["unexpected_changes"]:
            if change.get("scope") == "document":
                reasons.append(f"unexpected {change.get('field')} change")
        if not reasons:
            reasons.append("full-export isolation check did not pass")
        return "; ".join(reasons), reasons

    def set_properties(self, updates: dict[str, dict[str, str]], *, verify: bool = True) -> dict[str, Any]:
        """Apply guarded ADI updates and verify the complete logical-SDF delta.

        The old implementation generated only ``IF REF="R1"``.  On 8.9 SP2 that
        also matches local R1 objects in hierarchical model sheets.  We now
        derive a component-identity guard from a baseline native SDF export and,
        with ``verify=True`` (default), require the complete post-import SDF to
        differ from the baseline only in the requested target fields.  Any
        other difference triggers one native Undo and a structured failure.
        """
        with self._lock:
            target = self._assert_write_access()
            target, info = self._require_unblocked_main()
            observation = self._observe_simulation(target, info)
            flags, state = observation["menu_enabled"], observation["state"]
            if state == "idle" and flags.get("ascii_import") is False:
                flags = self._refresh_edit_mode_after_stop(target)
                state = self._observe_simulation(target, info)["state"]
            if state not in {"idle", "ready"}:
                raise ControllerError(
                    f"Cannot apply ASCII Data Import while simulation state hint is {state!r}.",
                    hint="Stop the simulation first and verify status is idle/ready.",
                )
            if flags.get("ascii_import") is False:
                raise ControllerError(
                    "The ASCII Data Import menu command is disabled in the current Proteus state.",
                    hint="Stop simulation and close blocking dialogs before applying properties.",
                )
            cleaned = self._validate_updates(updates)

            # A baseline export is required even when verification is disabled:
            # without it there is no safe identity guard for the ADI expression.
            baseline_export, baseline = self._export_sdf_snapshot()
            try:
                strong_plan = build_adi_script(cleaned, baseline, strong=True)
            except IsolationPlanError as exc:
                raise ControllerError(
                    str(exc),
                    hint=(
                        "proteus_set_properties only targets references present in the native logical SDF "
                        "PARTLIST so that the ADI filter can include DEVICE/VALUE identity. Hierarchical "
                        "parent references are flattened in SDF and cannot be guarded safely here."
                    ),
                ) from exc
            plans: list[tuple[str, dict[str, Any]]] = [("strong_identity_guard", strong_plan)]
            if strong_plan["optional_guard_fields_used"]:
                try:
                    weak_plan = build_adi_script(cleaned, baseline, strong=False)
                except IsolationPlanError:
                    weak_plan = None
                if weak_plan is not None and weak_plan["text"] != strong_plan["text"]:
                    plans.append(("ref_device_guard_fallback", weak_plan))

            adi_dir = self.settings.ensure_artifact_dir("adi")
            base_result: dict[str, Any] = {
                "updates": cleaned,
                "baseline_netlist_path": baseline_export["output"],
                "baseline_counts": baseline.counts,
                "saved": False,
            }

            if not verify:
                stage, plan = plans[0]
                adi_path = self._write_adi_file(adi_dir, plan["text"], stage=stage)
                self._apply_adi_file(target, adi_path)
                base_result.update({
                    "adi_path": str(adi_path),
                    "adi_text": plan["text"],
                    "guard": plan["filters"],
                    "guard_stage": stage,
                    "verification": {
                        "verified": None,
                        "status": "skipped",
                        "warning": (
                            "verify=false: no post-import full-SDF comparison was performed. "
                            "Guard generation is best-effort and unintended changes may remain."
                        ),
                    },
                    "note": (
                        "Changes are in memory only. Isolation was NOT verified; do not save unless you "
                        "independently export and diff the full SDF."
                    ),
                })
                return base_result

            last_report: dict[str, Any] | None = None
            last_plan: dict[str, Any] | None = None
            last_path: Path | None = None
            last_stage: str | None = None
            for index, (stage, plan) in enumerate(plans):
                adi_path = self._write_adi_file(adi_dir, plan["text"], stage=stage)
                self._apply_adi_file(target, adi_path)
                after_export, after = self._export_sdf_snapshot()
                report = compare_exports(baseline, after, cleaned)
                report["baseline_netlist_path"] = baseline_export["output"]
                report["netlist_path"] = after_export["output"]
                last_report, last_plan, last_path, last_stage = report, plan, adi_path, stage
                if report["verified"]:
                    base_result.update({
                        "adi_path": str(adi_path),
                        "adi_text": plan["text"],
                        "guard": plan["filters"],
                        "guard_stage": stage,
                        "verification": report,
                        "note": (
                            "Changes are in memory only. verified=true means the complete native logical SDF "
                            "baseline-vs-after diff contains only the requested target field changes and all "
                            "other parts, nets, document properties and modeldefs are identical. Call "
                            "proteus_save to persist; this is an SDF-export-scoped check."
                        ),
                    })
                    return base_result

                # If the guard was too strict and nothing changed, we can safely
                # try the REF+DEVICE fallback.  Any actual difference that is not
                # an exact requested-only change is never retried: roll it back.
                if report["any_differences"]:
                    break
                if index < len(plans) - 1:
                    continue
                break

            assert last_report is not None and last_plan is not None and last_path is not None
            if last_report["any_differences"]:
                rollback = self._rollback_last_adi(target, baseline, baseline_export)
            else:
                rollback = self._rollback_not_needed(baseline_export)
            message, reasons = self._verification_summary_failure(last_report)
            details = {
                "verification": last_report,
                "guard": last_plan["filters"],
                "guard_stage": last_stage,
                "adi_path": str(last_path),
                "rollback": rollback,
                "baseline_netlist_path": baseline_export["output"],
            }
            if rollback["status"] == "restored":
                hint = (
                    "The ADI import was rolled back with one native Undo; the post-Undo SDF matches the "
                    "pre-call baseline, so no project change should remain. Re-export to confirm if desired."
                )
            elif rollback["status"] == "not_needed":
                hint = (
                    "No engineering-content difference from the pre-call baseline was observed. The ADI "
                    "import did not apply as requested; no Undo was sent."
                )
            else:
                hint = (
                    "Undo could not restore the pre-call baseline. DO NOT SAVE this project. Close it "
                    "without saving (proteus_close(discard_unsaved=true) for an owned copy) or restore "
                    "from your own backup. See details.rollback and the baseline/after exports."
                )
            raise ControllerError(
                "ADI update was not isolated to the requested target: " + message + ".",
                hint=hint,
                details=details,
            )

    # ------------------------------------------------------------------ simulation / menus

    def _observe_simulation(self, target: Target, info: winapi.WindowInfo) -> dict[str, Any]:
        flags = winapi.read_simulation_menu(target.hwnd)["enabled"]
        reading, reason = None, None
        refreshed = False
        if info.enabled and not info.iconic and _sim_state(flags, None) == "running_or_paused":
            refreshed = winapi.refresh_debug_menu(target.hwnd)
            if refreshed:
                flags = winapi.read_simulation_menu(target.hwnd)["enabled"]
        if not info.enabled or info.iconic:
            reason = "blocked" if not info.enabled else "minimized"
        else:
            reading, reason = read_animation(target.hwnd, target.pid)
        active = reading is not None and reading.state in {"paused", "running"}
        state = _sim_state(flags, reading.state if reading else None)
        basis = "debug_menu"
        if active:
            if state == "unknown":
                basis, reason = "conflict", "pane_menu_disagree"
            else:
                basis = "animation_pane"
        elif reading and reading.state == "idle" and state == "idle":
            basis = "animation_pane+debug_menu"
        elif refreshed and state == "running_or_paused" and not reading:
            state = "running" if flags["pause"] else "paused"
            basis = "refreshed_debug_menu"
        timed = active and state == reading.state and reading.seconds is not None
        seconds = float(reading.seconds) if timed else None
        progress = "unknown"
        previous = self._last_clock
        if timed and previous and previous[:2] == (target.pid, state):
            progress = "unchanged" if previous[2] == seconds else "advanced" if seconds > previous[2] else "reset"
        self._last_clock = (target.pid, state, seconds) if timed else None
        return {
            "state": state, "basis": basis, "menu_enabled": flags,
            "menu_refreshed": refreshed, "time_progress": progress,
            "last_action": self._last_sim_action, "blocked": not info.enabled,
            "simulation_time_s": seconds,
            "timer_breakpoint": bool(timed and reading.timer_breakpoint),
            "time_text": reading.raw if timed else None,
            "time_resolution_s": float(reading.resolution) if timed else None,
            "time_source": "animation_pane" if timed else "unknown",
            "time_unavailable_reason": None if timed else (
                "inactive" if state in {"ready", "idle"} else reason or "unsupported_time_format"),
        }

    def simulation_status(self) -> dict[str, Any]:
        with self._lock:
            target, info = self._require_main()
            observed = self._observe_simulation(target, info)
            dialogs = [d.to_dict() for d in winapi.list_dialogs(target.pid) if d.enabled]
            return {**observed, "dialog_count": len(dialogs), "enabled_dialogs": dialogs}

    def _note_menu_state(self, command_id: int) -> None:
        if command_id in (560, 561, 562, 563, 565, 566, 567):
            self._last_sim_action = f"menu:{command_id}"
            self._last_clock = None

    def _transition_sample(self, target, action, before_dialogs):
        current, info = self._require_main()
        if current is not target:
            raise ControllerError("Simulation target changed. Recheck status before continuing.")
        dialogs = [d for d in winapi.list_dialogs(target.pid) if d.enabled and d.hwnd not in before_dialogs]
        if dialogs or not info.enabled:
            raise ControllerError(
                f"Simulation {action} blocked by a dialog.",
                hint="Inspect and resolve the dialog first, then query simulation status.",
                details={"action": action, "confirmed": False, "dialogs": [d.to_dict() for d in dialogs]},
            )
        return self._observe_simulation(target, info)

    def simulation(self, action: str, *, wait_seconds: float = 0.0,
                   timeout_s: float = 4.0) -> dict[str, Any]:
        """Post exactly once. Never infer acknowledgement from the requested action."""
        with self._lock:
            action = str(action).strip().lower()
            if action == "status":
                return self.simulation_status()
            rules = {
                "start": (560, {"ready", "idle"}, "running"),
                "pause": (565, {"running"}, "paused"),
                "resume": (560, {"paused"}, "running"),
                "stop": (566, {"running", "paused", "running_or_paused"}, "idle"),
            }
            if action not in rules:
                raise ValueError("action must be one of: status, start, pause, resume, stop")
            if not 0 <= wait_seconds <= 30 or not 0 < timeout_s <= 30:
                raise ValueError("wait_seconds must be in [0, 30] and timeout_s in (0, 30]")
            command, allowed, expected = rules[action]
            self._assert_write_access(require_project=True)
            target, info = self._require_unblocked_main()
            before = self._observe_simulation(target, info)
            state = before["state"]
            if state not in allowed or (action == "stop" and before["menu_enabled"].get("stop") is not True):
                raise ControllerError(
                    f"Cannot {action} from {state!r}.",
                    hint="Query status. Restore the animation pane if hidden. Stop an ambiguous active session first.",
                    details={"action": action, "dispatched": False, "observation": before},
                )
            before_dialogs = {d.hwnd for d in winapi.list_dialogs(target.pid) if d.enabled}
            if not winapi.post_command(target.hwnd, command):
                raise ControllerError(f"Could not post simulation command {command} to Proteus.")
            self._last_sim_action = action
            self._last_clock = None
            start = time.monotonic()
            deadline = start + timeout_s
            first_match = None
            while True:
                observed = self._transition_sample(target, action, before_dialogs)
                now = time.monotonic()
                if now >= deadline:
                    raise ControllerError(
                        f"Simulation {action} was dispatched but {expected!r} was not confirmed in {timeout_s:g}s.",
                        hint="Query status before retrying. Stop an active session or reopen a disposable copy.",
                        details={"action": action, "dispatched": True, "confirmed": False,
                                 "expected": expected, "observation": observed},
                    )
                if observed["state"] == expected:
                    if first_match is None:
                        first_match = now
                    elif now - first_match >= 0.06:
                        break
                else:
                    first_match = None
                time.sleep(min(0.075, deadline - now))

            if action == "stop" and observed["menu_enabled"].get("ascii_import") is False:
                self._refresh_edit_mode_after_stop(target)
            until = time.monotonic() + wait_seconds
            recheck = action == "stop" or wait_seconds > 0
            while recheck:
                # Also check late dialogs and auto-termination during caller-requested waits.
                delay = until - time.monotonic()
                if delay > 0:
                    time.sleep(min(0.15, delay))
                observed = self._transition_sample(target, action, before_dialogs)
                if observed["state"] != expected:
                    raise ControllerError(
                        f"Simulation left {expected!r} during {action} verification.",
                        details={"action": action, "dispatched": True, "confirmed": False, "observation": observed},
                    )
                recheck = time.monotonic() < until
            return {**observed, "action": action, "command_id": command, "confirmed": True,
                    "previous_state": state, "elapsed_s": round(time.monotonic()-start, 3), "dialogs": []}

    def menu(self, command_id: int, *, wait_seconds: float = 0.5) -> dict[str, Any]:
        with self._lock:
            if not 0 <= wait_seconds <= 30:
                raise ValueError("wait_seconds must be between 0 and 30")
            target = self._assert_write_access(require_project=False)
            target, info = self._require_unblocked_main()
            entries = winapi.find_menu_command(target.hwnd, int(command_id))
            if not entries:
                raise ControllerError(f"No native menu command has id {command_id}.")
            if not any(entry.enabled for entry in entries):
                raise ControllerError(f"Menu command {command_id} is currently disabled.")
            label = next((entry.path for entry in entries if entry.enabled), entries[0].path)
            before_dialogs = {dialog.hwnd for dialog in winapi.list_dialogs(target.pid)}
            if not winapi.post_command(target.hwnd, int(command_id)):
                raise ControllerError(f"Could not post native menu command {command_id}.")
            self._note_menu_state(int(command_id))
            if wait_seconds:
                time.sleep(wait_seconds)
            dialogs = [window.to_dict() for window in winapi.list_dialogs(target.pid)
                       if window.hwnd not in before_dialogs and window.enabled]
            windows = [window.to_dict() for window in winapi.list_top_windows(target.pid)]
            if not winapi.window_exists(target.hwnd):
                pid = target.pid
                self._forget_target(restore_topmost=False)
                return {
                    "command_id": int(command_id),
                    "menu_path": label,
                    "dispatched": True,
                    "target_closed": True,
                    "closed_pid": pid,
                    "dialogs": dialogs,
                    "windows": windows,
                    "simulation": None,
                    "hint": (
                        "The native menu command closed the target window. The controller has detached "
                        "its target; call proteus_status to confirm. If other dialogs were open they "
                        "may still exist."
                    ),
                }
            return {
                "command_id": int(command_id),
                "menu_path": label,
                "dispatched": True,
                "target_closed": False,
                "dialogs": dialogs,
                "windows": windows,
                "simulation": self.simulation_status(),
                "hint": "Menu commands act immediately. Take a new screenshot or inspect windows before more input.",
            }

    # ------------------------------------------------------------------ observation / low-level input

    def _prune_snapshots(self) -> None:
        now = time.monotonic()
        for sid in [sid for sid, snap in self._snapshots.items()
                    if snap.expires_monotonic <= now or snap.consumed]:
            self._snapshots.pop(sid, None)
        if not self.settings.persistent_snapshots:
            while len(self._snapshots) > 128:
                self._snapshots.popitem(last=False)

    def inspect(self, *, include_menus: bool = False, compact: bool = False,
                include_controls: bool = True, include_widgets: bool = False) -> dict[str, Any]:
        with self._lock:
            if self.target is None:
                return {
                    "target": None,
                    "install": self._install.to_dict() if self._install else None,
                    "note": "No target attached. Use proteus_attach or proteus_open.",
                }
            target, info = self._require_main()
            target_summary = self._target_summary()
            windows: list[dict[str, Any]] = []
            foreground = winapi.get_foreground_window()
            foreground_root = winapi.root_window(foreground) if foreground else 0
            try:
                foreground_info = winapi.window_info(foreground_root) if foreground_root else None
            except winapi.WinApiError:
                foreground_info = None
            foreground_in_target = bool(foreground_info and foreground_info.pid == target.pid)
            all_windows = winapi.list_top_windows(target.pid)
            # Put dialogs / other active windows before the main document so a
            # reader sees the relevant window first.
            all_windows.sort(key=lambda window: (window.hwnd == target.hwnd, window.hwnd))
            dialog_count = 0
            for window in all_windows:
                row = window.to_dict()
                kind = row.get("kind")
                if kind in {"native_dialog", "qt_dialog"}:
                    dialog_count += 1
                    if not compact and include_controls:
                        row["controls"] = [control.to_dict()
                                           for control in winapi.list_controls(window.hwnd, visible_only=True)]
                elif window.hwnd == target.hwnd and not compact and include_widgets:
                    children = [c.to_dict() for c in winapi.list_controls(window.hwnd, visible_only=True)
                                if c.cls not in {"Button", "Static", "ComboBox", "Edit"}]
                    if children:
                        row["custom_child_windows"] = children[:50]
                windows.append(row)
            if compact:
                compact_windows = [
                    {key: row[key] for key in ("hwnd", "pid", "title", "class", "kind", "rect",
                                               "visible", "enabled", "minimized") if key in row}
                    for row in windows
                ]
                return {
                    "target": target_summary,
                    "foreground_hwnd": foreground,
                    "foreground_root_hwnd": foreground_root,
                    "foreground_belongs_to_target": foreground_in_target,
                    "windows": compact_windows,
                    "dialog_count": dialog_count,
                    "simulation": self.simulation_status(),
                    "active_snapshots": len(self._snapshots),
                }
            result: dict[str, Any] = {
                "target": target_summary,
                "foreground_hwnd": foreground,
                "foreground_root_hwnd": foreground_root,
                "foreground_belongs_to_target": foreground_in_target,
                "windows": windows,
                "dialog_count": dialog_count,
                "simulation": self.simulation_status(),
                "active_snapshots": len(self._snapshots),
            }
            if include_menus:
                result["menus"] = [entry.to_dict() for entry in winapi.list_menu_items(target.hwnd)]
            return result

    def screenshot(self, scope: str = "main", save_to: str | None = None) -> tuple[dict[str, Any], Path]:
        with self._lock:
            target = self._require_target()
            window = winapi.resolve_scope_window(target.pid, target.hwnd, scope)
            image = winapi.capture_window(window.hwnd)
            # capture_window may restore a minimized window before capturing.
            # Record the live rectangle so snapshot validation matches the image.
            window = winapi.window_info(window.hwnd)
            if (image.width, image.height) != (window.rect.width, window.rect.height):
                raise ControllerError(
                    "Window geometry changed while capturing; no snapshot token was issued.",
                    hint="Call proteus_screenshot again.",
                )
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
            data = buffer.getvalue()
            digest = hashlib.sha256(data).hexdigest()
            snapshot_id = secrets.token_urlsafe(12)
            if save_to:
                try:
                    destination = self.settings.resolve(save_to)
                except ConfigurationError as exc:
                    raise ControllerError(str(exc)) from exc
                if destination.suffix.lower() != ".png":
                    raise ControllerError("save_to must end with .png")
                if destination.exists():
                    raise ControllerError(f"Screenshot destination already exists: {destination}")
                destination.parent.mkdir(parents=True, exist_ok=True)
            else:
                shot_dir = self.settings.ensure_artifact_dir("screenshots")
                destination = shot_dir / f"{_safe_stem(window.title)}_{_utc_stamp()}_{secrets.token_hex(4)}.png"
            destination.write_bytes(data)
            now = time.monotonic()
            snapshot = Snapshot(
                snapshot_id=snapshot_id,
                hwnd=window.hwnd,
                pid=window.pid,
                title=window.title,
                window_class=window.cls,
                scope=scope,
                rect=window.rect,
                width=image.width,
                height=image.height,
                image_path=destination,
                image_sha256=digest,
                created_monotonic=now,
                expires_monotonic=now + self.settings.snapshot_ttl_s,
                enabled=window.enabled,
            )
            self._prune_snapshots()
            self._snapshots[snapshot_id] = snapshot
            meta = snapshot.to_dict()
            meta["image_size_bytes"] = len(data)
            meta["image_path"] = str(destination)
            meta["window_kind"] = winapi.window_kind(window)
            meta["dpi"] = winapi.dpi_info(window.hwnd)
            frame = winapi.dwm_frame_bounds(window.hwnd)
            if frame is not None:
                meta["dwm_frame_bounds"] = frame.to_dict()
            meta["coordinate_mapping"] = (
                "All values are physical pixels (process DPI-aware). For a point (x,y) in THIS image, "
                "screen_point = (window_rect.left + x, window_rect.top + y). window_rect includes the "
                "window's invisible resize borders; dwm_frame_bounds is the visible frame reported by "
                "DWM/CUA-style tools."
            )
            meta["hint"] = (
                "Coordinates for proteus_click are pixels relative to THIS image, origin top-left. "
                "The snapshot token is single-use, expires, and is invalidated by a bounds/identity change."
            )
            return meta, destination

    def _lookup_snapshot(self, snapshot_id: str) -> Snapshot:
        self._prune_snapshots()
        snapshot = self._snapshots.get(str(snapshot_id))
        if snapshot is None or snapshot.consumed:
            raise ControllerError(
                "Snapshot is missing, expired, or already consumed.",
                hint="Call proteus_screenshot again and act only on the new image.",
            )
        return snapshot

    def _validate_snapshot_live(self, snapshot: Snapshot) -> winapi.WindowInfo:
        if not winapi.window_exists(snapshot.hwnd) or not winapi.is_visible(snapshot.hwnd):
            raise ControllerError("The window captured by this snapshot no longer exists or is hidden.")
        info = winapi.window_info(snapshot.hwnd)
        if info.rect != snapshot.rect or info.pid != snapshot.pid:
            raise ControllerError(
                "The target window moved or resized after the snapshot; input was not sent.",
                hint="Call proteus_screenshot again and confirm the new picture.",
            )
        if not info.enabled:
            raise ControllerError(
                "The target window is disabled by a modal dialog; input was not sent.",
                hint="Inspect/screenshot the dialog instead.",
            )
        return info

    @staticmethod
    @contextlib.contextmanager
    def _hold_modifiers(modifiers: Iterable[str]) -> Iterator[None]:
        import win32api

        vks = {"ctrl": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B}
        pressed: list[int] = []
        try:
            for modifier in modifiers:
                if modifier not in vks:
                    raise ValueError(f"Unsupported modifier {modifier!r}")
                vk = vks[modifier]
                win32api.keybd_event(vk, 0, 0x0001 if modifier == "win" else 0, 0)
                pressed.append(vk)
            yield
        finally:
            for vk in reversed(pressed):
                win32api.keybd_event(vk, 0, 0x0002 | (0x0001 if vk == 0x5B else 0), 0)

    def click(self, snapshot_id: str, x: int, y: int, *, button: str = "left",
              count: int = 1, modifiers: Iterable[str] | None = None,
              dwell_ms: int = 120) -> dict[str, Any]:
        with self._lock:
            self._assert_ui_access()
            snapshot = self._lookup_snapshot(snapshot_id)
            if snapshot.scope not in {"main", "dialog", "active"}:
                raise ControllerError("Snapshot scope is not clickable.")
            if isinstance(x, bool) or isinstance(y, bool) or not isinstance(x, int) or not isinstance(y, int):
                raise ValueError("x and y must be integers in snapshot pixels")
            if not (0 <= x < snapshot.width and 0 <= y < snapshot.height):
                raise ValueError(f"Point ({x}, {y}) is outside the {snapshot.width}×{snapshot.height} snapshot")
            if button not in {"left", "right"}:
                raise ValueError("button must be 'left' or 'right'")
            if count not in {1, 2}:
                raise ValueError("count must be 1 or 2")
            if isinstance(dwell_ms, bool) or not isinstance(dwell_ms, int) or not 0 <= dwell_ms <= 2000:
                raise ValueError("dwell_ms must be an integer between 0 and 2000")
            mods = [str(mod).lower() for mod in (modifiers or [])]
            if any(mod not in {"ctrl", "alt", "shift", "win"} for mod in mods):
                raise ValueError("modifiers may contain only ctrl, alt, shift, win")
            self._validate_snapshot_live(snapshot)
            winapi.activate_window(snapshot.hwnd)
            self._validate_snapshot_live(snapshot)
            sx = snapshot.rect.left + x
            sy = snapshot.rect.top + y
            if winapi.point_root_window(sx, sy) != snapshot.hwnd:
                raise ControllerError(
                    "The requested screenshot pixel is not currently covered by the target window (another window may cover it).",
                    hint="Bring the target forward or take a new screenshot; no input was sent.",
                )
            self._snapshots.pop(snapshot.snapshot_id, None)
            snapshot.consumed = True
            with self._hold_modifiers(mods):
                winapi.submit_mouse_click(sx, sy, button=button, count=count, dwell_s=dwell_ms / 1000)
            time.sleep(0.18)
            return {
                "dispatched": True,
                "snapshot_consumed": True,
                "target": {"snapshot_id": snapshot_id, "hwnd": snapshot.hwnd, "pid": snapshot.pid},
                "screen_point": {"x": sx, "y": sy},
                "snapshot_point": {"x": x, "y": y},
                "button": button,
                "count": count,
                "modifiers": mods,
                "dwell_ms": dwell_ms,
                "hint": (
                    "Input dispatched does not prove a component was committed. Call proteus_screenshot "
                    "again and inspect. In Proteus, selecting a device from the DEVICES list often needs "
                    "one click to arm the magenta placement preview and a second click at the target grid "
                    "point to commit it. A right click cancels placement; Escape exits a mode."
                ),
            }

    def hover(self, snapshot_id: str, x: int, y: int, *, settle_ms: int = 250) -> dict[str, Any]:
        """Move the real pointer to a snapshot pixel without clicking (for hover/ghost previews)."""
        with self._lock:
            self._assert_ui_access()
            snapshot = self._lookup_snapshot(snapshot_id)
            if isinstance(x, bool) or isinstance(y, bool) or not isinstance(x, int) or not isinstance(y, int):
                raise ValueError("x and y must be integers in snapshot pixels")
            if not (0 <= x < snapshot.width and 0 <= y < snapshot.height):
                raise ValueError(f"Point ({x}, {y}) is outside the {snapshot.width}×{snapshot.height} snapshot")
            if isinstance(settle_ms, bool) or not isinstance(settle_ms, int) or not 0 <= settle_ms <= 2000:
                raise ValueError("settle_ms must be an integer between 0 and 2000")
            self._validate_snapshot_live(snapshot)
            winapi.activate_window(snapshot.hwnd)
            self._validate_snapshot_live(snapshot)
            sx = snapshot.rect.left + x
            sy = snapshot.rect.top + y
            if winapi.point_root_window(sx, sy) != snapshot.hwnd:
                raise ControllerError(
                    "The requested screenshot pixel is not currently covered by the target window "
                    "(another window may cover it).",
                    hint="Bring the target forward or take a new screenshot; the pointer was not moved.",
                )
            self._snapshots.pop(snapshot.snapshot_id, None)
            snapshot.consumed = True
            actual = winapi.move_pointer(sx, sy, settle_s=settle_ms / 1000)
            return {
                "dispatched": True,
                "snapshot_consumed": True,
                "target": {"snapshot_id": snapshot_id, "hwnd": snapshot.hwnd, "pid": snapshot.pid},
                "screen_point": {"x": actual[0], "y": actual[1]},
                "snapshot_point": {"x": x, "y": y},
                "settle_ms": settle_ms,
                "hint": (
                    "The real pointer was moved and left there (no click). Take a new screenshot to see "
                    "any hover/placement ghost; a snapshot token is single-use."
                ),
            }

    def keys(self, snapshot_id: str, key: str, *, modifiers: Iterable[str] | None = None) -> dict[str, Any]:
        with self._lock:
            self._assert_ui_access()
            snapshot = self._lookup_snapshot(snapshot_id)
            base, parsed_mods = winapi.parse_key_combo(key, modifiers)
            self._validate_snapshot_live(snapshot)
            winapi.activate_window(snapshot.hwnd)
            self._validate_snapshot_live(snapshot)
            if winapi.foreground_root() != snapshot.hwnd:
                raise ControllerError("The target window is not foreground; keyboard input was not sent.")
            self._snapshots.pop(snapshot.snapshot_id, None)
            snapshot.consumed = True
            sent = winapi.press_key_combo(key, modifiers)
            time.sleep(0.12)
            return {
                "dispatched": True,
                "snapshot_consumed": True,
                "key": sent["key"],
                "modifiers": sent["modifiers"],
                "target": {"snapshot_id": snapshot_id, "hwnd": snapshot.hwnd, "pid": snapshot.pid},
                "hint": "Take a new screenshot to verify the effect. Keyboard shortcuts can change modes or discard edits.",
            }

    def type_text(self, snapshot_id: str, text: str, *, via_clipboard: bool = False) -> dict[str, Any]:
        with self._lock:
            self._assert_ui_access()
            snapshot = self._lookup_snapshot(snapshot_id)
            if not isinstance(text, str) or not text:
                raise ValueError("text must be a non-empty string")
            self._validate_snapshot_live(snapshot)
            winapi.activate_window(snapshot.hwnd)
            self._validate_snapshot_live(snapshot)
            if winapi.foreground_root() != snapshot.hwnd:
                raise ControllerError("The target window is not foreground; text was not sent.")
            self._snapshots.pop(snapshot.snapshot_id, None)
            snapshot.consumed = True
            if via_clipboard:
                # Qt's QLineEdit path fields use inline completion; fast
                # KEYEVENTF_UNICODE typing can lose/duplicate characters there.
                # An atomic clipboard paste is reliable (overwrites our clipboard).
                winapi.set_clipboard_text(text)
                time.sleep(0.05)
                winapi.press_key_combo("v", ["ctrl"])
                sent = len(text)
            else:
                sent = winapi.type_unicode_text(text)
            time.sleep(0.12)
            return {
                "dispatched": True,
                "snapshot_consumed": True,
                "characters_dispatched": sent,
                "via_clipboard": via_clipboard,
                "target": {"snapshot_id": snapshot_id, "hwnd": snapshot.hwnd, "pid": snapshot.pid},
                "hint": (
                    "Text is sent to whatever control currently has keyboard focus. Verify with a new "
                    "screenshot. For Qt path/text fields where fast typing is mangled, take a fresh "
                    "screenshot and retry with via_clipboard=true (this replaces the clipboard text)."
                ),
            }

    # ------------------------------------------------------------------ offline files / close / status

    def read_netlist(self, netlist_path: str, *, include_details: bool = True) -> dict[str, Any]:
        with self._lock:
            try:
                path = self.settings.resolve(netlist_path, must_exist=True)
            except ConfigurationError as exc:
                raise ControllerError(str(exc)) from exc
            if not path.is_file():
                raise ControllerError(f"Netlist file does not exist: {path}")
            try:
                parsed: SdfNetlist = read_sdf_file(path)
            except SdfFormatError as exc:
                raise ControllerError(f"Could not parse SDF netlist: {exc}") from exc
            return {"path": str(path), "sha256": parsed.source_sha256, "encoding": parsed.encoding,
                    "netlist": parsed.to_dict(include_details=include_details)}

    def project_info(self, project_path: str) -> dict[str, Any]:
        with self._lock:
            try:
                path = self.settings.resolve(project_path, must_exist=True)
            except ConfigurationError as exc:
                raise ControllerError(str(exc)) from exc
            try:
                info = inspect_project(path)
            except ProjectFormatError as exc:
                raise ControllerError(str(exc)) from exc
            result = dict(info)
            result["format_description"] = describe_format(info)
            return result

    def close(self, *, discard_unsaved: bool = False, save_first: bool = False,
              force: bool = False) -> dict[str, Any]:
        with self._lock:
            target = self._require_target()
            main_info = winapi.window_info(target.hwnd)
            if not target.owned:
                self._forget_target(restore_topmost=True)
                return {
                    "closed": False,
                    "detached": True,
                    "pid": target.pid,
                    "note": "The attached user process is left running and untouched; only this server's target reference was released.",
                }
            if save_first:
                self.save()
            # Do not post close over a stop that was never acknowledged.
            if main_info.enabled:
                state = self._observe_simulation(target, main_info)["state"]
                if state in {"running", "paused", "running_or_paused"}:
                    self.simulation("stop")
                    target, main_info = self._require_unblocked_main()
            if main_info.enabled:
                winapi.post_close(target.hwnd)
            else:
                dialogs = [d for d in winapi.list_dialogs(target.pid) if d.enabled]
                raise ControllerError(
                    "Cannot close: a modal dialog is open.",
                    hint="Resolve it first. Dialog: " + "; ".join(d.title for d in dialogs),
                )
            process = target.process
            deadline = time.monotonic() + 5.0
            dialog_seen: winapi.WindowInfo | None = None
            while time.monotonic() < deadline:
                if process is not None:
                    returncode = process.poll()
                else:
                    returncode = None if psutil.pid_exists(target.pid) else 0
                if returncode is not None:
                    self._forget_target(restore_topmost=False)
                    return {"closed": True, "detached": False, "pid": target.pid, "forced": False}
                dialogs = [d for d in winapi.list_dialogs(target.pid) if d.enabled]
                if dialogs:
                    dialog_seen = dialogs[0]
                    break
                time.sleep(0.1)
            if dialog_seen is not None:
                text = _dialog_text(dialog_seen.hwnd)
                lower = text.lower()
                controls = winapi.list_controls(dialog_seen.hwnd, visible_only=True)
                buttons = [c for c in controls if c.cls == "Button" and c.enabled]
                def button_matching(needles: tuple[str, ...]) -> int | None:
                    for button in buttons:
                        label = button.text.replace("&", "").strip().lower()
                        if any(needle in label for needle in needles):
                            return button.hwnd
                    return None
                if "save" in lower or "保存" in text:
                    if discard_unsaved:
                        button = button_matching(("no", "否", "不保存", "discard"))
                        if button is None:
                            raise ControllerError(
                                "Unsaved-changes prompt was shown, but no No button could be identified.",
                                hint="Inspect it with proteus_inspect: " + _dialog_text(dialog_seen.hwnd)[:300],
                            )
                        winapi.click_window_message(button)
                        deadline = time.monotonic() + 6.0
                        while time.monotonic() < deadline:
                            if process is not None and process.poll() is not None:
                                self._forget_target(restore_topmost=False)
                                return {"closed": True, "detached": False, "pid": target.pid, "forced": False}
                            time.sleep(0.1)
                        raise ControllerError("Proteus did not exit after answering No to the save prompt.")
                    cancel = button_matching(("cancel", "取消"))
                    if cancel is not None:
                        winapi.click_window_message(cancel)
                        time.sleep(0.2)
                    raise ControllerError(
                        "Proteus is asking about unsaved changes; it was not closed.",
                        hint="Save first with proteus_save, or call proteus_close(discard_unsaved=True) to discard.",
                    )
                raise ControllerError(
                    "Proteus showed a dialog while closing; it was left open.",
                    hint=_dialog_text(dialog_seen.hwnd)[:500],
                )
            if force and process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    pass
                self._forget_target(restore_topmost=False)
                return {"closed": True, "detached": False, "pid": target.pid, "forced": True}
            raise ControllerError(
                "Proteus did not exit within 5 seconds after WM_CLOSE.",
                hint="Inspect for a hidden dialog, or retry close with force=True only for a server-owned disposable process.",
            )

    def status(self, *, include_menus: bool = False) -> dict[str, Any]:
        with self._lock:
            install = self.install()
            result: dict[str, Any] = {
                "server_version": __version__,
                "platform": os.name,
                "workspace": str(self.settings.workspace),
                "allowed_roots": [str(root) for root in self.settings.allowed_roots],
                "artifact_dir": str(self.settings.artifact_dir),
                "read_only": self.settings.read_only,
                "snapshot_ttl_s": self.settings.snapshot_ttl_s,
                "install": install.to_dict() if install else None,
                "running_proteus_pids": [row["pid"] for row in self._open_proteus_processes()],
                "target": None,
                "active_snapshots": len(self._snapshots),
            }
            if self.target is not None:
                try:
                    result["target"] = self._target_summary()
                    if include_menus:
                        result["menus"] = [entry.to_dict() for entry in winapi.list_menu_items(self.target.hwnd)]
                except (winapi.WinApiError, ControllerError) as exc:
                    result["target_error"] = str(exc)
            return result
