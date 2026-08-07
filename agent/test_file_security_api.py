from __future__ import annotations

import json
import asyncio
import io
import tempfile
import unittest
from pathlib import Path
from queue import Queue
from unittest.mock import patch

from fastapi import HTTPException

import backend
from mcap.writer import Writer


service = backend._module


class MemoryUpload:
    def __init__(self, filename: str, content: bytes) -> None:
        self.filename = filename
        self.content = content
        self.offset = 0
        self.closed = False

    async def read(self, size: int = -1) -> bytes:
        if self.offset >= len(self.content):
            return b""
        end = len(self.content) if size < 0 else self.offset + size
        chunk = self.content[self.offset:end]
        self.offset += len(chunk)
        return chunk

    async def close(self) -> None:
        self.closed = True


class FileSecurityApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.jobs = Path(self.temp.name) / "jobs"
        self.jobs.mkdir()
        self.old_jobs = service.JOBS_DIR
        self.old_queue = service.job_queue
        service.JOBS_DIR = self.jobs
        service.job_queue = Queue()

    def tearDown(self) -> None:
        service.JOBS_DIR = self.old_jobs
        service.job_queue = self.old_queue
        self.temp.cleanup()

    def rejected_job(self) -> str:
        job_id = "a" * 32
        root = self.jobs / job_id
        input_dir = root / "input"
        input_dir.mkdir(parents=True)
        source = input_dir / "rejected.mcap"
        source.write_bytes(b"not mcap")
        payload = {
            "id": job_id,
            "status": "failed",
            "progress": 100,
            "created_at": "2026-08-07T00:00:00+00:00",
            "updated_at": "2026-08-07T00:00:00+00:00",
            "files": [{
                "name": source.name,
                "size": source.stat().st_size,
                "security": {"status": "FAIL", "code": "INVALID_MAGIC", "message": "文件内容不是有效的 MCAP 格式"},
            }],
            "file_count": 1,
            "input_paths": [str(source)],
            "output_dir": str(root / "output"),
            "results": [],
            "lerobot_results": [],
            "lerobot_errors": [],
            "succeeded_count": 0,
            "failed_count": 1,
            "security_status": "FAIL",
        }
        (root / "job.json").write_text(json.dumps(payload), encoding="utf-8")
        return job_id

    @staticmethod
    def valid_mcap_bytes() -> bytes:
        stream = io.BytesIO()
        writer = Writer(stream)
        writer.start(profile="test", library="api-tests")
        writer.finish()
        return stream.getvalue()

    def test_valid_upload_exposes_passed_security_evidence(self) -> None:
        upload = MemoryUpload("valid.mcap", self.valid_mcap_bytes())
        with patch.object(service, "ensure_worker", return_value=None):
            result = asyncio.run(service.create_job([upload], False, 12))

        self.assertEqual(result["security_status"], "PASS")
        self.assertEqual(result["files"][0]["security"]["status"], "PASS")
        self.assertEqual(result["files"][0]["security"]["code"], "SAFE")
        self.assertEqual(len(result["files"][0]["security"]["sha256"]), 64)
        self.assertEqual(service.job_queue.qsize(), 1)

    def test_disguised_upload_is_rejected_before_queueing(self) -> None:
        upload = MemoryUpload("fake.mcap", b"not an mcap")
        with patch.object(service, "ensure_worker", return_value=None):
            with self.assertRaises(HTTPException) as caught:
                asyncio.run(service.create_job([upload], False, 12))

        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(caught.exception.detail["code"], "INVALID_MAGIC")
        self.assertEqual(service.job_queue.qsize(), 0)
        self.assertEqual(list(self.jobs.iterdir()), [])

    def test_oversized_upload_stops_and_closes_the_stream(self) -> None:
        upload = MemoryUpload("large.mcap", b"12345")
        with (
            patch.object(service, "ensure_worker", return_value=None),
            patch.object(service, "MAX_UPLOAD_BYTES", 4),
        ):
            with self.assertRaises(HTTPException) as caught:
                asyncio.run(service.create_job([upload], False, 12))

        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(caught.exception.detail["code"], "FILE_TOO_LARGE")
        self.assertTrue(upload.closed)
        self.assertEqual(list(self.jobs.iterdir()), [])

    def test_rejected_job_cannot_enter_any_downstream_operation(self) -> None:
        job_id = self.rejected_job()
        with (
            patch.object(service, "ensure_worker", return_value=None),
            patch.object(service, "run_mcap_analyses", return_value={}) as analyze,
        ):
            errors = []
            for operation in (
                lambda: service.retry_job(job_id),
                lambda: service.analyze_job(job_id),
                lambda: service.create_lerobot_dataset(job_id, 12),
            ):
                with self.assertRaises(HTTPException) as caught:
                    operation()
                errors.append(caught.exception)

        self.assertEqual([error.status_code for error in errors], [409, 409, 409])
        self.assertTrue(all(error.detail["code"] == "UNSAFE_INPUT" for error in errors))
        analyze.assert_not_called()
        self.assertEqual(service.job_queue.qsize(), 0)


if __name__ == "__main__":
    unittest.main()
