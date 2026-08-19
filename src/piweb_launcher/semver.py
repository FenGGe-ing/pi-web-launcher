"""Strict SemVer 2.0 parsing and precedence comparison."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import total_ordering


_SEMVER_RE = re.compile(
    r"""
    ^
    (?P<major>0|[1-9]\d*)\.
    (?P<minor>0|[1-9]\d*)\.
    (?P<patch>0|[1-9]\d*)
    (?:-
        (?P<prerelease>
            (?:0|[1-9]\d*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*)
            (?:\.(?:0|[1-9]\d*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*))*
        )
    )?
    (?:\+
        (?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)
    )?
    $
    """,
    re.VERBOSE | re.ASCII,
)


@total_ordering
@dataclass(frozen=True, slots=True)
class SemVer:
    """A SemVer value.

    Build metadata is retained for display but deliberately ignored for
    equality, hashing, and precedence as required by SemVer 2.0.
    """

    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] = ()
    build: tuple[str, ...] = ()

    @classmethod
    def parse(cls, value: str, *, allow_v: bool = False) -> "SemVer":
        if not isinstance(value, str):
            raise TypeError("version must be a string")
        text = value.strip() if allow_v else value
        if allow_v and text.startswith(("v", "V")):
            text = text[1:]
        match = _SEMVER_RE.fullmatch(text)
        if match is None:
            raise ValueError(f"invalid SemVer 2.0 version: {value!r}")
        prerelease = tuple((match.group("prerelease") or "").split("."))
        if prerelease == ("",):
            prerelease = ()
        build = tuple((match.group("build") or "").split("."))
        if build == ("",):
            build = ()
        return cls(
            major=int(match.group("major")),
            minor=int(match.group("minor")),
            patch=int(match.group("patch")),
            prerelease=prerelease,
            build=build,
        )

    @classmethod
    def coerce(cls, value: str) -> "SemVer":
        """Parse command output, accepting Node's conventional leading ``v``."""

        return cls.parse(value, allow_v=True)

    def __str__(self) -> str:
        value = f"{self.major}.{self.minor}.{self.patch}"
        if self.prerelease:
            value += "-" + ".".join(self.prerelease)
        if self.build:
            value += "+" + ".".join(self.build)
        return value

    def _precedence_key(self) -> tuple[int, int, int]:
        return self.major, self.minor, self.patch

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return (
            self._precedence_key() == other._precedence_key()
            and _compare_prerelease(self.prerelease, other.prerelease) == 0
        )

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        if self._precedence_key() != other._precedence_key():
            return self._precedence_key() < other._precedence_key()
        return _compare_prerelease(self.prerelease, other.prerelease) < 0

    def __hash__(self) -> int:
        return hash((self.major, self.minor, self.patch, self.prerelease))


def _compare_prerelease(left: tuple[str, ...], right: tuple[str, ...]) -> int:
    if not left and not right:
        return 0
    if not left:
        return 1
    if not right:
        return -1

    for left_id, right_id in zip(left, right, strict=False):
        if left_id == right_id:
            continue
        left_numeric = left_id.isdigit()
        right_numeric = right_id.isdigit()
        if left_numeric and right_numeric:
            # Leading zeroes are rejected by the parser, so length then ASCII
            # comparison avoids converting attacker-controlled huge integers.
            if len(left_id) != len(right_id):
                return -1 if len(left_id) < len(right_id) else 1
            return -1 if left_id < right_id else 1
        if left_numeric != right_numeric:
            return -1 if left_numeric else 1
        return -1 if left_id < right_id else 1
    if len(left) == len(right):
        return 0
    return -1 if len(left) < len(right) else 1


def compare(left: str | SemVer, right: str | SemVer) -> int:
    """Return ``-1``, ``0``, or ``1`` using SemVer precedence."""

    left_version = SemVer.parse(left) if isinstance(left, str) else left
    right_version = SemVer.parse(right) if isinstance(right, str) else right
    if left_version < right_version:
        return -1
    if left_version > right_version:
        return 1
    return 0
