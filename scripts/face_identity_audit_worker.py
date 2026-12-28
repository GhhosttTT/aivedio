"""Run InsightFace identity evidence in the locally provisioned ML runtime."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import cv2
import numpy as np
from insightface.app import FaceAnalysis


def _largest_face(faces):
    return max(faces, key=lambda face: max(0.0, float(face.bbox[2] - face.bbox[0])) * max(0.0, float(face.bbox[3] - face.bbox[1]))) if faces else None


def _normalized_embedding(face):
    embedding = getattr(face, "embedding", None)
    if embedding is None:
        return None
    vector = embedding.astype(np.float32)
    vector /= max(float(np.linalg.norm(vector)), 1e-8)
    return vector


def _best_matching_face(faces, reference_embedding):
    """Select the visible face closest to the approved character identity."""
    best_face = None
    best_similarity = None
    for face in faces or []:
        embedding = _normalized_embedding(face)
        if embedding is None:
            continue
        similarity = float(np.dot(reference_embedding, embedding))
        if best_similarity is None or similarity > best_similarity:
            best_face = face
            best_similarity = similarity
    return best_face, best_similarity


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--video", required=True)
    parser.add_argument("--reference", required=True)
    parser.add_argument("--model-root", required=True)
    parser.add_argument("--sample-count", type=int, default=12)
    parser.add_argument("--min-similarity", type=float, default=0.58)
    parser.add_argument("--min-detection-ratio", type=float, default=0.75)
    parser.add_argument("--safe-margin", type=float, default=0.04)
    parser.add_argument("--min-safe-frame-ratio", type=float, default=0.75)
    args = parser.parse_args()

    model_root = Path(args.model_root).resolve()
    model_dir = model_root / "models" / "buffalo_l"
    missing = [name for name in ("det_10g.onnx", "w600k_r50.onnx") if not (model_dir / name).is_file()]
    if missing:
        print("FACE_AUDIT_RESULT=" + json.dumps({"status": "unavailable", "error": "local face models missing: " + ", ".join(missing)}))
        return 0
    app = FaceAnalysis(name="buffalo_l", root=str(model_root), providers=["CPUExecutionProvider"],
                       allowed_modules=["detection", "recognition"])
    app.prepare(ctx_id=-1, det_size=(640, 640))
    reference = cv2.imread(args.reference)
    reference_faces = app.get(reference) if reference is not None else []
    reference_face = _largest_face(reference_faces)
    if reference_face is None:
        print("FACE_AUDIT_RESULT=" + json.dumps({"status": "unavailable", "error": "no face in identity reference"}))
        return 0
    reference_embedding = _normalized_embedding(reference_face)

    capture = cv2.VideoCapture(args.video)
    frame_count = max(1, int(capture.get(cv2.CAP_PROP_FRAME_COUNT)))
    sample_count = max(4, min(int(args.sample_count), frame_count))
    indices = np.linspace(0, frame_count - 1, sample_count, dtype=int).tolist()
    similarities = []
    missing_indices = []
    safe_frames = 0
    edge_margins = []
    frame_positions = []
    for index in indices:
        capture.set(cv2.CAP_PROP_POS_FRAMES, index)
        ok, frame = capture.read()
        faces = app.get(frame) if ok and frame is not None else []
        face, similarity = _best_matching_face(faces, reference_embedding)
        if face is None:
            missing_indices.append(index)
            continue
        height, width = frame.shape[:2]
        x1, y1, x2, y2 = [float(value) for value in face.bbox]
        edge_margin = min(
            x1 / max(width, 1),
            y1 / max(height, 1),
            (width - x2) / max(width, 1),
            (height - y2) / max(height, 1),
        )
        edge_margin = max(0.0, edge_margin)
        edge_margins.append(edge_margin)
        frame_positions.append({
            "index": index,
            "center_x": round(((x1 + x2) / 2) / max(width, 1), 4),
            "center_y": round(((y1 + y2) / 2) / max(height, 1), 4),
            "width_ratio": round(max(0.0, x2 - x1) / max(width, 1), 4),
            "height_ratio": round(max(0.0, y2 - y1) / max(height, 1), 4),
            "edge_margin": round(edge_margin, 4),
        })
        if edge_margin >= args.safe_margin:
            safe_frames += 1
        similarities.append(float(similarity))
    capture.release()
    detected_ratio = len(similarities) / max(len(indices), 1)
    safe_frame_ratio = safe_frames / max(len(indices), 1)
    p10 = float(np.percentile(similarities, 10)) if similarities else 0.0
    average = float(np.mean(similarities)) if similarities else 0.0
    status = (
        "passed"
        if (
            detected_ratio >= args.min_detection_ratio
            and p10 >= args.min_similarity
            and safe_frame_ratio >= args.min_safe_frame_ratio
        )
        else "needs_review"
    )
    print("FACE_AUDIT_RESULT=" + json.dumps({
        "status": status,
        "sample_count": len(indices),
        "detected_frames": len(similarities),
        "detection_ratio": round(detected_ratio, 4),
        "missing_frame_indices": missing_indices,
        "similarity_min": round(min(similarities), 4) if similarities else None,
        "similarity_p10": round(p10, 4),
        "similarity_average": round(average, 4),
        "min_similarity": args.min_similarity,
        "min_detection_ratio": args.min_detection_ratio,
        "safe_frame_ratio": round(safe_frame_ratio, 4),
        "safe_margin": args.safe_margin,
        "min_safe_frame_ratio": args.min_safe_frame_ratio,
        "edge_margin_min": round(min(edge_margins), 4) if edge_margins else None,
        "face_frame_positions": frame_positions,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
