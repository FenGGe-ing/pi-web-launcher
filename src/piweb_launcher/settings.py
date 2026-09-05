"""User-facing host/port settings with conservative validation."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any


HOSTNAME_RE = re.compile(
    r"(?=.{1,253}\Z)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z"
)


@dataclass(slots=True)
class LauncherSettings:
    host: str = "localhost"
    port: int = 30141
    use_custom_target: bool = False
    auto_update: bool = True

    @property
    def active_host(self) -> str:
        return self.host if self.use_custom_target else "localhost"

    @property
    def active_port(self) -> int:
        return self.port if self.use_custom_target else 30141


def valid_host(value: str) -> bool:
    candidate = value.strip()
    if not candidate or "://" in candidate or candidate.startswith("["):
        return False
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        return HOSTNAME_RE.fullmatch(candidate) is not None


def valid_port(value: str | int) -> bool:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return False
    try:
        port = int(value)
    except (TypeError, ValueError):
        return False
    return 1 <= port <= 65535


class SettingsStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> LauncherSettings:
        try:
            raw: Any = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("settings root must be an object")
            host_value = raw.get("host", "localhost")
            host = str(host_value).strip() if isinstance(host_value, str) else "localhost"
            if not valid_host(host):
                host = "localhost"
            port_value = raw.get("port", 30141)
            port = int(port_value) if valid_port(port_value) else 30141
            custom_value = raw.get("use_custom_target", False)
            custom = custom_value if isinstance(custom_value, bool) else False
            auto_update_value = raw.get("auto_update", True)
            auto_update = (
                auto_update_value
                if isinstance(auto_update_value, bool)
                else True
            )
            return LauncherSettings(
                host=host,
                port=port,
                use_custom_target=custom,
                auto_update=auto_update,
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return LauncherSettings()

    def save(self, settings: LauncherSettings) -> None:
        if not valid_host(settings.host) or not valid_port(settings.port):
            raise ValueError("invalid host or port")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "host": settings.host,
            "port": settings.port,
            "use_custom_target": settings.use_custom_target,
            "auto_update": settings.auto_update,
        }
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(payload, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, self.path)
        except BaseException:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
