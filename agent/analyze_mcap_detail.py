#!/usr/bin/env python3
"""Professional cross-platform MCAP QA Analyzer.

The analyzer uses only the official MCAP SDK plus protobuf dynamic descriptors.
It intentionally does not depend on mcap_protobuf or any deprecated package.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from google.protobuf import descriptor_pool, message_factory
from google.protobuf.descriptor_pb2 import FileDescriptorSet
from mcap.exceptions import McapError
from mcap.reader import make_reader


LOG = logging.getLogger("mcap_qa")

VIDEO_TOPICS = ["/ego/camera/0", "/ego/camera/1", "/robot0/sensor/camera0/video"]
DEPTH_TOPICS = ["/ego/camera/depth", "/ego/depth", "/robot0/sensor/camera0/depth"]
IMU_TOPICS = ["/ego/imu/0/quat", "/robot0/sensor/imu"]
IMU_INFO_TOPICS = ["/ego/imu/0/info"]
CAMERA_INFO_TOPICS = [
    "/ego/camera/0/intrinsics",
    "/ego/camera/1/intrinsics",
    "/robot0/sensor/camera0/camera_info",
]
DEFAULT_TARGET_HZ = {
    "/ego/camera/0": 30.0,
    "/ego/camera/1": 30.0,
    "/robot0/sensor/camera0/video": 30.0,
    "/robot0/sensor/camera0/depth": 15.0,
    "/robot0/sensor/imu": 50.0,
}
COMMON_RESOLUTIONS = [
    (3840, 2160),
    (2560, 1440),
    (1920, 1080),
    (1280, 800),
    (1280, 720),
    (1024, 768),
    (640, 480),
    (640, 360),
    (320, 240),
]
MIN_REASONABLE_UNIX_S = 1_000_000_000
DEFAULT_VIDEO_TARGET_FPS = 30.0
PRESET_RGB_FPS_OPTIONS = (30.0,)
PRESET_DEPTH_FPS_OPTIONS = (15.0, 30.0)
PRESET_IMU_HZ_OPTIONS = (50.0, 100.0, 200.0, 500.0)
PRESET_RGB_RESOLUTIONS = ((1920, 1080), (1280, 800))
PRESET_DEPTH_RESOLUTIONS = ((1280, 800), (1280, 720))
FPS_WARMUP_SECONDS = 2.0
RGB_MIN_PASS_FPS = 29.0
CAPTURE_EFFICIENCY_MIN_PCT = 98.0
IMU_MAX_ERROR_HZ = 1.0
VIDEO_PROBE_MAX_MESSAGES = 64
VIDEO_PROBE_MAX_BYTES = 8 * 1024 * 1024
TOPIC_SCORE_MINIMUM = 30
MAX_INTERVAL_SAMPLES = 250_000
DEFAULT_DEPTH_PROFILE_FILE = "depth_codec_profiles.json"


@dataclass
class TopicStats:
    topic: str
    count: int = 0
    payload_bytes: int = 0
    first_log_time: int | None = None
    last_log_time: int | None = None
    first_msg_time: int | None = None
    last_msg_time: int | None = None
    previous_msg_time: int | None = None
    intervals_ns: list[int] = field(default_factory=list)
    intervals_seen: int = 0
    max_interval_ns: int = 0
    invalid_timestamps: int = 0
    duplicate_messages: int = 0
    last_sequence: int | None = None
    post_warmup_count: int = 0
    first_post_warmup_time: int | None = None
    last_post_warmup_time: int | None = None
    timestamps_ns: list[int] = field(default_factory=list)

    def add(
        self,
        log_time: int,
        decoded: Any | None,
        payload_bytes: int = 0,
        publish_time: int | None = None,
        sequence: int | None = None,
    ) -> None:
        if sequence and sequence == self.last_sequence:
            self.duplicate_messages += 1
            return
        if sequence:
            self.last_sequence = sequence
        self.count += 1
        self.payload_bytes += max(0, payload_bytes)
        if self.first_log_time is None or log_time < self.first_log_time:
            self.first_log_time = log_time
        if self.last_log_time is None or log_time > self.last_log_time:
            self.last_log_time = log_time

        msg_time = preferred_time_ns(extract_message_time(decoded), log_time, publish_time)
        if msg_time is None:
            self.invalid_timestamps += 1
            return
        self.timestamps_ns.append(msg_time)
        if self.first_msg_time is None or msg_time < self.first_msg_time:
            self.first_msg_time = msg_time
        if (
            msg_time is not None
            and self.first_msg_time is not None
            and msg_time >= self.first_msg_time + int(FPS_WARMUP_SECONDS * 1e9)
        ):
            self.post_warmup_count += 1
            if self.first_post_warmup_time is None:
                self.first_post_warmup_time = msg_time
            self.last_post_warmup_time = msg_time
        if self.previous_msg_time is not None:
            interval = msg_time - self.previous_msg_time
            if interval > 0:
                self.intervals_seen += 1
                self.max_interval_ns = max(self.max_interval_ns, interval)
                if len(self.intervals_ns) < MAX_INTERVAL_SAMPLES:
                    self.intervals_ns.append(interval)
                else:
                    self.intervals_ns[(self.intervals_seen - 1) % MAX_INTERVAL_SAMPLES] = interval
            else:
                self.invalid_timestamps += 1
        self.previous_msg_time = msg_time
        if self.last_msg_time is None or msg_time > self.last_msg_time:
            self.last_msg_time = msg_time

    @property
    def hz(self) -> float | None:
        start = self.first_msg_time if self.first_msg_time is not None else self.first_log_time
        end = self.last_msg_time if self.last_msg_time is not None else self.last_log_time
        if self.count <= 1 or start is None or end is None or end <= start:
            return None
        return (self.count - 1) / ((end - start) / 1e9)

    @property
    def span_s(self) -> float | None:
        start = self.first_msg_time if self.first_msg_time is not None else self.first_log_time
        end = self.last_msg_time if self.last_msg_time is not None else self.last_log_time
        if start is None or end is None or end < start:
            return None
        return (end - start) / 1e9

    @property
    def post_warmup_hz(self) -> float | None:
        start = self.first_post_warmup_time
        end = self.last_post_warmup_time
        if self.post_warmup_count <= 1 or start is None or end is None or end <= start:
            return None
        return (self.post_warmup_count - 1) / ((end - start) / 1e9)

    def drop_count(self, target_hz: float | None) -> int:
        if not target_hz or target_hz <= 0:
            return 0
        expected_ns = 1e9 / target_hz
        sampled = sum(1 for interval in self.intervals_ns if interval > expected_ns * 1.5)
        if not self.intervals_ns or self.intervals_seen <= len(self.intervals_ns):
            return sampled
        return round(sampled * self.intervals_seen / len(self.intervals_ns))

    def max_gap_ms(self) -> float | None:
        if self.max_interval_ns <= 0:
            return None
        return self.max_interval_ns / 1e6

    @property
    def start_raw_s(self) -> int | None:
        source = self.first_msg_time if self.first_msg_time is not None else self.first_log_time
        return raw_seconds_from_ns(source)

    @property
    def end_raw_s(self) -> int | None:
        source = self.last_msg_time if self.last_msg_time is not None else self.last_log_time
        return raw_seconds_from_ns(source)

    @property
    def start_unix_s(self) -> int | None:
        source = self.first_msg_time if self.first_msg_time is not None else self.first_log_time
        return unix_seconds_from_ns(source)

    @property
    def end_unix_s(self) -> int | None:
        source = self.last_msg_time if self.last_msg_time is not None else self.last_log_time
        return unix_seconds_from_ns(source)


@dataclass
class TopicEvidence:
    topic: str
    schema_name: str = "-"
    schema_encoding: str = "-"
    message_encoding: str = "-"
    metadata: dict[str, str] = field(default_factory=dict)
    format: str = "-"
    frame_id: str = "-"
    resolution: tuple[int, int] | None = None
    field_names: set[str] = field(default_factory=set)
    decoded_messages: int = 0
    sample_payloads: list[bytes] = field(default_factory=list)
    sample_payload_bytes: int = 0

    def add_payload(self, payload: bytes) -> None:
        if (
            not payload
            or len(self.sample_payloads) >= VIDEO_PROBE_MAX_MESSAGES
            or self.sample_payload_bytes >= VIDEO_PROBE_MAX_BYTES
        ):
            return
        remaining = VIDEO_PROBE_MAX_BYTES - self.sample_payload_bytes
        sample = bytes(payload[:remaining])
        if sample:
            self.sample_payloads.append(sample)
            self.sample_payload_bytes += len(sample)


@dataclass
class TopicCandidate:
    topic: str
    kind: str
    score: int
    selected: bool
    reasons: list[str]
    schema_name: str
    message_encoding: str
    media_format: str
    message_count: int
    hz: float | None


@dataclass
class ResolutionEvidence:
    value: tuple[int, int] | None
    source: str
    confidence: str
    detail: str = ""
    inferred: bool = False
    error: str = ""


@dataclass
class MetricRow:
    file_name: str
    file_size_mb: str
    duration_s: str
    metric: str
    topic: str
    target: str
    actual: str
    result: str
    note: str


@dataclass
class FrameDiagnostics:
    topic: str
    frame_count: int
    duration_s: float | None
    average_fps: float | None
    interval_mean_ms: float | None
    interval_p50_ms: float | None
    interval_p95_ms: float | None
    interval_p99_ms: float | None
    interval_max_ms: float | None
    normal_interval_count: int
    double_interval_count: int
    large_interval_count: int
    estimated_missing_frames: int
    first_drop_offset_s: float | None


@dataclass
class FileReport:
    path: str
    file_name: str
    file_size_mb: float
    duration_s: float | None
    monotonic_duration_s: float | None
    start_time_raw_s: int | None
    end_time_raw_s: int | None
    start_time_unix: int | None
    end_time_unix: int | None
    video_start_time_raw_s: int | None
    video_end_time_raw_s: int | None
    video_start_time_unix: int | None
    video_end_time_unix: int | None
    total_messages: int
    topic_count: int
    total_payload_bytes: int
    video_payload_bytes: int
    depth_payload_bytes: int
    imu_payload_bytes: int
    frame_diagnostics: FrameDiagnostics | None
    sync_analysis: dict[str, Any] | None
    metrics: list[MetricRow]
    topic_candidates: list[TopicCandidate]
    error: str | None = None


class DynamicProtobufDecoder:
    """Decode protobuf messages from MCAP embedded FileDescriptorSet schemas."""

    def __init__(self) -> None:
        self._classes: dict[int, Any] = {}
        self._unsupported: set[int] = set()

    def decode(self, schema: Any, data: bytes) -> Any | None:
        if schema is None or schema.encoding != "protobuf":
            return None
        schema_id = getattr(schema, "id", id(schema))
        if schema_id in self._unsupported:
            return None
        try:
            msg_cls = self._classes.get(schema_id)
            if msg_cls is None:
                msg_cls = self._build_message_class(schema)
                self._classes[schema_id] = msg_cls
            message = msg_cls()
            message.ParseFromString(data)
            return message
        except Exception as exc:  # noqa: BLE001 - unsupported schemas must not abort QA.
            self._unsupported.add(schema_id)
            LOG.debug("Unable to decode schema %s: %s", getattr(schema, "name", "?"), exc)
            return None

    @staticmethod
    def _build_message_class(schema: Any) -> Any:
        descriptor_set = FileDescriptorSet()
        descriptor_set.ParseFromString(schema.data)
        pool = descriptor_pool.DescriptorPool()
        pending = list(descriptor_set.file)
        while pending:
            remaining = []
            added_any = False
            for file_descriptor in pending:
                try:
                    pool.Add(file_descriptor)
                    added_any = True
                except Exception:
                    remaining.append(file_descriptor)
            if not added_any:
                break
            pending = remaining
        descriptor = pool.FindMessageTypeByName(schema.name)
        return message_factory.GetMessageClass(descriptor)


def fmt_float(value: float | None, digits: int = 2) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def fmt_int(value: int | None) -> str:
    return "-" if value is None else str(value)


def payload_size_text(payload_bytes: int, total_payload_bytes: int) -> str:
    if payload_bytes <= 0:
        return "-"
    payload_mb = payload_bytes / 1024 / 1024
    if total_payload_bytes > 0:
        share = payload_bytes / total_payload_bytes * 100
        return f"{payload_mb:.3f} MB ({share:.1f}%)"
    return f"{payload_mb:.3f} MB"


def is_valid_unix_s(value: int | None) -> bool:
    return value is not None and value >= MIN_REASONABLE_UNIX_S


def fmt_unix_with_datetime(value: int | None) -> str:
    if value is None:
        return "-"
    if not is_valid_unix_s(value):
        return f"{value} (monotonic/relative s)"
    dt = datetime.fromtimestamp(value).astimezone()
    return f"{value} ({dt.strftime('%Y-%m-%d %H:%M:%S %z')})"


def fmt_unix_summary(value: int | None) -> str:
    if value is None:
        return "-"
    if not is_valid_unix_s(value):
        return f"{value} (mono)"
    dt = datetime.fromtimestamp(value).astimezone()
    return f"{value} ({dt.strftime('%m-%d %H:%M:%S')})"


def unix_seconds_from_ns(value_ns: int | None) -> int | None:
    if value_ns is None:
        return None
    value_s = int(value_ns // 1_000_000_000)
    return value_s if is_valid_unix_s(value_s) else None


def raw_seconds_from_ns(value_ns: int | None) -> int | None:
    return None if value_ns is None else int(value_ns // 1_000_000_000)


def resolution_text(value: tuple[int, int] | None) -> str:
    return "-" if value is None else f"{value[0]}x{value[1]}"


def fps_result(actual: float | None, target: float | None, optional: bool = False) -> str:
    if actual is None:
        return "N/A" if optional else "FAIL"
    if target is None:
        return "N/A"
    minimum = RGB_MIN_PASS_FPS if target >= RGB_MIN_PASS_FPS else max(0.0, target - 1.0)
    return "PASS" if actual >= minimum else "CHECK"


def efficiency_result(
    actual_count: int | None,
    expected_count: int | None,
    optional: bool = False,
) -> str:
    efficiency = capture_efficiency(actual_count, expected_count)
    if efficiency is None:
        return "N/A" if optional else "FAIL"
    return "PASS" if efficiency >= CAPTURE_EFFICIENCY_MIN_PCT else "CHECK"


def imu_result(actual: float | None, target: float | None) -> str:
    if actual is None:
        return "FAIL"
    if target is None:
        return "N/A"
    return "PASS" if abs(actual - target) <= IMU_MAX_ERROR_HZ else "CHECK"


def expected_frame_count(duration_s: float | None, target_fps: float | None) -> int | None:
    if duration_s is None or duration_s <= 0 or target_fps is None or target_fps <= 0:
        return None
    return max(1, round(duration_s * target_fps))


def capture_efficiency(actual_count: int | None, expected_count: int | None) -> float | None:
    if actual_count is None or expected_count is None or expected_count <= 0:
        return None
    return actual_count / expected_count * 100


def percentile(values: list[float], ratio: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * ratio
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] * (1 - fraction) + ordered[upper] * fraction


def build_frame_diagnostics(topic: str | None, stat: TopicStats | None) -> FrameDiagnostics | None:
    if topic is None or stat is None:
        return None
    intervals_ms = [value / 1e6 for value in stat.intervals_ns]
    expected_interval_ms = 1000.0 / DEFAULT_VIDEO_TARGET_FPS
    elapsed_ns = 0
    first_drop_offset_s = None
    estimated_missing = 0
    truncated = stat.intervals_seen > len(stat.intervals_ns)
    for interval_ns, interval_ms in zip(stat.intervals_ns, intervals_ms):
        if not truncated:
            elapsed_ns += interval_ns
        if not truncated and interval_ms > expected_interval_ms * 1.5 and first_drop_offset_s is None:
            first_drop_offset_s = elapsed_ns / 1e9
        estimated_missing += max(0, round(interval_ms / expected_interval_ms) - 1)
    scale = stat.intervals_seen / len(stat.intervals_ns) if stat.intervals_ns else 1.0
    return FrameDiagnostics(
        topic=topic,
        frame_count=stat.count,
        duration_s=stat.span_s,
        average_fps=stat.hz,
        interval_mean_ms=statistics.mean(intervals_ms) if intervals_ms else None,
        interval_p50_ms=percentile(intervals_ms, 0.50),
        interval_p95_ms=percentile(intervals_ms, 0.95),
        interval_p99_ms=percentile(intervals_ms, 0.99),
        interval_max_ms=stat.max_gap_ms(),
        normal_interval_count=round(sum(28 <= value < 36 for value in intervals_ms) * scale),
        double_interval_count=round(sum(55 <= value < 80 for value in intervals_ms) * scale),
        large_interval_count=round(sum(value >= 80 for value in intervals_ms) * scale),
        estimated_missing_frames=round(estimated_missing * scale),
        first_drop_offset_s=first_drop_offset_s,
    )


def nearest_time_diagnostics(
    reference: TopicStats | None,
    candidates: TopicStats | None,
) -> dict[str, float | int] | None:
    if not reference or not candidates or not reference.timestamps_ns or not candidates.timestamps_ns:
        return None
    deltas_ms: list[float] = []
    candidate_times = candidates.timestamps_ns
    index = 0
    for timestamp in reference.timestamps_ns:
        while (
            index + 1 < len(candidate_times)
            and abs(candidate_times[index + 1] - timestamp)
            <= abs(candidate_times[index] - timestamp)
        ):
            index += 1
        deltas_ms.append((candidate_times[index] - timestamp) / 1e6)
    absolute = [abs(value) for value in deltas_ms]
    return {
        "sample_count": len(deltas_ms),
        "signed_p50_ms": percentile(deltas_ms, 0.50) or 0.0,
        "abs_p50_ms": percentile(absolute, 0.50) or 0.0,
        "abs_p95_ms": percentile(absolute, 0.95) or 0.0,
        "abs_p99_ms": percentile(absolute, 0.99) or 0.0,
        "abs_max_ms": max(absolute),
        "over_5ms": sum(value > 5.0 for value in absolute),
        "over_10ms": sum(value > 10.0 for value in absolute),
        "first_signed_ms": deltas_ms[0],
        "last_signed_ms": deltas_ms[-1],
    }


def build_sync_analysis(
    stats: dict[str, TopicStats],
    selected: dict[str, str],
) -> dict[str, Any]:
    rgb_topic = selected.get("RGB")
    gray_topic = selected.get("Gray")
    imu_topic = selected.get("IMU")
    rgb = stats.get(rgb_topic) if rgb_topic else None
    gray = stats.get(gray_topic) if gray_topic else None
    imu = stats.get(imu_topic) if imu_topic else None
    rgb_imu = nearest_time_diagnostics(rgb, imu)
    gray_imu = nearest_time_diagnostics(gray, imu)
    rgb_gray = nearest_time_diagnostics(rgb, gray)
    available = bool(rgb and imu and rgb_imu)
    if not available:
        return {
            "status": "N/A",
            "summary": "缺少 RGB 或 IMU 时间戳，无法进行跨流同步分析。",
            "data_impact": "同步影响未知；请确认视频和 IMU Topic 均存在有效时间戳。",
            "rgb_topic": rgb_topic,
            "gray_topic": gray_topic,
            "imu_topic": imu_topic,
        }

    monotonic_issues = sum(
        item.invalid_timestamps for item in (rgb, gray, imu) if item is not None
    )
    rgb_imu_p95 = float(rgb_imu["abs_p95_ms"])
    rgb_gray_p95 = float(rgb_gray["abs_p95_ms"]) if rgb_gray else 0.0
    status = (
        "PASS"
        if monotonic_issues == 0 and rgb_imu_p95 <= 5.0 and rgb_gray_p95 <= 2.0
        else "CHECK"
    )
    start_offsets = {
        "imu_minus_rgb_ms": (imu.timestamps_ns[0] - rgb.timestamps_ns[0]) / 1e6,
        "gray_minus_rgb_ms": (
            (gray.timestamps_ns[0] - rgb.timestamps_ns[0]) / 1e6
            if gray and gray.timestamps_ns else None
        ),
    }
    end_offsets = {
        "imu_minus_rgb_ms": (imu.timestamps_ns[-1] - rgb.timestamps_ns[-1]) / 1e6,
        "gray_minus_rgb_ms": (
            (gray.timestamps_ns[-1] - rgb.timestamps_ns[-1]) / 1e6
            if gray and gray.timestamps_ns else None
        ),
    }
    boundary_issue = (
        abs(float(start_offsets["imu_minus_rgb_ms"])) > 10.0
        or abs(float(end_offsets["imu_minus_rgb_ms"])) > 10.0
        or (
            end_offsets["gray_minus_rgb_ms"] is not None
            and abs(float(end_offsets["gray_minus_rgb_ms"])) > 10.0
        )
    )
    summary = (
        f"RGB–IMU 95% 最近时间差 {rgb_imu_p95:.3f} ms"
        + (
            f"，RGB–Gray 95% 最近时间差 {rgb_gray_p95:.3f} ms"
            if rgb_gray else ""
        )
        + ("；存在首尾采集边界差异。" if boundary_issue else "；首尾边界正常。")
    )
    impact = (
        "持续采集阶段同步正常；首尾少量样本的启停边界不同。按时间戳最近邻对齐即可，原始数据不受修改。"
        if status == "PASS" and boundary_issue
        else "时间同步满足检测标准，按时间戳对齐不会对主体数据造成明显影响。"
        if status == "PASS"
        else "检测到时间同步偏差或非单调时间戳，融合使用前应复核异常区间。"
    )
    return {
        "status": status,
        "summary": summary,
        "data_impact": impact,
        "rgb_topic": rgb_topic,
        "gray_topic": gray_topic,
        "imu_topic": imu_topic,
        "timestamp_issue_count": monotonic_issues,
        "rgb_to_imu": rgb_imu,
        "gray_to_imu": gray_imu,
        "rgb_to_gray": rgb_gray,
        "start_offsets": start_offsets,
        "end_offsets": end_offsets,
    }


def frame_count_note(
    actual_count: int | None,
    expected_count: int | None,
    duration_s: float | None,
    target_fps: float | None,
) -> str:
    efficiency = capture_efficiency(actual_count, expected_count)
    if efficiency is None:
        return "efficiency unavailable"
    return (
        f"efficiency={efficiency:.2f}%, "
        f"duration={fmt_float(duration_s, 3)}s, target={fmt_float(target_fps)}fps"
    )


def post_warmup_rate_note(stat: TopicStats | None, unit: str = "frames") -> str:
    if stat is None:
        return "topic missing"
    excluded = max(0, stat.count - stat.post_warmup_count)
    return (
        f"{unit}={stat.post_warmup_count}, excluded={excluded}, "
        f"warmup={FPS_WARMUP_SECONDS:.1f}s"
    )


def resolution_result(
    actual: tuple[int, int] | None,
    target: tuple[int, int] | None,
    optional: bool = False,
    strict: bool = False,
) -> str:
    if actual is None:
        return "N/A" if optional else ("FAIL" if strict else "CHECK")
    if target is None:
        return "N/A"
    return "PASS" if actual == target else "FAIL"


def extract_message_time(decoded: Any | None) -> int | None:
    if decoded is None:
        return None
    timestamp = decoded_value(decoded, "timestamp", "stamp", "time")
    if timestamp is not None:
        seconds = decoded_value(timestamp, "seconds", "sec", "secs")
        nanos = decoded_value(timestamp, "nanos", "nanosec", "nsec", "nsecs")
        if seconds is not None:
            return int(seconds) * 1_000_000_000 + int(nanos or 0)
        if isinstance(timestamp, (int, float)) and timestamp > 0:
            value = int(timestamp)
            return value if value >= 1_000_000_000_000 else int(float(timestamp) * 1e9)
    header = decoded_value(decoded, "header")
    header_timestamp = decoded_value(header, "timestamp", "stamp")
    if header_timestamp is not None:
        try:
            seconds = decoded_value(header_timestamp, "seconds", "sec", "secs")
            nanos = decoded_value(header_timestamp, "nanos", "nanosec", "nsec", "nsecs")
            if seconds is not None:
                return int(seconds) * 1_000_000_000 + int(nanos or 0)
            value = int(header_timestamp)
            return value if value > 0 else None
        except (TypeError, ValueError):
            return None
    return None


def preferred_time_ns(
    message_time_ns: int | None,
    log_time_ns: int | None,
    publish_time_ns: int | None = None,
) -> int | None:
    candidates = [
        value
        for value in (message_time_ns, publish_time_ns, log_time_ns)
        if value is not None and value > 0
    ]
    if not candidates:
        return None
    for value in candidates:
        if value // 1_000_000_000 >= MIN_REASONABLE_UNIX_S:
            return value
    for value in (message_time_ns, publish_time_ns, log_time_ns):
        if value is not None and value > 0:
            return value
    return None


def infer_uint16_resolution(data_len: int) -> tuple[int, int] | None:
    for overhead in range(0, 129, 2):
        payload_len = data_len - overhead
        if payload_len <= 0 or payload_len % 2:
            continue
        pixels = payload_len // 2
        for width, height in COMMON_RESOLUTIONS:
            if width * height == pixels:
                return width, height
    return None


def read_varint(data: bytes, offset: int) -> tuple[int, int] | tuple[None, int]:
    shift = 0
    value = 0
    while offset < len(data) and shift < 70:
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, offset
        shift += 7
    return None, offset


def iter_protobuf_fields(data: bytes) -> Iterable[tuple[int, int, Any]]:
    offset = 0
    while offset < len(data):
        key, offset = read_varint(data, offset)
        if key is None:
            return
        field_number = key >> 3
        wire_type = key & 0x07
        if wire_type == 0:
            value, offset = read_varint(data, offset)
            if value is None:
                return
            yield field_number, wire_type, value
        elif wire_type == 1:
            if offset + 8 > len(data):
                return
            yield field_number, wire_type, data[offset:offset + 8]
            offset += 8
        elif wire_type == 2:
            length, offset = read_varint(data, offset)
            if length is None or offset + length > len(data):
                return
            yield field_number, wire_type, data[offset:offset + length]
            offset += length
        elif wire_type == 5:
            if offset + 4 > len(data):
                return
            yield field_number, wire_type, data[offset:offset + 4]
            offset += 4
        else:
            return


def fallback_camera_resolution(raw_data: bytes) -> tuple[int, int] | None:
    width = None
    height = None
    for field_number, wire_type, value in iter_protobuf_fields(raw_data):
        if field_number not in {2, 3}:
            continue
        if wire_type == 5 and isinstance(value, bytes):
            number = int.from_bytes(value, "little", signed=False)
        elif wire_type == 0 and isinstance(value, int):
            number = value
        else:
            continue
        if field_number == 2:
            width = number
        elif field_number == 3:
            height = number
    if width and height and 0 < width <= 10000 and 0 < height <= 10000:
        return int(width), int(height)
    return None


def fallback_bytes_field_length(raw_data: bytes, field_number: int) -> int | None:
    for current_field, wire_type, value in iter_protobuf_fields(raw_data):
        if current_field == field_number and wire_type == 2 and isinstance(value, bytes):
            return len(value)
    return None


def header_expect_hz(decoded: Any | None) -> float | None:
    header = decoded_value(decoded, "header")
    if header is None:
        return None
    value = decoded_value(header, "expect_hz", "expected_hz", "rate_hz")
    if value is None or value <= 0:
        return None
    return float(value)


def target_hz_for(
    topic: str | None,
    topic_targets: dict[str, float],
    actual_hz: float | None = None,
) -> float | None:
    if topic is None:
        return None
    if topic in topic_targets:
        return topic_targets[topic]
    if topic in DEPTH_TOPICS and actual_hz is not None:
        return 30.0 if actual_hz >= 22.0 else 15.0
    if topic in IMU_TOPICS and actual_hz is not None:
        return 200.0 if actual_hz >= 100.0 else 50.0
    return DEFAULT_TARGET_HZ.get(topic)


def select_preset_rate(
    actual: float | None,
    options: tuple[float, ...],
    fallback: float,
) -> float:
    if actual is None or actual <= 0:
        return fallback
    return min(options, key=lambda value: abs(value - actual))


def select_preset_resolution(
    actual: tuple[int, int] | None,
    options: tuple[tuple[int, int], ...],
    fallback: tuple[int, int],
) -> tuple[int, int]:
    if actual is None:
        return fallback
    if actual in options:
        return actual
    width, height = actual
    return min(options, key=lambda value: abs(value[0] - width) + abs(value[1] - height))


def decoded_field_names(decoded: Any | None) -> set[str]:
    if decoded is None:
        return set()
    if isinstance(decoded, dict):
        return {str(key).lower() for key in decoded}
    descriptor = getattr(decoded, "DESCRIPTOR", None)
    if descriptor is not None:
        return {item.name.lower() for item in descriptor.fields}
    return {
        name.lower()
        for name in dir(decoded)
        if not name.startswith("_") and not callable(getattr(decoded, name, None))
    }


def decoded_value(decoded: Any | None, *names: str) -> Any | None:
    if decoded is None:
        return None
    for name in names:
        if isinstance(decoded, dict):
            for key, value in decoded.items():
                if str(key).lower() == name.lower():
                    return value
        elif hasattr(decoded, name):
            return getattr(decoded, name)
    return None


def decode_json_payload(data: bytes) -> Any | None:
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def extract_frame_id(decoded: Any | None) -> str:
    value = decoded_value(decoded, "frame_id", "frameId")
    if value:
        return str(value)
    header = decoded_value(decoded, "header")
    value = decoded_value(header, "frame_id", "frameId")
    return str(value) if value else "-"


def extract_binary_payload(decoded: Any | None, raw_data: bytes) -> bytes:
    value = decoded_value(decoded, "data", "payload", "bytes", "image")
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    if isinstance(value, str):
        return b""
    return raw_data


def sensible_resolution(width: Any, height: Any) -> tuple[int, int] | None:
    try:
        width_int = int(width)
        height_int = int(height)
    except (TypeError, ValueError):
        return None
    if 16 <= width_int <= 16384 and 16 <= height_int <= 16384:
        return width_int, height_int
    return None


def extract_resolution_fields(decoded: Any | None, depth: int = 0) -> tuple[int, int] | None:
    if decoded is None or depth > 3:
        return None
    pairs = (
        ("width", "height"),
        ("image_width", "image_height"),
        ("imageWidth", "imageHeight"),
        ("cols", "rows"),
    )
    for width_name, height_name in pairs:
        resolution = sensible_resolution(
            decoded_value(decoded, width_name),
            decoded_value(decoded, height_name),
        )
        if resolution:
            return resolution
    shape = decoded_value(decoded, "shape", "resolution", "size")
    if isinstance(shape, (list, tuple)) and len(shape) >= 2:
        resolution = sensible_resolution(shape[-1], shape[-2])
        if resolution:
            return resolution
    nested_names = ("metadata", "info", "camera_info", "image", "frame", "header")
    for name in nested_names:
        nested = decoded_value(decoded, name)
        resolution = extract_resolution_fields(nested, depth + 1)
        if resolution:
            return resolution
    return None


def topic_tokens(*values: str) -> set[str]:
    return {
        token
        for value in values
        for token in re.findall(r"[a-z0-9]+", (value or "").lower())
    }


def score_topic_kind(evidence: TopicEvidence, stat: TopicStats, kind: str) -> tuple[int, list[str]]:
    topic = evidence.topic.lower()
    schema = evidence.schema_name.lower()
    frame_id = evidence.frame_id.lower()
    data_format = evidence.format.lower()
    metadata_text = " ".join(f"{key}={value}" for key, value in evidence.metadata.items()).lower()
    text = " ".join((topic, schema, frame_id, data_format, metadata_text))
    tokens = topic_tokens(topic, schema, frame_id, data_format, metadata_text)
    reasons: list[str] = []
    score = 0

    def add(points: int, reason: str) -> None:
        nonlocal score
        score += points
        reasons.append(f"{points:+d} {reason}")

    is_video = (
        "compressedvideo" in schema
        or bool({"h264", "h265", "hevc", "mjpeg", "jpeg", "jpg", "png"} & tokens)
        or "video" in tokens
        or "image" in tokens
    )
    has_gray = bool({"gray", "grey", "mono", "monochrome"} & tokens)
    has_depth = "depth" in tokens or "depth" in schema
    has_rgb = bool({"rgb", "color", "colour"} & tokens)

    if kind == "Depth":
        if has_depth:
            add(120, "topic/schema contains depth")
        if "uint16" in text or "16uc1" in text:
            add(20, "depth pixel encoding")
        if is_video and not has_depth:
            add(-20, "generic video without depth evidence")
    elif kind == "Gray":
        if has_gray:
            add(120, "explicit gray/mono token")
        if is_video:
            add(20, "video/image schema or codec")
        if has_rgb and not has_gray:
            add(-60, "explicit RGB/color token")
        if has_depth:
            add(-120, "depth stream")
        if evidence.resolution in PRESET_RGB_RESOLUTIONS:
            add(15, "resolution matches camera preset")
        if stat.hz is not None and abs(stat.hz - DEFAULT_VIDEO_TARGET_FPS) <= 1.0:
            add(10, "rate matches 30 FPS preset")
    elif kind == "RGB":
        if has_rgb:
            add(120, "explicit RGB/color token")
        if is_video:
            add(25, "video/image schema or codec")
        if "camera0" in tokens or "camera" in tokens:
            add(15, "camera topic")
        if "rg" in tokens:
            add(3, "weak rg token")
        if has_gray:
            add(-140, "explicit gray/mono token")
        if has_depth:
            add(-140, "depth stream")
        if evidence.resolution in PRESET_RGB_RESOLUTIONS:
            add(20, "resolution matches RGB preset")
        if stat.hz is not None and abs(stat.hz - DEFAULT_VIDEO_TARGET_FPS) <= 1.0:
            add(10, "rate matches 30 FPS preset")
    elif kind == "IMU":
        if "imu" in tokens or "inertial" in tokens or "imu" in schema:
            add(130, "IMU topic/schema")
        if {"angular_velocity", "linear_acceleration"} <= evidence.field_names:
            add(50, "IMU measurement fields")
    elif kind == "CameraInfo":
        if {"camera", "info"} <= tokens or "camerainfo" in schema:
            add(130, "camera_info topic/schema")
        if {"width", "height"} <= evidence.field_names:
            add(40, "width/height fields")
        if {"k", "d"} <= evidence.field_names:
            add(30, "intrinsic matrix fields")
    elif kind == "Calibration":
        if {"calibration", "calib", "intrinsics", "extrinsics"} & tokens:
            add(130, "calibration/intrinsics token")
        if {"fx", "fy", "cx", "cy"} <= evidence.field_names:
            add(40, "calibration fields")

    if stat.count >= 2 and score > 0:
        add(min(10, max(1, stat.count.bit_length() - 1)), "message count support")
    return score, reasons


def discover_topics(
    stats: dict[str, TopicStats],
    evidence_by_topic: dict[str, TopicEvidence],
) -> tuple[dict[str, str | None], list[TopicCandidate]]:
    kinds = ("RGB", "Gray", "Depth", "IMU", "CameraInfo", "Calibration")
    scored: dict[str, list[tuple[int, str, list[str]]]] = {kind: [] for kind in kinds}
    for topic, stat in stats.items():
        evidence = evidence_by_topic[topic]
        for kind in kinds:
            score, reasons = score_topic_kind(evidence, stat, kind)
            if score > 0:
                scored[kind].append((score, topic, reasons))

    selected: dict[str, str | None] = {}
    for kind, values in scored.items():
        eligible = [item for item in values if item[0] >= TOPIC_SCORE_MINIMUM]
        selected[kind] = (
            max(
                eligible,
                key=lambda item: (
                    item[0],
                    stats[item[1]].payload_bytes if kind in {"RGB", "Gray", "Depth"} else stats[item[1]].count,
                ),
            )[1]
            if eligible
            else None
        )

    candidates: list[TopicCandidate] = []
    for kind, values in scored.items():
        for score, topic, reasons in sorted(values, reverse=True):
            if score < TOPIC_SCORE_MINIMUM:
                continue
            evidence = evidence_by_topic[topic]
            candidates.append(TopicCandidate(
                topic=topic,
                kind=kind,
                score=score,
                selected=selected[kind] == topic,
                reasons=reasons,
                schema_name=evidence.schema_name,
                message_encoding=evidence.message_encoding,
                media_format=evidence.format,
                message_count=stats[topic].count,
                hz=stats[topic].hz,
            ))
    represented = {item.topic for item in candidates}
    for topic, stat in stats.items():
        if topic in represented:
            continue
        evidence = evidence_by_topic[topic]
        reason = "no classification reached score threshold"
        if evidence.decoded_messages == 0:
            reason += "; schema payload not decoded"
        candidates.append(TopicCandidate(
            topic=topic,
            kind="Unrecognized",
            score=0,
            selected=False,
            reasons=[reason],
            schema_name=evidence.schema_name,
            message_encoding=evidence.message_encoding,
            media_format=evidence.format,
            message_count=stat.count,
            hz=stat.hz,
        ))
    return selected, candidates


def image_header_resolution(data: bytes) -> tuple[int, int] | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        return sensible_resolution(
            int.from_bytes(data[16:20], "big"),
            int.from_bytes(data[20:24], "big"),
        )
    if not data.startswith(b"\xff\xd8"):
        return None
    offset = 2
    sof_markers = {
        0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
        0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
    }
    while offset + 4 <= len(data):
        if data[offset] != 0xFF:
            offset += 1
            continue
        marker = data[offset + 1]
        offset += 2
        if marker in {0xD8, 0xD9}:
            continue
        length = int.from_bytes(data[offset:offset + 2], "big")
        if length < 2 or offset + length > len(data):
            return None
        if marker in sof_markers and length >= 7:
            return sensible_resolution(
                int.from_bytes(data[offset + 5:offset + 7], "big"),
                int.from_bytes(data[offset + 3:offset + 5], "big"),
            )
        offset += length
    return None


def avcc_to_annexb(data: bytes) -> bytes:
    if b"\x00\x00\x01" in data[:64]:
        return data
    output = bytearray()
    offset = 0
    while offset + 4 <= len(data):
        length = int.from_bytes(data[offset:offset + 4], "big")
        offset += 4
        if length <= 0 or offset + length > len(data):
            return data
        output.extend(b"\x00\x00\x00\x01")
        output.extend(data[offset:offset + length])
        offset += length
    return bytes(output) if output and offset == len(data) else data


class BitReader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.position = 0

    def read(self, count: int = 1) -> int:
        if count < 0 or self.position + count > len(self.data) * 8:
            raise ValueError("truncated bitstream")
        value = 0
        for _ in range(count):
            byte = self.data[self.position // 8]
            value = (value << 1) | ((byte >> (7 - self.position % 8)) & 1)
            self.position += 1
        return value

    def unsigned_exp_golomb(self) -> int:
        leading_zeroes = 0
        while self.read() == 0:
            leading_zeroes += 1
            if leading_zeroes > 31:
                raise ValueError("invalid Exp-Golomb value")
        return (1 << leading_zeroes) - 1 + self.read(leading_zeroes)

    def signed_exp_golomb(self) -> int:
        value = self.unsigned_exp_golomb()
        return (value + 1) // 2 if value % 2 else -(value // 2)


def annexb_nal_units(data: bytes) -> list[bytes]:
    starts = [match for match in re.finditer(b"\x00\x00\x01", data)]
    units: list[bytes] = []
    for index, match in enumerate(starts):
        start = match.end()
        if start < len(data) and start >= 4 and data[start - 4] == 0:
            pass
        end = starts[index + 1].start() if index + 1 < len(starts) else len(data)
        unit = data[start:end].rstrip(b"\x00")
        if unit:
            units.append(unit)
    return units


def remove_emulation_prevention(data: bytes) -> bytes:
    output = bytearray()
    zero_count = 0
    for byte in data:
        if zero_count >= 2 and byte == 3:
            zero_count = 0
            continue
        output.append(byte)
        zero_count = zero_count + 1 if byte == 0 else 0
    return bytes(output)


def skip_h264_scaling_list(reader: BitReader, size: int) -> None:
    last_scale = 8
    next_scale = 8
    for index in range(size):
        if next_scale != 0:
            next_scale = (last_scale + reader.signed_exp_golomb() + 256) % 256
        last_scale = next_scale if next_scale != 0 else last_scale


def parse_h264_sps_resolution(payloads: list[bytes]) -> ResolutionEvidence:
    high_profiles = {44, 83, 86, 100, 110, 118, 122, 128, 134, 135, 138, 139, 144, 244}
    prepared = [avcc_to_annexb(payload) for payload in payloads]
    candidates = prepared + ([b"".join(prepared)] if len(prepared) > 1 else [])
    for sample_index, data in enumerate(candidates):
        for nal in annexb_nal_units(data):
            if not nal or nal[0] & 0x1F != 7:
                continue
            try:
                reader = BitReader(remove_emulation_prevention(nal[1:]))
                profile_idc = reader.read(8)
                reader.read(8)
                reader.read(8)
                reader.unsigned_exp_golomb()
                chroma_format_idc = 1
                separate_colour_plane_flag = 0
                if profile_idc in high_profiles:
                    chroma_format_idc = reader.unsigned_exp_golomb()
                    if chroma_format_idc == 3:
                        separate_colour_plane_flag = reader.read()
                    reader.unsigned_exp_golomb()
                    reader.unsigned_exp_golomb()
                    reader.read()
                    if reader.read():
                        list_count = 8 if chroma_format_idc != 3 else 12
                        for index in range(list_count):
                            if reader.read():
                                skip_h264_scaling_list(reader, 16 if index < 6 else 64)
                reader.unsigned_exp_golomb()
                pic_order_cnt_type = reader.unsigned_exp_golomb()
                if pic_order_cnt_type == 0:
                    reader.unsigned_exp_golomb()
                elif pic_order_cnt_type == 1:
                    reader.read()
                    reader.signed_exp_golomb()
                    reader.signed_exp_golomb()
                    for _ in range(reader.unsigned_exp_golomb()):
                        reader.signed_exp_golomb()
                reader.unsigned_exp_golomb()
                reader.read()
                width_mbs = reader.unsigned_exp_golomb() + 1
                height_map_units = reader.unsigned_exp_golomb() + 1
                frame_mbs_only = reader.read()
                if not frame_mbs_only:
                    reader.read()
                reader.read()
                crop_left = crop_right = crop_top = crop_bottom = 0
                if reader.read():
                    crop_left = reader.unsigned_exp_golomb()
                    crop_right = reader.unsigned_exp_golomb()
                    crop_top = reader.unsigned_exp_golomb()
                    crop_bottom = reader.unsigned_exp_golomb()
                chroma_array_type = 0 if separate_colour_plane_flag else chroma_format_idc
                sub_width_c = 1 if chroma_array_type in {0, 3} else 2
                sub_height_c = 2 if chroma_array_type == 1 else 1
                crop_unit_x = 1 if chroma_array_type == 0 else sub_width_c
                crop_unit_y = (2 - frame_mbs_only) * (
                    1 if chroma_array_type == 0 else sub_height_c
                )
                resolution = sensible_resolution(
                    width_mbs * 16 - (crop_left + crop_right) * crop_unit_x,
                    (2 - frame_mbs_only) * height_map_units * 16
                    - (crop_top + crop_bottom) * crop_unit_y,
                )
                if resolution:
                    return ResolutionEvidence(
                        resolution,
                        "H264 SPS parser",
                        "high",
                        (
                            f"sample={sample_index + 1}"
                            if sample_index < len(prepared)
                            else f"joined_samples={len(prepared)}"
                        ),
                    )
            except ValueError:
                continue
    return ResolutionEvidence(None, "H264 SPS parser", "none", "SPS not found or truncated")


def ffprobe_resolution(payloads: list[bytes], data_format: str) -> ResolutionEvidence:
    executable = shutil.which("ffprobe")
    if not executable:
        return ResolutionEvidence(None, "ffprobe", "none", "ffprobe unavailable")
    lowered = data_format.lower()
    if "265" in lowered or "hevc" in lowered:
        demuxer, suffix = "hevc", ".h265"
    elif "264" in lowered or not lowered:
        demuxer, suffix = "h264", ".h264"
    else:
        return ResolutionEvidence(None, "ffprobe", "none", f"unsupported codec={data_format}")
    prepared = [avcc_to_annexb(item) for item in payloads]
    temp_path = ""
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as stream:
            temp_path = stream.name
            for item in prepared:
                stream.write(item)
        completed = subprocess.run(
            [
                executable, "-v", "error", "-f", demuxer,
                "-select_streams", "v:0",
                "-show_entries", "stream=width,height",
                "-of", "json", temp_path,
            ],
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )
        parsed = json.loads(completed.stdout or "{}")
        for stream_info in parsed.get("streams", []):
            resolution = sensible_resolution(stream_info.get("width"), stream_info.get("height"))
            if resolution:
                return ResolutionEvidence(
                    resolution,
                    f"{demuxer.upper()} SPS via ffprobe",
                    "high",
                    f"samples={len(payloads)}",
                )
        detail = completed.stderr.strip().splitlines()[-1] if completed.stderr.strip() else "no video dimensions"
        return ResolutionEvidence(
            None,
            "ffprobe",
            "none",
            f"returncode={completed.returncode}",
            error=detail,
        )
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        return ResolutionEvidence(None, "ffprobe", "none", error=str(exc))
    finally:
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def probe_payload_resolution(evidence: TopicEvidence) -> ResolutionEvidence:
    for index, payload in enumerate(evidence.sample_payloads):
        resolution = image_header_resolution(payload)
        if resolution:
            image_type = "PNG" if payload.startswith(b"\x89PNG") else "JPEG"
            return ResolutionEvidence(resolution, f"{image_type} header", "high", f"sample={index + 1}")
    codec = evidence.format
    if codec == "-":
        codec = evidence.metadata.get("payload_encoding", "")
    if "h264" in codec.lower():
        parsed = parse_h264_sps_resolution(evidence.sample_payloads)
        if parsed.value:
            return parsed
        probed = ffprobe_resolution(evidence.sample_payloads, codec)
        return probed if probed.value else parsed
    if any(token in codec.lower() for token in ("h265", "hevc")):
        return ffprobe_resolution(evidence.sample_payloads, codec)
    return ResolutionEvidence(None, "payload probe", "none", f"format={codec or '-'}")


def load_depth_codec_profiles(
    path: Path | None = None,
) -> tuple[dict[str, dict[str, Any]], str | None]:
    profile_path = path or Path(__file__).resolve().with_name(DEFAULT_DEPTH_PROFILE_FILE)
    try:
        content = json.loads(profile_path.read_text(encoding="utf-8"))
        raw_profiles = content.get("profiles", content)
        if not isinstance(raw_profiles, dict):
            raise ValueError("root must be an object or contain a profiles object")
        profiles: dict[str, dict[str, Any]] = {}
        for codec, value in raw_profiles.items():
            if not isinstance(value, dict):
                continue
            resolution = sensible_resolution(value.get("width"), value.get("height"))
            if resolution is None:
                continue
            profiles[str(codec).strip().lower()] = {
                "width": resolution[0],
                "height": resolution[1],
                "confidence": str(value.get("confidence", "medium")),
                "description": str(value.get("description", "")),
            }
        return profiles, None
    except FileNotFoundError:
        return {}, f"profile file not found: {profile_path}"
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return {}, f"invalid profile file {profile_path}: {exc}"


def depth_codec_name(evidence: TopicEvidence) -> str:
    values = (
        evidence.format,
        evidence.metadata.get("payload_encoding", ""),
        evidence.metadata.get("codec", ""),
        evidence.metadata.get("format", ""),
    )
    for value in values:
        normalized = str(value).strip()
        if normalized and normalized != "-":
            return normalized
    return "-"


def best_auxiliary_resolution(
    topic: str,
    frame_id: str,
    resolutions: dict[str, tuple[int, int]],
) -> tuple[str | None, tuple[int, int] | None]:
    if frame_id != "-" and frame_id in resolutions:
        return frame_id, resolutions[frame_id]
    normalized_topic = normalize_camera_topic(topic)
    topic_parts = normalized_topic.strip("/").split("/")
    best_topic: str | None = None
    best_value: tuple[int, int] | None = None
    best_score = 0
    for candidate_topic, candidate_value in resolution_candidates(resolutions):
        candidate_parts = normalize_camera_topic(candidate_topic).strip("/").split("/")
        score = 0
        for left, right in zip(topic_parts, candidate_parts):
            if left != right:
                break
            score += 1
        if score > best_score:
            best_topic = candidate_topic
            best_value = candidate_value
            best_score = score
    return best_topic, best_value


def resolve_depth_resolution(
    topic: str | None,
    evidence_by_topic: dict[str, TopicEvidence],
    resolutions: dict[str, tuple[int, int]],
    resolution_evidence: dict[str, ResolutionEvidence],
    profiles: dict[str, dict[str, Any]],
    profile_error: str | None,
) -> None:
    if topic is None:
        return
    evidence = evidence_by_topic[topic]

    source, auxiliary = best_auxiliary_resolution(topic, evidence.frame_id, resolutions)
    direct_evidence = resolution_evidence.get(topic)
    if auxiliary is not None:
        resolutions[topic] = auxiliary
        resolution_evidence[topic] = ResolutionEvidence(
            auxiliary,
            "camera_info",
            "high",
            f"matched={source}",
        )
        evidence.resolution = auxiliary
        return
    if topic in resolutions:
        value = resolutions[topic]
        source_name = "metadata"
        confidence = direct_evidence.confidence if direct_evidence else "high"
        detail = direct_evidence.detail if direct_evidence else "message/channel metadata"
        resolutions[topic] = value
        resolution_evidence[topic] = ResolutionEvidence(
            value,
            source_name,
            confidence,
            detail,
        )
        evidence.resolution = value
        return

    codec = depth_codec_name(evidence)
    profile = profiles.get(codec.lower())
    if profile is not None:
        value = (int(profile["width"]), int(profile["height"]))
        resolutions[topic] = value
        evidence.resolution = value
        detail_parts = [f"codec={codec}"]
        if profile.get("description"):
            detail_parts.append(str(profile["description"]))
        resolution_evidence[topic] = ResolutionEvidence(
            value,
            "codec_profile",
            str(profile.get("confidence", "medium")),
            ", ".join(detail_parts),
            inferred=True,
        )
        return

    detail = f"codec={codec}; no matching camera_info/metadata/codec profile"
    resolution_evidence[topic] = ResolutionEvidence(
        None,
        "unknown",
        "none",
        detail,
        error=profile_error or "",
    )


def is_video_topic(topic: str, schema_name: str | None) -> bool:
    lowered = topic.lower()
    return topic in VIDEO_TOPICS or (
        "video" in lowered and "depth" not in lowered
    ) or (schema_name or "").endswith("CompressedVideo")


def is_depth_topic(topic: str, schema_name: str | None) -> bool:
    lowered = topic.lower()
    return topic in DEPTH_TOPICS or "depth" in lowered or "Depth" in (schema_name or "")


def is_camera_info_topic(topic: str, decoded: Any | None) -> bool:
    return topic in CAMERA_INFO_TOPICS or "camera_info" in topic or "intrinsics" in topic


def is_imu_topic(topic: str, schema_name: str | None) -> bool:
    lowered = topic.lower()
    return topic in IMU_TOPICS or "imu" in lowered or "IMU" in (schema_name or "")


def analyze_mcap(
    path: Path,
    strict_resolution: bool = False,
    depth_profiles_path: Path | None = None,
) -> FileReport:
    decoder = DynamicProtobufDecoder()
    depth_profiles, depth_profile_error = load_depth_codec_profiles(depth_profiles_path)
    stats: dict[str, TopicStats] = {}
    schema_names: dict[str, str] = {}
    evidence_by_topic: dict[str, TopicEvidence] = {}
    resolutions: dict[str, tuple[int, int]] = {}
    resolution_evidence: dict[str, ResolutionEvidence] = {}
    formats: dict[str, str] = {}
    target_hz: dict[str, float] = {}
    depth_data_resolution: tuple[int, int] | None = None
    duration_s: float | None = None
    start_time_raw_s: int | None = None
    end_time_raw_s: int | None = None
    start_time_unix: int | None = None
    end_time_unix: int | None = None
    total_messages = 0
    expected_messages = 0
    processed_messages = 0
    last_progress = -1
    error: str | None = None

    try:
        with path.open("rb") as stream:
            reader = make_reader(stream)
            summary = reader.get_summary()
            if summary and summary.statistics:
                stat = summary.statistics
                duration_s = (stat.message_end_time - stat.message_start_time) / 1e9
                start_time_raw_s = raw_seconds_from_ns(stat.message_start_time)
                end_time_raw_s = raw_seconds_from_ns(stat.message_end_time)
                start_time_unix = unix_seconds_from_ns(stat.message_start_time)
                end_time_unix = unix_seconds_from_ns(stat.message_end_time)
                total_messages = int(stat.message_count)
                expected_messages = total_messages
            print("QA_PROGRESS 3 正在读取 MCAP 消息", flush=True)

            for schema, channel, raw_message in reader.iter_messages():
                processed_messages += 1
                if expected_messages and processed_messages % 500 == 0:
                    progress = min(
                        86,
                        3 + int(processed_messages / expected_messages * 83),
                    )
                    if progress >= last_progress + 2:
                        last_progress = progress
                        print(
                            f"QA_PROGRESS {progress} "
                            f"正在检查消息 {processed_messages:,}/{expected_messages:,}",
                            flush=True,
                        )
                topic = channel.topic
                decoded = decoder.decode(schema, raw_message.data)
                if decoded is None and (
                    "json" in (channel.message_encoding or "").lower()
                    or "json" in ((schema.encoding if schema else "") or "").lower()
                ):
                    decoded = decode_json_payload(raw_message.data)
                schema_name = schema.name if schema else None
                schema_names[topic] = schema_name or "-"
                topic_stats = stats.setdefault(topic, TopicStats(topic))
                topic_stats.add(
                    raw_message.log_time,
                    decoded,
                    len(raw_message.data),
                    publish_time=getattr(raw_message, "publish_time", None),
                    sequence=getattr(raw_message, "sequence", None),
                )
                evidence = evidence_by_topic.setdefault(
                    topic,
                    TopicEvidence(
                        topic=topic,
                        schema_name=schema_name or "-",
                        schema_encoding=(schema.encoding if schema else None) or "-",
                        message_encoding=channel.message_encoding or "-",
                        metadata={str(key): str(value) for key, value in (channel.metadata or {}).items()},
                    ),
                )
                evidence.field_names.update(decoded_field_names(decoded))
                if decoded is not None:
                    evidence.decoded_messages += 1
                metadata_resolution = extract_resolution_fields(evidence.metadata)
                if metadata_resolution and topic not in resolutions:
                    evidence.resolution = metadata_resolution
                    resolutions[topic] = metadata_resolution
                    resolution_evidence[topic] = ResolutionEvidence(
                        metadata_resolution,
                        "metadata",
                        "high",
                        "channel metadata width/height",
                    )

                expect_hz = header_expect_hz(decoded)
                if expect_hz is not None:
                    target_hz[topic] = expect_hz

                data_format = decoded_value(decoded, "format", "encoding", "codec")
                if data_format:
                    formats[topic] = str(data_format)
                    evidence.format = str(data_format)
                frame_id = extract_frame_id(decoded)
                if frame_id != "-":
                    evidence.frame_id = frame_id

                field_resolution = extract_resolution_fields(decoded)
                if field_resolution:
                    evidence.resolution = field_resolution
                    resolutions.setdefault(topic, field_resolution)
                    resolution_evidence.setdefault(
                        topic,
                        ResolutionEvidence(field_resolution, "message width/height fields", "high"),
                    )

                if (
                    "video" in topic.lower()
                    or "image" in topic.lower()
                    or "compressedvideo" in (schema_name or "").lower()
                    or data_format
                ):
                    evidence.add_payload(extract_binary_payload(decoded, raw_message.data))

                if (
                    decoded is not None
                    and is_camera_info_topic(topic, decoded)
                    and field_resolution is not None
                ):
                    resolution = field_resolution
                    resolutions[topic] = resolution
                    resolution_evidence[topic] = ResolutionEvidence(
                        resolution, "CameraInfo width/height", "high",
                    )
                    if frame_id != "-":
                        resolutions[str(frame_id)] = resolution
                    if topic.endswith("/camera_info"):
                        resolutions[topic.replace("/camera_info", "/video")] = resolution
                        resolutions[topic.replace("/camera_info", "/depth")] = resolution

                if decoded is not None and is_depth_topic(topic, schema_name) and hasattr(decoded, "data"):
                    depth_data_resolution = depth_data_resolution or infer_uint16_resolution(len(decoded.data))

                if is_camera_info_topic(topic, decoded):
                    fallback_resolution = fallback_camera_resolution(raw_message.data)
                    if fallback_resolution:
                        resolutions.setdefault(topic, fallback_resolution)
                        resolution_evidence.setdefault(
                            topic,
                            ResolutionEvidence(
                                fallback_resolution,
                                "protobuf CameraInfo fallback",
                                "medium",
                            ),
                        )
                        if topic.endswith("/camera_info"):
                            resolutions.setdefault(topic.replace("/camera_info", "/video"), fallback_resolution)
                            resolutions.setdefault(topic.replace("/camera_info", "/depth"), fallback_resolution)

                if is_depth_topic(topic, schema_name):
                    data_len = fallback_bytes_field_length(raw_message.data, 2)
                    if data_len is not None:
                        depth_data_resolution = depth_data_resolution or infer_uint16_resolution(data_len)

        if total_messages == 0:
            total_messages = sum(item.count for item in stats.values())
        print("QA_PROGRESS 88 正在核对分辨率与传感器主题", flush=True)
    except FileNotFoundError:
        error = "File not found"
    except PermissionError:
        error = "Permission denied"
    except McapError as exc:
        error = f"Invalid MCAP: {exc}"
    except Exception as exc:  # noqa: BLE001 - user-facing QA tool should not crash.
        error = f"Analysis failed: {exc}"

    for topic, evidence in evidence_by_topic.items():
        if topic in resolutions or not evidence.sample_payloads:
            continue
        probed = probe_payload_resolution(evidence)
        resolution_evidence[topic] = probed
        if probed.value:
            resolutions[topic] = probed.value
            evidence.resolution = probed.value

    selected, topic_candidates = discover_topics(stats, evidence_by_topic)
    video_topic = selected.get("RGB")
    video_stat = stats.get(video_topic) if video_topic else None
    depth_topic = selected.get("Depth")
    depth_stat = stats.get(depth_topic) if depth_topic else None
    imu_topic = selected.get("IMU")
    imu_stat = stats.get(imu_topic) if imu_topic else None

    for kind in ("RGB", "Gray"):
        topic = selected.get(kind)
        if not topic or topic in resolutions:
            continue
        frame_id = evidence_by_topic[topic].frame_id
        if frame_id in resolutions:
            resolutions[topic] = resolutions[frame_id]
            resolution_evidence[topic] = ResolutionEvidence(
                resolutions[frame_id],
                "matched CameraInfo frame_id",
                "high",
                f"frame_id={frame_id}",
            )
            continue
        matched_topic, matched_resolution = best_resolution_match(topic, resolutions)
        if matched_resolution:
            resolutions[topic] = matched_resolution
            resolution_evidence[topic] = ResolutionEvidence(
                matched_resolution,
                "matched CameraInfo/calibration",
                "medium",
                f"source={matched_topic}",
            )
            continue
        probed = probe_payload_resolution(evidence_by_topic[topic])
        resolution_evidence[topic] = probed
        if probed.value:
            resolutions[topic] = probed.value

    resolve_depth_resolution(
        depth_topic,
        evidence_by_topic,
        resolutions,
        resolution_evidence,
        depth_profiles,
        depth_profile_error,
    )

    if video_stat and video_stat.span_s is not None and video_stat.span_s > 0:
        duration_s = video_stat.span_s
        start_time_raw_s = video_stat.start_raw_s
        end_time_raw_s = video_stat.end_raw_s
        start_time_unix = video_stat.start_unix_s
        end_time_unix = video_stat.end_unix_s

    metrics = build_metric_rows(
        file_name=path.name,
        size_mb=path.stat().st_size / 1024 / 1024 if path.exists() else 0,
        duration_s=duration_s,
        stats=stats,
        schema_names=schema_names,
        resolutions=resolutions,
        formats=formats,
        target_hz=target_hz,
        depth_data_resolution=depth_data_resolution,
        selected=selected,
        resolution_evidence=resolution_evidence,
        strict_resolution=strict_resolution,
        error=error,
    )
    print("QA_PROGRESS 98 正在生成完整性检测报告", flush=True)
    return FileReport(
        path=str(path),
        file_name=path.name,
        file_size_mb=path.stat().st_size / 1024 / 1024 if path.exists() else 0,
        duration_s=duration_s,
        monotonic_duration_s=duration_s,
        start_time_raw_s=start_time_raw_s,
        end_time_raw_s=end_time_raw_s,
        start_time_unix=start_time_unix,
        end_time_unix=end_time_unix,
        video_start_time_raw_s=video_stat.start_raw_s if video_stat else None,
        video_end_time_raw_s=video_stat.end_raw_s if video_stat else None,
        video_start_time_unix=video_stat.start_unix_s if video_stat else None,
        video_end_time_unix=video_stat.end_unix_s if video_stat else None,
        total_messages=total_messages,
        topic_count=len(stats),
        total_payload_bytes=sum(item.payload_bytes for item in stats.values()),
        video_payload_bytes=video_stat.payload_bytes if video_stat else 0,
        depth_payload_bytes=depth_stat.payload_bytes if depth_stat else 0,
        imu_payload_bytes=imu_stat.payload_bytes if imu_stat else 0,
        frame_diagnostics=build_frame_diagnostics(video_topic, video_stat),
        sync_analysis=build_sync_analysis(stats, selected),
        metrics=metrics,
        topic_candidates=topic_candidates,
        error=error,
    )


def find_topic(
    stats: dict[str, TopicStats],
    schema_names: dict[str, str],
    predicate: Any,
) -> str | None:
    candidates = [topic for topic in stats if predicate(topic, schema_names.get(topic))]
    if not candidates:
        return None
    return max(candidates, key=lambda topic: stats[topic].count)


def build_metric_rows(
    file_name: str,
    size_mb: float,
    duration_s: float | None,
    stats: dict[str, TopicStats],
    schema_names: dict[str, str],
    resolutions: dict[str, tuple[int, int]],
    formats: dict[str, str],
    target_hz: dict[str, float],
    depth_data_resolution: tuple[int, int] | None,
    selected: dict[str, str | None],
    resolution_evidence: dict[str, ResolutionEvidence],
    strict_resolution: bool,
    error: str | None,
) -> list[MetricRow]:
    base = {
        "file_name": file_name,
        "file_size_mb": f"{size_mb:.1f}",
        "duration_s": fmt_float(duration_s, 3),
    }
    if error:
        return [MetricRow(**base, metric="File", topic="-", target="-", actual="-", result="FAIL", note=error)]

    rows: list[MetricRow] = []
    camera_topic = selected.get("RGB")
    camera_stat = stats.get(camera_topic) if camera_topic else None
    camera_actual = camera_stat.hz if camera_stat else None
    camera_target = select_preset_rate(camera_actual, PRESET_RGB_FPS_OPTIONS, DEFAULT_VIDEO_TARGET_FPS)
    camera_duration_s = camera_stat.span_s if camera_stat else None
    camera_expected_frames = expected_frame_count(camera_duration_s, camera_target)
    camera_res = resolutions.get(camera_topic or "") or camera_resolution(camera_topic, resolutions)
    camera_target_res = select_preset_resolution(
        camera_res,
        PRESET_RGB_RESOLUTIONS,
        PRESET_RGB_RESOLUTIONS[0],
    )
    rows.append(MetricRow(
        **base,
        metric="Camera FPS",
        topic=camera_topic or "-",
        target=fmt_float(camera_target),
        actual=fmt_float(camera_actual),
        result=fps_result(camera_actual, camera_target),
        note=topic_note(camera_stat, camera_target, formats.get(camera_topic or "")),
    ))
    rows.append(MetricRow(
        **base,
        metric="RGB 去前2秒平均FPS",
        topic=camera_topic or "-",
        target=fmt_float(camera_target),
        actual=fmt_float(camera_stat.post_warmup_hz if camera_stat else None),
        result=fps_result(camera_stat.post_warmup_hz if camera_stat else None, camera_target),
        note=post_warmup_rate_note(camera_stat),
    ))
    rows.append(MetricRow(
        **base,
        metric="RGB 帧数",
        topic=camera_topic or "-",
        target=fmt_int(camera_expected_frames),
        actual=fmt_int(camera_stat.count if camera_stat else None),
        result=efficiency_result(
            camera_stat.count if camera_stat else None,
            camera_expected_frames,
        ),
        note=frame_count_note(
            camera_stat.count if camera_stat else None,
            camera_expected_frames,
            camera_duration_s,
            camera_target,
        ),
    ))
    rows.append(MetricRow(
        **base,
        metric="Video start_time",
        topic=camera_topic or "-",
        target="-",
        actual=fmt_unix_with_datetime(camera_stat.start_raw_s if camera_stat else None),
        result="PASS" if camera_stat and camera_stat.start_raw_s is not None else "FAIL",
        note="first video timestamp; unix only if valid",
    ))
    rows.append(MetricRow(
        **base,
        metric="Video end_time",
        topic=camera_topic or "-",
        target="-",
        actual=fmt_unix_with_datetime(camera_stat.end_raw_s if camera_stat else None),
        result="PASS" if camera_stat and camera_stat.end_raw_s is not None else "FAIL",
        note="last video timestamp; unix only if valid",
    ))
    rows.append(MetricRow(
        **base,
        metric="Camera 分辨率",
        topic=camera_info_topic(camera_topic, resolutions),
        target=resolution_text(camera_target_res),
        actual=resolution_text(camera_res),
        result=resolution_result(camera_res, camera_target_res, strict=strict_resolution),
        note=resolution_note(camera_topic, resolution_evidence, camera_res),
    ))

    gray_topic = selected.get("Gray")
    if gray_topic:
        gray_stat = stats.get(gray_topic)
        gray_res = resolutions.get(gray_topic)
        gray_target = DEFAULT_VIDEO_TARGET_FPS
        gray_expected_frames = expected_frame_count(
            gray_stat.span_s if gray_stat else None,
            gray_target,
        )
        gray_target_res = select_preset_resolution(
            gray_res,
            PRESET_RGB_RESOLUTIONS,
            PRESET_RGB_RESOLUTIONS[0],
        )
        rows.append(MetricRow(
            **base,
            metric="Gray FPS",
            topic=gray_topic,
            target=fmt_float(gray_target),
            actual=fmt_float(gray_stat.hz if gray_stat else None),
            result=fps_result(
                gray_stat.hz if gray_stat else None,
                gray_target,
                optional=True,
            ),
            note=topic_note(gray_stat, gray_target, formats.get(gray_topic)),
        ))
        rows.append(MetricRow(
            **base,
            metric="Gray 帧数",
            topic=gray_topic,
            target=fmt_int(gray_expected_frames),
            actual=fmt_int(gray_stat.count if gray_stat else None),
            result=efficiency_result(
                gray_stat.count if gray_stat else None,
                gray_expected_frames,
                optional=True,
            ),
            note=frame_count_note(
                gray_stat.count if gray_stat else None,
                gray_expected_frames,
                gray_stat.span_s if gray_stat else None,
                gray_target,
            ),
        ))
        rows.append(MetricRow(
            **base,
            metric="Gray 分辨率",
            topic=gray_topic,
            target=resolution_text(gray_target_res),
            actual=resolution_text(gray_res),
            result=resolution_result(gray_res, gray_target_res, optional=True),
            note=resolution_note(gray_topic, resolution_evidence, gray_res),
        ))

    imu_topic = selected.get("IMU")
    imu_stat = stats.get(imu_topic) if imu_topic else None
    imu_actual = imu_stat.hz if imu_stat else None
    imu_target = select_preset_rate(imu_actual, PRESET_IMU_HZ_OPTIONS, PRESET_IMU_HZ_OPTIONS[0])
    rows.append(MetricRow(
        **base,
        metric="IMU Hz",
        topic=imu_topic or "-",
        target=fmt_float(imu_target),
        actual=fmt_float(imu_actual),
        result=imu_result(imu_actual, imu_target),
        note=topic_note(imu_stat, imu_target),
    ))
    rows.append(MetricRow(
        **base,
        metric="IMU 去前2秒平均Hz",
        topic=imu_topic or "-",
        target=fmt_float(imu_target),
        actual=fmt_float(imu_stat.post_warmup_hz if imu_stat else None),
        result=imu_result(imu_stat.post_warmup_hz if imu_stat else None, imu_target),
        note=post_warmup_rate_note(imu_stat, "samples"),
    ))
    rows.append(MetricRow(
        **base,
        metric="Gyro Hz",
        topic=imu_topic or "-",
        target=fmt_float(imu_target),
        actual=fmt_float(imu_actual),
        result=imu_result(imu_actual, imu_target),
        note="same IMU messages",
    ))
    rows.append(MetricRow(
        **base,
        metric="Accel Hz",
        topic=imu_topic or "-",
        target=fmt_float(imu_target),
        actual=fmt_float(imu_actual),
        result=imu_result(imu_actual, imu_target),
        note="same IMU messages",
    ))

    depth_topic = selected.get("Depth")
    depth_stat = stats.get(depth_topic) if depth_topic else None
    depth_actual = depth_stat.hz if depth_stat else None
    depth_target = select_preset_rate(depth_actual, PRESET_DEPTH_FPS_OPTIONS, DEFAULT_VIDEO_TARGET_FPS)
    depth_duration_s = depth_stat.span_s if depth_stat else None
    depth_expected_frames = expected_frame_count(depth_duration_s, depth_target)
    depth_actual_res = resolutions.get(depth_topic or "")
    depth_target_res = select_preset_resolution(
        depth_actual_res,
        PRESET_DEPTH_RESOLUTIONS,
        PRESET_DEPTH_RESOLUTIONS[0],
    )
    rows.append(MetricRow(
        **base,
        metric="Depth FPS",
        topic=depth_topic or "-",
        target=fmt_float(depth_target),
        actual=fmt_float(depth_actual),
        result=fps_result(depth_actual, depth_target, optional=True),
        note=topic_note(depth_stat, depth_target),
    ))
    rows.append(MetricRow(
        **base,
        metric="Depth 去前2秒平均FPS",
        topic=depth_topic or "-",
        target=fmt_float(depth_target),
        actual=fmt_float(depth_stat.post_warmup_hz if depth_stat else None),
        result=fps_result(
            depth_stat.post_warmup_hz if depth_stat else None,
            depth_target,
            optional=True,
        ),
        note=post_warmup_rate_note(depth_stat),
    ))
    rows.append(MetricRow(
        **base,
        metric="Depth 帧数",
        topic=depth_topic or "-",
        target=fmt_int(depth_expected_frames),
        actual=fmt_int(depth_stat.count if depth_stat else None),
        result=efficiency_result(
            depth_stat.count if depth_stat else None,
            depth_expected_frames,
            optional=True,
        ),
        note=frame_count_note(
            depth_stat.count if depth_stat else None,
            depth_expected_frames,
            depth_duration_s,
            depth_target,
        ),
    ))
    rows.append(MetricRow(
        **base,
        metric="Depth 分辨率",
        topic=depth_topic or "-",
        target=resolution_text(depth_target_res),
        actual=resolution_text(depth_actual_res),
        result=resolution_result(
            depth_actual_res,
            depth_target_res,
            optional=depth_topic is None,
        ),
        note=resolution_note(
            depth_topic,
            resolution_evidence,
            depth_actual_res,
            optional=depth_topic is None,
        ),
    ))
    return rows


def resolution_note(
    topic: str | None,
    evidence_by_topic: dict[str, ResolutionEvidence],
    resolution: tuple[int, int] | None,
    optional: bool = False,
) -> str:
    evidence = evidence_by_topic.get(topic or "")
    if evidence is not None:
        source_key = evidence.source.lower().replace(" ", "_")
        camera_info_present = (
            "camerainfo" in source_key
            or "camera_info" in source_key
            or "calibration" in source_key
        )
        parts = [
            f"resolution={resolution_text(resolution)}",
            f"resolution_source={source_key}",
            f"confidence={evidence.confidence}",
            f"inferred={str(evidence.inferred).lower()}",
            f"camera_info={str(camera_info_present).lower()}",
        ]
        if evidence.detail:
            parts.append(evidence.detail)
        if evidence.error:
            parts.append(f"error={evidence.error}")
        if (
            resolution is not None
            and topic is not None
            and "side_by_side" in topic.lower()
            and resolution[0] % 2 == 0
        ):
            parts.append(
                f"mono_estimate={resolution[0] // 2}x{resolution[1]}, mono_inferred=true"
            )
        return ", ".join(parts)
    if resolution:
        return "resolution_source=camera_info, confidence=medium, inferred=false"
    if optional and topic is None:
        return "resolution_source=unknown, optional stream missing"
    return (
        "resolution=-, resolution_source=unknown, confidence=none, inferred=false, "
        "camera_info=false"
    )


def topic_note(stat: TopicStats | None, target_hz: float | None, data_format: str | None = None) -> str:
    if stat is None:
        return "topic missing"
    parts = [f"messages={stat.count}"]
    if data_format:
        parts.append(f"format={data_format}")
    drops = stat.drop_count(target_hz)
    if drops:
        parts.append(f"drops={drops}")
    max_gap = stat.max_gap_ms()
    if max_gap is not None:
        parts.append(f"max_gap={max_gap:.1f}ms")
    if stat.invalid_timestamps:
        parts.append(f"invalid_ts={stat.invalid_timestamps}")
    if stat.duplicate_messages:
        parts.append(f"duplicates={stat.duplicate_messages}")
    if stat.intervals_seen > len(stat.intervals_ns):
        parts.append(f"interval_sample={len(stat.intervals_ns)}/{stat.intervals_seen}")
    return ", ".join(parts)


def normalize_camera_topic(topic: str) -> str:
    normalized = topic
    for suffix in (
        "/camera_info",
        "/intrinsics",
        "/video",
        "/image",
        "/compressed",
    ):
        if normalized.endswith(suffix):
            normalized = normalized[: -len(suffix)]
    normalized = normalized.replace("_video", "")
    normalized = normalized.replace("_camera_info", "")
    normalized = normalized.replace("_intrinsics", "")
    return normalized


def resolution_candidates(resolutions: dict[str, tuple[int, int]]) -> list[tuple[str, tuple[int, int]]]:
    return [
        (topic, value)
        for topic, value in resolutions.items()
        if "/" in topic and ("camera_info" in topic or "intrinsics" in topic)
    ]


def best_resolution_match(
    topic: str | None,
    resolutions: dict[str, tuple[int, int]],
) -> tuple[str | None, tuple[int, int] | None]:
    if topic is None:
        return None, None
    if topic in resolutions:
        return topic, resolutions[topic]
    if topic.startswith("/ego/camera/"):
        camera_id = topic.rsplit("/", 1)[-1]
        ego_topic = f"/ego/camera/{camera_id}/intrinsics"
        ego_res = resolutions.get(f"cam{camera_id}") or resolutions.get(ego_topic)
        if ego_res is not None:
            return ego_topic, ego_res

    normalized_topic = normalize_camera_topic(topic)
    topic_parts = normalized_topic.strip("/").split("/")
    best_topic = None
    best_res = None
    best_score = -1

    for candidate_topic, candidate_res in resolution_candidates(resolutions):
        candidate_parts = normalize_camera_topic(candidate_topic).strip("/").split("/")
        score = 0
        for left, right in zip(topic_parts, candidate_parts):
            if left != right:
                break
            score += 1
        if score > best_score:
            best_score = score
            best_topic = candidate_topic
            best_res = candidate_res

    if best_score > 0:
        return best_topic, best_res
    return None, None


def camera_resolution(topic: str | None, resolutions: dict[str, tuple[int, int]]) -> tuple[int, int] | None:
    _, resolution = best_resolution_match(topic, resolutions)
    return resolution


def camera_info_topic(topic: str | None, resolutions: dict[str, tuple[int, int]]) -> str:
    matched_topic, _ = best_resolution_match(topic, resolutions)
    return matched_topic or "-"


def quality_summary_row(report: FileReport) -> dict[str, str]:
    metrics = {row.metric: row for row in report.metrics}
    camera_fps = metrics.get("Camera FPS")
    camera_res = metrics.get("Camera 分辨率")
    depth_fps = metrics.get("Depth FPS")
    depth_res = metrics.get("Depth 分辨率")
    imu_hz = metrics.get("IMU Hz")
    return {
        "文件名称": report.file_name,
        "大小MB": f"{report.file_size_mb:.1f}",
        "时长s": fmt_float(report.duration_s, 3),
        "消息数": str(report.total_messages),
        "Topic数": str(report.topic_count),
        "RGB目标": camera_fps.target if camera_fps else "-",
        "RGB实际": camera_fps.actual if camera_fps else "-",
        "RGB": camera_fps.result if camera_fps else "FAIL",
        "RGB分辨率": camera_res.actual if camera_res else "-",
        "Depth目标": depth_fps.target if depth_fps else "-",
        "Depth实际": depth_fps.actual if depth_fps else "-",
        "Depth": depth_fps.result if depth_fps else "FAIL",
        "Depth分辨率": depth_res.actual if depth_res else "-",
        "IMU目标": imu_hz.target if imu_hz else "-",
        "IMU实际": imu_hz.actual if imu_hz else "-",
        "IMU": imu_hz.result if imu_hz else "FAIL",
    }


def metric_efficiency_text(row: MetricRow | None) -> str:
    if row is None or row.actual == "-" or row.target == "-":
        return "-"
    try:
        expected = float(row.target)
        actual = float(row.actual)
    except ValueError:
        return "-"
    if expected <= 0:
        return "-"
    return f"{actual / expected * 100:.2f}%"


def frame_summary_row(report: FileReport) -> dict[str, str]:
    metrics = {row.metric: row for row in report.metrics}
    camera_fps = metrics.get("Camera FPS")
    rgb_frames = metrics.get("RGB 帧数")
    depth_fps = metrics.get("Depth FPS")
    depth_frames = metrics.get("Depth 帧数")
    return {
        "文件名称": report.file_name,
        "时长s": fmt_float(report.duration_s, 3),
        "RGB目标FPS": camera_fps.target if camera_fps else "-",
        "RGB理论帧": rgb_frames.target if rgb_frames else "-",
        "RGB实际帧": rgb_frames.actual if rgb_frames else "-",
        "RGB效率": metric_efficiency_text(rgb_frames),
        "RGB帧结果": rgb_frames.result if rgb_frames else "FAIL",
        "Depth目标FPS": depth_fps.target if depth_fps else "-",
        "Depth理论帧": depth_frames.target if depth_frames else "-",
        "Depth实际帧": depth_frames.actual if depth_frames else "-",
        "Depth效率": metric_efficiency_text(depth_frames),
        "Depth帧结果": depth_frames.result if depth_frames else "FAIL",
    }


def warmup_fps_summary_row(report: FileReport) -> dict[str, str]:
    metrics = {row.metric: row for row in report.metrics}
    rgb = metrics.get("RGB 去前2秒平均FPS")
    depth = metrics.get("Depth 去前2秒平均FPS")
    imu = metrics.get("IMU 去前2秒平均Hz")
    return {
        "文件名称": report.file_name,
        "RGB目标FPS": rgb.target if rgb else "30.00",
        "RGB去前2秒FPS": rgb.actual if rgb else "-",
        "RGB": rgb.result if rgb else "FAIL",
        "Depth目标FPS": depth.target if depth else "30.00",
        "Depth去前2秒FPS": depth.actual if depth else "-",
        "Depth": depth.result if depth else "FAIL",
        "IMU目标Hz": imu.target if imu else "-",
        "IMU去前2秒Hz": imu.actual if imu else "-",
        "IMU": imu.result if imu else "FAIL",
    }


def combined_metric_result(*rows: MetricRow | None) -> str:
    results = [row.result for row in rows if row is not None]
    if not results:
        return "FAIL"
    if "FAIL" in results:
        return "FAIL"
    if "CHECK" in results:
        return "CHECK"
    if all(result == "PASS" for result in results):
        return "PASS"
    return "N/A"


def final_test_summary_rows(report: FileReport) -> list[dict[str, str]]:
    metrics = {row.metric: row for row in report.metrics}
    camera_fps = metrics.get("Camera FPS")
    camera_warmup = metrics.get("RGB 去前2秒平均FPS")
    camera_frames = metrics.get("RGB 帧数")
    camera_res = metrics.get("Camera 分辨率")
    imu_hz = metrics.get("IMU Hz")
    imu_warmup = metrics.get("IMU 去前2秒平均Hz")
    depth_fps = metrics.get("Depth FPS")
    depth_warmup = metrics.get("Depth 去前2秒平均FPS")
    depth_frames = metrics.get("Depth 帧数")
    depth_res = metrics.get("Depth 分辨率")
    common = {
        "测试文件": report.file_name,
        "大小MB": f"{report.file_size_mb:.1f}",
        "时长s": fmt_float(report.duration_s, 3),
    }
    rows = [{
        **common,
        "测试项": "RGB",
        "目标频率": f"{camera_fps.target if camera_fps else '-'} FPS",
        "实际频率": f"{camera_fps.actual if camera_fps else '-'} FPS",
        "去前2秒": f"{camera_warmup.actual if camera_warmup else '-'} FPS",
        "帧数(实际/理论)": f"{camera_frames.actual if camera_frames else '-'}/{camera_frames.target if camera_frames else '-'}",
        "采集效率": metric_efficiency_text(camera_frames),
        "分辨率(实际/目标)": f"{camera_res.actual if camera_res else '-'} / {camera_res.target if camera_res else '-'}",
        "结果": combined_metric_result(camera_fps, camera_warmup, camera_frames, camera_res),
    }, {
        **common,
        "测试项": "IMU",
        "目标频率": f"{imu_hz.target if imu_hz else '-'} Hz",
        "实际频率": f"{imu_hz.actual if imu_hz else '-'} Hz",
        "去前2秒": f"{imu_warmup.actual if imu_warmup else '-'} Hz",
        "帧数(实际/理论)": "-",
        "采集效率": "-",
        "分辨率(实际/目标)": "-",
        "结果": combined_metric_result(imu_hz, imu_warmup),
    }]
    if depth_fps and depth_fps.actual != "-":
        rows.append({
            **common,
            "测试项": "Depth",
            "目标频率": f"{depth_fps.target} FPS",
            "实际频率": f"{depth_fps.actual} FPS",
            "去前2秒": f"{depth_warmup.actual if depth_warmup else '-'} FPS",
            "帧数(实际/理论)": f"{depth_frames.actual if depth_frames else '-'}/{depth_frames.target if depth_frames else '-'}",
            "采集效率": metric_efficiency_text(depth_frames),
            "分辨率(实际/目标)": f"{depth_res.actual if depth_res else '-'} / {depth_res.target if depth_res else '-'}",
            "结果": combined_metric_result(depth_fps, depth_warmup, depth_frames, depth_res),
        })
    component_results = [row["结果"] for row in rows]
    summary_result = (
        "FAIL" if "FAIL" in component_results
        else "CHECK" if "CHECK" in component_results
        else "PASS"
    )
    rows.append({
        **common,
        "测试项": "综合",
        "目标频率": "全部满足",
        "实际频率": "-",
        "去前2秒": "-",
        "帧数(实际/理论)": f"{camera_frames.actual if camera_frames else '-'}/{camera_frames.target if camera_frames else '-'}",
        "采集效率": metric_efficiency_text(camera_frames),
        "分辨率(实际/目标)": f"{camera_res.actual if camera_res else '-'} / {camera_res.target if camera_res else '-'}",
        "结果": summary_result,
    })
    return rows


def time_summary_row(report: FileReport) -> dict[str, str]:
    return {
        "文件名称": report.file_name,
        "时长s": fmt_float(report.duration_s, 3),
        "录制开始": fmt_unix_summary(report.start_time_raw_s),
        "录制结束": fmt_unix_summary(report.end_time_raw_s),
        "视频开始": fmt_unix_summary(report.video_start_time_raw_s),
        "视频结束": fmt_unix_summary(report.video_end_time_raw_s),
    }


def storage_summary_row(report: FileReport) -> dict[str, str]:
    return {
        "文件名称": report.file_name,
        "文件大小MB": f"{report.file_size_mb:.1f}",
        "消息载荷MB": f"{report.total_payload_bytes / 1024 / 1024:.3f}",
        "RGB占用": payload_size_text(report.video_payload_bytes, report.total_payload_bytes),
        "Depth占用": payload_size_text(report.depth_payload_bytes, report.total_payload_bytes),
        "IMU占用": payload_size_text(report.imu_payload_bytes, report.total_payload_bytes),
    }


def ansi_enabled() -> bool:
    return sys.stdout.isatty() and os.environ.get("NO_COLOR") is None and os.environ.get("TERM") != "dumb"


class Style:
    enabled = ansi_enabled()
    BOLD = "\033[1m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    RED = "\033[31m"
    CYAN = "\033[36m"
    WHITE = "\033[37m"
    RESET = "\033[0m"

    @classmethod
    def apply(cls, text: Any, *codes: str) -> str:
        value = str(text)
        if not cls.enabled or not codes:
            return value
        return "".join(codes) + value + cls.RESET


def color_for_result(result: str) -> str:
    if result == "PASS":
        return Style.GREEN
    if result == "CHECK":
        return Style.YELLOW
    if result == "FAIL":
        return Style.RED
    return Style.WHITE


def display_width(text: Any) -> int:
    width = 0
    for char in str(text):
        width += 2 if unicodedata.east_asian_width(char) in {"F", "W"} else 1
    return width


def pad(text: Any, width: int) -> str:
    value = str(text)
    return value + " " * max(0, width - display_width(value))


def truncate_display(text: Any, width: int) -> str:
    value = str(text)
    if display_width(value) <= width:
        return value
    if width <= 1:
        return "…"
    result = ""
    used = 0
    limit = width - 1
    for char in value:
        char_width = 2 if unicodedata.east_asian_width(char) in {"F", "W"} else 1
        if used + char_width > limit:
            break
        result += char
        used += char_width
    return result + "…"


def table_width(widths: dict[str, int], headers: list[str]) -> int:
    return sum(widths[header] + 2 for header in headers) + len(headers) + 1


def fit_widths(rows: list[dict[str, str]], headers: list[str]) -> dict[str, int]:
    widths = {
        header: max(display_width(header), *(display_width(row[header]) for row in rows))
        for header in headers
    }
    terminal_width = shutil.get_terminal_size((160, 24)).columns
    flexible_min = {
        "文件名": 14,
        "文件名称": 18,
        "Topic": 18,
        "备注": 18,
        "视频开始时间": 22,
        "视频结束时间": 22,
        "测试文件": 18,
        "实际值": 24,
        "预定值": 12,
        "分辨率(实际/目标)": 18,
        "Schema": 16,
        "判断依据": 24,
    }
    while table_width(widths, headers) > terminal_width:
        candidates = [
            header for header in headers
            if header in flexible_min and widths[header] > flexible_min[header]
        ]
        if not candidates:
            break
        widest = max(candidates, key=lambda header: widths[header])
        widths[widest] -= 1
    return widths


def style_cell(header: str, value: str) -> str:
    stripped = value.strip()
    if header in {"结果", "RGB", "Depth", "IMU", "RGB帧结果", "Depth帧结果"}:
        return Style.apply(value, color_for_result(stripped))
    if header == "Topic" and stripped != "-":
        return Style.apply(value, Style.CYAN)
    if header in {"文件名", "文件名称"}:
        return Style.apply(value, Style.WHITE)
    return value


def print_table(rows: list[dict[str, str]]) -> None:
    if not rows:
        return
    headers = list(rows[0].keys())
    widths = fit_widths(rows, headers)

    def divider(left: str, middle: str, right: str) -> str:
        return left + middle.join("─" * (widths[header] + 2) for header in headers) + right

    def line(values: dict[str, str]) -> str:
        cells = []
        for header in headers:
            raw_value = truncate_display(values[header], widths[header])
            cells.append(f" {style_cell(header, pad(raw_value, widths[header]))} ")
        return "│" + "│".join(cells) + "│"

    print(divider("┌", "┬", "┐"))
    print(line({header: header for header in headers}))
    print(divider("├", "┼", "┤"))
    for row in rows:
        print(line(row))
    print(divider("└", "┴", "┘"))


def metric_rows_for_table(report: FileReport) -> list[dict[str, str]]:
    return [
        {
            "文件名": row.file_name,
            "文件大小MB": row.file_size_mb,
            "文件时长s": row.duration_s,
            "指标": row.metric,
            "Topic": row.topic,
            "目标值": row.target,
            "实际值": row.actual,
            "结果": row.result,
            "备注": row.note,
        }
        for row in report.metrics
    ]


def topic_candidate_rows(report: FileReport, selected_only: bool = False) -> list[dict[str, str]]:
    candidates = [
        item
        for item in report.topic_candidates
        if item.selected or not selected_only
    ]
    return [
        {
            "文件名称": report.file_name,
            "类型": item.kind,
            "Topic": item.topic,
            "分数": str(item.score),
            "选择": "YES" if item.selected else "-",
            "消息数": str(item.message_count),
            "频率": fmt_float(item.hz),
            "Schema": item.schema_name,
            "Encoding": item.message_encoding,
            "Codec": item.media_format,
            "判断依据": "; ".join(item.reasons),
        }
        for item in sorted(candidates, key=lambda value: (value.kind, -value.score, value.topic))
    ]


def frame_diagnostic_rows(report: FileReport) -> list[dict[str, str]]:
    item = report.frame_diagnostics
    if item is None:
        return []
    expected = expected_frame_count(item.duration_s, DEFAULT_VIDEO_TARGET_FPS)
    efficiency = capture_efficiency(item.frame_count, expected)
    return [
        {"逐帧指标": "视频 Topic", "实际值": item.topic, "说明": "逐条 CompressedVideo 消息统计"},
        {"逐帧指标": "视频帧数", "实际值": str(item.frame_count), "说明": "每条视频消息按一帧"},
        {"逐帧指标": "视频持续时间", "实际值": f"{fmt_float(item.duration_s, 3)} s", "说明": "视频首末帧时间差"},
        {"逐帧指标": "平均帧率", "实际值": f"{fmt_float(item.average_fps, 3)} FPS", "说明": "全视频平均"},
        {"逐帧指标": "30FPS理论帧数", "实际值": fmt_int(expected), "说明": "持续时间 × 30"},
        {"逐帧指标": "采集效率", "实际值": "-" if efficiency is None else f"{efficiency:.2f}%", "说明": "实际帧数 / 理论帧数"},
        {"逐帧指标": "平均帧间隔", "实际值": f"{fmt_float(item.interval_mean_ms, 3)} ms", "说明": "理想值 33.333 ms"},
        {"逐帧指标": "帧间隔 P50", "实际值": f"{fmt_float(item.interval_p50_ms, 3)} ms", "说明": "中位数"},
        {"逐帧指标": "帧间隔 P95", "实际值": f"{fmt_float(item.interval_p95_ms, 3)} ms", "说明": "95% 帧间隔不超过此值"},
        {"逐帧指标": "帧间隔 P99", "实际值": f"{fmt_float(item.interval_p99_ms, 3)} ms", "说明": "99% 帧间隔不超过此值"},
        {"逐帧指标": "最大帧间隔", "实际值": f"{fmt_float(item.interval_max_ms, 3)} ms", "说明": "最大连续间隔"},
        {"逐帧指标": "正常间隔次数", "实际值": str(item.normal_interval_count), "说明": "28–36 ms"},
        {"逐帧指标": "双倍间隔次数", "实际值": str(item.double_interval_count), "说明": "55–80 ms，通常缺 1 帧"},
        {"逐帧指标": "大间隔次数", "实际值": str(item.large_interval_count), "说明": "≥80 ms，可能连续缺帧"},
        {"逐帧指标": "估算缺帧数", "实际值": str(item.estimated_missing_frames), "说明": "以 33.333 ms 周期估算"},
        {"逐帧指标": "首次缺帧位置", "实际值": "-" if item.first_drop_offset_s is None else f"{item.first_drop_offset_s:.3f} s", "说明": "相对视频第一帧"},
    ]


def print_frame_diagnostics(report: FileReport) -> None:
    rows = frame_diagnostic_rows(report)
    if not rows:
        print(Style.apply(f"逐帧诊断：{report.file_name}", Style.BOLD))
        print("未找到 RGB 视频 Topic。")
        return
    print(Style.apply(f"逐帧诊断：{report.file_name}", Style.BOLD))
    print_table(rows)


def print_test_summary(reports: list[FileReport]) -> None:
    rows = [row for report in reports for row in final_test_summary_rows(report)]
    print()
    print(Style.apply("最终测试总结（预定档位）", Style.BOLD))
    print_table(rows)
    print(
        "预定档位："
        f"RGB FPS={'/'.join(fmt_float(value) for value in PRESET_RGB_FPS_OPTIONS)}、"
        f"RGB分辨率={'/'.join(resolution_text(value) for value in PRESET_RGB_RESOLUTIONS)}、"
        f"IMU Hz={'/'.join(fmt_float(value) for value in PRESET_IMU_HZ_OPTIONS)}、"
        f"Depth FPS={'/'.join(fmt_float(value) for value in PRESET_DEPTH_FPS_OPTIONS)}、"
        f"Depth分辨率={'/'.join(resolution_text(value) for value in PRESET_DEPTH_RESOLUTIONS)}"
    )
    print(
        f"验收阈值：RGB FPS≥{RGB_MIN_PASS_FPS:.2f}、"
        f"采集效率≥{CAPTURE_EFFICIENCY_MIN_PCT:.2f}%、"
        f"IMU与目标档位误差≤{IMU_MAX_ERROR_HZ:.2f} Hz；"
        "未采集的可选项目显示N/A，不影响综合结果。"
    )


def result_counts(rows: Iterable[dict[str, str]]) -> dict[str, int]:
    counts = {"PASS": 0, "CHECK": 0, "FAIL": 0}
    for row in rows:
        for key, value in row.items():
            if key in {"结果", "RGB", "Depth", "IMU", "RGB帧结果", "Depth帧结果"} and value in counts:
                counts[value] += 1
    return counts


def overall_result(counts: dict[str, int]) -> str:
    if counts["FAIL"] > 0:
        return "FAIL"
    if counts["CHECK"] > 0:
        return "CHECK"
    return "PASS"


def print_final_summary(rows: list[dict[str, str]], title: str = "Summary") -> None:
    counts = result_counts(rows)
    overall = overall_result(counts)
    print()
    print("═" * 60)
    print(Style.apply(title, Style.BOLD))
    print()
    print(f"PASS : {Style.apply(counts['PASS'], Style.GREEN)}")
    print(f"CHECK: {Style.apply(counts['CHECK'], Style.YELLOW)}")
    print(f"FAIL : {Style.apply(counts['FAIL'], Style.RED)}")
    print()
    print(Style.apply("Overall Result", Style.BOLD))
    print()
    print(Style.apply(overall, color_for_result(overall), Style.BOLD))
    print("═" * 60)


def print_single_report(report: FileReport, frame_detail: bool = False) -> None:
    rows = metric_rows_for_table(report)
    print()
    print(Style.apply("MCAP 指标报告", Style.BOLD))
    print("═" * 60)
    print()
    print(f"文件名：{Style.apply(report.file_name, Style.WHITE)}")
    print(f"文件大小：{report.file_size_mb:.1f} MB")
    print(f"有效录制时长(视频)：{fmt_float(report.monotonic_duration_s, 3)} s")
    print(f"有效开始时间：{fmt_unix_with_datetime(report.start_time_unix) if report.start_time_unix is not None else '不可用'}")
    print(f"有效结束时间：{fmt_unix_with_datetime(report.end_time_unix) if report.end_time_unix is not None else '不可用'}")
    print(f"视频开始时间：{fmt_unix_with_datetime(report.video_start_time_raw_s)}")
    print(f"视频结束时间：{fmt_unix_with_datetime(report.video_end_time_raw_s)}")
    print(f"总消息数：{report.total_messages}")
    print(f"Topic 数：{report.topic_count}")
    print(f"消息载荷大小：{report.total_payload_bytes / 1024 / 1024:.3f} MB")
    print(f"RGB 消息占用：{payload_size_text(report.video_payload_bytes, report.total_payload_bytes)}")
    print(f"Depth 消息占用：{payload_size_text(report.depth_payload_bytes, report.total_payload_bytes)}")
    print(f"IMU 消息占用：{payload_size_text(report.imu_payload_bytes, report.total_payload_bytes)}")
    print("说明：占用按消息 data 载荷统计，不含 MCAP 元数据、索引和压缩块开销。")
    if report.error:
        print(f"错误：{report.error}")
    print()
    print(Style.apply("Topic 自动识别诊断", Style.BOLD))
    print_table(topic_candidate_rows(report))
    print()
    print_table(rows)
    if frame_detail:
        print()
        print_frame_diagnostics(report)
    print_final_summary(rows)
    print_test_summary([report])


def print_batch_report(reports: list[FileReport], frame_detail: bool = False) -> None:
    quality_rows = [quality_summary_row(report) for report in reports]
    frame_rows = [frame_summary_row(report) for report in reports]
    warmup_rows = [warmup_fps_summary_row(report) for report in reports]
    time_rows = [time_summary_row(report) for report in reports]
    storage_rows = [storage_summary_row(report) for report in reports]
    print()
    print(Style.apply("MCAP 多文件指标汇总", Style.BOLD))
    print("═" * 60)
    print()
    print(Style.apply("各文件选中的数据流", Style.BOLD))
    selected_rows = [row for report in reports for row in topic_candidate_rows(report, selected_only=True)]
    print_table(selected_rows)
    print()
    print(Style.apply("质量概览", Style.BOLD))
    print_table(quality_rows)
    print()
    print(Style.apply("帧数与采集效率", Style.BOLD))
    print_table(frame_rows)
    print("说明：理论帧数 = 对应 RGB/Depth Topic 持续时长 × 目标 FPS；采集效率 = 实际帧数 ÷ 理论帧数 × 100%。")
    print()
    print(Style.apply("去除开头2秒后的平均采集频率", Style.BOLD))
    print_table(warmup_rows)
    print()
    print(Style.apply("时间信息", Style.BOLD))
    print_table(time_rows)
    print()
    print(Style.apply("数据占用", Style.BOLD))
    print_table(storage_rows)
    print("说明：占用按消息 data 载荷统计，不含 MCAP 元数据、索引和压缩块开销。")
    if frame_detail:
        for report in reports:
            print()
            print_frame_diagnostics(report)
    print_final_summary(quality_rows + frame_rows + warmup_rows, "Batch Summary")
    print_test_summary(reports)


def collect_mcap_paths(args: list[str], recursive: bool = False) -> list[Path]:
    paths: list[Path] = []
    for arg in args or ["."]:
        path = Path(arg)
        if path.is_dir():
            pattern = "**/*.mcap" if recursive else "*.mcap"
            paths.extend(sorted(path.glob(pattern)))
        else:
            paths.append(path)
    return paths


def export_json(reports: list[FileReport], path: Path) -> None:
    path.write_text(
        json.dumps([asdict(report) for report in reports], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def export_csv(reports: list[FileReport], path: Path) -> None:
    rows = [quality_summary_row(report) for report in reports]
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def export_markdown(reports: list[FileReport], path: Path) -> None:
    rows = [quality_summary_row(report) for report in reports]
    if not rows:
        path.write_text("# MCAP QA Report\n\nNo records.\n", encoding="utf-8")
        return
    headers = list(rows[0].keys())
    lines = ["# MCAP QA Report", "", "| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * len(headers)) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(row[header] for header in headers) + " |")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_exports(reports: list[FileReport], args: argparse.Namespace) -> None:
    if not (args.json or args.csv or args.markdown):
        return
    stem = "mcap_qa_report" if len(reports) != 1 else Path(reports[0].file_name).stem + "_qa_report"
    if args.json:
        out = Path(stem + ".json")
        export_json(reports, out)
        print(f"Exported JSON: {out}")
    if args.csv:
        out = Path(stem + ".csv")
        export_csv(reports, out)
        print(f"Exported CSV: {out}")
    if args.markdown:
        out = Path(stem + ".md")
        export_markdown(reports, out)
        print(f"Exported Markdown: {out}")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Professional MCAP QA Analyzer for camera, depth and IMU recordings.",
    )
    parser.add_argument("paths", nargs="*", help="MCAP file(s) or folder(s) to analyze.")
    parser.add_argument("--recursive", action="store_true", help="Recursively scan folders for .mcap files.")
    parser.add_argument("--frame-detail", action="store_true", help="Print detailed per-frame interval diagnostics.")
    parser.add_argument("--json", action="store_true", help="Export report data as JSON.")
    parser.add_argument("--csv", action="store_true", help="Export batch summary as CSV.")
    parser.add_argument("--markdown", action="store_true", help="Export batch summary as Markdown.")
    parser.add_argument(
        "--strict-resolution",
        action="store_true",
        help="Treat unresolved required RGB resolution as FAIL instead of CHECK.",
    )
    parser.add_argument(
        "--depth-profiles",
        type=Path,
        help=(
            "Depth codec profile JSON path. Defaults to depth_codec_profiles.json "
            "next to the script."
        ),
    )
    parser.add_argument("--debug", action="store_true", help="Enable debug logging.")
    args = parser.parse_args(argv)
    return args


def configure_utf8_output() -> None:
    """Keep Chinese text and Unicode tables readable on Windows and Linux."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    configure_utf8_output()
    args = parse_args(argv or sys.argv[1:])
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.WARNING, format="%(levelname)s: %(message)s")
    paths = collect_mcap_paths(args.paths, args.recursive)
    if not paths:
        print("No .mcap files found.", file=sys.stderr)
        return 1

    reports: list[FileReport] = []
    for path in paths:
        if len(paths) > 1:
            print(f"Analyzing: {path.name}", file=sys.stderr)
        reports.append(analyze_mcap(
            path,
            strict_resolution=args.strict_resolution,
            depth_profiles_path=args.depth_profiles,
        ))

    if len(reports) == 1:
        print_single_report(reports[0], args.frame_detail)
    else:
        print_batch_report(reports, args.frame_detail)
    write_exports(reports, args)
    return 1 if any(report.error for report in reports) else 0


if __name__ == "__main__":
    raise SystemExit(main())
