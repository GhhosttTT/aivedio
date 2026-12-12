"""Prepare and audit the video actually consumed by LTX Union Control."""

from __future__ import annotations

import math
import subprocess
import tempfile
from pathlib import Path

from src.config import settings
from src.services import ltx_union
from src.services.generation_review import file_hash
from src.services.video_quality_metrics import _probe, video_candidate_metrics, video_motion_reference_metrics


def inspect_source(source, duration, fps):
    path = Path(source)
    if not path.is_file() or path.suffix.lower() not in {".mp4", ".mov", ".mkv", ".webm", ".m4v"}:
        raise ValueError("Union Control 需要本地 MP4、MOV、MKV、WebM 或 M4V 参考视频")
    try:
        info = _probe(path.resolve())
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError("无法解码 Union Control 参考视频") from exc
    available = info["video_duration_seconds"] or info["duration_seconds"]
    if available + 0.5 / fps < duration:
        raise ValueError(f"参考画面只有 {available:.3f} 秒，短于镜头所需的 {duration:.3f} 秒")
    return path.resolve()


def verify_clip(path, width, height, frames, fps):
    try:
        info = _probe(Path(path))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError("Cannot inspect normalized Union Control video") from exc
    if (info["width"], info["height"], info["video_frame_count"], info["fps"], info["audio_present"]) != (
        width, height, frames, fps, False,
    ):
        raise ValueError("Union Control video must match the native canvas, frame count and fps without audio")


def prepare(source, directory, width, height, frames, fps, duration):
    """Use the first shot-length interval. Extend only the native 8k+1 tail."""
    source = inspect_source(source, duration, fps)
    digest = file_hash(source)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as work:
        temp = Path(work) / "guide.mp4"
        visible = max(1, round(duration * fps))
        filters = (
            f"setpts=PTS-STARTPTS,fps={fps},trim=end_frame={visible},"
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},setsar=1,tpad=stop_mode=clone:stop={frames-visible}"
        )
        try:
            subprocess.run([
                "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file",
                "-i", str(source), "-map", "0:v:0", "-map_metadata", "-1", "-map_chapters", "-1",
                "-an", "-sn", "-dn", "-vf", filters, "-frames:v", str(frames),
                "-c:v", "libx264", "-crf", "15", "-pix_fmt", "yuv420p", str(temp),
            ], capture_output=True, check=True, timeout=180)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("无法转换参考视频，请检查视频流及 FFmpeg") from exc
        verify_clip(temp, width, height, frames, fps)
        if file_hash(source) != digest:
            raise ValueError("参考视频在转换期间发生变化")
        hashed = file_hash(temp)
        result = directory / f"union-{hashed}.mp4"
        temp.replace(result)
    return {"source": str(source), "source_sha256": digest, "path": str(result.resolve()),
            "sha256": hashed, "frames": frames}


def motion_review(path, metrics, contract):
    record = contract.get("union_control") or {}
    try:
        if not current(record):
            raise ValueError("Union Control 参考视频已改变或丢失")
        adherence = video_motion_reference_metrics(metrics, video_candidate_metrics(record["path"]))
        return {**adherence, "mode": record["mode"], "reference_sha256": record["sha256"],
                "video_sha256": file_hash(Path(path))}
    except (OSError, TypeError, KeyError, ValueError) as exc:
        return {"status": "unavailable", "error": str(exc)}


def current(record):
    try:
        return (file_hash(Path(record["source"])) == record["source_sha256"]
                and file_hash(Path(record["path"])) == record["sha256"])
    except (OSError, KeyError, TypeError, ValueError):
        return False


def matches(metrics, contract, digest):
    record = contract.get("union_control") or {}
    route = contract.get("local_engine_route") or {}
    evidence = metrics.get("driving_motion_reference") or {}
    if not all(isinstance(item, dict) for item in (record, route, evidence)):
        return False
    direction = evidence.get("direction_similarity")
    score = evidence.get("score")
    return (
        record.get("mode") in ltx_union.PROFILES
        and route.get("model_profile") == ltx_union.PROFILES[record["mode"]]
        and "motion_control" in (route.get("requested_capabilities") or [])
        and current(record)
        and evidence.get("mode") == record["mode"]
        and evidence.get("reference_sha256") == record["sha256"]
        and evidence.get("video_sha256") == digest
        and evidence.get("status") == evidence.get("spatial_evidence_status") == "available"
        and type(score) in (float, int) and math.isfinite(score)
        and settings.GENERATION_VIDEO_DRIVING_MOTION_MIN_SCORE <= score <= 5
        and type(direction) in (float, int) and math.isfinite(direction)
        and settings.GENERATION_VIDEO_DRIVING_MOTION_MIN_DIRECTION_SIMILARITY <= direction <= 1
    )
