"""Environment-driven configuration and workspace path policy."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


class ConfigurationError(ValueError):
    """Invalid or unsafe configuration."""


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name, "").strip().strip('"')
    return Path(value).expanduser().resolve() if value else None


def _truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _split_roots(value: str) -> list[Path]:
    return [Path(part.strip().strip('"')).expanduser().resolve() for part in value.split(os.pathsep) if part.strip()]


@dataclass(frozen=True)
class Settings:
    workspace: Path
    allowed_roots: tuple[Path, ...]
    artifact_dir: Path
    executable: Path | None = None
    snapshot_ttl_s: float = 120.0
    operation_timeout_s: float = 20.0
    read_only: bool = False
    persistent_snapshots: bool = False
    device_library: Path | None = None

    @classmethod
    def from_env(cls) -> "Settings":
        workspace = _env_path("PROTEUS_MCP_WORKSPACE") or _env_path("PROTEUS89_MCP_WORKSPACE") or Path.cwd().resolve()
        raw_roots = os.environ.get("PROTEUS_MCP_ALLOWED_ROOTS", "").strip()
        roots = _split_roots(raw_roots) if raw_roots else [workspace]
        if workspace not in roots:
            roots.insert(0, workspace)
        artifact = _env_path("PROTEUS_MCP_ARTIFACTS") or workspace / ".proteus-mcp"
        exe = _env_path("PROTEUS_MCP_EXE")
        try:
            ttl = float(os.environ.get("PROTEUS_MCP_SNAPSHOT_TTL", "120"))
            timeout = float(os.environ.get("PROTEUS_MCP_TIMEOUT", "20"))
        except ValueError as exc:
            raise ConfigurationError("PROTEUS_MCP_SNAPSHOT_TTL and PROTEUS_MCP_TIMEOUT must be numbers") from exc
        if not 5 <= ttl <= 3600:
            raise ConfigurationError("PROTEUS_MCP_SNAPSHOT_TTL must be between 5 and 3600 seconds")
        if not 1 <= timeout <= 300:
            raise ConfigurationError("PROTEUS_MCP_TIMEOUT must be between 1 and 300 seconds")
        return cls(
            workspace=workspace,
            allowed_roots=tuple(dict.fromkeys(roots)),
            artifact_dir=artifact,
            executable=exe,
            snapshot_ttl_s=ttl,
            operation_timeout_s=timeout,
            read_only=_truthy("PROTEUS_MCP_READ_ONLY"),
            persistent_snapshots=_truthy("PROTEUS_MCP_PERSISTENT_SNAPSHOTS"),
            device_library=_env_path("PROTEUS_MCP_DEVICE_LIBRARY"),
        )

    def is_allowed(self, path: Path) -> bool:
        resolved = path.expanduser().resolve()
        for root in self.allowed_roots:
            try:
                resolved.relative_to(root)
            except ValueError:
                continue
            return True
        return False

    def resolve(self, value: str | os.PathLike[str], *, must_exist: bool = False) -> Path:
        """Resolve a user path relative to the workspace and enforce allowed roots."""
        raw = Path(os.path.expandvars(str(value))).expanduser()
        candidate = raw if raw.is_absolute() else self.workspace / raw
        resolved = candidate.resolve()
        if not self.is_allowed(resolved):
            roots = "; ".join(str(root) for root in self.allowed_roots)
            raise ConfigurationError(f"Path is outside the allowed roots ({roots}): {resolved}")
        if must_exist and not resolved.exists():
            raise ConfigurationError(f"Path does not exist: {resolved}")
        return resolved

    def ensure_artifact_dir(self, category: str) -> Path:
        category_path = (self.artifact_dir / category).resolve()
        if not self.is_allowed(category_path):
            raise ConfigurationError(f"Artifact directory escapes allowed roots: {category_path}")
        category_path.mkdir(parents=True, exist_ok=True)
        return category_path

