"""Create a conservative single-character face-identity repair candidate."""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
from pathlib import Path

import cv2
import numpy as np
from insightface.app import FaceAnalysis
from insightface.model_zoo import get_model


def _embedding(face):
    value = getattr(face, "embedding", None)
    if value is None:
        return None
    value = value.astype(np.float32)
    return value / max(float(np.linalg.norm(value)), 1e-8)


def _largest_face(faces):
    return max(
        faces or [],
        key=lambda item: max(0.0, float(item.bbox[2] - item.bbox[0]))
        * max(0.0, float(item.bbox[3] - item.bbox[1])),
        default=None,
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--video", required=True)
    parser.add_argument("--reference", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--model-root", required=True)
    parser.add_argument("--swapper", required=True)
    parser.add_argument("--min-face-size", type=int, default=40)
    args = parser.parse_args()

    video_path = Path(args.video).resolve()
    reference_path = Path(args.reference).resolve()
    output_path = Path(args.output).resolve()
    model_root = Path(args.model_root).resolve()
    reference_image = cv2.imread(str(reference_path))
    if reference_image is None:
        print("FACE_REPAIR_RESULT=" + json.dumps({"status": "unavailable", "error": "reference image unreadable"}))
        return 0

    try:
        app = FaceAnalysis(name="buffalo_l", root=str(model_root), providers=["CPUExecutionProvider"],
                           allowed_modules=["detection", "recognition"])
        app.prepare(ctx_id=-1, det_size=(640, 640))
    except Exception as exc:
        print("FACE_REPAIR_RESULT=" + json.dumps({"status": "unavailable", "error": f"face analysis unavailable: {exc}"}))
        return 0
    references = app.get(reference_image)
    reference_face = references[0] if len(references) == 1 else None
    if reference_face is None:
        print("FACE_REPAIR_RESULT=" + json.dumps({"status": "unavailable", "error": "no face in reference"}))
        return 0

    try:
        swapper = get_model(str(Path(args.swapper).resolve()), providers=["CPUExecutionProvider"])
    except Exception as exc:
        print("FACE_REPAIR_RESULT=" + json.dumps({"status": "unavailable", "error": f"face swap model unavailable: {exc}"}))
        return 0
    capture = cv2.VideoCapture(str(video_path))
    fps = float(capture.get(cv2.CAP_PROP_FPS) or 24.0)
    width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
    height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
    frame_count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    if width < 1 or height < 1 or frame_count < 1:
        capture.release()
        print("FACE_REPAIR_RESULT=" + json.dumps({"status": "unavailable", "error": "video metadata unavailable"}))
        return 0

    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_video = output_path.with_suffix(".silent.avi")
    writer = cv2.VideoWriter(
        str(temp_video), cv2.VideoWriter_fourcc(*"FFV1"), fps, (width, height)
    )
    processed = 0
    swapped = 0
    while True:
        ok, frame = capture.read()
        if not ok:
            break
        faces = app.get(frame)
        if len(faces) > 1:
            break
        target = faces[0] if faces else None
        if target is not None:
            x1, y1, x2, y2 = [float(value) for value in target.bbox]
            if min(x2 - x1, y2 - y1) >= args.min_face_size:
                frame = swapper.get(frame, target, reference_face, paste_back=True)
                swapped += 1
        writer.write(frame)
        processed += 1
    capture.release()
    writer.release()

    if processed != frame_count or swapped / max(processed, 1) < 0.75:
        temp_video.unlink(missing_ok=True)
        print("FACE_REPAIR_RESULT=" + json.dumps({
            "status": "needs_review",
            "processed_frames": processed,
            "swapped_frames": swapped,
            "swapped_ratio": round(swapped / max(processed, 1), 4),
            "error": "face coverage too low for a reliable repair",
        }))
        return 0

    # Preserve the original audio stream when the source contains one.
    command = [
        "ffmpeg", "-y", "-i", str(temp_video), "-i", str(video_path),
        "-map", "0:v:0", "-map", "1:a?", "-c:v", "libx264",
        "-threads", "2", "-crf", "15", "-pix_fmt", "yuv420p", "-c:a", "copy", str(output_path),
    ]
    completed = subprocess.run(command, capture_output=True, text=True, check=False)
    temp_video.unlink(missing_ok=True)
    if completed.returncode != 0 or not output_path.is_file():
        output_path.unlink(missing_ok=True)
        print("FACE_REPAIR_RESULT=" + json.dumps({
            "status": "unavailable", "error": (completed.stderr or "ffmpeg failed")[-1000:],
        }))
        return 0
    print("FACE_REPAIR_RESULT=" + json.dumps({
        "status": "candidate",
        "processed_frames": processed,
        "swapped_frames": swapped,
        "swapped_ratio": round(swapped / max(processed, 1), 4),
        "output": str(output_path),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
