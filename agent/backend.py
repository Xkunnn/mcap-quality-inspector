#!/usr/bin/env python3
"""Local-only API for queueing large MCAP conversion batches."""

from __future__ import annotations

import json
import os
import re
import shutil
import shlex
import subprocess
import sys
import threading
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from queue import Queue
from typing import Any

from fastapi import Body, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from backend.file_security import (
    SecurityValidationError,
    security_result_dict,
    validate_filename,
    validate_mcap,
)


APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("MCAP_WEB_DATA", APP_DIR / "web_data")).resolve()
JOBS_DIR = DATA_DIR / "jobs"
CONVERTER = Path(
    os.environ.get(
        "MCAP_CONVERTER",
        APP_DIR / "export_mcap_media.py",
    )
).resolve()
CONVERTER_PYTHON = Path(
    os.environ.get(
        "MCAP_CONVERTER_PYTHON",
        sys.executable,
    )
).expanduser()
ANALYZER = Path(
    os.environ.get("MCAP_ANALYZER", APP_DIR / "analyze_mcap_detail.py")
).resolve()
DEPTH_PROFILES = Path(
    os.environ.get("MCAP_DEPTH_PROFILES", APP_DIR / "depth_codec_profiles.json")
).resolve()
LEROBOT_CONVERTER = Path(
    os.environ.get("MCAP_LEROBOT_CONVERTER", APP_DIR / "mcap_to_lerobot.py")
).resolve()
CHUNK_SIZE = 8 * 1024 * 1024
DEFAULT_MAX_UPLOAD_BYTES = 20 * 1024**3
try:
    MAX_UPLOAD_BYTES = max(1, int(os.environ.get("MCAP_MAX_UPLOAD_BYTES", DEFAULT_MAX_UPLOAD_BYTES)))
except ValueError:
    MAX_UPLOAD_BYTES = DEFAULT_MAX_UPLOAD_BYTES
SYSTEM_MIN_DECODE_RATIO = 0.0

app = FastAPI(title="MCAP 数据处理工作台", version="2.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=(
        r"^https://(?:[a-z0-9-]+\.)*pages\.dev$"
        r"|^https://(?:[a-z0-9-]+\.)*vercel\.app$"
        r"|^http://(?:localhost|127\.0\.0\.1)(?::\d+)?$"
    ),
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    allow_private_network=True,
)

job_queue: Queue[str] = Queue()
job_lock = threading.Lock()
worker_started = False


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def clean_filename(name: str) -> str:
    name = Path(name or "upload.mcap").name
    name = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_", name)
    return name if name.lower().endswith(".mcap") else name + ".mcap"


def job_dir(job_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    return JOBS_DIR / job_id


def read_job(job_id: str) -> dict[str, Any]:
    path = job_dir(job_id) / "job.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail="任务不存在")
    return json.loads(path.read_text(encoding="utf-8"))


def write_job(job_id: str, data: dict[str, Any]) -> None:
    root = JOBS_DIR / job_id
    root.mkdir(parents=True, exist_ok=True)
    data["updated_at"] = utc_now()
    temporary = root / "job.json.tmp"
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(root / "job.json")


def update_job(job_id: str, **changes: Any) -> dict[str, Any]:
    with job_lock:
        data = read_job(job_id)
        data.update(changes)
        write_job(job_id, data)
        return data


def public_job(data: dict[str, Any]) -> dict[str, Any]:
    result = dict(data)
    result.pop("input_paths", None)
    result.pop("output_dir", None)
    return result


def unsafe_input_detail(filename: str, code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message, "filename": Path(filename).name}


def require_safe_inputs(data: dict[str, Any], inputs: list[Path]) -> None:
    security_by_name = {
        str(item.get("name") or ""): item.get("security") or {}
        for item in data.get("files", [])
    }
    for path in inputs:
        security = security_by_name.get(path.name, {})
        if security.get("status") != "PASS":
            raise HTTPException(
                status_code=409,
                detail=unsafe_input_detail(
                    path.name,
                    "UNSAFE_INPUT",
                    "文件未通过安全检查，禁止继续处理",
                ),
            )


def summarize_analysis(
    job_id: str, report: dict[str, Any], report_path: Path
) -> dict[str, Any]:
    metrics = report.get("metrics") or []
    counts = {"PASS": 0, "CHECK": 0, "FAIL": 0, "N/A": 0}
    for metric in metrics:
        result = str(metric.get("result") or "N/A").upper()
        counts[result if result in counts else "N/A"] += 1
    status = "FAIL" if counts["FAIL"] else "CHECK" if counts["CHECK"] else "PASS"
    frame = report.get("frame_diagnostics") or {}
    duration = float(frame.get("duration_s") or report.get("duration_s") or 0)
    frame_count = int(frame.get("frame_count") or 0)
    expected_frames = round(duration * 30) if duration > 0 else 0
    efficiency = frame_count / expected_frames * 100 if expected_frames else None
    metric_by_name = {
        str(item.get("metric")): item for item in metrics if item.get("metric")
    }
    candidates = report.get("topic_candidates") or []

    def sensor_summary(
        kind: str,
        rate_metric: str,
        resolution_metric: str | None,
        count_metric: str | None,
    ) -> dict[str, Any]:
        rate = metric_by_name.get(rate_metric) or {}
        resolution = metric_by_name.get(resolution_metric or "") or {}
        count_row = metric_by_name.get(count_metric or "") or {}
        candidate = next(
            (
                item
                for item in candidates
                if item.get("selected") and item.get("kind") == kind
            ),
            {},
        )
        results = [
            str(item.get("result") or "N/A").upper()
            for item in (rate, resolution, count_row)
            if item
        ]
        status_value = (
            "FAIL"
            if "FAIL" in results
            else "CHECK"
            if "CHECK" in results
            else "PASS"
            if "PASS" in results
            else "N/A"
        )
        return {
            "kind": kind,
            "status": status_value,
            "topic": candidate.get("topic") or rate.get("topic"),
            "format": candidate.get("media_format"),
            "rate": rate.get("actual"),
            "rate_target": rate.get("target"),
            "resolution": resolution.get("actual") if resolution else None,
            "resolution_target": resolution.get("target") if resolution else None,
            "count": candidate.get("message_count") or count_row.get("actual"),
            "rate_unit": "Hz" if kind == "IMU" else "FPS",
        }

    sensors = {
        "RGB": sensor_summary("RGB", "Camera FPS", "Camera 分辨率", "RGB 帧数"),
        "IMU": sensor_summary("IMU", "IMU Hz", None, None),
        "Depth": sensor_summary(
            "Depth", "Depth FPS", "Depth 分辨率", "Depth 帧数"
        ),
    }
    root = JOBS_DIR / job_id
    return {
        "status": "ERROR" if report.get("error") else status,
        "counts": counts,
        "file_size_mb": report.get("file_size_mb"),
        "duration_s": report.get("duration_s"),
        "total_messages": report.get("total_messages"),
        "topic_count": report.get("topic_count"),
        "total_payload_bytes": report.get("total_payload_bytes"),
        "video_payload_bytes": report.get("video_payload_bytes"),
        "depth_payload_bytes": report.get("depth_payload_bytes"),
        "imu_payload_bytes": report.get("imu_payload_bytes"),
        "start_time_unix": report.get("start_time_unix"),
        "end_time_unix": report.get("end_time_unix"),
        "capture_efficiency_pct": efficiency,
        "sensors": sensors,
        "frame_diagnostics": frame,
        "sync_analysis": report.get("sync_analysis"),
        "metrics": metrics,
        "selected_topics": [
            item for item in (report.get("topic_candidates") or []) if item.get("selected")
        ],
        "error": report.get("error"),
        "report_url": (
            f"/api/jobs/{job_id}/download/"
            f"{report_path.relative_to(root).as_posix()}"
        ),
    }


def run_mcap_analyses(
    job_id: str,
    input_paths: list[str],
    progress_min: int = 5,
    progress_max: int = 98,
) -> dict[str, dict[str, Any]]:
    root = JOBS_DIR / job_id
    analysis_root = root / "analysis"
    analysis_root.mkdir(parents=True, exist_ok=True)
    analyses: dict[str, dict[str, Any]] = {}
    total = max(1, len(input_paths))
    for index, input_path in enumerate(input_paths, start=1):
        source = Path(input_path)
        work_dir = analysis_root / f"{index:03d}_{clean_filename(source.name)}"
        shutil.rmtree(work_dir, ignore_errors=True)
        work_dir.mkdir(parents=True, exist_ok=True)
        log_path = work_dir / "analysis.log"
        command = [
            str(CONVERTER_PYTHON),
            "-u",
            str(ANALYZER),
            str(source),
            "--json",
            "--frame-detail",
        ]
        if DEPTH_PROFILES.is_file():
            command.extend(["--depth-profiles", str(DEPTH_PROFILES)])
        try:
            update_job(
                job_id,
                progress=progress_min
                + int((index - 1) / total * (progress_max - progress_min)),
                message=f"正在检测 {source.name}（{index}/{total}）",
            )
            process = subprocess.Popen(
                command,
                cwd=work_dir,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            log_lines: list[str] = []
            assert process.stdout is not None
            with log_path.open("w", encoding="utf-8") as log:
                for line in process.stdout:
                    log.write(line)
                    log.flush()
                    log_lines.append(line)
                    if line.startswith("QA_PROGRESS "):
                        parts = line.strip().split(" ", 2)
                        try:
                            file_progress = max(0, min(100, int(parts[1])))
                        except (ValueError, IndexError):
                            continue
                        overall = ((index - 1) + file_progress / 100) / total
                        progress = progress_min + int(
                            overall * (progress_max - progress_min)
                        )
                        message = (
                            parts[2] if len(parts) > 2 else "正在检测 MCAP"
                        )
                        update_job(
                            job_id,
                            progress=min(progress_max, progress),
                            message=message,
                        )
            return_code = process.wait()
            candidates = sorted(work_dir.glob("*_qa_report.json"))
            if return_code != 0 or not candidates:
                detail = "".join(log_lines).strip()[-500:]
                raise RuntimeError(detail or f"检测脚本退出码 {return_code}")
            raw = json.loads(candidates[0].read_text(encoding="utf-8"))
            report = raw[0] if isinstance(raw, list) and raw else raw
            if not isinstance(report, dict):
                raise ValueError("检测报告格式无效")
            analyses[source.name] = summarize_analysis(
                job_id, report, candidates[0]
            )
        except Exception as exc:
            analyses[source.name] = {
                "status": "ERROR",
                "counts": {"PASS": 0, "CHECK": 0, "FAIL": 0, "N/A": 0},
                "metrics": [],
                "selected_topics": [],
                "frame_diagnostics": {},
                "error": f"{type(exc).__name__}: {exc}",
            }
    return analyses


def collect_results(
    job_id: str,
    output_dir: Path,
    analyses: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    root = JOBS_DIR / job_id
    for report_path in sorted(output_dir.rglob("report.json")):
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for stream in report.get("streams", []):
            mp4 = Path(stream.get("mp4") or "")
            if not mp4.is_file():
                continue
            quality = stream.get("visual_quality") or {}
            source = Path(report.get("mcap", "unknown.mcap")).name
            source_frames = int(stream.get("source_frame_count") or 0)
            validated_frames = int(stream.get("validated_frame_count") or 0)
            missing_frames = max(0, source_frames - validated_frames)
            completeness_pct = (
                validated_frames / source_frames * 100.0
                if source_frames else None
            )
            data_impact = (
                "仅生成的 MP4 预览缺少少量画面；原始 MCAP、传感器数据和质量检测结果不受影响。"
                if missing_frames
                else "MP4 帧完整；原始 MCAP 和检测数据不受转换影响。"
            )
            results.append(
                {
                    "source": source,
                    "name": mp4.name,
                    "topic": stream.get("topic_name"),
                    "codec": stream.get("codec"),
                    "width": stream.get("width"),
                    "height": stream.get("height"),
                    "frames": validated_frames,
                    "source_frames": source_frames,
                    "missing_frames": missing_frames,
                    "completeness_pct": completeness_pct,
                    "conversion_warning": stream.get("validation_warning"),
                    "data_impact": data_impact,
                    "fps": stream.get("fps"),
                    "blur_score": quality.get("blur_score"),
                    "crop_applied": bool(stream.get("crop_applied")),
                    "method": stream.get("export_method"),
                    "size": mp4.stat().st_size,
                    "view_url": f"/api/jobs/{job_id}/view/{mp4.relative_to(root).as_posix()}",
                    "download_url": f"/api/jobs/{job_id}/download/{mp4.relative_to(root).as_posix()}",
                    "report_url": f"/api/jobs/{job_id}/download/{report_path.relative_to(root).as_posix()}",
                    "analysis": (analyses or {}).get(source),
                }
            )
    represented_sources = {str(item.get("source") or "") for item in results}
    for source, analysis in (analyses or {}).items():
        if source in represented_sources:
            continue
        results.append(
            {
                "source": source,
                "name": source,
                "size": 0,
                "view_url": None,
                "download_url": "",
                "report_url": analysis.get("report_url") or "",
                "analysis": analysis,
                "analysis_only": True,
            }
        )
    return results


def archive_directory(source: Path, destination: Path) -> None:
    temporary = destination.with_suffix(".zip.tmp")
    temporary.unlink(missing_ok=True)
    with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_STORED) as archive:
        for path in sorted(source.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(source.parent))
    temporary.replace(destination)


def lerobot_result(job_id: str, source: Path, dataset_dir: Path) -> dict[str, Any]:
    root = JOBS_DIR / job_id
    info_path = dataset_dir / "meta" / "info.json"
    info = json.loads(info_path.read_text(encoding="utf-8"))
    videos = sorted((dataset_dir / "videos").rglob("*.mp4"))
    archive_path = dataset_dir.with_suffix(".zip")
    archive_directory(dataset_dir, archive_path)
    return {
        "source": source.name,
        "name": dataset_dir.name,
        "version": info.get("codebase_version", "v3.0"),
        "robot_type": info.get("robot_type"),
        "fps": info.get("fps"),
        "episodes": info.get("total_episodes", 0),
        "frames": info.get("total_frames", 0),
        "completeness_pct": info.get("video_frame_completeness_pct"),
        "data_size_mb": info.get("data_files_size_in_mb", 0),
        "video_size_mb": info.get("video_files_size_in_mb", 0),
        "archive_size": archive_path.stat().st_size,
        "download_url": (
            f"/api/jobs/{job_id}/download/"
            f"{archive_path.relative_to(root).as_posix()}"
        ),
        "info_url": (
            f"/api/jobs/{job_id}/download/{info_path.relative_to(root).as_posix()}"
        ),
        "preview_url": (
            f"/api/jobs/{job_id}/view/{videos[0].relative_to(root).as_posix()}"
            if videos
            else None
        ),
    }


def run_lerobot_exports(
    job_id: str,
    input_paths: list[str],
    fps: float,
    progress_min: int = 5,
    progress_max: int = 98,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    root = JOBS_DIR / job_id
    output_root = root / "lerobot"
    output_root.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    total = max(1, len(input_paths))
    for index, input_path in enumerate(input_paths):
        source = Path(input_path)
        dataset_dir = output_root / f"{source.stem}_lerobot"
        shutil.rmtree(dataset_dir, ignore_errors=True)
        dataset_dir.with_suffix(".zip").unlink(missing_ok=True)
        log_path = output_root / f"{source.stem}_lerobot.log"
        command = [
            str(CONVERTER_PYTHON),
            "-u",
            str(LEROBOT_CONVERTER),
            str(source),
            "-o",
            str(dataset_dir),
            "--fps",
            str(fps),
        ]
        try:
            with log_path.open("w", encoding="utf-8") as log:
                process = subprocess.Popen(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                )
                assert process.stdout is not None
                for line in process.stdout:
                    log.write(line)
                    log.flush()
                    if line.startswith("LEROBOT_PROGRESS "):
                        parts = line.strip().split(" ", 2)
                        try:
                            file_progress = max(0, min(100, int(parts[1])))
                        except (ValueError, IndexError):
                            continue
                        overall = (index + file_progress / 100) / total
                        progress = progress_min + int(
                            overall * (progress_max - progress_min)
                        )
                        message = parts[2] if len(parts) > 2 else "正在生成 LeRobot"
                        update_job(
                            job_id,
                            progress=min(progress_max, progress),
                            message=message,
                        )
                return_code = process.wait()
            info_path = dataset_dir / "meta" / "info.json"
            if return_code != 0 or not info_path.is_file():
                useful = [
                    line.strip()
                    for line in log_path.read_text(
                        encoding="utf-8", errors="replace"
                    ).splitlines()
                    if line.strip()
                ]
                raise RuntimeError(
                    useful[-1][-500:] if useful else f"脚本退出码 {return_code}"
                )
            update_job(
                job_id,
                progress=min(progress_max, progress_max - 1),
                message=f"正在打包 {dataset_dir.name}.zip",
            )
            results.append(lerobot_result(job_id, source, dataset_dir))
        except Exception as exc:
            errors.append(
                {"source": source.name, "error": f"{type(exc).__name__}: {exc}"}
            )
    return results, errors


def run_job(job_id: str) -> None:
    data = read_job(job_id)
    output_dir = Path(data["output_dir"])
    output_dir.mkdir(parents=True, exist_ok=True)
    update_job(job_id, status="processing", started_at=utc_now(), progress=5)
    command = [
        str(CONVERTER_PYTHON),
        str(CONVERTER),
        *data["input_paths"],
        "-o",
        str(output_dir),
        "--only-good",
        "--min-decode-ratio",
        str(SYSTEM_MIN_DECODE_RATIO),
        "-v",
    ]
    log_path = JOBS_DIR / job_id / "convert.log"
    completed_files = 0
    total_files = max(1, len(data["files"]))
    last_progress = 5
    try:
        with log_path.open("w", encoding="utf-8") as log:
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            assert process.stdout is not None
            for line in process.stdout:
                log.write(line)
                log.flush()
                if line.startswith("MCAP:"):
                    completed_files += 1
                    video_max = 72 if data.get("create_lerobot") else 90
                    progress = min(
                        video_max,
                        5
                        + int(
                            (completed_files - 1)
                            / total_files
                            * (video_max - 5)
                        ),
                    )
                    last_progress = max(last_progress, progress)
                    update_job(job_id, progress=last_progress, message=line.strip())
                elif line.startswith("WEB_PROGRESS "):
                    parts = line.strip().split(" ", 2)
                    try:
                        file_percent = max(0, min(100, int(parts[1])))
                    except (ValueError, IndexError):
                        continue
                    file_index = max(0, completed_files - 1)
                    video_max = 72 if data.get("create_lerobot") else 96
                    progress = 5 + int(
                        ((file_index + file_percent / 100.0) / total_files)
                        * (video_max - 5)
                    )
                    last_progress = max(last_progress, min(video_max, progress))
                    message = parts[2] if len(parts) > 2 else "正在转换"
                    update_job(job_id, progress=last_progress, message=message)
                elif "SELECTED:" in line or "REJECTED:" in line:
                    update_job(job_id, message=line.strip())
            return_code = process.wait()
        analysis_progress = 75 if data.get("create_lerobot") else 97
        update_job(
            job_id,
            progress=analysis_progress,
            message="MP4 已生成，正在分析 MCAP 采集质量",
        )
        analyses = run_mcap_analyses(
            job_id,
            data["input_paths"],
            73 if data.get("create_lerobot") else 92,
            77 if data.get("create_lerobot") else 98,
        )
        results = collect_results(job_id, output_dir, analyses)
        lerobot_results = data.get("lerobot_results", [])
        lerobot_errors: list[dict[str, str]] = []
        if data.get("create_lerobot"):
            update_job(
                job_id,
                progress=78,
                message="质量检测完成，正在生成 LeRobot V3.0 数据集",
            )
            lerobot_results, lerobot_errors = run_lerobot_exports(
                job_id,
                data["input_paths"],
                float(data.get("lerobot_fps", 12.0)),
                78,
                98,
            )
        succeeded = sum(
            1 for result in results if not result.get("analysis_only")
        )
        failed = total_files - succeeded
        status = "completed" if succeeded or lerobot_results else "failed"
        message = (
            f"已生成 {succeeded} 个可播放 MP4，并完成采集质量检测"
            + (f"，{failed} 个文件未通过检测" if failed else "")
        )
        if data.get("create_lerobot"):
            message += f"，生成 {len(lerobot_results)} 个 LeRobot 数据集"
            if lerobot_errors:
                message += f"，{len(lerobot_errors)} 个 LeRobot 导出失败"
        if not succeeded and log_path.exists():
            useful = [line.strip() for line in log_path.read_text(
                encoding="utf-8", errors="replace"
            ).splitlines() if line.strip()]
            if useful:
                message = "未生成 MP4：" + useful[-1][-300:]
        update_job(
            job_id,
            status=status,
            progress=100,
            finished_at=utc_now(),
            results=results,
            lerobot_results=lerobot_results,
            lerobot_errors=lerobot_errors,
            succeeded_count=succeeded,
            failed_count=max(0, failed),
            return_code=return_code,
            pending_operation=None,
            message=message,
        )
    except Exception as exc:
        update_job(
            job_id,
            status="failed",
            progress=100,
            finished_at=utc_now(),
            message=f"转换进程异常：{type(exc).__name__}: {exc}",
        )


def run_lerobot_job(job_id: str) -> None:
    data = read_job(job_id)
    update_job(
        job_id,
        status="processing",
        started_at=utc_now(),
        progress=5,
        message="正在准备 LeRobot V3.0 数据集",
    )
    try:
        results, errors = run_lerobot_exports(
            job_id,
            data["input_paths"],
            float(data.get("lerobot_fps", 12.0)),
        )
        updated_results = {
            item.get("source"): item for item in data.get("lerobot_results", [])
        }
        updated_results.update({item["source"]: item for item in results})
        all_results = list(updated_results.values())
        update_job(
            job_id,
            status="completed" if data.get("results") or all_results else "failed",
            progress=100,
            finished_at=utc_now(),
            lerobot_results=all_results,
            lerobot_errors=errors,
            pending_operation=None,
            message=(
                f"已生成 {len(results)} 个 LeRobot V3.0 数据集"
                + (f"，{len(errors)} 个文件不兼容" if errors else "")
            ),
        )
    except Exception as exc:
        update_job(
            job_id,
            status="completed" if data.get("results") else "failed",
            progress=100,
            finished_at=utc_now(),
            pending_operation=None,
            message=f"LeRobot 导出异常：{type(exc).__name__}: {exc}",
        )


def worker() -> None:
    while True:
        current = job_queue.get()
        try:
            data = read_job(current)
            if data.get("pending_operation") == "lerobot":
                run_lerobot_job(current)
            else:
                run_job(current)
        finally:
            job_queue.task_done()


def ensure_worker() -> None:
    global worker_started
    if worker_started:
        return
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    thread = threading.Thread(target=worker, name="mcap-converter", daemon=True)
    thread.start()
    worker_started = True


@app.on_event("startup")
def startup() -> None:
    ensure_worker()
    ensure_remote_services()
    for path in sorted(JOBS_DIR.glob("*/job.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if data.get("status") in {"queued", "processing"}:
            data.update(status="queued", progress=0, message="服务重启，任务已重新排队")
            write_job(data["id"], data)
            job_queue.put(data["id"])


remote_ssh = None
remote_recorders = None


def import_remote_recording(task: dict[str, Any], path: Path, _: dict[str, Any]) -> str:
    """Create a normal platform job so remote conclusions share the existing history model."""
    job_id = uuid.uuid4().hex
    root = JOBS_DIR / job_id
    output_dir = root / "output"
    data = {
        "id": job_id,
        "status": "processing",
        "progress": 5,
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "started_at": task.get("start_time"),
        "finished_at": None,
        "files": [{"name": path.name, "size": path.stat().st_size}],
        "file_count": 1,
        "input_paths": [str(path.resolve())],
        "output_dir": str(output_dir.resolve()),
        "min_decode_ratio": 0.99,
        "create_lerobot": False,
        "lerobot_fps": 12.0,
        "results": [],
        "lerobot_results": [],
        "lerobot_errors": [],
        "succeeded_count": 0,
        "failed_count": 0,
        "source": "remote_recording",
        "recording_task_id": task["id"],
        "device": task.get("device"),
        "message": "远程录制完成，正在合并质量结论",
    }
    write_job(job_id, data)
    return job_id


def merge_remote_conclusion(job_id: str, path: Path, report: dict[str, Any]) -> None:
    """Merge remote integrity/live evidence into the existing analysis conclusion."""
    result = {
        "source": path.name,
        "name": path.name,
        "size": path.stat().st_size,
        "view_url": None,
        "download_url": "",
        "report_url": report.get("report_url") or "",
        "analysis": report,
        "analysis_only": True,
        "source_type": "remote_recording",
    }
    update_job(
        job_id,
        status="completed" if report.get("status") != "ERROR" else "failed",
        progress=100,
        finished_at=utc_now(),
        results=[result],
        succeeded_count=1 if report.get("status") != "ERROR" else 0,
        failed_count=1 if report.get("status") == "ERROR" else 0,
        message=f"远程录制检测完成，综合结论：{report.get('status', 'CHECK')}",
    )


def ensure_remote_services() -> None:
    global remote_ssh, remote_recorders
    if remote_ssh is not None:
        return
    from backend.quality_analyzer import QualityAnalyzer
    from backend.recorder_manager import RecorderManager
    from backend.ssh_manager import SSHManager
    remote_ssh = SSHManager()
    remote_recorders = RecorderManager(
        DATA_DIR, remote_ssh, QualityAnalyzer(run_mcap_analyses),
        import_remote_recording, merge_remote_conclusion,
    )


@app.post("/api/devices/connect")
def connect_device(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    ensure_remote_services()
    required = ("device", "ip", "username")
    missing = [name for name in required if not str(payload.get(name) or "").strip()]
    if missing:
        raise HTTPException(status_code=400, detail=f"缺少字段：{', '.join(missing)}")
    try:
        return remote_ssh.connect(payload)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"SSH 连接失败：{exc}") from exc


@app.post("/api/devices/{session_id}/preflight")
def preflight_device(session_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    ensure_remote_services()
    try:
        return remote_ssh.preflight(session_id, str(payload.get("platform_host") or ""))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"设备预检失败：{exc}") from exc


@app.delete("/api/devices/{session_id}")
def disconnect_device(session_id: str) -> dict[str, bool]:
    ensure_remote_services()
    remote_ssh.close(session_id)
    return {"ok": True}


def safe_mcap_directory(value: str) -> PurePosixPath:
    directory = PurePosixPath(value.strip())
    if not directory.is_absolute() or ".." in directory.parts:
        raise HTTPException(status_code=400, detail="MCAP 目录必须是安全的绝对路径")
    return directory


def safe_mcap_remote_path(directory: PurePosixPath, value: str) -> PurePosixPath:
    relative = PurePosixPath(value)
    if relative.is_absolute() or not relative.parts or ".." in relative.parts or relative.suffix.lower() != ".mcap":
        raise HTTPException(status_code=400, detail="非法 MCAP 文件名")
    target = directory / relative
    try:
        target.relative_to(directory)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="文件必须位于配置的 MCAP 目录") from exc
    return target


@app.get("/api/devices/{session_id}/directories/complete")
def complete_device_directory(session_id: str, path: str) -> dict[str, Any]:
    """Return remote directory matches for terminal-style Tab completion."""
    value = path.strip()
    if not value.startswith("/") or "\x00" in value or ".." in PurePosixPath(value).parts:
        raise HTTPException(status_code=400, detail="目录补全仅支持安全的绝对路径")
    requested = PurePosixPath(value)
    if value.endswith("/"):
        parent, prefix = requested, ""
    else:
        parent, prefix = requested.parent, requested.name
    pattern = f"{prefix}*"
    command = (
        f"find {shlex.quote(str(parent))} -mindepth 1 -maxdepth 1 -type d "
        f"-name {shlex.quote(pattern)} -printf '%p\\n' 2>/dev/null | sort | head -50"
    )
    try:
        code, stdout, stderr = remote_ssh.execute(session_id, command, 15)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if code:
        raise HTTPException(status_code=502, detail=f"读取远程目录失败：{stderr.strip() or '父目录不可访问'}")
    matches = [line.strip().rstrip("/") + "/" for line in stdout.splitlines() if line.strip().startswith("/")]
    return {"path": value, "matches": matches}


@app.get("/api/devices/{session_id}/mcap-files")
def list_device_mcap_files(session_id: str, directory: str) -> dict[str, Any]:
    ensure_remote_services()
    base = safe_mcap_directory(directory)
    command = (
        f"find {shlex.quote(str(base))} -type f -name '*.mcap' "
        r"-printf '%P\t%s\t%T@\n' 2>/dev/null"
    )
    try:
        code, stdout, stderr = remote_ssh.execute(session_id, command, 30)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if code:
        raise HTTPException(status_code=502, detail=f"读取远程 MCAP 文件失败：{stderr.strip() or '目录不可访问'}")
    files = []
    for line in stdout.splitlines():
        parts = line.rsplit("\t", 2)
        if len(parts) != 3:
            continue
        try:
            files.append({"name": parts[0], "size": int(parts[1]), "modified": float(parts[2])})
        except ValueError:
            continue
    files.sort(key=lambda item: item["modified"], reverse=True)
    return {"directory": str(base), "files": files}


@app.post("/api/devices/{session_id}/mcap-files/copy")
def copy_device_mcap_file(session_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    ensure_remote_services()
    base = safe_mcap_directory(str(payload.get("directory") or ""))
    relative_name = str(payload.get("name") or "")
    remote_path = safe_mcap_remote_path(base, relative_name)
    copy_id = uuid.uuid4().hex
    copy_dir = DATA_DIR / "copies" / copy_id
    copy_dir.mkdir(parents=True, exist_ok=False)
    filename = "__".join(PurePosixPath(relative_name).parts)
    local_path = copy_dir / filename
    try:
        code, stdout, stderr = remote_ssh.execute(
            session_id, f"test -f {shlex.quote(str(remote_path))} && stat -c %s {shlex.quote(str(remote_path))}", 15
        )
        if code or not stdout.strip().isdigit():
            raise RuntimeError(stderr.strip() or "远程文件不存在")
        remote_size = int(stdout.strip())
        remote_ssh.sftp_get(session_id, str(remote_path), str(local_path))
        local_size = local_path.stat().st_size
        if local_size <= 0 or local_size != remote_size:
            raise RuntimeError(f"下载大小校验失败：远端 {remote_size} bytes，本地 {local_size} bytes")
    except Exception as exc:
        shutil.rmtree(copy_dir, ignore_errors=True)
        raise HTTPException(status_code=502, detail=f"复制 MCAP 失败：{exc}") from exc
    return {
        "copy_id": copy_id, "name": relative_name, "size": local_size, "verified": True,
        "download_url": f"/api/mcap-copies/{copy_id}/download",
    }


@app.get("/api/mcap-copies/{copy_id}/download")
def download_mcap_copy(copy_id: str) -> FileResponse:
    if not re.fullmatch(r"[a-f0-9]{32}", copy_id):
        raise HTTPException(status_code=404, detail="复制文件不存在")
    copy_dir = (DATA_DIR / "copies" / copy_id).resolve()
    files = list(copy_dir.glob("*.mcap")) if copy_dir.is_dir() else []
    if len(files) != 1 or copy_dir not in files[0].resolve().parents:
        raise HTTPException(status_code=404, detail="复制文件不存在")
    return FileResponse(files[0], filename=files[0].name, media_type="application/octet-stream")


@app.post("/api/recordings")
def start_recording(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    ensure_remote_services()
    try:
        return remote_recorders.start(payload)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/recordings")
def list_recordings() -> list[dict[str, Any]]:
    ensure_remote_services()
    return remote_recorders.list()


@app.get("/api/recordings/{task_id}")
def get_recording(task_id: str) -> dict[str, Any]:
    ensure_remote_services()
    try:
        return remote_recorders.read(task_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/recordings/{task_id}/stop")
def stop_recording(task_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    ensure_remote_services()
    try:
        return remote_recorders.stop(task_id, str(payload.get("session_id") or ""))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/health")
def health() -> dict[str, Any]:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    return {
        "ok": (
            CONVERTER.exists()
            and CONVERTER_PYTHON.exists()
            and bool(ffmpeg)
            and bool(ffprobe)
        ),
        "converter": str(CONVERTER),
        "analyzer": str(ANALYZER),
        "analyzer_ok": ANALYZER.exists(),
        "lerobot_converter": str(LEROBOT_CONVERTER),
        "lerobot_ok": LEROBOT_CONVERTER.exists() and bool(ffmpeg) and bool(ffprobe),
        "ffmpeg": ffmpeg,
        "ffprobe": ffprobe,
        "python": str(CONVERTER_PYTHON),
        "queue_size": job_queue.qsize(),
    }


@app.post("/api/jobs")
async def create_job(
    files: list[UploadFile] = File(...),
    create_lerobot: bool = Form(False),
    lerobot_fps: float = Form(12.0),
) -> dict[str, Any]:
    if not 1.0 <= lerobot_fps <= 60.0:
        raise HTTPException(status_code=400, detail="LeRobot FPS 必须在 1 到 60 之间")
    if not files:
        raise HTTPException(status_code=400, detail="请选择 MCAP 文件")
    invalid = [item.filename for item in files if not (item.filename or "").lower().endswith(".mcap")]
    if invalid:
        raise HTTPException(status_code=400, detail=f"仅支持 .mcap 文件：{', '.join(invalid)}")
    job_id = uuid.uuid4().hex
    root = JOBS_DIR / job_id
    input_dir = root / "input"
    output_dir = root / "output"
    input_dir.mkdir(parents=True, exist_ok=True)
    saved: list[dict[str, Any]] = []
    input_paths: list[str] = []
    used: set[str] = set()
    try:
        for upload in files:
            try:
                try:
                    validate_filename(upload.filename or "")
                except SecurityValidationError as exc:
                    raise HTTPException(
                        status_code=400,
                        detail=unsafe_input_detail(upload.filename or "upload.mcap", exc.code, exc.message),
                    ) from exc
                filename = clean_filename(upload.filename or "upload.mcap")
                stem, suffix = Path(filename).stem, Path(filename).suffix
                candidate = filename
                number = 2
                while candidate.lower() in used:
                    candidate = f"{stem}_{number}{suffix}"
                    number += 1
                used.add(candidate.lower())
                destination = input_dir / candidate
                size = 0
                with destination.open("wb") as target:
                    while chunk := await upload.read(CHUNK_SIZE):
                        target.write(chunk)
                        size += len(chunk)
                        if size > MAX_UPLOAD_BYTES:
                            raise HTTPException(
                                status_code=400,
                                detail=unsafe_input_detail(
                                    candidate,
                                    "FILE_TOO_LARGE",
                                    "MCAP 文件超过允许的大小限制",
                                ),
                            )
                security = validate_mcap(destination, input_dir, MAX_UPLOAD_BYTES)
                if security.status != "PASS":
                    raise HTTPException(
                        status_code=400,
                        detail=unsafe_input_detail(candidate, security.code, security.message),
                    )
                saved.append({"name": candidate, "size": size, "security": security_result_dict(security)})
                input_paths.append(str(destination))
            finally:
                await upload.close()
        data: dict[str, Any] = {
            "id": job_id,
            "status": "queued",
            "progress": 0,
            "created_at": utc_now(),
            "updated_at": utc_now(),
            "started_at": None,
            "finished_at": None,
            "files": saved,
            "file_count": len(saved),
            "input_paths": input_paths,
            "output_dir": str(output_dir),
            "min_decode_ratio": SYSTEM_MIN_DECODE_RATIO,
            "create_lerobot": create_lerobot,
            "lerobot_fps": lerobot_fps,
            "results": [],
            "lerobot_results": [],
            "lerobot_errors": [],
            "succeeded_count": 0,
            "failed_count": 0,
            "security_status": "PASS",
            "message": "已上传，等待转换",
        }
        write_job(job_id, data)
        ensure_worker()
        job_queue.put(job_id)
        return public_job(data)
    except Exception:
        shutil.rmtree(root, ignore_errors=True)
        raise


@app.get("/api/jobs")
def list_jobs() -> list[dict[str, Any]]:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    jobs = []
    for path in JOBS_DIR.glob("*/job.json"):
        try:
            jobs.append(public_job(json.loads(path.read_text(encoding="utf-8"))))
        except (OSError, json.JSONDecodeError):
            continue
    jobs.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    return jobs


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str) -> dict[str, Any]:
    return public_job(read_job(job_id))


@app.get("/api/jobs/{job_id}/download/{relative_path:path}")
def download(job_id: str, relative_path: str) -> FileResponse:
    root = job_dir(job_id).resolve()
    target = (root / relative_path).resolve()
    if root not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    media_types = {
        ".mp4": "video/mp4",
        ".json": "application/json",
        ".jsonl": "application/jsonl",
        ".zip": "application/zip",
        ".parquet": "application/octet-stream",
    }
    media_type = media_types.get(target.suffix.lower(), "application/octet-stream")
    return FileResponse(target, filename=target.name, media_type=media_type)


@app.get("/api/jobs/{job_id}/view/{relative_path:path}")
def view_video(job_id: str, relative_path: str) -> FileResponse:
    root = job_dir(job_id).resolve()
    target = (root / relative_path).resolve()
    if root not in target.parents or not target.is_file() or target.suffix.lower() != ".mp4":
        raise HTTPException(status_code=404, detail="视频不存在")
    return FileResponse(
        target,
        media_type="video/mp4",
        headers={
            "Cache-Control": "private, max-age=3600",
            "Content-Disposition": "inline",
        },
    )


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: str) -> dict[str, bool]:
    data = read_job(job_id)
    if data.get("status") in {"queued", "processing"}:
        raise HTTPException(status_code=409, detail="运行中的任务不能删除")
    shutil.rmtree(job_dir(job_id))
    return {"ok": True}


@app.post("/api/jobs/{job_id}/retry")
def retry_job(job_id: str) -> dict[str, Any]:
    ensure_worker()
    with job_lock:
        data = read_job(job_id)
        if data.get("status") in {"queued", "processing"}:
            raise HTTPException(status_code=409, detail="任务正在运行")
        root = job_dir(job_id)
        inputs = sorted((root / "input").glob("*.mcap"))
        if not inputs:
            raise HTTPException(status_code=409, detail="原始 MCAP 副本不存在，无法重试")
        require_safe_inputs(data, inputs)
        output_dir = root / "output"
        shutil.rmtree(output_dir, ignore_errors=True)
        data.update(
            status="queued",
            progress=0,
            started_at=None,
            finished_at=None,
            input_paths=[str(path.resolve()) for path in inputs],
            output_dir=str(output_dir.resolve()),
            min_decode_ratio=SYSTEM_MIN_DECODE_RATIO,
            results=[],
            succeeded_count=0,
            failed_count=0,
            pending_operation=None,
            message="已使用新版转换器重新排队",
        )
        write_job(job_id, data)
    job_queue.put(job_id)
    return public_job(data)


@app.post("/api/jobs/{job_id}/lerobot")
def create_lerobot_dataset(
    job_id: str,
    fps: float = 12.0,
) -> dict[str, Any]:
    ensure_worker()
    if not 1.0 <= fps <= 60.0:
        raise HTTPException(status_code=400, detail="LeRobot FPS 必须在 1 到 60 之间")
    with job_lock:
        data = read_job(job_id)
        if data.get("status") in {"queued", "processing"}:
            raise HTTPException(status_code=409, detail="任务正在运行")
        inputs = sorted((job_dir(job_id) / "input").glob("*.mcap"))
        if not inputs:
            raise HTTPException(status_code=409, detail="原始 MCAP 副本不存在")
        require_safe_inputs(data, inputs)
        data.update(
            status="queued",
            progress=0,
            started_at=None,
            finished_at=None,
            input_paths=[str(path.resolve()) for path in inputs],
            lerobot_fps=fps,
            pending_operation="lerobot",
            message="LeRobot 数据集已加入处理队列",
        )
        write_job(job_id, data)
    job_queue.put(job_id)
    return public_job(data)


@app.post("/api/jobs/{job_id}/analyze")
def analyze_job(job_id: str) -> dict[str, Any]:
    data = read_job(job_id)
    if data.get("status") in {"queued", "processing"}:
        raise HTTPException(status_code=409, detail="任务正在运行")
    inputs = [Path(path) for path in data.get("input_paths", [])]
    if not inputs:
        inputs = sorted((job_dir(job_id) / "input").glob("*.mcap"))
    inputs = [path.resolve() for path in inputs if path.is_file()]
    if not inputs:
        raise HTTPException(status_code=409, detail="原始 MCAP 副本不存在，无法检测")
    require_safe_inputs(data, inputs)
    output_dir = Path(data["output_dir"])
    update_job(
        job_id,
        status="processing",
        progress=5,
        message="正在分析 MCAP 采集质量",
    )
    try:
        analyses = run_mcap_analyses(
            job_id, [str(path) for path in inputs], 5, 98
        )
        results = collect_results(job_id, output_dir, analyses)
        errors = sum(1 for item in analyses.values() if item.get("status") == "ERROR")
        message = f"已完成 {len(analyses) - errors} 个 MCAP 检测"
        if errors:
            message += f"，{errors} 个检测异常"
        updated = update_job(
            job_id,
            status="completed" if results else "failed",
            progress=100,
            finished_at=utc_now(),
            results=results,
            message=message,
        )
        return public_job(updated)
    except Exception as exc:
        update_job(
            job_id,
            status="completed" if data.get("results") else "failed",
            progress=100,
            message=f"检测进程异常：{type(exc).__name__}: {exc}",
        )
        raise HTTPException(status_code=500, detail="检测运行失败") from exc
