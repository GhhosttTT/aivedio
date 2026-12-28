"""Optional local face repair candidate with a second identity audit gate."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from src.config import settings


def repair_video_identity(video_path: str, reference_path: str | None) -> dict:
    if not bool(getattr(settings, "FACE_IDENTITY_REPAIR_ENABLED", False)):
        return {"status": "disabled", "reason": "face_identity_repair_disabled"}
    source = Path(video_path).resolve()
    reference = Path(reference_path).resolve() if reference_path else None
    if not source.is_file() or reference is None or not reference.is_file():
        return {"status": "unavailable", "error": "video or reference image is missing"}
    worker = Path(__file__).resolve().parents[2] / "scripts" / "face_identity_repair_worker.py"
    swapper = Path(getattr(settings, "FACE_IDENTITY_SWAPPER_PATH", "") or "").resolve()
    model_root = Path(getattr(settings, "FACE_IDENTITY_MODEL_ROOT", "") or "").resolve()
    if not worker.is_file() or not swapper.is_file():
        return {"status": "unavailable", "error": "face identity repair assets are missing"}
    output = source.with_name(source.stem + ".identity_repaired.mp4")
    command = [
        str(getattr(settings, "FACE_IDENTITY_RUNTIME", "") or sys.executable),
        str(worker), "--video", str(source), "--reference", str(reference),
        "--output", str(output), "--model-root", str(model_root),
        "--swapper", str(swapper),
    ]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=max(60, int(getattr(settings, "FACE_IDENTITY_REPAIR_TIMEOUT_SECONDS", 900))),
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "unavailable", "error": str(exc)}
    marker = "FACE_REPAIR_RESULT="
    line = next((item[len(marker):].strip() for item in reversed(completed.stdout.splitlines()) if item.startswith(marker)), None)
    if not line:
        return {"status": "unavailable", "error": (completed.stderr or completed.stdout or "worker returned no result")[-1000:]}
    try:
        result = json.loads(line)
    except (TypeError, ValueError) as exc:
        return {"status": "unavailable", "error": f"invalid face repair JSON: {exc}"}
    if not isinstance(result, dict):
        return {"status": "unavailable", "error": "invalid face repair result"}
    result["output"] = str(output) if output.is_file() else result.get("output")
    return result
