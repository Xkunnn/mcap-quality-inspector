from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from mcap.reader import make_reader


MCAP_MAGIC = b"\x89MCAP0\r\n"
MAX_FILENAME_LENGTH = 160


@dataclass(frozen=True)
class SecurityResult:
    status: str
    code: str
    message: str
    filename: str
    size: int
    max_size: int
    sha256: str


class SecurityValidationError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def validate_filename(name: str) -> str:
    if (
        not name
        or len(name) > MAX_FILENAME_LENGTH
        or "\x00" in name
        or Path(name).name != name
        or "/" in name
        or "\\" in name
        or not name.lower().endswith(".mcap")
    ):
        raise SecurityValidationError("UNSAFE_FILENAME", "文件名不安全或不是 .mcap 文件")
    return name


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _failed(code: str, message: str, path: Path, size: int, max_bytes: int, digest: str = "") -> SecurityResult:
    return SecurityResult("FAIL", code, message, path.name, size, max_bytes, digest)


def validate_mcap(path: Path, root: Path, max_bytes: int) -> SecurityResult:
    candidate = path.resolve()
    managed_root = root.resolve()
    try:
        candidate.relative_to(managed_root)
    except ValueError as exc:
        raise SecurityValidationError("UNSAFE_PATH", "文件不在受管任务目录内") from exc

    validate_filename(path.name)
    size = candidate.stat().st_size
    if size == 0:
        return _failed("EMPTY_FILE", "MCAP 文件为空", path, size, max_bytes)
    if size > max_bytes:
        return _failed("FILE_TOO_LARGE", "MCAP 文件超过允许的大小限制", path, size, max_bytes)

    digest = _sha256(candidate)
    with candidate.open("rb") as source:
        header = source.read(len(MCAP_MAGIC))
        if header != MCAP_MAGIC:
            return _failed("INVALID_MAGIC", "文件内容不是有效的 MCAP 格式", path, size, max_bytes, digest)
        if size < len(MCAP_MAGIC) * 2:
            return _failed("TRUNCATED_MCAP", "MCAP 文件不完整或已截断", path, size, max_bytes, digest)
        source.seek(-len(MCAP_MAGIC), 2)
        if source.read(len(MCAP_MAGIC)) != MCAP_MAGIC:
            return _failed("TRUNCATED_MCAP", "MCAP 文件不完整或已截断", path, size, max_bytes, digest)

    try:
        with candidate.open("rb") as source:
            for _schema, _channel, _message in make_reader(source).iter_messages():
                pass
    except (OSError, ValueError, EOFError) as exc:
        return _failed("INVALID_MCAP", "MCAP 文件结构无法安全读取", path, size, max_bytes, digest)

    return SecurityResult("PASS", "SAFE", "MCAP 文件格式与完整性检查通过", path.name, size, max_bytes, digest)


def security_result_dict(result: SecurityResult) -> dict[str, Any]:
    return asdict(result)
