from __future__ import annotations

import unittest

from piweb_launcher.semver import SemVer, compare


class SemVerTests(unittest.TestCase):
    def test_official_precedence_sequence(self) -> None:
        values = [
            "1.0.0-alpha",
            "1.0.0-alpha.1",
            "1.0.0-alpha.beta",
            "1.0.0-beta",
            "1.0.0-beta.2",
            "1.0.0-beta.11",
            "1.0.0-rc.1",
            "1.0.0",
        ]
        parsed = [SemVer.parse(value) for value in values]
        self.assertEqual(parsed, sorted(parsed))
        self.assertTrue(
            all(
                left < right
                for left, right in zip(parsed[:-1], parsed[1:], strict=True)
            )
        )

    def test_build_metadata_does_not_change_precedence(self) -> None:
        left = SemVer.parse("2.4.1+build.7")
        right = SemVer.parse("2.4.1+build.99")
        self.assertEqual(left, right)
        self.assertEqual(hash(left), hash(right))
        self.assertEqual(compare(left, right), 0)

    def test_strict_parser_rejects_invalid_versions(self) -> None:
        invalid = [
            "",
            "1",
            "1.2",
            "01.2.3",
            "1.02.3",
            "1.2.03",
            "1.2.3-01",
            "1.2.3-",
            "1.2.3+",
            "1.2.3-alpha..1",
            "v1.2.3",
            "1.2.3.4",
            "  ",
            " 1.2.3",
            "1.2.3 ",
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                SemVer.parse(value)

    def test_coerce_accepts_node_leading_v(self) -> None:
        self.assertEqual(str(SemVer.coerce("v22.19.0")), "22.19.0")

    def test_numeric_prerelease_identifiers_sort_before_text(self) -> None:
        self.assertLess(SemVer.parse("1.0.0-9"), SemVer.parse("1.0.0-alpha"))
        self.assertGreater(SemVer.parse("1.0.0-10"), SemVer.parse("1.0.0-2"))


if __name__ == "__main__":
    unittest.main()
