"""Shared, dependency-free data models for the PiWeb launcher."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class RuntimeInfo:
    """Resolved executables used by the launcher.

    Every field has a default so the runtime discovery code can build this
    incrementally and callers can represent a partially available runtime.
    """

    node_exe: Path | None = None
    npm_cmd: Path | None = None
    npx_cmd: Path | None = None
    npm_prefix: Path | None = None
    node_version: str | None = None
    git_exe: Path | None = None
    bash_exe: Path | None = None
    git_version: str | None = None
    node_managed: bool = False
    git_managed: bool = False
    path_changed: bool = False
    warnings: tuple[str, ...] = ()

    @property
    def npm_global_prefix(self) -> Path | None:
        """Compatibility alias emphasizing that this is the global prefix."""

        return self.npm_prefix


@dataclass(frozen=True, slots=True)
class PackageSpec:
    """Integrity requirements for one globally installed npm package."""

    name: str
    bin_names: tuple[str, ...]
    required_paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PackageState:
    """Observed local state derived from files, never from the state cache."""

    name: str
    complete: bool
    version: str | None = None
    package_dir: Path | None = None
    manifest_path: Path | None = None
    entry_path: Path | None = None
    reason: str | None = None

    @property
    def installed(self) -> bool:
        return self.complete and self.version is not None


@dataclass(frozen=True, slots=True)
class RegistryResult:
    """Result of a registry ``/latest`` query."""

    package_name: str
    version: str | None = None
    etag: str | None = None
    not_modified: bool = False
    error: str | None = None

    @property
    def available(self) -> bool:
        return self.version is not None and self.error is None


class UpdateAction(StrEnum):
    """Action selected after comparing local and registry state."""

    KEEP = "keep"
    INSTALL = "install"
    UPDATE = "update"
    AHEAD = "ahead"
    OFFLINE = "offline"
    BLOCKED = "blocked"


@dataclass(frozen=True, slots=True)
class UpdateDecision:
    """One package's update decision and whether its current copy can launch."""

    package_name: str
    action: UpdateAction
    local: PackageState
    latest_version: str | None = None
    message: str = ""
    can_launch: bool = False

    @property
    def needs_install(self) -> bool:
        return self.action in (UpdateAction.INSTALL, UpdateAction.UPDATE)


@dataclass(frozen=True, slots=True)
class InstallResult:
    """Outcome of an exact-version npm install followed by file validation."""

    decision: UpdateDecision
    state: PackageState
    success: bool
    returncode: int | None = None
    output: str = ""
    error: str | None = None
    fallback_available: bool = False


@dataclass(frozen=True, slots=True)
class RegistryCacheEntry:
    """Persisted conditional-request metadata for an npm package."""

    version: str
    etag: str | None = None
    checked_at: str | None = None


@dataclass(slots=True)
class LauncherState:
    """Small persisted cache; it is advisory and never proves installation."""

    schema_version: int = 1
    runtime: dict[str, Any] = field(default_factory=dict)
    npm_prefix: str | None = None
    packages: dict[str, str] = field(default_factory=dict)
    registry: dict[str, RegistryCacheEntry] = field(default_factory=dict)
    verified_at: str | None = None


class StatusLevel(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class StatusEvent:
    """UI-neutral progress message emitted by background work."""

    message: str
    level: StatusLevel = StatusLevel.INFO
    detail: str | None = None


PIWEB_PACKAGE = PackageSpec(
    name="@agegr/pi-web",
    bin_names=("pi-web",),
    required_paths=(".next",),
)
PI_AGENT_PACKAGE = PackageSpec(
    name="@earendil-works/pi-coding-agent",
    bin_names=("pi", "pi-coding-agent"),
)
DEFAULT_PACKAGE_SPECS = (PIWEB_PACKAGE, PI_AGENT_PACKAGE)
