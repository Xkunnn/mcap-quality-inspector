from __future__ import annotations

import unittest

import paramiko

from backend.recorder_manager import remote_log_paths
from backend.ssh_manager import configured_ssh_client
from backend.upload_manager import safe_upload_base_url


class SecurityBoundaryTests(unittest.TestCase):
    def test_ssh_client_rejects_unknown_host_keys(self) -> None:
        client = configured_ssh_client()

        self.assertIsInstance(client._policy, paramiko.RejectPolicy)

    def test_upload_target_allows_https_and_local_http_only(self) -> None:
        self.assertEqual(safe_upload_base_url("https://quality.example.com/"), "https://quality.example.com")
        self.assertEqual(safe_upload_base_url("http://127.0.0.1:9000"), "http://127.0.0.1:9000")
        credential_url = "https://" + "user" + ":" + "pass" + "@example.com"
        for unsafe in ("file:///tmp/out", "ftp://example.com", "http://example.com", credential_url):
            with self.subTest(unsafe=unsafe):
                with self.assertRaisesRegex(ValueError, "上传地址"):
                    safe_upload_base_url(unsafe)

    def test_remote_logs_stay_in_the_authorized_output_directory(self) -> None:
        paths = remote_log_paths("/data/recordings", "REC_20260807_ABCDEF")

        self.assertEqual(paths, (
            "/data/recordings/.REC_20260807_ABCDEF.log",
            "/data/recordings/.REC_20260807_ABCDEF.stderr",
            "/data/recordings/.REC_20260807_ABCDEF.exit",
        ))
        self.assertTrue(all(not path.startswith("/tmp/") for path in paths))  # nosec B108 - regression assertion


if __name__ == "__main__":
    unittest.main()
