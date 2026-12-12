"""Technical quality metrics for generated video candidates."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any

from src.config import settings


class _MetricsUnavailable(Exception):
    """Carries an unavailable metrics payload without caching it."""

    def __init__(self, metrics: dict[str, Any]):
        super().__init__(str(metrics.get("error") or "video metrics unavailable"))
        self.metrics = metrics


@lru_cache(maxsize=32)
def _cached_video_candidate_metrics(
    absolute_path: str,
    mtime_ns: int,
    size: int,
    inode: int,
    ctime_ns: int,
    max_samples: int | None,
) -> dict[str, Any]:
    metrics = _compute_video_candidate_metrics(Path(absolute_path), max_samples)
    if metrics.get("status") != "available":
        # A transient decode failure should be retried on the next call rather
        # than pinned in the cache until the file signature changes.
        raise _MetricsUnavailable(metrics)
    return metrics


def clear_video_candidate_metrics_cache() -> None:
    _cached_video_candidate_metrics.cache_clear()


def video_candidate_metrics(path: str | Path, max_samples: int | None = None) -> dict[str, Any]:
    """Return bounded, local technical metrics for one candidate clip.

    Metrics are cached by path, inode, change time, mtime and size because the provider validation
    and the candidate-ranking pass score the same freshly written clip. Callers
    may enrich the returned dict, so cache hits are deep-copied.
    """

    video_path = Path(path)
    try:
        stat = video_path.stat()
    except OSError:
        return _compute_video_candidate_metrics(video_path, max_samples)
    try:
        metrics = deepcopy(
            _cached_video_candidate_metrics(
                os.path.abspath(video_path),
                stat.st_mtime_ns,
                stat.st_size,
                stat.st_ino,
                stat.st_ctime_ns,
                max_samples,
            )
        )
    except _MetricsUnavailable as exc:
        metrics = deepcopy(exc.metrics)
    if isinstance(metrics, dict) and "path" in metrics:
        metrics["path"] = str(video_path)
    return metrics


def _compute_video_candidate_metrics(
    video_path: Path, max_samples: int | None = None
) -> dict[str, Any]:
    """Run the expensive frame/audio analysis for one candidate clip."""

    try:
        cv2, np = _load_cv2_numpy()
        probe = _probe(video_path)
        frames = _sample_frames(
            video_path,
            max_samples,
            cv2,
            np,
            duration_seconds=float(probe["duration_seconds"]),
        )
        gray_frames = [cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) for frame in frames]
        frame_hashes = [_gray_frame_dhash(frame, cv2) for frame in gray_frames]
        histogram_jump_values = _frame_histogram_distances(frames, cv2)
        motion_values, motion_direction_profile, motion_centroid_profile = _motion_profiles(gray_frames, cv2, np)
        static_transition_ratio = (
            sum(value < 0.5 for value in motion_values) / len(motion_values)
            if motion_values else 1.0
        )
        max_static_run = _max_consecutive_true(
            [value < 0.5 for value in motion_values]
        )
        sample_interval = (
            float(probe["duration_seconds"]) / max(len(gray_frames) - 1, 1)
        )
        sharpness_values = [float(cv2.Laplacian(gray, cv2.CV_64F).var()) for gray in gray_frames]
        brightness_values = [float(np.mean(gray)) for gray in gray_frames]
        motion_energy = float(np.mean(motion_values)) if motion_values else 0.0
        sharpness = float(np.mean(sharpness_values)) if sharpness_values else 0.0
        brightness = float(np.mean(brightness_values)) if brightness_values else 0.0
        brightness_variance = float(np.var(brightness_values)) if brightness_values else 0.0
        brightness_steps = [
            abs(brightness_values[index] - brightness_values[index - 1])
            for index in range(1, len(brightness_values))
        ]
        brightness_step_p95 = (
            float(np.percentile(brightness_steps, 95)) if brightness_steps else 0.0
        )
        motion_median = float(np.median(motion_values)) if motion_values else 0.0
        motion_jitter_ratio = (
            float(np.mean(np.abs(np.asarray(motion_values) - motion_median)))
            / max(motion_median, 1.0)
            if motion_values else 0.0
        )
        temporal_jump_ratio = (
            sum(value >= 0.55 for value in histogram_jump_values) / len(histogram_jump_values)
            if histogram_jump_values else 0.0
        )
        temporal_jump_p95 = (
            float(np.percentile(histogram_jump_values, 95))
            if histogram_jump_values else 0.0
        )
        black_frame_flags = [
            float(np.mean(gray < settings.GENERATION_VIDEO_BLACK_PIXEL_LUMA_THRESHOLD))
            >= settings.GENERATION_VIDEO_BLACK_PIXEL_RATIO_THRESHOLD
            for gray in gray_frames
        ]
        max_black_run = _max_consecutive_true(black_frame_flags)
        metrics = {
            "status": "available",
            "path": str(video_path),
            "duration_seconds": round(float(probe["duration_seconds"]), 3),
            "video_duration_seconds": probe.get("video_duration_seconds"),
            "video_frame_count": probe.get("video_frame_count"),
            "width": int(probe["width"]),
            "height": int(probe["height"]),
            "fps": round(float(probe["fps"]), 3),
            "video_codec": probe.get("video_codec"),
            "pixel_format": probe.get("pixel_format"),
            "high_bit_depth": bool(probe.get("high_bit_depth")),
            "sampled_frames": len(frames),
            "temporal_sample_evidence": (
                "sufficient"
                if len(frames) >= settings.GENERATION_VIDEO_MIN_TEMPORAL_SAMPLES
                else "insufficient"
            ),
            "temporal_sample_minimum": settings.GENERATION_VIDEO_MIN_TEMPORAL_SAMPLES,
            "sampling_interval_seconds": round(sample_interval, 3),
            "sampling_strategy": "explicit" if max_samples is not None else "adaptive_temporal",
            "perceptual_fingerprint": {
                "algorithm": "dhash-64-sequence",
                "frame_hashes": frame_hashes,
                "sample_count": len(frame_hashes),
            },
            "motion_energy": round(motion_energy, 3),
            "motion_profile": [round(value, 4) for value in motion_values],
            "motion_direction_profile": motion_direction_profile,
            "motion_centroid_profile": motion_centroid_profile,
            "static_transition_ratio": round(static_transition_ratio, 3),
            "max_static_run_seconds": round(max_static_run * sample_interval, 3),
            "sharpness": round(sharpness, 3),
            "brightness": round(brightness, 3),
            "brightness_variance": round(brightness_variance, 3),
            "brightness_step_p95": round(brightness_step_p95, 3),
            "motion_jitter_ratio": round(motion_jitter_ratio, 3),
            "temporal_jump_ratio": round(temporal_jump_ratio, 3),
            "temporal_jump_p95": round(temporal_jump_p95, 3),
            "black_frame_ratio": round(
                sum(black_frame_flags) / len(black_frame_flags), 3
            ) if black_frame_flags else 0.0,
            "max_black_run_seconds": round(max_black_run * sample_interval, 3),
            "audio_present": bool(probe.get("audio_present")),
            "audio_video_start_delta_seconds": probe.get("audio_video_start_delta_seconds"),
            "audio_duration_seconds": (
                round(float(probe["audio_duration_seconds"]), 3)
                if probe.get("audio_duration_seconds") is not None else None
            ),
            "audio_codec": probe.get("audio_codec"),
            "audio_channels": probe.get("audio_channels"),
        }
        if metrics["audio_present"]:
            metrics.update(_audio_signal_metrics(video_path, metrics["duration_seconds"]))
            metrics["audio_visual_alignment"] = _audio_visual_alignment_metrics(
                video_path,
                motion_values,
                metrics["duration_seconds"],
            )
        if metrics["audio_present"] and metrics["audio_duration_seconds"] is not None:
            metrics["audio_duration_delta_seconds"] = round(
                abs((metrics["video_duration_seconds"] or metrics["duration_seconds"])
                    - metrics["audio_duration_seconds"]), 3
            )
        if metrics["audio_present"] and metrics.get("audio_video_start_delta_seconds") is not None:
            metrics["audio_video_start_delta_seconds"] = round(
                float(metrics["audio_video_start_delta_seconds"]), 3
            )
        metrics["technical_score"] = video_technical_score(metrics)
        return metrics
    except Exception as exc:
        return {
            "status": "unavailable",
            "path": str(video_path),
            "technical_score": None,
            "error": str(exc),
        }


def _gray_frame_dhash(gray_frame, cv2) -> str:
    """Return a 64-bit difference hash for one decoded grayscale frame."""
    resized = cv2.resize(gray_frame, (9, 8), interpolation=cv2.INTER_AREA)
    comparisons = (resized[:, :-1] > resized[:, 1:]).reshape(-1)
    value = 0
    for bit in comparisons:
        value = (value << 1) | int(bool(bit))
    return f"{value:016x}"


def video_perceptual_distance(
    first: dict[str, Any], second: dict[str, Any],
) -> dict[str, float | int] | None:
    """Compare aligned sampled-frame hashes and basic temporal statistics."""
    first_fp = first.get("perceptual_fingerprint") if isinstance(first, dict) else None
    second_fp = second.get("perceptual_fingerprint") if isinstance(second, dict) else None
    first_hashes = first_fp.get("frame_hashes") if isinstance(first_fp, dict) else None
    second_hashes = second_fp.get("frame_hashes") if isinstance(second_fp, dict) else None
    if not isinstance(first_hashes, list) or not isinstance(second_hashes, list):
        return None
    sample_count = min(len(first_hashes), len(second_hashes))
    if sample_count < 2:
        return None

    def aligned_index(position: int, total: int) -> int:
        if sample_count <= 1 or total <= 1:
            return 0
        return round(position * (total - 1) / (sample_count - 1))

    distances = []
    try:
        for position in range(sample_count):
            left = int(str(first_hashes[aligned_index(position, len(first_hashes))]), 16)
            right = int(str(second_hashes[aligned_index(position, len(second_hashes))]), 16)
            distances.append((left ^ right).bit_count())
    except (TypeError, ValueError):
        return None
    return {
        "average_hamming_distance": round(sum(distances) / len(distances), 3),
        "max_hamming_distance": max(distances),
        "motion_energy_delta": round(
            abs(float(first.get("motion_energy") or 0) - float(second.get("motion_energy") or 0)), 3
        ),
        "duration_delta_seconds": round(
            abs(float(first.get("duration_seconds") or 0) - float(second.get("duration_seconds") or 0)), 3
        ),
        "compared_samples": sample_count,
    }


def _motion_profiles(gray_frames, cv2, np):
    changes = [
        float(np.mean(cv2.absdiff(current, previous)))
        for previous, current in zip(gray_frames, gray_frames[1:])
    ]
    return changes, *_optical_flow_motion_profiles(gray_frames, cv2, np)


def video_motion_prefix_metrics(path: str | Path, frames: int, fps: float) -> dict[str, Any]:
    """Sample only the visible interval of an 8k+1 clip, without re-encoding it."""
    cv2, np = _load_cv2_numpy()
    images = _sample_frames(Path(path), None, cv2, np, duration_seconds=frames / fps, end_frame=frames)
    gray = [cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) for image in images]
    changes, directions, centroids = _motion_profiles(gray, cv2, np)
    return {
        "status": "available", "duration_seconds": round(frames / fps, 3),
        "motion_profile": [round(value, 4) for value in changes],
        "motion_energy": round(float(np.mean(changes)), 3),
        "motion_direction_profile": directions, "motion_centroid_profile": centroids,
    }


def video_motion_reference_metrics(
    candidate: dict[str, Any], reference: dict[str, Any], *, sample_count: int = 12,
) -> dict[str, Any]:
    """Compare temporal motion shape against an explicit driving video.

    Pixel similarity is excluded because the driven character and environment
    may differ from the performer. The metric checks normalized motion timing,
    total motion energy, and duration.
    """
    if candidate.get("status") != "available" or reference.get("status") != "available":
        return {"status": "unavailable", "score": None, "error": "candidate or driving-video metrics unavailable"}
    candidate_profile = candidate.get("motion_profile")
    reference_profile = reference.get("motion_profile")
    if not isinstance(candidate_profile, list) or not isinstance(reference_profile, list):
        return {"status": "unavailable", "score": None, "error": "motion profile missing"}
    if len(candidate_profile) < 2 or len(reference_profile) < 2:
        return {"status": "unavailable", "score": None, "error": "motion profile has insufficient samples"}

    def resample(values: list, count: int) -> list[float]:
        source = [float(value) for value in values]
        result = []
        for index in range(count):
            position = index * (len(source) - 1) / max(count - 1, 1)
            left = int(math.floor(position))
            right = min(len(source) - 1, left + 1)
            fraction = position - left
            result.append(source[left] * (1.0 - fraction) + source[right] * fraction)
        return result

    count = max(3, min(int(sample_count), len(candidate_profile), len(reference_profile)))
    left = resample(candidate_profile, count)
    right = resample(reference_profile, count)
    left_mean = sum(left) / count
    right_mean = sum(right) / count
    left_std = math.sqrt(sum((value - left_mean) ** 2 for value in left) / count)
    right_std = math.sqrt(sum((value - right_mean) ** 2 for value in right) / count)
    if left_std < 1e-6 or right_std < 1e-6:
        correlation = 1.0 if left_std < 1e-6 and right_std < 1e-6 else 0.0
    else:
        correlation = sum(
            ((left[index] - left_mean) / left_std) * ((right[index] - right_mean) / right_std)
            for index in range(count)
        ) / count
    correlation = max(-1.0, min(1.0, correlation))
    shape_score = max(0.0, correlation) * 5.0
    candidate_energy = max(0.0, float(candidate.get("motion_energy") or left_mean))
    reference_energy = max(0.0, float(reference.get("motion_energy") or right_mean))
    energy_log_delta = abs(math.log((candidate_energy + 0.5) / (reference_energy + 0.5)))
    energy_score = max(0.0, 5.0 - energy_log_delta * 3.0)
    candidate_duration = max(0.0, float(candidate.get("duration_seconds") or 0.0))
    reference_duration = max(0.0, float(reference.get("duration_seconds") or 0.0))
    duration_delta_ratio = abs(candidate_duration - reference_duration) / max(reference_duration, 0.001)
    duration_score = max(0.0, 5.0 - duration_delta_ratio * 5.0)
    score = shape_score * 0.65 + energy_score * 0.25 + duration_score * 0.10
    spatial_metrics = _spatial_motion_reference_metrics(candidate, reference, count=count)
    if spatial_metrics is not None:
        score = (
            shape_score * 0.50
            + energy_score * 0.15
            + duration_score * 0.10
            + float(spatial_metrics["spatial_score"]) * 0.25
        )
    result = {
        "status": "available",
        "score": round(max(0.0, min(5.0, score)), 2),
        "trajectory_correlation": round(correlation, 4),
        "shape_score": round(shape_score, 2),
        "energy_score": round(energy_score, 2),
        "duration_score": round(duration_score, 2),
        "sample_count": count,
    }
    if spatial_metrics is None:
        result["spatial_evidence_status"] = "unavailable"
    else:
        result.update(spatial_metrics)
        result["spatial_evidence_status"] = "available"
    return result


def _resample_vector_profile(values: list, count: int) -> list[tuple[float, float]]:
    source = [
        (float(item[0]), float(item[1]))
        for item in values
        if isinstance(item, (list, tuple)) and len(item) == 2
    ]
    if len(source) < 2:
        return []
    result = []
    for index in range(count):
        position = index * (len(source) - 1) / max(count - 1, 1)
        left = int(math.floor(position))
        right = min(len(source) - 1, left + 1)
        fraction = position - left
        result.append((
            source[left][0] * (1.0 - fraction) + source[right][0] * fraction,
            source[left][1] * (1.0 - fraction) + source[right][1] * fraction,
        ))
    return result


def _spatial_motion_reference_metrics(
    candidate: dict[str, Any], reference: dict[str, Any], *, count: int,
) -> dict[str, Any] | None:
    candidate_direction = _resample_vector_profile(
        candidate.get("motion_direction_profile") or [], count,
    )
    reference_direction = _resample_vector_profile(
        reference.get("motion_direction_profile") or [], count,
    )
    candidate_centroid = _resample_vector_profile(
        candidate.get("motion_centroid_profile") or [], count,
    )
    reference_centroid = _resample_vector_profile(
        reference.get("motion_centroid_profile") or [], count,
    )
    if not all((candidate_direction, reference_direction, candidate_centroid, reference_centroid)):
        return None
    direction_similarities = []
    for left, right in zip(candidate_direction, reference_direction):
        left_norm = math.hypot(*left)
        right_norm = math.hypot(*right)
        if left_norm < 1e-6 or right_norm < 1e-6:
            continue
        cosine = (left[0] * right[0] + left[1] * right[1]) / (left_norm * right_norm)
        direction_similarities.append(max(-1.0, min(1.0, cosine)))
    if not direction_similarities:
        return None
    direction_similarity = sum(direction_similarities) / len(direction_similarities)
    direction_score = max(0.0, direction_similarity) * 5.0
    centroid_distance = sum(
        math.hypot(left[0] - right[0], left[1] - right[1])
        for left, right in zip(candidate_centroid, reference_centroid)
    ) / count
    centroid_score = max(0.0, 5.0 * (1.0 - centroid_distance / math.sqrt(2.0)))
    spatial_score = direction_score * 0.65 + centroid_score * 0.35
    return {
        "direction_similarity": round(direction_similarity, 4),
        "direction_score": round(direction_score, 2),
        "motion_centroid_distance": round(centroid_distance, 4),
        "motion_centroid_score": round(centroid_score, 2),
        "spatial_score": round(spatial_score, 2),
        "spatial_sample_count": len(direction_similarities),
    }


def video_metrics_are_near_duplicate(
    first: dict[str, Any],
    second: dict[str, Any],
    *,
    max_average_hamming: float,
    max_motion_energy_delta: float,
    max_duration_delta_seconds: float,
) -> tuple[bool, dict[str, float | int] | None]:
    distance = video_perceptual_distance(first, second)
    if distance is None:
        return False, None
    return (
        float(distance["average_hamming_distance"]) <= max_average_hamming
        and float(distance["motion_energy_delta"]) <= max_motion_energy_delta
        and float(distance["duration_delta_seconds"]) <= max_duration_delta_seconds,
        distance,
    )


def temporal_sample_evidence_error(
    metrics: dict[str, Any], *, context: str = "video"
) -> str | None:
    """Return a delivery error when temporal metrics lack enough samples."""
    if not isinstance(metrics, dict) or metrics.get("status") != "available":
        return None
    if metrics.get("temporal_sample_evidence") != "insufficient":
        return None
    sampled = metrics.get("sampled_frames")
    minimum = metrics.get("temporal_sample_minimum", settings.GENERATION_VIDEO_MIN_TEMPORAL_SAMPLES)
    return (
        f"{context} has insufficient temporal evidence: sampled_frames={sampled}, "
        f"minimum={minimum}"
    )


def video_technical_score(
    metrics: dict[str, Any],
    *,
    duration_low: float = 1.0,
    duration_high: float = 6.5,
    duration_soft_low: float = 0.5,
    duration_soft_high: float = 8.0,
) -> float:
    duration = float(metrics.get("duration_seconds") or 0.0)
    width = int(metrics.get("width") or 0)
    height = int(metrics.get("height") or 0)
    fps = float(metrics.get("fps") or 0.0)
    sampled_frames = int(metrics.get("sampled_frames") or 0)
    motion_energy = float(metrics.get("motion_energy") or 0.0)
    sharpness = float(metrics.get("sharpness") or 0.0)
    brightness = float(metrics.get("brightness") or 0.0)
    brightness_variance = float(metrics.get("brightness_variance") or 0.0)
    brightness_step_p95 = float(metrics.get("brightness_step_p95") or 0.0)
    motion_jitter_ratio = float(metrics.get("motion_jitter_ratio") or 0.0)
    static_transition_ratio = float(metrics.get("static_transition_ratio") or 0.0)
    max_black_run_seconds = float(metrics.get("max_black_run_seconds") or 0.0)

    resolution_score = min((width * height) / max(768 * 1344, 1), 1.0) * 5.0
    fps_score = _range_score(fps, low=7.5, high=30.5, soft_low=5.0, soft_high=36.0)
    duration_score = _range_score(
        duration,
        low=duration_low,
        high=duration_high,
        soft_low=duration_soft_low,
        soft_high=duration_soft_high,
    )
    sample_score = min(sampled_frames / 6.0, 1.0) * 5.0
    motion_score = _range_score(motion_energy, low=2.0, high=34.0, soft_low=0.4, soft_high=55.0)
    sharpness_score = _range_score(sharpness, low=8.0, high=220.0, soft_low=2.0, soft_high=380.0)
    exposure_score = max(0.0, 5.0 - min(abs(brightness - 128.0) / 25.6, 5.0))
    stability_score = max(0.0, 5.0 - min(brightness_variance / 180.0, 5.0))
    freeze_score = max(0.0, 5.0 - min(static_transition_ratio * 7.0, 5.0))
    black_score = max(0.0, 5.0 - min(max_black_run_seconds / 0.2 * 5.0, 5.0))
    exposure_step_score = max(0.0, 5.0 - min(brightness_step_p95 / 18.0, 5.0))
    motion_stability_score = max(0.0, 5.0 - min(motion_jitter_ratio * 2.5, 5.0))
    temporal_jump_ratio = float(metrics.get("temporal_jump_ratio") or 0.0)
    temporal_stability_score = (
        exposure_step_score * 0.6
        + motion_stability_score * 0.4
        - min(temporal_jump_ratio * 5.0, 5.0)
    )
    temporal_stability_score = max(0.0, temporal_stability_score)

    score = (
        resolution_score * 0.10
        + fps_score * 0.07
        + duration_score * 0.07
        + sample_score * 0.04
        + motion_score * 0.15
        + sharpness_score * 0.14
        + exposure_score * 0.09
        + stability_score * 0.07
        + freeze_score * 0.16
        + black_score * 0.05
        + temporal_stability_score * 0.06
    )
    return round(max(0.0, min(5.0, score)), 2)


def _max_consecutive_true(values: list[bool]) -> int:
    longest = current = 0
    for value in values:
        if value:
            current += 1
            longest = max(longest, current)
        else:
            current = 0
    return longest


def _optical_flow_motion_profiles(gray_frames, cv2, np) -> tuple[list[list[float]], list[list[float]]]:
    """Measure dominant motion direction and its normalized spatial center."""
    directions: list[list[float]] = []
    centroids: list[list[float]] = []
    for index in range(1, len(gray_frames)):
        flow = cv2.calcOpticalFlowFarneback(
            gray_frames[index - 1], gray_frames[index], None,
            0.5, 3, 15, 3, 5, 1.2, 0,
        )
        horizontal = flow[..., 0]
        vertical = flow[..., 1]
        magnitude = cv2.magnitude(horizontal, vertical)
        threshold = max(0.2, float(np.percentile(magnitude, 70)))
        mask = magnitude >= threshold
        if not bool(np.any(mask)):
            directions.append([0.0, 0.0])
            centroids.append([0.5, 0.5])
            continue
        weights = magnitude[mask]
        total = float(np.sum(weights))
        if total <= 1e-6:
            directions.append([0.0, 0.0])
            centroids.append([0.5, 0.5])
            continue
        mean_horizontal = float(np.sum(horizontal[mask] * weights) / total)
        mean_vertical = float(np.sum(vertical[mask] * weights) / total)
        norm = math.hypot(mean_horizontal, mean_vertical)
        if norm <= 1e-6:
            directions.append([0.0, 0.0])
        else:
            directions.append([
                round(mean_horizontal / norm, 4),
                round(mean_vertical / norm, 4),
            ])
        rows, columns = np.nonzero(mask)
        height, width = magnitude.shape[:2]
        centroids.append([
            round(float(np.sum(columns * weights) / total) / max(width - 1, 1), 4),
            round(float(np.sum(rows * weights) / total) / max(height - 1, 1), 4),
        ])
    return directions, centroids


def _color_histogram(frame):
    """Distribute each pixel over its eight neighboring BGR bins."""
    import numpy as np

    colors = frame.reshape(-1, 3).astype(np.float32) * (15.0 / 255.0)
    lower = np.minimum(colors.astype(np.int32), 14)
    fraction = colors - lower
    origin = (lower[:, 0] * 16 + lower[:, 1]) * 16 + lower[:, 2]
    hist = np.zeros(16 ** 3, dtype=np.float64)
    for b in (0, 1):
        blue = fraction[:, 0] if b else 1 - fraction[:, 0]
        for g in (0, 1):
            weight = blue * (fraction[:, 1] if g else 1 - fraction[:, 1])
            index = origin + b * 256 + g * 16
            hist += np.bincount(index, weight * (1 - fraction[:, 2]), minlength=hist.size)
            hist += np.bincount(index + 1, weight * fraction[:, 2], minlength=hist.size)
    return hist.astype(np.float32)


def _histogram_distance(first, second, cv2):
    distance = float(cv2.compareHist(first, second, cv2.HISTCMP_BHATTACHARYYA))
    return max(0.0, min(1.0, distance))


def _frame_histogram_distances(frames, cv2) -> list[float]:
    """Measure large content resets between adjacent sampled frames."""
    histograms = [_color_histogram(frame) for frame in frames]
    return [
        _histogram_distance(before, after, cv2)
        for before, after in zip(histograms, histograms[1:])
    ]


def _range_score(value: float, *, low: float, high: float, soft_low: float, soft_high: float) -> float:
    if not math.isfinite(value):
        return 0.0
    if low <= value <= high:
        return 5.0
    if value < low:
        return max(0.0, 5.0 * (value - soft_low) / max(low - soft_low, 1e-6))
    return max(0.0, 5.0 * (soft_high - value) / max(soft_high - high, 1e-6))


def _probe(path: Path, *, local_video_only: bool = False) -> dict[str, Any]:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            *(["-protocol_whitelist", "file", "-format_whitelist", "mov,matroska,webm"] if local_video_only else []),
            "-show_entries",
            "stream=codec_type,codec_name,pix_fmt,width,height,r_frame_rate,nb_frames,channels,sample_rate,duration,start_time:format=duration",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    data = json.loads(result.stdout)
    streams = data.get("streams") or []
    stream = next((item for item in streams if item.get("codec_type") == "video"), {})
    if not isinstance(stream, dict) or not stream:
        raise ValueError("ffprobe found no video stream")
    duration = float((data.get("format") or {}).get("duration") or 0)
    try:
        video_duration = float(stream.get("duration"))
        if not math.isfinite(video_duration) or video_duration <= 0:
            video_duration = None
    except (ValueError, TypeError):
        video_duration = None
    frames = str(stream.get("nb_frames") or "")
    width = int(stream.get("width") or 0)
    height = int(stream.get("height") or 0)
    fps = _parse_fps(str(stream.get("r_frame_rate") or "0/1"))
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("ffprobe reported a non-positive video duration")
    if width <= 0 or height <= 0:
        raise ValueError("ffprobe reported invalid video geometry")
    if not math.isfinite(fps) or fps <= 0:
        raise ValueError("ffprobe reported an invalid video frame rate")
    audio_stream = next((item for item in streams if item.get("codec_type") == "audio"), None)
    audio_duration = None
    video_start_time = _stream_start_time(stream)
    audio_start_time = _stream_start_time(audio_stream)
    if isinstance(audio_stream, dict):
        try:
            audio_duration = float(audio_stream.get("duration")) if audio_stream.get("duration") is not None else None
        except (TypeError, ValueError):
            audio_duration = None
        if audio_duration is None:
            try:
                audio_duration = float((data.get("format") or {}).get("duration") or 0) or None
            except (TypeError, ValueError):
                audio_duration = None
    return {
        "duration_seconds": duration,
        "video_duration_seconds": video_duration,
        "video_frame_count": int(frames) if frames.isdigit() else None,
        "width": width,
        "height": height,
        "fps": fps,
        "video_codec": stream.get("codec_name"),
        "pixel_format": stream.get("pix_fmt"),
        "high_bit_depth": any(
            token in str(stream.get("pix_fmt") or "").lower() for token in ("p10", "p12", "p14")
        ),
        "audio_present": audio_stream is not None,
        "audio_duration_seconds": audio_duration,
        "audio_video_start_delta_seconds": (
            abs(audio_start_time - video_start_time)
            if audio_start_time is not None and video_start_time is not None else None
        ),
        "audio_codec": audio_stream.get("codec_name") if isinstance(audio_stream, dict) else None,
        "audio_channels": int(audio_stream.get("channels") or 0) if isinstance(audio_stream, dict) else None,
        "audio_sample_rate": int(audio_stream.get("sample_rate") or 0) if isinstance(audio_stream, dict) else None,
    }


def _stream_start_time(stream: dict | None) -> float | None:
    if not isinstance(stream, dict) or stream.get("start_time") is None:
        return None
    try:
        return float(stream["start_time"])
    except (TypeError, ValueError):
        return None


def _audio_formats_match(previous_probe: dict[str, Any], current_probe: dict[str, Any]) -> bool:
    """Require adjacent clips to agree on audio presence and stream format."""
    previous_present = bool(previous_probe.get("audio_present"))
    current_present = bool(current_probe.get("audio_present"))
    if previous_present != current_present:
        return False
    if not previous_present:
        return True
    return all(
        previous_probe.get(key)
        and current_probe.get(key)
        and previous_probe.get(key) == current_probe.get(key)
        for key in ("audio_codec", "audio_channels", "audio_sample_rate")
    )


def _audio_signal_metrics(path: Path, duration_seconds: float) -> dict[str, Any]:
    """Measure whether an audio stream contains usable signal, not only packets."""
    try:
        result = subprocess.run(
            [
                "ffmpeg", "-v", "info", "-i", str(path), "-vn",
                "-af", "silencedetect=noise=-45dB:d=0.25,astats=metadata=1,ebur128=peak=true:framelog=verbose",
                "-f", "null", "-",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
        if result.returncode != 0:
            raise ValueError(f"ffmpeg audio analysis failed with exit code {result.returncode}")
        output = f"{result.stdout}\n{result.stderr}"
        starts = [float(value) for value in re.findall(r"silence_start:\s*([0-9.]+)", output)]
        ends = [float(value) for value in re.findall(r"silence_end:\s*([0-9.]+)", output)]
        silent_seconds = 0.0
        for index, start in enumerate(starts):
            end = ends[index] if index < len(ends) else duration_seconds
            silent_seconds += max(0.0, min(float(duration_seconds), end) - max(0.0, start))
        peak_values = [
            float(value) for value in re.findall(
                r"Peak level dB:\s*(-?(?:\d+(?:\.\d+)?|inf))", output, re.I
            ) if value.lower() not in {"inf", "-inf"}
        ]
        rms_values = [
            float(value) for value in re.findall(
                r"RMS level dB:\s*(-?(?:\d+(?:\.\d+)?|inf))", output, re.I
            ) if value.lower() not in {"inf", "-inf"}
        ]
        if not peak_values and not rms_values:
            raise ValueError("ffmpeg audio analysis produced no measurable signal")
        silence_ratio = min(1.0, silent_seconds / max(float(duration_seconds), 1e-6))
        peak_db = max(peak_values) if peak_values else None
        rms_db = max(rms_values) if rms_values else None
        integrated_lufs_values = [
            float(value) for value in re.findall(
                r"\bI:\s*(-?(?:\d+(?:\.\d+)?|inf))\s*LUFS", output, re.I
            ) if value.lower() not in {"inf", "-inf"}
        ]
        true_peak_values = [
            float(value) for value in re.findall(
                r"\bPeak:\s*(-?(?:\d+(?:\.\d+)?|inf))\s*dBFS", output, re.I
            ) if value.lower() not in {"inf", "-inf"}
        ]
        near_silent = bool(
            (
                peak_db is not None
                and peak_db <= settings.GENERATION_VIDEO_AUDIO_NEAR_SILENT_PEAK_DB
            )
            or silence_ratio >= settings.GENERATION_VIDEO_AUDIO_SILENCE_RATIO
        )
        clipping = bool(
            peak_db is not None
            and peak_db >= settings.GENERATION_VIDEO_AUDIO_CLIPPING_PEAK_DB
        )
        return {
            "audio_silence_ratio": round(silence_ratio, 3),
            "audio_peak_db": round(peak_db, 2) if peak_db is not None else None,
            "audio_rms_db": round(rms_db, 2) if rms_db is not None else None,
            "audio_integrated_lufs": round(integrated_lufs_values[-1], 2) if integrated_lufs_values else None,
            "audio_true_peak_db": round(max(true_peak_values), 2) if true_peak_values else None,
            "audio_signal_status": "near_silent" if near_silent else "usable",
            "audio_clipping_status": "clipped" if clipping else "ok",
        }
    except Exception as exc:
        return {
            "audio_signal_status": "unavailable",
            "audio_signal_error": str(exc),
        }


def _audio_visual_alignment_metrics(
    path: Path,
    motion_values: list[float],
    duration_seconds: float,
) -> dict[str, Any]:
    """Compare decoded audio activity with sampled visual motion over time.

    This is a bounded timing signal, not a lip-reading model. It helps surface
    clips where dialogue/audio is active while the generated picture remains
    frozen, or where the strongest visual response consistently trails audio.
    """
    if len(motion_values) < 3 or duration_seconds <= 0:
        return {"status": "not_applicable"}
    try:
        import numpy as np

        sample_rate = 8000
        result = subprocess.run(
            [
                "ffmpeg", "-v", "error", "-i", str(path), "-vn",
                "-ac", "1", "-ar", str(sample_rate), "-f", "f32le", "pipe:1",
            ],
            capture_output=True,
            check=True,
            timeout=90,
        )
        audio = np.frombuffer(result.stdout, dtype=np.float32)
        if audio.size < sample_rate // 4:
            raise ValueError("decoded audio is too short for audio/visual alignment")
        edges = np.linspace(0, audio.size, len(motion_values) + 1, dtype=int)
        audio_rms = np.asarray([
            float(np.sqrt(np.mean(np.square(audio[start:end]))))
            for start, end in zip(edges, edges[1:])
            if end > start
        ], dtype=float)
        if len(audio_rms) != len(motion_values):
            raise ValueError("audio and motion samples could not be aligned")
        audio_activity = np.maximum(audio_rms - np.percentile(audio_rms, 10), 0.0)
        motion = np.asarray(motion_values, dtype=float)
        motion_activity = np.maximum(motion - np.percentile(motion, 10), 0.0)
        if float(np.std(audio_activity)) < 1e-8 or float(np.std(motion_activity)) < 1e-8:
            return {
                "status": "insufficient_variation",
                "audio_activity_ratio": round(float(np.mean(audio_activity > 0)), 3),
                "visual_motion_activity_ratio": round(float(np.mean(motion_activity > 0)), 3),
            }
        audio_norm = (audio_activity - np.mean(audio_activity)) / max(float(np.std(audio_activity)), 1e-8)
        motion_norm = (motion_activity - np.mean(motion_activity)) / max(float(np.std(motion_activity)), 1e-8)
        interval = float(duration_seconds) / max(len(motion_values), 1)
        best_correlation = -1.0
        best_lag = 0
        max_lag = min(2, len(motion_norm) // 4)
        for lag in range(-max_lag, max_lag + 1):
            if lag < 0:
                correlation = float(np.mean(audio_norm[-lag:] * motion_norm[:lag]))
            elif lag > 0:
                correlation = float(np.mean(audio_norm[:-lag] * motion_norm[lag:]))
            else:
                correlation = float(np.mean(audio_norm * motion_norm))
            if correlation > best_correlation:
                best_correlation = correlation
                best_lag = lag
        score = max(0.0, min(5.0, 5.0 * (best_correlation + 1.0) / 2.0))
        return {
            "status": "available",
            "correlation": round(best_correlation, 3),
            "lag_seconds": round(best_lag * interval, 3),
            "score": round(score, 2),
            "audio_activity_ratio": round(float(np.mean(audio_activity > 0)), 3),
            "visual_motion_activity_ratio": round(float(np.mean(motion_activity > 0)), 3),
            "sample_count": len(motion_values),
        }
    except Exception as exc:
        return {"status": "unavailable", "error": str(exc)}


def video_boundary_continuity(video_paths: list[str | Path]) -> dict[str, Any]:
    """Measure technical discontinuities at adjacent shot boundaries.

    A hard cut is not inherently an error, so this is an evidence report rather
    than a blanket similarity gate. It catches accidental black frames,
    extreme exposure jumps, mismatched geometry, and other failures that a
    semantic VLM review can overlook.
    """
    paths = [Path(path) for path in video_paths if path]
    if len(paths) < 2:
        return {"status": "not_applicable", "boundary_count": 0, "boundaries": []}
    try:
        cv2, np = _load_cv2_numpy()
        boundaries = []
        for index, (previous, current) in enumerate(zip(paths, paths[1:]), start=1):
            previous_frame = _read_boundary_frame(previous, cv2, np, from_end=True)
            current_frame = _read_boundary_frame(current, cv2, np, from_end=False)
            previous_probe = _probe(previous)
            current_probe = _probe(current)
            previous_gray = cv2.cvtColor(previous_frame, cv2.COLOR_BGR2GRAY)
            current_gray = cv2.cvtColor(current_frame, cv2.COLOR_BGR2GRAY)
            previous_hsv = cv2.cvtColor(previous_frame, cv2.COLOR_BGR2HSV)
            current_hsv = cv2.cvtColor(current_frame, cv2.COLOR_BGR2HSV)
            previous_small = cv2.resize(previous_frame, (256, 144), interpolation=cv2.INTER_AREA)
            current_small = cv2.resize(current_frame, (256, 144), interpolation=cv2.INTER_AREA)
            brightness_delta = abs(
                float(np.mean(previous_gray)) - float(np.mean(current_gray))
            ) / 255.0
            saturation_delta = abs(
                float(np.mean(previous_hsv[:, :, 1]))
                - float(np.mean(current_hsv[:, :, 1]))
            ) / 255.0
            contrast_delta = abs(
                float(np.std(previous_gray)) - float(np.std(current_gray))
            ) / 255.0
            pixel_delta = float(np.mean(cv2.absdiff(previous_small, current_small))) / 255.0
            histogram_distance = _histogram_distance(
                _color_histogram(previous_small), _color_histogram(current_small), cv2
            )
            severe = brightness_delta >= 0.65 and histogram_distance >= 0.7
            severe_style = (
                (saturation_delta >= 0.35 or contrast_delta >= 0.4)
                and histogram_distance >= 0.7
            )
            abrupt_visual_jump = _is_abrupt_visual_jump(pixel_delta, histogram_distance)
            previous_fps = float(previous_probe.get("fps") or 0.0)
            current_fps = float(current_probe.get("fps") or 0.0)
            fps_match = (
                previous_fps > 0
                and current_fps > 0
                and abs(previous_fps - current_fps) <= 2.0
            )
            previous_pixel_format = str(previous_probe.get("pixel_format") or "").lower()
            current_pixel_format = str(current_probe.get("pixel_format") or "").lower()
            pixel_format_match = bool(previous_pixel_format and current_pixel_format) and (
                previous_pixel_format == current_pixel_format
            )
            previous_audio_present = bool(previous_probe.get("audio_present"))
            current_audio_present = bool(current_probe.get("audio_present"))
            audio_format_match = _audio_formats_match(previous_probe, current_probe)
            boundaries.append({
                "boundary_index": index,
                "previous_path": str(previous),
                "current_path": str(current),
                "previous_geometry": [previous_probe["width"], previous_probe["height"]],
                "current_geometry": [current_probe["width"], current_probe["height"]],
                "previous_fps": round(previous_fps, 3),
                "current_fps": round(current_fps, 3),
                "fps_delta": round(abs(previous_fps - current_fps), 3),
                "fps_match": fps_match,
                "previous_pixel_format": previous_pixel_format,
                "current_pixel_format": current_pixel_format,
                "pixel_format_match": pixel_format_match,
                "previous_audio_present": previous_audio_present,
                "current_audio_present": current_audio_present,
                "previous_audio_codec": previous_probe.get("audio_codec"),
                "current_audio_codec": current_probe.get("audio_codec"),
                "previous_audio_channels": previous_probe.get("audio_channels"),
                "current_audio_channels": current_probe.get("audio_channels"),
                "previous_audio_sample_rate": previous_probe.get("audio_sample_rate"),
                "current_audio_sample_rate": current_probe.get("audio_sample_rate"),
                "audio_format_match": audio_format_match,
                "geometry_match": (
                    previous_probe["width"] == current_probe["width"]
                    and previous_probe["height"] == current_probe["height"]
                ),
                "brightness_delta": round(brightness_delta, 3),
                "saturation_delta": round(saturation_delta, 3),
                "contrast_delta": round(contrast_delta, 3),
                "pixel_delta": round(pixel_delta, 3),
                "histogram_distance": round(histogram_distance, 3),
                "severe_exposure_or_black_transition": severe,
                "severe_style_transition": severe_style,
                "abrupt_visual_jump": abrupt_visual_jump,
            })
        severe_count = sum(item["severe_exposure_or_black_transition"] for item in boundaries)
        severe_style_count = sum(item["severe_style_transition"] for item in boundaries)
        visual_jump_count = sum(item["abrupt_visual_jump"] for item in boundaries)
        geometry_mismatch_count = sum(not item["geometry_match"] for item in boundaries)
        fps_mismatch_count = sum(not item["fps_match"] for item in boundaries)
        pixel_format_mismatch_count = sum(not item["pixel_format_match"] for item in boundaries)
        audio_format_mismatch_count = sum(not item["audio_format_match"] for item in boundaries)
        return {
            "status": "available",
            "boundary_count": len(boundaries),
            "severe_transition_count": severe_count,
            "severe_style_transition_count": severe_style_count,
            "visual_jump_count": visual_jump_count,
                "cut_smoothness_score": round(
                    max(0.0, 5.0 - sum(
                        min(1.5, item["pixel_delta"] * 1.5 + item["histogram_distance"] * 1.5)
                        for item in boundaries
                    ) / max(1, len(boundaries))),
                    2,
                ),
            "geometry_mismatch_count": geometry_mismatch_count,
            "fps_mismatch_count": fps_mismatch_count,
            "pixel_format_mismatch_count": pixel_format_mismatch_count,
            "audio_format_mismatch_count": audio_format_mismatch_count,
            "boundaries": boundaries,
        }
    except Exception as exc:
        return {
            "status": "unavailable",
            "boundary_count": max(0, len(paths) - 1),
            "boundaries": [],
            "error": str(exc),
        }


def _is_abrupt_visual_jump(pixel_delta: float, histogram_distance: float) -> bool:
    """Classify a boundary with an unusually large unaccounted visual jump."""
    return pixel_delta >= 0.72 and histogram_distance >= 0.72


def video_start_frame_reference_metrics(
    video_path: str | Path,
    reference_image: str | Path | None,
) -> dict[str, Any]:
    """Compare a generated clip's first frame with its locked keyframe."""
    return _video_boundary_frame_reference_metrics(video_path, reference_image, from_end=False)


def video_end_frame_reference_metrics(
    video_path: str | Path,
    reference_image: str | Path | None,
) -> dict[str, Any]:
    """Compare a generated clip's last frame with its locked end-frame target."""
    return _video_boundary_frame_reference_metrics(video_path, reference_image, from_end=True)


def video_continuity_reference_metrics(
    video_path: str | Path,
    reference_image: str | Path | None,
) -> dict[str, Any]:
    """Compare a clip's opening frame with the accepted prior-shot tail frame."""
    result = _video_boundary_frame_reference_metrics(video_path, reference_image, from_end=False)
    if result.get("status") == "available":
        result["boundary"] = "continuity_start"
    return result


def video_frame_reference_metrics(
    video_path: str | Path,
    reference_image: str | Path | None,
    frame_index: int,
) -> dict[str, Any]:
    """Compare a requested internal video frame with a locked keyframe image."""
    if not reference_image:
        return {"status": "not_applicable"}
    try:
        cv2, np = _load_cv2_numpy()
        frame = _read_frame_at_index(Path(video_path), cv2, frame_index)
        result = _frame_reference_metrics(frame, reference_image, cv2, np)
        result.update(boundary="internal", frame_index=frame_index)
        return result
    except Exception as exc:
        return {
            "status": "unavailable",
            "frame_index": frame_index,
            "error": str(exc),
        }


def _video_boundary_frame_reference_metrics(
    video_path: str | Path,
    reference_image: str | Path | None,
    *,
    from_end: bool,
) -> dict[str, Any]:
    """Compare one video boundary frame with a locked reference image."""
    if not reference_image:
        return {"status": "not_applicable"}
    try:
        cv2, np = _load_cv2_numpy()
        boundary_frame = _read_boundary_frame(Path(video_path), cv2, np, from_end=from_end)
        result = _frame_reference_metrics(boundary_frame, reference_image, cv2, np)
        result["boundary"] = "end" if from_end else "start"
        return result
    except Exception as exc:
        return {"status": "unavailable", "error": str(exc)}


def _frame_reference_metrics(frame, reference_image: str | Path, cv2, np) -> dict[str, Any]:
    reference = cv2.imread(str(reference_image), cv2.IMREAD_COLOR)
    if reference is None:
        raise RuntimeError("video frame or reference image is unreadable")
    frame = cv2.resize(frame, (256, 144), interpolation=cv2.INTER_AREA)
    reference = cv2.resize(reference, (256, 144), interpolation=cv2.INTER_AREA)
    boundary_gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    reference_gray = cv2.cvtColor(reference, cv2.COLOR_BGR2GRAY)
    brightness_delta = abs(
        float(np.mean(boundary_gray)) - float(np.mean(reference_gray))
    ) / 255.0
    pixel_delta = float(np.mean(cv2.absdiff(frame, reference))) / 255.0
    histogram_distance = _histogram_distance(
        _color_histogram(frame), _color_histogram(reference), cv2
    )
    score = max(
        0.0,
        min(5.0, 5.0 * (0.35 * (1.0 - pixel_delta) + 0.65 * (1.0 - histogram_distance))),
    )
    return {
        "status": "available",
        "reference_image": str(reference_image),
        "histogram_method": "bgr-16-soft-v1",
        "brightness_delta": round(brightness_delta, 3),
        "pixel_delta": round(pixel_delta, 3),
        "histogram_distance": round(histogram_distance, 3),
        "score": round(score, 2),
    }


def _read_position(capture, cv2, index: int):
    """Never label a frame as a keyframe when the backend could not seek there."""
    prop = cv2.CAP_PROP_POS_FRAMES
    if capture.get(prop) != index:
        if not capture.set(prop, index) or capture.get(prop) != index:
            raise RuntimeError(f"Cannot seek to video frame {index}")
    ok, frame = capture.read()
    if not ok or frame is None or capture.get(prop) != index + 1:
        raise RuntimeError(f"Cannot confirm decoded video frame {index}")
    return frame


def _read_boundary_frame(path: Path, cv2, np, *, from_end: bool):
    capture = cv2.VideoCapture(str(path))
    if not capture.isOpened():
        raise RuntimeError(f"Video cannot be opened for boundary analysis: {path}")
    try:
        frame_count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if frame_count <= 0:
            raise RuntimeError(f"Video has no frames for boundary analysis: {path}")
        return _read_position(capture, cv2, frame_count - 1 if from_end else 0)
    finally:
        capture.release()


def _read_frame_at_index(path: Path, cv2, frame_index: int):
    if isinstance(frame_index, bool) or not isinstance(frame_index, int) or frame_index < 0:
        raise RuntimeError("Video frame index must be a nonnegative integer")
    capture = cv2.VideoCapture(str(path))
    if not capture.isOpened():
        raise RuntimeError(f"Video cannot be opened for frame analysis: {path}")
    try:
        frame_count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if frame_index >= frame_count:
            raise RuntimeError(
                f"Requested frame {frame_index} exceeds video frame count {frame_count}: {path}"
            )
        return _read_position(capture, cv2, frame_index)
    finally:
        capture.release()


def _parse_fps(value: str) -> float:
    if "/" not in value:
        return float(value or 0)
    numerator, denominator = value.split("/", 1)
    denominator_value = float(denominator or 1)
    return float(numerator or 0) / denominator_value if denominator_value else 0.0


def _sample_frames(
    path: Path,
    max_samples: int | None,
    cv2,
    np,
    *,
    duration_seconds: float | None = None,
    end_frame: int | None = None,
) -> list[Any]:
    capture = cv2.VideoCapture(str(path))
    if not capture.isOpened():
        raise RuntimeError(f"Cannot open video: {path}")
    try:
        frame_count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if end_frame is not None:
            if not 2 <= end_frame <= frame_count:
                raise ValueError("Video does not cover the requested motion interval")
            frame_count = end_frame
        if frame_count <= 0:
            raise RuntimeError(f"Video has no readable frames: {path}")
        if max_samples is None:
            # Dense enough to expose short temporal defects while keeping a
            # long-form composition bounded for local review and ranking.
            duration = max(0.0, float(duration_seconds or 0.0))
            target_samples = max(24, int(math.ceil(duration * 4.0)) + 1)
            target_samples = min(96, target_samples)
        else:
            target_samples = max(2, int(max_samples))
        sample_count = min(target_samples, frame_count)
        positions = np.linspace(0, frame_count - 1, sample_count, dtype=int)
        frames = []
        for position in positions:
            frame = _read_position(capture, cv2, int(position))
            frames.append(cv2.resize(frame, (256, 144), interpolation=cv2.INTER_AREA))
    finally:
        capture.release()
    if len(frames) < 2:
        raise RuntimeError(f"Video has too few sampled frames: {path}")
    return frames


def _load_cv2_numpy():
    try:
        import cv2
        import numpy as np
    except ModuleNotFoundError as exc:
        raise RuntimeError("Video technical metrics require opencv-python and numpy") from exc
    return cv2, np
