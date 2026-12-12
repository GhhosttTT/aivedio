"""Prepare and audit the video actually consumed by LTX Union Control."""

from __future__ import annotations

import math
import os
import re
import subprocess
import tempfile
from pathlib import Path

from src.config import settings
from src.services import ltx_union, pose_review
from src.services.generation_review import file_hash
from src.services.video_quality_metrics import _probe, video_motion_prefix_metrics, video_motion_reference_metrics


VIDEO_SUFFIXES = {".mp4", ".mov", ".mkv", ".webm", ".m4v"}
MAX_UPLOAD_BYTES = 256 * 1024 * 1024


def project_directory(project_id):
    from src.utils.storage import storage_manager

    project = storage_manager.get_project_path(project_id)
    directory = project / "motion-references"
    if directory.is_symlink() or project.is_symlink():
        raise ValueError("参考视频目录无效")
    return directory


def require_project_source(project_id, source):
    path = Path(source)
    if (path.suffix.lower() not in VIDEO_SUFFIXES or not re.fullmatch("[0-9a-f]{64}", path.stem)
            or path.is_symlink() or path.resolve().parent != project_directory(project_id).resolve()
            or not path.is_file() or file_hash(path) != path.stem):
        raise ValueError("请上传当前项目的动作参考视频，文件缺失或已改变")


def store_upload(project_id, filename, stream):
    suffix = Path(filename or "").suffix.lower()
    if suffix not in VIDEO_SUFFIXES:
        raise ValueError("请选择 MP4、MOV、MKV、WebM 或 M4V 文件")
    directory = project_directory(project_id)
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as work:
        temp = Path(work) / ("input" + suffix)
        with temp.open("wb") as output:
            while block := stream.read(1024 * 1024):
                if output.tell() + len(block) > MAX_UPLOAD_BYTES:
                    raise ValueError("参考视频不能超过 256 MB")
                output.write(block)
        if not temp.stat().st_size:
            raise ValueError("参考视频为空")
        info = inspect_media(temp)
        duration = info["video_duration_seconds"] or info["duration_seconds"]
        digest = file_hash(temp)
        result = directory / (digest + suffix)
        os.replace(temp, result)
    return {"motion_reference_video": str(result), "sha256": digest,
            "duration_seconds": round(duration, 3), "width": info["width"], "height": info["height"]}


def inspect_media(path):
    try:
        return _probe(path.resolve(), local_video_only=True)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError("无法解码 Union Control 参考视频") from exc


def inspect_source(source, duration, fps):
    path = Path(source)
    if not path.is_file() or path.suffix.lower() not in VIDEO_SUFFIXES:
        raise ValueError("Union Control 需要本地 MP4、MOV、MKV、WebM 或 M4V 参考视频")
    info = inspect_media(path)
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
                "-format_whitelist", "mov,matroska,webm",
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
            "sha256": hashed, "frames": frames, "visible_frames": visible}


def motion_review(path, metrics, contract, *, final=False):
    record = contract.get("union_control") or {}
    try:
        if not current(record):
            raise ValueError("Union Control 参考视频已改变或丢失")
        duration, fps = contract["duration_seconds"], contract["fps"]
        visible = max(1, round(duration * fps))
        if visible != record["visible_frames"]:
            raise ValueError("Union Control 参考视频的有效帧数与分镜时长不符")
        if final:
            if metrics.get("video_frame_count") != max(1, round(duration * metrics["fps"])):
                raise ValueError("Union Control 成片帧数与分镜时长不符")
        elif metrics.get("fps") != fps or metrics.get("video_frame_count") != record["frames"]:
            raise ValueError("Union Control 候选片与模型原生帧数或帧率不符")
        elif visible < record["frames"]:
            metrics = video_motion_prefix_metrics(path, visible, fps)
        guide = video_motion_prefix_metrics(record["path"], visible, fps)
        adherence = video_motion_reference_metrics(metrics, guide)
        if record["mode"] == "pose":
            adherence["pose"] = pose_review.review(
                record["path"], visible, fps, path, metrics["video_frame_count"] if final else visible,
            )
        return {**adherence, "mode": record["mode"], "visible_guide_frames": visible, "final": final,
                "reference_sha256": record["sha256"],
                "video_sha256": file_hash(Path(path))}
    except (OSError, RuntimeError, TypeError, KeyError, ValueError, ArithmeticError) as exc:
        return {"status": "unavailable", "error": str(exc)}


def current(record):
    try:
        return (type(record["visible_frames"]) is int and type(record["frames"]) is int
                and 0 < record["visible_frames"] <= record["frames"]
                and file_hash(Path(record["source"])) == record["source_sha256"]
                and file_hash(Path(record["path"])) == record["sha256"])
    except (OSError, KeyError, TypeError, ValueError):
        return False


def matches(metrics, contract, digest, *, final=False):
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
        and evidence.get("final") is final
        and evidence.get("visible_guide_frames") == record["visible_frames"]
        and evidence.get("mode") == record["mode"]
        and (record["mode"] != "pose" or pose_review.matches(evidence.get("pose")))
        and evidence.get("reference_sha256") == record["sha256"]
        and evidence.get("video_sha256") == digest
        and evidence.get("status") == evidence.get("spatial_evidence_status") == "available"
        and type(score) in (float, int) and math.isfinite(score)
        and settings.GENERATION_VIDEO_DRIVING_MOTION_MIN_SCORE <= score <= 5
        and type(direction) in (float, int) and math.isfinite(direction)
        and settings.GENERATION_VIDEO_DRIVING_MOTION_MIN_DIRECTION_SIMILARITY <= direction <= 1
    )
