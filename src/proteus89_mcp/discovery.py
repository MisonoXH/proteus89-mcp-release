"""Locate the installed Proteus 8.9 SP2 executable and inspect its version."""

from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class InstallInfo:
    executable: Path
    home: Path
    data_dir: Path | None
    file_version: str | None
    product_version: str | None
    source: str
    validated: bool

    def to_dict(self) -> dict:
        result = asdict(self)
        result["executable"] = str(self.executable)
        result["home"] = str(self.home)
        result["data_dir"] = str(self.data_dir) if self.data_dir else None
        return result


def version_strings(path: Path) -> tuple[str | None, str | None]:
    """Return (FileVersion, ProductVersion) from a PE file using version.dll."""
    if sys.platform != "win32":
        return None, None
    version = ctypes.WinDLL("version", use_last_error=True)
    version.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    version.GetFileVersionInfoSizeW.restype = wintypes.DWORD
    version.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    version.GetFileVersionInfoW.restype = wintypes.BOOL
    version.VerQueryValueW.argtypes = [
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.UINT),
    ]
    version.VerQueryValueW.restype = wintypes.BOOL
    try:
        size = version.GetFileVersionInfoSizeW(str(path), None)
        if not size:
            return None, None
        buffer = ctypes.create_string_buffer(size)
        if not version.GetFileVersionInfoW(str(path), 0, size, buffer):
            return None, None
        pointer = ctypes.c_void_p()
        length = wintypes.UINT()
        file_version = product_version = None
        if version.VerQueryValueW(buffer, "\\", ctypes.byref(pointer), ctypes.byref(length)):
            class FixedFileInfo(ctypes.Structure):
                _fields_ = [
                    ("signature", wintypes.DWORD),
                    ("struct_version", wintypes.DWORD),
                    ("file_version_ms", wintypes.DWORD),
                    ("file_version_ls", wintypes.DWORD),
                    ("product_version_ms", wintypes.DWORD),
                    ("product_version_ls", wintypes.DWORD),
                    ("flags_mask", wintypes.DWORD),
                    ("flags", wintypes.DWORD),
                    ("os", wintypes.DWORD),
                    ("type", wintypes.DWORD),
                    ("subtype", wintypes.DWORD),
                    ("date_ms", wintypes.DWORD),
                    ("date_ls", wintypes.DWORD),
                ]
            info = ctypes.cast(pointer, ctypes.POINTER(FixedFileInfo)).contents
            file_version = (
                f"{info.file_version_ms >> 16}.{info.file_version_ms & 0xFFFF}."
                f"{info.file_version_ls >> 16}.{info.file_version_ls & 0xFFFF}"
            )
            product_version = (
                f"{info.product_version_ms >> 16}.{info.product_version_ms & 0xFFFF}."
                f"{info.product_version_ls >> 16}.{info.product_version_ls & 0xFFFF}"
            )
        # Human-readable ProductVersion can contain "8.9 SP2".
        for language in ("040904b0", "040904e4", "04070000", "080404b0"):
            query = f"\\StringFileInfo\\{language}\\ProductVersion"
            if version.VerQueryValueW(buffer, query, ctypes.byref(pointer), ctypes.byref(length)) and length.value:
                value = ctypes.wstring_at(pointer.value).split("\0", 1)[0]
                if value:
                    product_version = value
                    break
        return file_version, product_version
    except (OSError, ValueError):
        return None, None


def _registry_candidates() -> list[tuple[Path, str]]:
    if sys.platform != "win32":
        return []
    import winreg

    found: list[tuple[Path, str]] = []
    keys = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Labcenter Electronics\Proteus 8 Professional"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Labcenter Electronics\Proteus 8 Professional"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Labcenter Electronics\Proteus 8 Professional"),
    ]
    for hive, subkey in keys:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                values = {}
                index = 0
                while True:
                    try:
                        name, value, _ = winreg.EnumValue(key, index)
                        values[name.lower()] = value
                        index += 1
                    except OSError:
                        break
                for field in ("path", "installpath", "installdir", "install dir"):
                    raw = values.get(field)
                    if isinstance(raw, str) and raw.strip():
                        found.append((Path(raw.strip()).expanduser(), f"registry:{subkey}:{field}"))
        except OSError:
            continue
    return found


def discover_proteus(explicit: str | os.PathLike[str] | None = None) -> InstallInfo | None:
    """Find PDS.EXE in this order: env/config, registry, conventional paths."""
    candidates: list[tuple[Path, str]] = []
    if explicit:
        candidates.append((Path(explicit).expanduser(), "PROTEUS_MCP_EXE"))
    env_exe = os.environ.get("PROTEUS_MCP_EXE", "").strip().strip('"')
    env_home = os.environ.get("PROTEUS_HOME", "").strip().strip('"')
    if env_exe:
        candidates.append((Path(env_exe).expanduser(), "PROTEUS_MCP_EXE"))
    if env_home:
        candidates.append((Path(env_home).expanduser(), "PROTEUS_HOME"))
    candidates.extend(_registry_candidates())
    for base in (
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Labcenter Electronics" / "Proteus 8 Professional",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Labcenter Electronics" / "Proteus 8 Professional",
        Path(r"D:\Proteus 8 Professional"),
    ):
        candidates.append((base, "conventional-path"))

    seen: set[Path] = set()
    for raw, source in candidates:
        exe = raw / "BIN" / "PDS.EXE" if raw.suffix.lower() != ".exe" else raw
        if raw.suffix.lower() != ".exe" and (raw / "PDS.EXE").is_file():
            exe = raw / "PDS.EXE"
        try:
            exe = exe.resolve()
        except OSError:
            continue
        if exe in seen or not exe.is_file():
            continue
        seen.add(exe)
        home = exe.parent.parent
        fixed, product = version_strings(exe)
        data = home / "DATA"
        # Version 8.9.28501 with product string 8.9 SP2 is the tested build.
        validated = bool(fixed and fixed.startswith("8.9."))
        return InstallInfo(
            executable=exe,
            home=home,
            data_dir=data if data.is_dir() else None,
            file_version=fixed,
            product_version=product,
            source=source,
            validated=validated,
        )
    return None

