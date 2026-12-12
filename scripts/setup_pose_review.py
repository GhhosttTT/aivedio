"""Install and check the pinned local RTMO-S export used for Union pose review."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile
import urllib.request
from zipfile import ZipFile

from src.services import pose_review
from src.services.video_quality_metrics import _probe


URL = (
    "https://download.openmmlab.com/mmpose/v1/projects/rtmo/onnx_sdk/"
    "rtmo-s_8xb32-600e_body7-640x640-dac2bf74_20231211.zip"
)
ARCHIVE_SHA256 = "3da7ad88b209f9da8be87ba5c325610639af04de3b5c8a96649b98cd9e2848a2"


def install(archive):
    path = pose_review.model_path()
    if path.exists():
        if hashlib.sha256(path.read_bytes()).hexdigest() != pose_review.MODEL_SHA256:
            raise ValueError(f"Refusing to overwrite an unrelated model at {path}")
        return
    path.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as work:
        if archive is None:
            archive = Path(work) / "rtmo.zip"
            with urllib.request.urlopen(URL, timeout=90) as response, archive.open("wb") as output:
                while block := response.read(1024 * 1024):
                    if output.tell() + len(block) > 64 * 1024 * 1024:
                        raise ValueError("Unexpected archive size")
                    output.write(block)
        if hashlib.sha256(archive.read_bytes()).hexdigest() != ARCHIVE_SHA256:
            raise ValueError("Unexpected RTMO-S archive SHA-256")
        with ZipFile(archive) as bundle:
            model = bundle.read("end2end.onnx")
        if hashlib.sha256(model).hexdigest() != pose_review.MODEL_SHA256:
            raise ValueError("Unexpected RTMO-S model SHA-256")
        temp = Path(work) / "rtmo.onnx"
        temp.write_bytes(model)
        os.link(temp, path)


def compare(reference, candidate):
    a, b = _probe(reference, local_video_only=True), _probe(candidate, local_video_only=True)
    for info in (a, b):
        frames, fps = info["video_frame_count"], info["fps"]
        if not frames or not fps or not (0 < frames <= 10000 and 0 < frames / fps <= 120):
            raise ValueError("Use bounded constant-frame-rate MP4 files with a known frame count")
    if abs(a["video_frame_count"] / a["fps"] - b["video_frame_count"] / b["fps"]) > max(
        1 / a["fps"], 1 / b["fps"],
    ):
        raise ValueError("Clips must have matching durations")
    return pose_review.review(reference, a["video_frame_count"], a["fps"], candidate, b["video_frame_count"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--archive", type=Path, help="Use a previously downloaded official ZIP")
    group.add_argument("--check", action="store_true", help="Check the installed model offline")
    group.add_argument("--compare", nargs=2, type=Path, metavar=("REFERENCE", "CANDIDATE"),
                       help="Measure the pose similarity of two equal-duration local videos offline")
    args = parser.parse_args()
    try:
        if not args.check and not args.compare:
            install(args.archive)
        pose_review.session()
        if args.compare:
            result = compare(*args.compare)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["status"] == "passed" else 1
        print(f"RTMO-S ready  {pose_review.model_path()}  {pose_review.MODEL_SHA256}")
        return 0
    except Exception as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
