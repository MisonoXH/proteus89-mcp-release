"""Environment checks exposed as the proteus_doctor MCP tool and CLI."""

from __future__ import annotations

import ctypes
import importlib.metadata
import os
import platform
import sys
from typing import Any

import psutil

from . import __version__, winapi
from .config import Settings
from .discovery import discover_proteus


def _check(name: str, status: str, detail: str) -> dict[str, str]:
    return {"check": name, "status": status, "detail": detail}


def _input_desktop_accessible() -> bool | None:
    if sys.platform != "win32":
        return None
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.OpenInputDesktop.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.c_uint]
        user32.OpenInputDesktop.restype = ctypes.c_void_p
        user32.CloseDesktop.argtypes = [ctypes.c_void_p]
        handle = user32.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
        if not handle:
            return False
        user32.CloseDesktop(handle)
        return True
    except Exception:
        return None


def diagnose(settings: Settings) -> dict[str, Any]:
    from .drawing.base import HASHES, WORK
    from .project import sha256_file

    checks: list[dict[str, str]] = []
    try:
        calibrated = all(settings.is_allowed(path) and path.is_file() and sha256_file(path) == expected
                         for path, expected in HASHES.items())
    except OSError:
        calibrated = False
    checks.append(_check(
        "calibration-base", "pass" if calibrated else "warn",
        f"Base templates verified under {WORK}. Plan-specific inputs are checked separately."
        if calibrated else "Optional drawing templates missing, outside allowed roots or changed. "
        "Set PROTEUS89_CALIBRATION_ROOT to the trusted calibration workspace inside allowed roots and restart.",
    ))
    checks.append(_check("platform", "pass" if sys.platform == "win32" else "fail",
                         f"{platform.system()} {platform.release()} · Python {platform.python_version()} · "
                         f"{platform.architecture()[0]}"))
    if sys.version_info < (3, 10):
        checks.append(_check("python", "fail", "Python 3.10 or newer is required"))
    else:
        checks.append(_check("python", "pass", f"Python {platform.python_version()}"))
    for module in ("mcp", "win32gui", "PIL", "psutil"):
        try:
            __import__(module)
            checks.append(_check(f"module:{module}", "pass", "import ok"))
        except Exception as exc:
            checks.append(_check(f"module:{module}", "fail", str(exc)))
    try:
        version = importlib.metadata.version("mcp")
        checks.append(_check("mcp-version", "pass", f"mcp {version}"))
    except importlib.metadata.PackageNotFoundError:
        checks.append(_check("mcp-version", "warn", "mcp package metadata not found"))

    try:
        install = discover_proteus(settings.executable)
    except Exception as exc:
        install = None
        checks.append(_check("proteus-install", "fail", f"Discovery raised {type(exc).__name__}: {exc}"))
    if install is None:
        checks.append(_check("proteus-install", "fail",
                             "PDS.EXE not found. Install Proteus 8.9 SP2 or set PROTEUS_MCP_EXE."))
    else:
        checks.append(_check("proteus-install", "pass",
                             f"{install.executable} (source: {install.source})"))
        version_ok = bool(install.file_version and install.file_version.startswith("8.9."))
        checks.append(_check(
            "proteus-version",
            "pass" if version_ok else "fail",
            f"FileVersion={install.file_version}; ProductVersion={install.product_version}. "
            "This server is built and verified for 8.9 SP2 (8.9.28501.0).",
        ))
        if version_ok and install.product_version and "SP2" not in install.product_version.upper():
            checks.append(_check("service-pack", "warn",
                                 f"ProductVersion is {install.product_version!r}, not the tested '8.9 SP2'."))
        sample = install.data_dir / "SAMPLES" / "Tutorials" / "555.pdsprj" if install.data_dir else None
        checks.append(_check("sample-circuit", "pass" if sample and sample.is_file() else "warn",
                             str(sample) if sample else "No sample path available"))

    for root in settings.allowed_roots:
        exists = root.exists()
        writable = os.access(root, os.W_OK) if exists else False
        status = "pass" if exists and writable else ("warn" if not exists else "fail")
        checks.append(_check("allowed-root", status, f"{root} (exists={exists}, writable={writable})"))
    try:
        artifact = settings.ensure_artifact_dir("doctor")
        probe = artifact / ".write_probe"
        probe.write_text("ok", encoding="ascii")
        probe.unlink()
        checks.append(_check("artifact-write", "pass", str(artifact)))
    except Exception as exc:
        checks.append(_check("artifact-write", "fail", f"{type(exc).__name__}: {exc}"))

    accessible = _input_desktop_accessible()
    if accessible is True:
        checks.append(_check("interactive-desktop", "pass", "input desktop can be opened"))
    elif accessible is False:
        checks.append(_check("interactive-desktop", "warn",
                             "OpenInputDesktop failed. The desktop may be locked; GUI actions require an interactive session."))
    else:
        checks.append(_check("interactive-desktop", "warn", "could not determine desktop lock state"))

    processes: list[int] = []
    try:
        for proc in psutil.process_iter(["pid", "name"]):
            if (proc.info.get("name") or "").lower() == "pds.exe":
                processes.append(proc.info["pid"])
        checks.append(_check("running-proteus", "pass" if processes else "warn",
                             f"PDS.EXE PIDs: {processes}" if processes else "No PDS.EXE currently running"))
        for pid in processes:
            try:
                mains = winapi.list_main_windows(pid)
                checks.append(_check(f"proteus-window:{pid}", "pass" if mains else "warn",
                                     f"{len(mains)} main window(s): " +
                                     "; ".join(f"{m.title} @ {m.rect.width}×{m.rect.height}" for m in mains)))
            except Exception as exc:
                checks.append(_check(f"proteus-window:{pid}", "warn", str(exc)))
    except Exception as exc:
        checks.append(_check("running-proteus", "warn", str(exc)))

    failures = [check for check in checks if check["status"] == "fail"]
    warnings = [check for check in checks if check["status"] == "warn"]
    return {
        "ok": not failures,
        "server_version": __version__,
        "summary": f"{len(checks) - len(failures) - len(warnings)} passed, {len(warnings)} warnings, {len(failures)} failed",
        "checks": checks,
        "workspace": str(settings.workspace),
        "allowed_roots": [str(root) for root in settings.allowed_roots],
        "read_only": settings.read_only,
    }

