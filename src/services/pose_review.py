"""Check the actor's joint motion independently of background optical flow."""

from __future__ import annotations

from functools import lru_cache
import hashlib
import math
import os
from pathlib import Path

from src.config import settings
from src.services.generation_review import file_hash

METHOD = "rtmo_s_coco17_v1"
MODEL_SHA256 = "d0703d40d19f3921da51ae725402d5fdae4d2478c7442072d3101bd396f370d8"
MIN_SAMPLES = 6
MIN_COVERAGE = 0.75
MIN_RANGE = 0.25
MIN_SIMILARITY = 0.55
MAX_MEAN_ERROR = 0.35
MAX_P90_ERROR = 0.70
# In COCO order these are elbows, wrists, knees and ankles.
LIMBS = (7, 8, 9, 10, 13, 14, 15, 16)
TORSO = (5, 6, 11, 12)


def model_path():
    return Path(settings.GENERATION_VIDEO_POSE_MODEL_PATH).expanduser().resolve()


@lru_cache(maxsize=1)
def _load_session(path, mtime_ns, size, inode, ctime_ns, process):
    import onnxruntime as ort

    data = Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest() != MODEL_SHA256:
        raise ValueError("RTMO-S 姿态模型文件校验失败")
    options = ort.SessionOptions()
    options.intra_op_num_threads = min(4, os.cpu_count() or 1)
    return ort.InferenceSession(data, sess_options=options, providers=["CPUExecutionProvider"])


def session():
    try:
        path = model_path()
        stat = path.stat()
        return _load_session(path, stat.st_mtime_ns, stat.st_size, stat.st_ino, stat.st_ctime_ns, os.getpid())
    except Exception as exc:
        raise ValueError(
            "请运行 python -m scripts.setup_pose_review 安装并检查 RTMO-S 姿态模型。"
            f"加载失败 {exc}"
        ) from exc


def _detect(frame, detector, cv2, np):
    height, width = frame.shape[:2]
    scale = 640 / max(width, height)
    w, h = max(1, int(width * scale)), max(1, int(height * scale))
    # The pinned ONNX export expects unnormalised BGR with right/bottom padding.
    canvas = np.full((640, 640, 3), 114, dtype=np.float32)
    canvas[:h, :w] = cv2.resize(frame, (w, h))
    boxes, joints = detector.run(["dets", "keypoints"], {"input": canvas.transpose(2, 0, 1)[None]})
    boxes, joints = boxes[0], joints[0]
    # RTMO may give a wide box and a narrow one around the same dancer.
    # Suppress duplicates by joint agreement so overlapping people remain distinct.
    indices = np.flatnonzero(boxes[:, 4] >= 0.55)
    if len(indices):
        best = indices[np.argmax(boxes[indices, 4])]
        pose = joints[best].copy()
        for other in indices:
            if other == best:
                continue
            common = (pose[5:, 2] >= 0.5) & (joints[other, 5:, 2] >= 0.5)
            delta = pose[5:, :2] - joints[other, 5:, :2]
            tolerance = max(4.0, 0.05 * (boxes[best, 3] - boxes[best, 1]))
            if common.sum() < 6 or np.percentile(np.linalg.norm(delta[common], axis=1), 75) > tolerance:
                raise ValueError("姿态控制只支持单人，检测到多个主体")
        pose[(pose[:, 0] < 0) | (pose[:, 0] >= w) | (pose[:, 1] < 0) | (pose[:, 1] >= h), 2] = 0
        return pose
    return np.zeros((17, 3), dtype=np.float32)


@lru_cache(maxsize=24)
def _sample(path, digest, frames, count, process):
    import cv2
    import numpy as np

    detector = session()
    cap = cv2.VideoCapture(path)
    try:
        if not cap.isOpened() or int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) < frames:
            raise ValueError("姿态视频缺帧")
        samples = []
        for index in np.linspace(0, frames - 1, count).round().astype(int):
            if not cap.set(cv2.CAP_PROP_POS_FRAMES, int(index)):
                raise ValueError(f"无法定位姿态视频第 {index} 帧")
            ok, frame = cap.read()
            if not ok:
                raise ValueError(f"无法读取姿态视频第 {index} 帧")
            samples.append(_detect(frame, detector, cv2, np))
    finally:
        cap.release()
    if file_hash(Path(path)) != digest:
        raise ValueError("姿态视频在检测中被修改")
    return np.stack(samples)


def _normalise(samples, np):
    if samples.ndim != 3 or samples.shape[1:] != (17, 3):
        raise ValueError("需要 17 个 COCO 人体关键点")
    valid = np.isfinite(samples).all(axis=2) & (samples[:, :, 2] >= 0.5)
    hips = samples[:, (11, 12), :2].mean(axis=1)
    shoulders = samples[:, (5, 6), :2].mean(axis=1)
    height = np.linalg.norm(hips - shoulders, axis=1)
    tracked = valid[:, TORSO].all(axis=1) & (height >= 16)
    # Keep horizontal direction and do not warp time or swap left and right.
    local = (samples[:, LIMBS, :2] - hips[:, None]) / np.maximum(height[:, None, None], 1)
    return local, valid[:, LIMBS] & tracked[:, None]


def _profile(poses, np):
    local, good = _normalise(poses, np)
    if len(poses) < MIN_SAMPLES or (good.sum(axis=1) >= 4).mean() < MIN_COVERAGE:
        raise ValueError("可见人体关节不足，请使用单人、遮挡少、四肢清晰的参考视频")
    axes = {}
    for k in range(len(LIMBS)):
        if good[:, k].mean() >= MIN_COVERAGE:
            low, high = np.percentile(local[good[:, k], k], [10, 90], axis=0)
            axes[k] = float(np.linalg.norm(high - low))
    if len(axes) < 4 or max(axes.values()) < MIN_RANGE:
        raise ValueError("参考视频缺少足够的肢体动作，无法区分表演与镜头平移")
    return local, good, axes


def compare(reference, rendered):
    """Compare synchronized local positions and the temporal shape of each moving limb."""
    import numpy as np

    expected, visible, ranges = _profile(reference, np)
    actual, detected = _normalise(rendered, np)
    if expected.shape != actual.shape:
        raise ValueError("姿态采样时间不匹配")
    joint_mask = detected & visible
    covered = (joint_mask.sum(axis=1) >= 4)
    errors, correlations, weights = [], [], []
    for k, span in ranges.items():
        valid = joint_mask[:, k]
        if valid.sum() < math.ceil(visible[:, k].sum() * MIN_COVERAGE):
            raise ValueError("成片中参考动作的关节被遮挡或丢失")
        a, b = expected[valid, k], actual[valid, k]
        errors.extend(np.linalg.norm(a - b, axis=1))
        if span >= MIN_RANGE:
            a, b = a - a.mean(axis=0), b - b.mean(axis=0)
            # A static or greatly attenuated performance must not score like a full movement.
            similarity = 2 * (a * b).sum() / max(float((a*a).sum() + (b*b).sum()), 1e-6)
            correlations.append(float(similarity))
            weights.append(min(span, 2.0))
    result = {
        "method": METHOD, "model_sha256": MODEL_SHA256,
        "samples": len(reference), "matched_samples": int(covered.sum()),
        "moving_joints": len(weights),
        "similarity": round(float(np.average(correlations, weights=weights)), 4),
        "mean_error": round(float(np.mean(errors)), 4),
        "p90_error": round(float(np.percentile(errors, 90)), 4),
    }
    result["status"] = "passed" if _passes(result) else "failed"
    return result


def matches(item):
    return _passes(item) and item.get("status") == "passed"


def _passes(item):
    return (
        isinstance(item, dict) and item.get("method") == METHOD and item.get("model_sha256") == MODEL_SHA256
        and all(type(item.get(k)) is int for k in ("samples", "matched_samples", "moving_joints"))
        and MIN_SAMPLES <= item["samples"] <= 32
        and MIN_COVERAGE * item["samples"] <= item["matched_samples"] <= item["samples"]
        and 1 <= item["moving_joints"] <= len(LIMBS)
        and all(type(item.get(k)) in (int, float) and math.isfinite(item[k])
                for k in ("similarity", "mean_error", "p90_error"))
        and MIN_SIMILARITY <= item["similarity"] <= 1
        and 0 <= item["mean_error"] <= MAX_MEAN_ERROR
        and 0 <= item["p90_error"] <= MAX_P90_ERROR
    )


def sample_count(frames, fps):
    count = min(32, frames, max(12, math.ceil(6 * frames / fps)))
    if count < MIN_SAMPLES:
        raise ValueError("姿态控制至少需要 6 帧有效画面")
    return count


def validate_guide(path, frames, fps):
    import numpy as np

    count = sample_count(frames, fps)
    samples = _sample(str(path), file_hash(Path(path)), frames, count, os.getpid())
    _profile(samples, np)


def review(source, source_frames, fps, rendered, rendered_frames):
    count = sample_count(source_frames, fps)
    if rendered_frames < count:
        raise ValueError("成片有效帧数不足以验证姿态")
    a = _sample(str(source), file_hash(Path(source)), source_frames, count, os.getpid())
    b = _sample(str(rendered), file_hash(Path(rendered)), rendered_frames, count, os.getpid())
    return compare(a, b)
