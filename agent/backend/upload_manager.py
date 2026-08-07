from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


def safe_upload_base_url(value: str) -> str:
    base = value.rstrip("/")
    parsed = urlsplit(base)
    local_hosts = {"127.0.0.1", "localhost", "::1"}
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.scheme not in {"http", "https"}
        or (parsed.scheme == "http" and parsed.hostname not in local_hosts)
    ):
        raise ValueError("上传地址必须使用 HTTPS；仅本机地址允许 HTTP")
    return base


class UploadManager:
    """Chunked resumable uploader. Tokens remain in the executing thread only."""

    def upload(self, base_url: str, token: str, task_id: str, files: list[Path], retries: int = 3) -> dict[str, Any]:
        base = safe_upload_base_url(base_url)
        uploaded: list[str] = []
        for path in files:
            if not path.is_file():
                continue
            offset = 0
            for attempt in range(retries):
                try:
                    with path.open("rb") as source:
                        source.seek(offset)
                        while chunk := source.read(8 * 1024 * 1024):
                            request = urllib.request.Request(
                                f"{base}/api/uploads/{task_id}/{path.name}",
                                data=chunk,
                                method="PUT",
                                headers={
                                    "Authorization": f"Bearer {token}",
                                    "Content-Type": "application/octet-stream",
                                    "Upload-Offset": str(offset),
                                },
                            )
                            # safe_upload_base_url restricts this request to HTTPS or loopback HTTP.
                            with urllib.request.urlopen(request, timeout=60) as response:  # nosec B310
                                payload = json.loads(response.read() or b"{}")
                                offset = int(payload.get("offset", offset + len(chunk)))
                    uploaded.append(path.name)
                    break
                except (OSError, urllib.error.URLError):
                    if attempt + 1 >= retries:
                        raise
                    time.sleep(2 ** attempt)
        return {"task_id": task_id, "files": uploaded, "status": "success"}
