"""Advisory launcher state with bounded, atomic JSON persistence."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any, Mapping

from .models import LauncherState, RegistryCacheEntry, RegistryResult
from .semver import SemVer


STATE_SCHEMA_VERSION = 1
MAX_STATE_BYTES = 1_048_576


def valid_registry_cache_entry(entry: object) -> bool:
    """Return whether an advisory registry entry is safe to reuse."""

    if not isinstance(entry, RegistryCacheEntry):
        return False
    try:
        SemVer.parse(entry.version)
    except (TypeError, ValueError):
        return False
    return True


def default_state_path(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    local_app_data = env.get("LOCALAPPDATA")
    if local_app_data:
        base = Path(local_app_data)
    else:
        # A defensive fallback for tests/non-Windows execution. The production
        # Windows launcher always has LOCALAPPDATA.
        base = Path.home() / "AppData" / "Local"
    return base / "PiWebLauncher" / "state.json"


class StateStore:
    """Loads and atomically replaces a small state cache.

    Invalid, incompatible, or oversized files are treated as an empty cache.
    The caller must still inspect executables and package manifests before use.
    """

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        max_bytes: int = MAX_STATE_BYTES,
    ) -> None:
        self.path = Path(path) if path is not None else default_state_path()
        self.max_bytes = max_bytes
        self.last_error: str | None = None

    def load(self) -> LauncherState:
        self.last_error = None
        try:
            with self.path.open("rb") as stream:
                raw = stream.read(self.max_bytes + 1)
        except FileNotFoundError:
            return LauncherState(schema_version=STATE_SCHEMA_VERSION)
        except OSError as exc:
            self.last_error = f"cannot read state: {exc}"
            return LauncherState(schema_version=STATE_SCHEMA_VERSION)

        if len(raw) > self.max_bytes:
            self.last_error = "state file exceeds size limit"
            return LauncherState(schema_version=STATE_SCHEMA_VERSION)
        try:
            value = json.loads(raw.decode("utf-8-sig"))
            return _decode_state(value)
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
            self.last_error = f"invalid state: {exc}"
            return LauncherState(schema_version=STATE_SCHEMA_VERSION)

    def save(self, state: LauncherState) -> None:
        payload = _encode_state(state)
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ).encode("utf-8")
        if len(encoded) > self.max_bytes:
            raise ValueError("state payload exceeds size limit")

        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.",
            suffix=".tmp",
            dir=self.path.parent,
        )
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_path, self.path)
        except BaseException:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def update_registry(
        self,
        state: LauncherState,
        results: Mapping[str, RegistryResult],
        *,
        checked_at: str | None = None,
    ) -> LauncherState:
        """Merge successful registry results and persist the state."""

        for package_name, result in results.items():
            if result.version is None or result.error is not None:
                continue
            previous = state.registry.get(package_name)
            state.registry[package_name] = RegistryCacheEntry(
                version=result.version,
                etag=result.etag if result.etag is not None else (
                    previous.etag if previous is not None else None
                ),
                checked_at=checked_at,
            )
        self.save(state)
        return state


def _decode_state(value: Any) -> LauncherState:
    if not isinstance(value, dict):
        raise ValueError("top-level state must be an object")
    schema_version = value.get("schema_version")
    if schema_version != STATE_SCHEMA_VERSION:
        raise ValueError(f"unsupported schema version: {schema_version!r}")

    runtime_value = value.get("runtime", {})
    if not isinstance(runtime_value, dict):
        raise ValueError("runtime must be an object")
    runtime = {
        key: item
        for key, item in runtime_value.items()
        if isinstance(key, str) and _is_json_scalar(item)
    }

    npm_prefix = value.get("npm_prefix")
    if npm_prefix is not None and not isinstance(npm_prefix, str):
        raise ValueError("npm_prefix must be a string or null")

    packages_value = value.get("packages", {})
    if not isinstance(packages_value, dict):
        raise ValueError("packages must be an object")
    packages = {
        key: item
        for key, item in packages_value.items()
        if isinstance(key, str) and isinstance(item, str)
    }

    registry_value = value.get("registry", {})
    if not isinstance(registry_value, dict):
        raise ValueError("registry must be an object")
    registry: dict[str, RegistryCacheEntry] = {}
    for package_name, raw_entry in registry_value.items():
        if not isinstance(package_name, str) or not isinstance(raw_entry, dict):
            continue
        version = raw_entry.get("version")
        etag = raw_entry.get("etag")
        checked_at = raw_entry.get("checked_at")
        if not isinstance(version, str):
            continue
        try:
            SemVer.parse(version)
        except (TypeError, ValueError):
            continue
        if etag is not None and not isinstance(etag, str):
            etag = None
        if isinstance(etag, str) and len(etag) > 512:
            etag = None
        if checked_at is not None and not isinstance(checked_at, str):
            checked_at = None
        registry[package_name] = RegistryCacheEntry(
            version=version,
            etag=etag,
            checked_at=checked_at,
        )

    verified_at = value.get("verified_at")
    if verified_at is not None and not isinstance(verified_at, str):
        verified_at = None
    return LauncherState(
        schema_version=STATE_SCHEMA_VERSION,
        runtime=runtime,
        npm_prefix=npm_prefix,
        packages=packages,
        registry=registry,
        verified_at=verified_at,
    )


def _encode_state(state: LauncherState) -> dict[str, Any]:
    if state.schema_version != STATE_SCHEMA_VERSION:
        raise ValueError(
            f"cannot save schema {state.schema_version}; "
            f"expected {STATE_SCHEMA_VERSION}"
        )
    return {
        "schema_version": STATE_SCHEMA_VERSION,
        "runtime": _json_safe_mapping(state.runtime),
        "npm_prefix": state.npm_prefix,
        "packages": dict(state.packages),
        "registry": {
            name: asdict(entry)
            for name, entry in state.registry.items()
        },
        "verified_at": state.verified_at,
    }


def _json_safe_mapping(value: Mapping[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            continue
        if isinstance(item, Path):
            result[key] = str(item)
        elif _is_json_scalar(item):
            result[key] = item
    return result


def _is_json_scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))
