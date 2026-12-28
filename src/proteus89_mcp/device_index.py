"""Internal, offline device inventory. No PDS, project changes or calibration writes."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
from contextlib import nullcontext
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from .config import ConfigurationError, Settings
from .device_library import LibraryError, parse_library
from .discovery import discover_proteus
from .project import sha256_file
from .writer import writer

FORMAT = 1
MAX_FILE = 64 * 1024 * 1024


def _encode(value) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _inventory(settings, roots, build):
    files, errors = {}, []
    for root in roots:
        if root.resolve() != root or not settings.is_allowed(root):
            raise ConfigurationError("Library root redirected")
        try:
            paths = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            errors.append([str(root), type(exc).__name__])
            continue
        for path in paths:
            if path.suffix.lower() not in (".lib", ".idx"):
                continue
            try:
                if (
                    path.is_symlink()
                    or path.resolve() != path
                    or not settings.is_allowed(path)
                ):
                    raise ConfigurationError("Redirected library file: " + str(path))
                if not path.is_file() or path.stat().st_size > MAX_FILE:
                    raise LibraryError("not a regular file or exceeds 64 MiB")
                files[str(path)] = sha256_file(path)
            except (OSError, LibraryError) as exc:
                errors.append([str(path), str(exc)])
    return {
        "format": FORMAT,
        "build": build,
        "roots": list(map(str, roots)),
        "files": files,
    }, errors


def _read_source(path, files):
    if path.resolve() != path or path.is_symlink():
        raise ConfigurationError("Redirected library file: " + str(path))
    with path.open("rb") as stream:
        data = stream.read(MAX_FILE + 1)
    if len(data) > MAX_FILE or _digest(data) != files[str(path)]:
        raise LibraryError("source changed during scan")
    return data


def _parse(files, errors):
    pairs = {}
    for name in files:
        path = Path(name)
        key = (path.parent, path.stem.casefold())
        pairs.setdefault(key, {}).setdefault(path.suffix.lower(), []).append(path)
    libraries = {}
    for pair in pairs.values():
        if len(pair.get(".lib", [])) != 1 or len(pair.get(".idx", [])) > 1:
            errors.append(
                [
                    str(next(iter(pair.values()))[0]),
                    "unpaired IDX or ambiguous filenames",
                ]
            )
            continue
        lib = pair[".lib"][0]
        idx = pair.get(".idx", [None])[0]
        try:
            data = _read_source(lib, files)
            sidecar = _read_source(idx, files) if idx else None
            catalog = parse_library(data, sidecar)
            catalog["idx"] = str(idx) if idx else None
            libraries[str(lib)] = catalog
        except (OSError, LibraryError) as exc:
            errors.append([str(lib), str(exc)])
    return libraries


def _cache_path(settings):
    root = settings.workspace.resolve()
    path = root / ".proteus-mcp" / "calibration" / "device-index.cache"
    if path.resolve() != path or not settings.is_allowed(path) or path.is_symlink():
        raise ConfigurationError("Redirected device index")
    return path


def _valid_entry(path, lib, files):
    idx = lib["idx"]
    if idx is not None and (
        idx not in files
        or Path(idx).with_suffix(".lib") != Path(path).with_suffix(".lib")
    ):
        return False
    rows = lib["devices"]
    if not isinstance(rows, list):
        return False
    if lib["kind"] == "non_device":
        return not rows
    if lib["kind"] != "device" or lib["index"] != ("checked" if idx else "missing"):
        return False
    if not all(type(lib[k]) is int and lib[k] >= 0 for k in ("pinouts", "instruments")):
        return False
    for row, name, default, choices in rows:
        if not (
            type(row) is int
            and row >= 0
            and isinstance(name, str)
            and name.strip()
            and isinstance(choices, list)
            and all(isinstance(p, str) for p in choices)
            and (default is None or default in choices)
        ):
            return False
    return True


def _load(path, manifest):
    try:
        if path.stat().st_size > MAX_FILE:
            return "corrupt", None
        with path.open("rb") as stream:
            checksum = stream.readline(66)
            payload = stream.read(MAX_FILE + 1)
        if len(payload) > MAX_FILE or checksum != _digest(payload).encode() + b"\n":
            return "corrupt", None
        record = json.loads(payload)
        if record["manifest"] != manifest:
            return "stale", None
        libraries = record["libraries"]
        expected = {p for p in manifest["files"] if p.lower().endswith(".lib")}
        if not isinstance(libraries, dict) or set(libraries) != expected:
            return "corrupt", None
        if not all(
            _valid_entry(p, lib, manifest["files"]) for p, lib in libraries.items()
        ):
            return "corrupt", None
        return "hit", libraries
    except FileNotFoundError:
        return "missing", None
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return "corrupt", None


def _store(settings, path, manifest, libraries):
    payload = _encode({"manifest": manifest, "libraries": libraries})
    if len(payload) + 65 > MAX_FILE:
        raise LibraryError("index exceeds 64 MiB")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path != _cache_path(settings):
        raise ConfigurationError("Cache path changed")
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temp = Path(stream.name)
            stream.write(_digest(payload).encode() + b"\n" + payload)
            stream.flush()
            os.fsync(stream.fileno())
        if _load(temp, manifest) != ("hit", libraries):
            raise LibraryError("staged index verification failed")
        if path != _cache_path(settings):
            raise ConfigurationError("Cache path changed")
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


@dataclass
class Catalog:
    """Point-in-time view. Reopen before a new request to recheck the sources."""

    manifest: dict
    libraries: dict
    errors: list
    cache: str
    stored: bool

    def summary(self):
        libs = self.libraries
        devices = [lib for lib in libs.values() if lib["kind"] == "device"]
        files = self.manifest["files"]
        return {
            "fingerprint": _digest(_encode(self.manifest)),
            "build": self.manifest["build"],
            "cache": self.cache,
            "stored": self.stored,
            "errors": self.errors,
            "lib_files": sum(p.lower().endswith(".lib") for p in files),
            "idx_files": sum(p.lower().endswith(".idx") for p in files),
            "device_libraries": len(devices),
            "non_device_libraries": len(libs) - len(devices),
            "without_idx": sorted(
                p for p, lib in libs.items() if lib.get("index") == "missing"
            ),
            "pinouts": sum(lib["pinouts"] for lib in devices),
            "instruments": sum(lib["instruments"] for lib in devices),
            "candidates": sum(len(lib["devices"]) for lib in devices),
            "distinct_models": len(self._by_name),
            "ambiguous_models": sum(len(rows) > 1 for rows in self._by_name.values()),
        }

    @cached_property
    def _by_name(self):
        index = {}
        for path, lib in sorted(self.libraries.items()):
            for device in lib["devices"]:
                index.setdefault(device[1].strip().casefold(), []).append(
                    (path, device)
                )
        return index

    def search(self, model, *, library=None, package=None, aliases=()):
        """Exact case-insensitive names, including all explicit alias collisions."""
        key = model.strip().casefold()
        if not key:
            raise ValueError("Empty device name")
        keys = {key} | {
            target.strip().casefold()
            for alias, target in aliases
            if alias.strip().casefold() == key
        }
        matches = []
        files = self.manifest["files"]
        for actual in sorted(keys):
            for path, (row, name, default, choices) in self._by_name.get(actual, ()):
                if library and library.casefold() not in (
                    path.casefold(),
                    Path(path).name.casefold(),
                ):
                    continue
                lib = self.libraries[path]
                if package and package.casefold() not in {
                    p.casefold() for p in choices
                }:
                    continue
                identity = {
                    "format": FORMAT,
                    "build": self.manifest["build"],
                    "library": path,
                    "sha256": files[path],
                    "idx_sha256": files.get(lib["idx"]),
                    "row": row,
                    "model": name,
                    "default_package": default,
                    "packages": list(choices),
                    "unit": None,
                }
                matches.append(
                    dict(
                        **identity,
                        candidate_id=_digest(_encode(identity)),
                        matched_by="model" if actual == key else "alias",
                        index=lib["index"],
                        capabilities=["search"],
                    )
                )
        state = (
            "ambiguous" if len(matches) > 1 else "single" if matches else "not_found"
        )
        return {
            "query": model,
            "state": state,
            "partial": bool(self.errors),
            "matches": matches,
        }


def open_catalog(settings: Settings, roots, *, build: str, refresh=False) -> Catalog:
    """Check exact file contents even on hits. Only explicit refresh can publish."""
    if refresh and settings.read_only:
        raise ConfigurationError("Cannot refresh the device index in read-only mode")
    roots = sorted({settings.resolve(p) for p in roots}, key=str)
    if not roots or not build.strip():
        raise ConfigurationError("Select a library directory and Proteus build")
    path = _cache_path(settings)
    with writer(independent=True) if refresh else nullcontext():
        manifest, errors = _inventory(settings, roots, build)
        state, libraries = (
            _load(path, manifest) if not errors else ("unavailable", None)
        )
        if libraries is not None:
            return Catalog(manifest, libraries, [], state, False)
        libraries = _parse(manifest["files"], errors)
        if not libraries and not errors:
            errors.append(["", "no LIB files"])
        if not errors and _inventory(settings, roots, build) != (manifest, []):
            raise LibraryError("Library inventory changed during scan")
        stored = refresh and not errors
        if stored:
            _store(settings, path, manifest, libraries)
        return Catalog(manifest, libraries, errors, state, stored)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        action="append",
        required=True,
        help="allowed library folder, repeatable",
    )
    parser.add_argument(
        "--refresh", action="store_true", help="publish a valid index if needed"
    )
    parser.add_argument("--model", action="append", default=[])
    parser.add_argument("--library", help="exact filename or full path")
    parser.add_argument("--package")
    parser.add_argument(
        "--inventory", action="store_true", help="include local paths and SHA-256"
    )
    args = parser.parse_args()
    try:
        settings = Settings.from_env()
        install = discover_proteus(settings.executable)
        if not install or not install.file_version:
            parser.error("Unable to identify local Proteus build")
        catalog = open_catalog(
            settings, args.root, build=install.file_version, refresh=args.refresh
        )
        report = catalog.summary()
        if args.inventory:
            report["inventory"] = catalog.manifest
        report["results"] = [
            catalog.search(model, library=args.library, package=args.package)
            for model in args.model
        ]
        print(json.dumps(report, indent=2))
        return 1 if catalog.errors else 0
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
