"""Compare rendered motion with user trajectories using local feature tracks."""

from __future__ import annotations

import math
from pathlib import Path

from src.services import motion_tracks
from src.services.generation_review import file_hash

METHOD = "sparse_lk_v1"
MIN_FEATURES = 3


def _passes(item: dict) -> bool:
    fields = ("movement_px", "mean_error_px", "p90_error_px", "end_error_px", "max_error_px")
    if any(type(item.get(k)) not in (int, float) or not math.isfinite(item[k]) or item[k] < 0 for k in fields):
        return False
    scale = item["movement_px"]
    return (
        type(item.get("tracked_features")) is int and item["tracked_features"] >= MIN_FEATURES
        and scale >= 4
        and item["mean_error_px"] <= 0.20 * scale
        and item["p90_error_px"] <= 0.35 * scale
        and item["end_error_px"] <= 0.35 * scale
        and item["max_error_px"] <= 0.65 * scale
    )


def matches(evidence, signature, digest) -> bool:
    if not isinstance(evidence, dict) or not isinstance(signature, dict) or not digest:
        return False
    items = evidence.get("tracks")
    if any(type(signature.get(key)) is not int for key in ("width", "height", "frame_count", "track_count")):
        return False
    return bool(
        evidence.get("status") == "passed" and evidence.get("method") == METHOD
        and evidence.get("signature") == signature and evidence.get("video_sha256") == digest
        and isinstance(signature.get("sha256"), str) and len(signature["sha256"]) == 64
        and signature["width"] > 0 and signature["height"] > 0 and signature["frame_count"] >= 9
        and type(evidence.get("measured_frames")) is int and evidence["measured_frames"] >= 3
        and isinstance(items, list) and 1 <= len(items) <= 8 and len(items) == signature.get("track_count")
        and all(isinstance(item, dict) and _passes(item) for item in items)
    )


def _measure(cap, tracks, signature, native_fps, cv2, np):
    count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    fps = float(cap.get(cv2.CAP_PROP_FPS))
    if not 3 <= count <= 10000 or not 1 <= fps <= 240 or not 24 <= native_fps <= 240:
        raise ValueError("无法确定轨迹视频帧数或帧率")
    if abs(count / fps - signature["frame_count"] / native_fps) > max(1 / fps, 1 / native_fps) + 0.005:
        raise ValueError("轨迹视频时长与原生采样计划不符")
    ok, frame = cap.read()
    if not ok:
        raise ValueError("无法读取轨迹视频首帧")
    height, width = frame.shape[:2]
    if abs(width / height / (signature["width"] / signature["height"]) - 1) > 0.01:
        raise ValueError("轨迹视频画幅已改变")
    ratio = min(1.0, 640 / max(height, width))
    size = (round(width * ratio), round(height * ratio))

    def grayscale(img):
        if img.shape[:2] != (height, width):
            raise ValueError("视频画布尺寸在镜头中途发生变化")
        return cv2.cvtColor(cv2.resize(img, size, interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)

    previous = grayscale(frame)
    paths = motion_tracks.sample_tracks(tracks, count, *size)
    expected = np.array([[[p["x"], p["y"]] for p in path] for path in paths], dtype=np.float32)
    initial = []
    labels = []
    for index, (x, y) in enumerate(expected[:, 0]):
        mask = np.zeros_like(previous)
        cv2.circle(mask, (round(float(x)), round(float(y))), max(10, round(min(size) * 0.065)), 255, -1)
        corners = cv2.goodFeaturesToTrack(previous, 24, 0.02, 3, mask=mask)
        if corners is None or len(corners) < MIN_FEATURES:
            raise ValueError(f"轨迹 {index + 1} 起点附近缺少可追踪纹理")
        initial.extend(corners[:, 0])
        labels.extend([index] * len(corners))
    anchor = np.asarray(initial, dtype=np.float32)
    current = anchor.copy()
    labels = np.asarray(labels)
    errors = [[] for _ in tracks]
    params = dict(winSize=(21, 21), maxLevel=3)
    for step in range(1, count):
        ok, frame = cap.read()
        if not ok:
            raise ValueError(f"轨迹视频在第 {step} 帧中断")
        gray = grayscale(frame)
        forward, valid, _ = cv2.calcOpticalFlowPyrLK(previous, gray, current, None, **params)
        backward, reverse, _ = cv2.calcOpticalFlowPyrLK(gray, previous, forward, None, **params)
        # Reject occlusions and jumps to similar-looking features elsewhere.
        good = (valid.ravel() == 1) & (reverse.ravel() == 1)
        good &= np.linalg.norm(current - backward, axis=1) <= 1.5
        good &= np.all((forward >= 0) & (forward < size), axis=1)
        current, anchor, labels = forward[good], anchor[good], labels[good]
        for index, series in enumerate(errors):
            members = labels == index
            if np.count_nonzero(members) < MIN_FEATURES:
                raise ValueError(f"轨迹 {index + 1} 在第 {step} 帧丢失目标")
            observed = np.median(current[members] - anchor[members], axis=0)
            target = expected[index, step] - expected[index, 0]
            series.append(float(np.linalg.norm(observed - target)))
        previous = gray

    summaries = []
    for index, series in enumerate(errors):
        movement = np.linalg.norm(expected[index] - expected[index, 0], axis=1)
        summaries.append({
            "tracked_features": int(np.count_nonzero(labels == index)),
            "movement_px": round(float(movement.max()), 3),
            "mean_error_px": round(float(np.mean(series)), 3),
            "p90_error_px": round(float(np.percentile(series, 90)), 3),
            "max_error_px": round(max(series), 3),
            "end_error_px": round(series[-1], 3),
        })
    return {"tracks": summaries, "measured_frames": count, "analysis_size": list(size),
            "status": "passed" if all(map(_passes, summaries)) else "failed"}


def review_video(path, tracks, contract) -> dict:
    """Rebuild the submitted trajectory and inspect the actual output independently."""
    evidence = {"method": METHOD, "status": "unavailable"}
    try:
        import cv2
        import numpy as np
    except ImportError:
        return {**evidence, "error": "运动轨迹检查需要 OpenCV 和 NumPy"}
    try:
        frames = motion_tracks.track_frame_count(contract["duration_seconds"], contract["fps"], 10000)
        signature = motion_tracks.track_signature(tracks, frames, contract["width"], contract["height"])
        if signature != contract.get("motion_tracks"):
            raise ValueError("送入采样器的轨迹与分镜不一致")
        evidence.update(signature=signature, video_sha256=file_hash(Path(path)))
        cap = cv2.VideoCapture(str(path))
        try:
            evidence.update(_measure(cap, tracks, signature, contract["fps"], cv2, np))
        finally:
            cap.release()
        if evidence["status"] == "failed":
            evidence["error"] = "实际运动与分镜轨迹偏差过大，或目标位移不足 4 个分析像素"
    except (cv2.error, KeyError, ValueError, TypeError, OSError, OverflowError) as exc:
        evidence["error"] = str(exc)
    return evidence
