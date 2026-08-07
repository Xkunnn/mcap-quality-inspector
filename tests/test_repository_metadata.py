from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]


class RepositoryMetadataTests(unittest.TestCase):
    def test_release_version_is_consistent(self) -> None:
        version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        package = json.loads((ROOT / "web/package.json").read_text(encoding="utf-8"))

        self.assertEqual(version, "1.0.0")
        self.assertEqual(package["version"], version)

    def test_runtime_data_and_credentials_are_actually_ignored(self) -> None:
        candidates = [
            "agent/.env",
            "agent/device.key",
            "agent/web_data/jobs/report.json",
            "recordings/private.mcap",
        ]
        result = subprocess.run(
            ["git", "check-ignore", "--no-index", "--stdin"],
            cwd=ROOT,
            input="\n".join(candidates) + "\n",
            text=True,
            capture_output=True,
            check=True,
        )

        self.assertEqual(result.stdout.splitlines(), candidates)

    def test_workflows_are_read_only_and_time_bounded(self) -> None:
        workflows = sorted((ROOT / ".github/workflows").glob("*.yml"))
        self.assertGreaterEqual(len(workflows), 2)
        for path in workflows:
            with self.subTest(path=path.name):
                workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
                self.assertEqual(workflow["permissions"], {"contents": "read"})
                self.assertTrue(workflow["jobs"])
                for job in workflow["jobs"].values():
                    self.assertIsInstance(job.get("timeout-minutes"), int)
                    self.assertLessEqual(job["timeout-minutes"], 30)

    def test_mit_license_identifies_release_holder(self) -> None:
        license_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("MIT License", license_text)
        self.assertIn("Copyright (c) 2026 MCAP Quality Inspector contributors", license_text)

    def test_trufflehog_action_does_not_repeat_its_builtin_fail_flag(self) -> None:
        workflow = yaml.safe_load(
            (ROOT / ".github/workflows/security.yml").read_text(encoding="utf-8")
        )
        steps = workflow["jobs"]["secrets"]["steps"]
        trufflehog_step = next(
            step for step in steps if str(step.get("uses", "")).startswith("trufflesecurity/trufflehog@")
        )

        self.assertNotIn("--fail", trufflehog_step.get("with", {}).get("extra_args", "").split())


if __name__ == "__main__":
    unittest.main()
