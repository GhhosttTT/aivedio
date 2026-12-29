"""Optional local face-identity evidence for generated video acceptance."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from src.config import settings


def audit_video_identity(video_path: str, reference_path: str | None) -> dict:
    """Compare sampled video faces with the approved identity reference.

    The main API environment intentionally does not import InsightFace. When
    a compatible runtime is configured, the small worker process performs the
    expensive ONNX inference and returns JSON evidence instead.
    """
    if not bool(getattr(settings, "FACE_IDENTITY_AUDIT_ENABLED", False)):
        return {"status": "disabled", "reason": "face_identity_audit_disabled"}
    if not reference_path or not Path(reference_path).is_file():
        return {"status": "unavailable", "error": "identity reference image is missing"}
    if not Path(video_path).is_file():
        return {"status": "unavailable", "error": "video file is missing"}
    runtime = str(getattr(settings, "FACE_IDENTITY_RUNTIME", "") or "").strip() or sys.executable
    worker = Path(__file__).resolve().parents[2] / "scripts" / "face_identity_audit_worker.py"
    if not worker.is_file():
        return {"status": "unavailable", "error": f"face audit worker is missing: {worker}"}
    command = [
        runtime,
        str(worker),
        "--video", str(Path(video_path).resolve()),
        "--reference", str(Path(reference_path).resolve()),
        "--model-root", str(getattr(settings, "FACE_IDENTITY_MODEL_ROOT", "") or ""),
        "--sample-count", str(max(4, int(getattr(settings, "FACE_IDENTITY_SAMPLE_COUNT", 12)))),
        "--min-similarity", str(float(getattr(settings, "FACE_IDENTITY_MIN_SIMILARITY", 0.58))),
        "--min-detection-ratio", str(float(getattr(settings, "FACE_IDENTITY_MIN_DETECTION_RATIO", 0.75))),
        "--safe-margin", str(float(getattr(settings, "FACE_IDENTITY_SAFE_MARGIN", 0.04))),
        "--min-safe-frame-ratio", str(float(getattr(settings, "FACE_IDENTITY_MIN_SAFE_FRAME_RATIO", 0.75))),
    ]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=max(30, int(getattr(settings, "FACE_IDENTITY_TIMEOUT_SECONDS", 300))),
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "unavailable", "error": str(exc)}
    marker = "FACE_AUDIT_RESULT="
    result_line = next(
        (line[len(marker):].strip() for line in reversed(completed.stdout.splitlines()) if line.startswith(marker)),
        None,
    )
    if completed.returncode != 0 or not result_line:
        return {
            "status": "unavailable",
            "error": (completed.stderr or completed.stdout or "face audit worker returned no result")[-1000:],
            "return_code": completed.returncode,
        }
    try:
        result = json.loads(result_line)
    except (TypeError, ValueError) as exc:
        return {"status": "unavailable", "error": f"invalid face audit JSON: {exc}"}
    return result if isinstance(result, dict) else {"status": "unavailable", "error": "invalid face audit result"}
