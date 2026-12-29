"""User-facing host/port settings with conservative validation."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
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
    theme: str = "light"

    @property
    def active_host(self) -> str:
        return self.host if self.use_custom_target else "localhost"

    @property
    def active_port(self) -> int:
        return self.port if self.use_custom_target else 30141


def valid_host(value: str) -> bool:
    if not isinstance(value, str):
        return False
    candidate = value.strip()
    if not candidate or "%" in candidate or "://" in candidate or candidate.startswith("["):
        return False
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        return HOSTNAME_RE.fullmatch(candidate) is not None


def valid_port(value: str | int) -> bool:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return False
    if isinstance(value, str) and not re.fullmatch(r"[0-9]+", value.strip()):
        return False
    try:
        port = int(value)
    except (TypeError, ValueError):
        return False
    return 1 <= port <= 65535


class SettingsStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.last_error: str | None = None
        self._loaded: dict[str, object] = {}

    def _read(self) -> dict[str, Any]:
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            return {}
        raw: Any = json.loads(data.decode("utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError("settings.json 的内容应为 JSON 对象")
        return raw

    def load(self) -> LauncherSettings:
        self.last_error = None
        try:
            raw = self._read()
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
            theme = raw.get("theme")
            settings = LauncherSettings(
                host=host,
                port=port,
                use_custom_target=custom,
                auto_update=auto_update,
                theme=theme if theme in ("light", "dark") else "light",
            )
            self._loaded = asdict(settings)
            return settings
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            self.last_error = f"读取 settings.json 失败，已暂停保存。请修复文件或访问权限后重启。{exc}"
            return LauncherSettings()

    def save(self, settings: LauncherSettings) -> None:
        if self.last_error:
            raise ValueError(self.last_error)
        if not valid_host(settings.host) or not valid_port(settings.port):
            raise ValueError("请填写有效的主机名或 IP 地址和 1 至 65535 的端口")
        if settings.theme not in ("light", "dark"):
            raise ValueError("不支持的界面主题")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Re-read before replacement. Preserve unrelated keys, including
        # changes by another window since our last successful read/write.
        payload = self._read()
        current = asdict(settings)
        for key, value in current.items():
            if key not in payload or self._loaded.get(key) != value:
                payload[key] = value
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(payload, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, self.path)
            self._loaded = current
        except BaseException:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
