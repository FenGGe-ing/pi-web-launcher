"""Small, bounded display messages for the workbench and launcher log."""

from __future__ import annotations

import re


_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?)")
_CONTROL = re.compile(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]+")
_SECRET = re.compile(
    r"""(?ix)
    (?:authorization|cookies?|token|secret|password|passwd|api[_-]?key|
       access[_-]?key|private[_-]?key|auth|session(?:[_-]?id)?|credentials?|签名|密钥|密码|令牌)
    ["']?\s*[:=：] |
    --(?:token|secret|password|passwd|api[_-]?key|auth|cookie)\s+\S+ |
    \b(?:bearer|basic)\s+\S+ | \b(?:sk-|gh[pousr]_|github_pat_|npm_)[a-z0-9_-]{8,} |
    -----\w+\s.*PRIVATE\sKEY----- | ^[a-z0-9+/]{60,}={0,2}$ |
    \beyJ[a-z0-9_-]+\.[a-z0-9_-]+\.[a-z0-9_-]+
    """
)
_USER_INFO = re.compile(r"(?i)(://)[^\s/@]+@")
_URL_ARGS = re.compile(r"(?i)((?:https?|wss?)://[^\s?#]*)[?#]\S+")
_HOME = re.compile(r"(?i)(?:[a-z]:[\\/]+users|/home|/users)[\\/]+[^\\/\r\n]+")
_EMAIL = re.compile(r"[\w.+-]{1,128}@[\w.-]+\.[\w-]+")


def display_text(value: object, limit: int = 1024) -> str:
    """Omit sensitive lines entirely, including quoted or multi-word values."""
    text = _CONTROL.sub(" ", _ANSI.sub("", str(value)[:8192])).strip()
    if _SECRET.search(text):
        return "已隐藏含敏感信息的内容"
    text = _USER_INFO.sub(r"\1***@", text)
    text = _URL_ARGS.sub(r"\1?…", text)
    text = _HOME.sub("~", text)
    if "@" in text:
        text = _EMAIL.sub("***@***", text)
    return text if len(text) <= limit else text[:limit - 1] + "…"
