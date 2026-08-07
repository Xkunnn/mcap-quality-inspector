from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from mcap.writer import Writer

from backend.file_security import (
    SecurityValidationError,
    validate_filename,
    validate_mcap,
)


class FileSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "jobs" / "input"
        self.root.mkdir(parents=True)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def write_valid_mcap(self, name: str = "valid.mcap") -> Path:
        path = self.root / name
        with path.open("wb") as stream:
            writer = Writer(stream)
            writer.start(profile="test", library="mcap-quality-inspector-tests")
            writer.finish()
        return path

    def test_valid_mcap_returns_integrity_evidence(self) -> None:
        path = self.write_valid_mcap("采集 文件.mcap")

        result = validate_mcap(path, self.root, 1024 * 1024)

        self.assertEqual(result.status, "PASS")
        self.assertEqual(result.code, "SAFE")
        self.assertEqual(result.filename, "采集 文件.mcap")
        self.assertEqual(result.size, path.stat().st_size)
        self.assertEqual(result.sha256, hashlib.sha256(path.read_bytes()).hexdigest())

    def test_empty_file_is_rejected(self) -> None:
        path = self.root / "empty.mcap"
        path.touch()

        result = validate_mcap(path, self.root, 1024)

        self.assertEqual((result.status, result.code), ("FAIL", "EMPTY_FILE"))

    def test_file_over_limit_is_rejected_before_parsing(self) -> None:
        path = self.root / "large.mcap"
        path.write_bytes(b"x" * 5)

        result = validate_mcap(path, self.root, 4)

        self.assertEqual((result.status, result.code), ("FAIL", "FILE_TOO_LARGE"))
        self.assertEqual(result.max_size, 4)

    def test_non_mcap_content_with_mcap_suffix_is_rejected(self) -> None:
        path = self.root / "fake.mcap"
        path.write_bytes(b"not an mcap")

        result = validate_mcap(path, self.root, 1024)

        self.assertEqual((result.status, result.code), ("FAIL", "INVALID_MAGIC"))

    def test_truncated_mcap_is_rejected(self) -> None:
        path = self.write_valid_mcap()
        path.write_bytes(path.read_bytes()[:-4])

        result = validate_mcap(path, self.root, 1024 * 1024)

        self.assertEqual((result.status, result.code), ("FAIL", "TRUNCATED_MCAP"))

    def test_structurally_invalid_mcap_is_reported_without_parser_exception(self) -> None:
        path = self.root / "corrupt.mcap"
        path.write_bytes(b"\x89MCAP0\r\ncorrupt-record\x89MCAP0\r\n")

        result = validate_mcap(path, self.root, 1024)

        self.assertEqual((result.status, result.code), ("FAIL", "INVALID_MCAP"))

    def test_path_outside_managed_root_is_rejected(self) -> None:
        outside = Path(self.temp.name) / "outside.mcap"
        outside.write_bytes(b"data")

        with self.assertRaises(SecurityValidationError) as caught:
            validate_mcap(outside, self.root, 1024)

        self.assertEqual(caught.exception.code, "UNSAFE_PATH")
        self.assertNotIn(str(outside), caught.exception.message)

    def test_unsafe_and_overlong_filenames_are_rejected(self) -> None:
        for name in ("../evil.mcap", "folder/file.mcap", "bad\x00name.mcap", f"{'a' * 156}.mcap"):
            with self.subTest(name=name):
                with self.assertRaises(SecurityValidationError) as caught:
                    validate_filename(name)
                self.assertEqual(caught.exception.code, "UNSAFE_FILENAME")

    def test_non_mcap_extension_is_rejected(self) -> None:
        with self.assertRaises(SecurityValidationError) as caught:
            validate_filename("recording.bin")

        self.assertEqual(caught.exception.code, "UNSAFE_FILENAME")


if __name__ == "__main__":
    unittest.main()
