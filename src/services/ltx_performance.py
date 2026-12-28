"""Offline, single-subject performance measurements for generated LTX drafts."""

from __future__ import annotations

import hashlib
import io
import json
import math
import statistics
import subprocess
from pathlib import Path

from src.services.ltx_preview import PreviewSettings, validate_reference_frames
from src.services.ltx_preview_assets import ASSETS, LTX_WEIGHTS, MODEL_DIR

FACE_MODEL = MODEL_DIR.parent / "face-review" / "face_landmarker.task"
MODEL_URL = "https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task"
MODEL_SHA256 = "64184e229b263107bc2b804c6625db1341ff2bb731874b0bcc2fe6544e0bc9ff"
MODEL_BYTES = 3758596
CHANNELS = ("yaw_degrees", "smile", "blink_left", "blink_right")


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def verify_model(data: bytes):
    if len(data) != MODEL_BYTES or _digest(data) != MODEL_SHA256:
        raise ValueError("Unexpected face landmarker size or SHA-256")


def _read(path: Path, limit: int):
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"Expected a regular file: {path}")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"File exceeds size limit: {path.name}")
    return data


def _checked_file(path, sha, limit):
    data = _read(path, limit)
    if _digest(data) != sha:
        raise ValueError(f"{path.name} no longer matches preview.json")
    return data


def _report(directory: Path):
    report = json.loads(_read(directory / "preview.json", 1024**2))
    if (
        not isinstance(report, dict)
        or report.get("kind") != "ltx_preview"
        or report.get("draft") is not True
    ):
        raise ValueError("This tool only reads LTX preview directories")
    if report.get("model") != LTX_WEIGHTS or report.get("asset_sha256") != {
        a.name: a.sha256 for a in ASSETS
    }:
        raise ValueError("Unknown draft model or asset versions")
    cfg = report.get("settings")
    if not isinstance(cfg, dict) or set(cfg) != {"width", "height", "fps", "seed", "frames"}:
        raise ValueError("Invalid draft settings")
    config = PreviewSettings(**cfg)
    if not isinstance(report.get("prompt"), str) or not report["prompt"].strip():
        raise ValueError("Missing draft caption")
    if report.get("device") not in ("cpu", "mps"):
        raise ValueError("Invalid draft device")
    for key in ("source_sha256", "keyframe_sha256", "video_sha256"):
        digest = report.get(key)
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)
        ):
            raise ValueError(f"Invalid {key}")
    guides = report.get("guidance", [])
    if not isinstance(guides, list) or not all(isinstance(row, dict) for row in guides):
        raise ValueError("Invalid draft guidance")
    validate_reference_frames(
        [row.get("frame_index") for row in guides], config, report.get("guide_region")
    )
    for guide in guides:
        if guide.get("time_seconds") != guide["frame_index"] / config.fps:
            raise ValueError("Reference timing does not match frame index")
    return report, config


def _samples(directory, report, cfg):
    from PIL import Image
    import numpy as np

    def still(name, sha):
        data = _checked_file(directory / name, sha, 4 * 1024**2)
        with Image.open(io.BytesIO(data), formats=("PNG",)) as image:
            if image.size != (cfg.width, cfg.height) or image.mode != "RGB" or image.is_animated:
                raise ValueError(f"Invalid reference: {name}")
            return np.array(image)

    targets = {0: still("keyframe.png", report.get("keyframe_sha256"))}
    for guide in report.get("guidance", []):
        i = guide["frame_index"]
        name = f"keyframe-{i:03d}.png"
        if guide.get("keyframe") != name:
            raise ValueError("Keyframe filename does not match its frame index")
        targets[i] = still(name, guide.get("keyframe_sha256"))
    video = _checked_file(directory / "preview.mp4", report.get("video_sha256"), 32 * 1024**2)
    return targets, video


def _decode(video, cfg):
    """Decode from byte zero, including B frames, with no seeks or external inputs."""
    import numpy as np

    common = ["-v", "error", "-protocol_whitelist", "pipe", "-f", "mov"]
    probe = subprocess.run(
        [
            "ffprobe",
            *common,
            "-show_entries",
            "stream=width,height,codec_name,avg_frame_rate,nb_frames",
            "-of",
            "json",
            "pipe:0",
        ],
        input=video,
        capture_output=True,
        check=True,
        timeout=20,
    )
    streams = json.loads(probe.stdout).get("streams")
    if not isinstance(streams, list) or len(streams) != 1:
        raise ValueError("Expected a single video stream")
    expected = {
        "width": cfg.width,
        "height": cfg.height,
        "codec_name": "h264",
        "avg_frame_rate": f"{cfg.fps}/1",
        "nb_frames": str(cfg.frames),
    }
    if any(streams[0].get(k) != v for k, v in expected.items()):
        raise ValueError("Preview video disagrees with its reported settings")
    result = subprocess.run(
        [
            "ffmpeg",
            *common,
            "-i",
            "pipe:0",
            "-frames:v",
            str(cfg.frames + 1),
            "-fps_mode",
            "passthrough",
            "-vf",
            f"scale={cfg.width}:{cfg.height}",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ],
        input=video,
        capture_output=True,
        check=True,
        timeout=45,
    )
    if len(result.stdout) != cfg.frames * cfg.height * cfg.width * 3 or result.stderr:
        raise ValueError("Failed to decode the complete draft")
    return np.frombuffer(result.stdout, dtype=np.uint8).reshape(
        cfg.frames, cfg.height, cfg.width, 3
    )


def _extract(result, label):
    if not (
        len(result.face_landmarks)
        == len(result.face_blendshapes)
        == len(result.facial_transformation_matrixes)
        == 1
    ):
        raise ValueError(f"{label}: expected exactly one visible face")
    matrix = result.facial_transformation_matrixes[0]
    scores = {entry.category_name: float(entry.score) for entry in result.face_blendshapes[0]}
    names = ("mouthSmileLeft", "mouthSmileRight", "eyeBlinkLeft", "eyeBlinkRight")
    if not all(0 <= scores.get(k, -1) <= 1 for k in names):
        raise ValueError(f"{label}: incomplete facial coefficients")
    x, z = float(matrix[0, 2]), float(matrix[2, 2])
    if not math.isfinite(x) or not math.isfinite(z) or math.hypot(x, z) < 1e-5:
        raise ValueError(f"{label}: invalid head pose")
    return {
        "yaw_degrees": round(math.degrees(math.atan2(x, z)), 3),
        "smile": round((scores[names[0]] + scores[names[1]]) / 2, 4),
        "blink_left": round(scores[names[2]], 4),
        "blink_right": round(scores[names[3]], 4),
    }


def _differences(actual, target):
    delta = {k: abs(actual[k] - target[k]) for k in CHANNELS}
    delta["yaw_degrees"] = min(delta["yaw_degrees"], 360 - delta["yaw_degrees"])
    return {k: round(v, 4) for k, v in delta.items()}


def _low_motion(frames, fps):
    """Longest run of sub-threshold mean absolute luma changes at preview scale."""
    import cv2
    import numpy as np

    previous = None
    run = longest = 0
    first = None
    for index, rgb in enumerate(frames):
        small = cv2.resize(rgb, (256, 144), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(small, cv2.COLOR_RGB2GRAY)
        if previous is not None:
            delta = float(np.mean(cv2.absdiff(previous, gray)))
            run = run + 1 if delta < 0.5 else 0
            if run > longest:
                longest, first = run, index - run
        previous = gray
    return {
        "start_frame": first,
        "transitions": longest,
        "seconds": round(longest / fps, 3),
        "mean_luma_delta_below": 0.5,
    }


def _measure(samples, targets):
    # Retain the requested frame and a five-frame median independently. A single
    # well-matched frame should not disguise a large change immediately beside it.
    checkpoints = []
    for index, goal in sorted(targets.items()):
        start = max(0, min(index - 2, len(samples) - 5))
        window = samples[start : start + 5]
        median = {k: statistics.median(row[k] for row in window) for k in CHANNELS}
        checkpoints.append(
            {
                "frame_index": index,
                "target": goal,
                "actual": samples[index],
                "error": _differences(samples[index], goal),
                "window_start": start,
                "median": median,
                "median_error": _differences(median, goal),
            }
        )
    changes = [_differences(b, a) for a, b in zip(samples, samples[1:])]
    peaks = {}
    for k in CHANNELS:
        peak = max(range(len(changes)), key=lambda i: changes[i][k])
        peaks[k] = {"frame_index": peak + 1, "change": changes[peak][k]}
    return {"checkpoints": checkpoints, "largest_step": peaks, "frames": samples}


def _paired(base, take):
    for key in (
        "settings",
        "prompt",
        "source_sha256",
        "keyframe_sha256",
        "device",
        "scene",
        "asset_sha256",
    ):
        if base.get(key) != take.get(key):
            raise ValueError(f"Paired comparison requires the same {key}")
    if base.get("guidance"):
        raise ValueError("Baseline must use first-frame guidance only")
    if not take.get("guidance"):
        raise ValueError("The comparison draft must have additional keyframes")


def review(directory: Path, *, baseline: Path | None = None, model: Path = FACE_MODEL):
    """Report measurements only. No identity, emotion inference or release approval."""
    report, cfg = _report(directory)
    images, video = _samples(directory, report, cfg)
    inputs = [("take", report, video)]
    if baseline is not None:
        base, _ = _report(baseline)
        _paired(base, report)
        _, baseline_video = _samples(baseline, base, cfg)
        inputs.append(("baseline", base, baseline_video))

    data = _read(model, MODEL_BYTES)
    verify_model(data)
    import mediapipe as mp

    options = mp.tasks.vision.FaceLandmarkerOptions(
        base_options=mp.tasks.BaseOptions(
            model_asset_buffer=data, delegate=mp.tasks.BaseOptions.Delegate.CPU
        ),
        num_faces=2,
        output_face_blendshapes=True,
        output_facial_transformation_matrixes=True,
    )
    evidence = {
        "kind": "ltx_performance_measurements",
        "draft": True,
        "settings": report["settings"],
        "mediapipe_version": mp.__version__,
        "face_model_sha256": MODEL_SHA256,
        "target_sha256": {
            "0": report["keyframe_sha256"],
            **{
                str(row["frame_index"]): row["keyframe_sha256"]
                for row in report.get("guidance", [])
            },
        },
    }
    if report.get("guide_region") is not None:
        evidence["guide_region"] = report["guide_region"]
    with mp.tasks.vision.FaceLandmarker.create_from_options(options) as detector:

        def measure(rgb, label):
            return _extract(
                detector.detect(mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)), label
            )

        goals = {i: measure(rgb, f"target {i}") for i, rgb in images.items()}
        for name, entry, blob in inputs:
            frames = _decode(blob, cfg)
            samples = [measure(frame, f"{name} frame {i}") for i, frame in enumerate(frames)]
            evidence[name] = {
                "longest_low_motion": _low_motion(frames, cfg.fps),
                "video_sha256": entry["video_sha256"],
                **_measure(samples, goals),
            }
    return evidence
