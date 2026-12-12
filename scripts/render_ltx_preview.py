"""Render a silent, isolated LTX image-to-video draft without touching production outputs."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.services.ltx_preview import PreviewSettings, generate_frames, validate_reference_frames
from src.services.ltx_preview_assets import ASSETS, LTX_WEIGHTS, MODEL_DIR


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _keyframe(source, config):
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(source), formats=("JPEG", "PNG", "WEBP")) as image:
        if image.width * image.height > 20_000_000 or getattr(image, "is_animated", False):
            raise ValueError("Use a still image of up to 20 megapixels")
        return ImageOps.fit(
            ImageOps.exif_transpose(image).convert("RGB"),
            (config.width, config.height),
            method=Image.Resampling.LANCZOS,
        )


def _encode_video(frames, config, path):
    if (
        frames.shape != (config.frames, config.height, config.width, 3)
        or str(frames.dtype) != "uint8"
    ):
        raise ValueError("Expected uint8 RGB frames at the requested dimensions")
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-n",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{config.width}x{config.height}",
            "-r",
            str(config.fps),
            "-i",
            "pipe:0",
            "-an",
            "-c:v",
            "libx264",
            "-crf",
            "16",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(path),
        ],
        input=frames.tobytes(),
        check=True,
        timeout=120,
    )


def _measure(video, keyframe, config):
    from src.services.video_quality_metrics import (
        video_candidate_metrics,
        video_start_frame_reference_metrics,
    )

    metrics = video_candidate_metrics(video, max_samples=config.frames)
    if metrics.get("status") != "available":
        raise ValueError(f"Could not measure video: {metrics.get('error')}")
    expected = {
        "width": config.width,
        "height": config.height,
        "video_frame_count": config.frames,
        "sampled_frames": config.frames,
        "fps": config.fps,
        "video_codec": "h264",
        "audio_present": False,
    }
    for name, value in expected.items():
        if metrics.get(name) != value:
            raise ValueError(f"Unexpected {name} in encoded clip: {metrics.get(name)}")
    if metrics["black_frame_ratio"] == 1 or metrics["motion_energy"] == 0:
        raise ValueError("Preview is entirely black or static")
    reference = video_start_frame_reference_metrics(video, keyframe)
    if reference.get("status") != "available":
        raise ValueError(f"Could not compare keyframe: {reference.get('error')}")
    metrics.pop("path", None)
    reference.pop("reference_image", None)
    return metrics, reference


def _check_runtime():
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            raise RuntimeError(f"{tool} is required")
    for name in ("torch", "diffusers", "transformers", "safetensors", "sentencepiece", "cv2"):
        if importlib.util.find_spec(name) is None:
            raise RuntimeError(
                f"Missing {name}. Install the preview extra with pip install -e '.[preview]'"
            )


def _publish(directory: Path, files):
    directory.mkdir()
    published = []
    try:
        for path in files:
            destination = directory / path.name
            os.link(path, destination)
            published.append(destination)
    except BaseException:
        for path in published:
            path.unlink(missing_ok=True)
        if not any(directory.iterdir()):
            directory.rmdir()
        raise


def _measure_reference(video, path, index, config):
    from src.services.video_quality_metrics import video_frame_reference_metrics

    comparison = video_frame_reference_metrics(video, path, index)
    if comparison.get("status") != "available":
        raise ValueError(f"Could not measure frame {index}: {comparison.get('error')}")
    comparison.pop("reference_image", None)
    comparison["boundary"] = "end" if index == config.frames - 1 else "internal"
    return comparison


def render(
    source,
    prompt,
    destination,
    config,
    model_dir,
    device,
    *,
    scene=None,
    references=None,
    guide_region=None,
):
    from src.config import settings

    root = Path(settings.STORAGE_PATH).resolve()
    if destination.resolve().is_relative_to((root / "projects").resolve()):
        raise ValueError("Save drafts outside storage/projects")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Choose a new directory: {destination}")
    references = references or {}
    validate_reference_frames(list(references), config, guide_region)
    image = _keyframe(source, config)
    guides = {i: _keyframe(references[i], config) for i in sorted(references)}
    _check_runtime()
    start = time.monotonic()

    def progress(stage):
        print(f"[{time.monotonic() - start:6.1f}s] {stage}", file=sys.stderr, flush=True)

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as work:
        keyframe = Path(work) / "keyframe.png"
        image.save(keyframe)
        guide_paths = {}
        for index, still in guides.items():
            guide = Path(work) / f"keyframe-{index:03d}.png"
            still.save(guide)
            guide_paths[index] = guide
        frames = generate_frames(
            model_dir,
            image,
            prompt,
            config,
            device=device,
            references=guides,
            guide_region=guide_region,
            progress=progress,
        )
        progress("encode and measure")
        video = Path(work) / "preview.mp4"
        _encode_video(frames, config, video)
        metrics, reference = _measure(video, keyframe, config)
        guidance = [
            {
                "frame_index": index,
                "time_seconds": index / config.fps,
                "source_sha256": _sha(references[index]),
                "keyframe": path.name,
                "keyframe_sha256": _sha(path.read_bytes()),
                "comparison": _measure_reference(video, path, index, config),
            }
            for index, path in guide_paths.items()
        ]
        report = {
            "kind": "ltx_preview",
            "draft": True,
            "scene": scene,
            "model": LTX_WEIGHTS,
            "device": device,
            "settings": asdict(config),
            "asset_sha256": {a.name: a.sha256 for a in ASSETS},
            "source_sha256": _sha(source),
            "keyframe_sha256": _sha(keyframe.read_bytes()),
            "video_sha256": _sha(video.read_bytes()),
            "prompt": prompt,
            "elapsed_seconds": round(time.monotonic() - start, 2),
            "metrics": metrics,
            "first_frame": reference,
            "guidance": guidance,
        }
        if guide_region is not None:
            report["guide_region"] = list(guide_region)
        path = Path(work) / "preview.json"
        path.write_text(
            json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf-8"
        )
        _publish(destination, [keyframe, *guide_paths.values(), video, path])
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--first-frame", type=Path)
    source.add_argument("--project-id", type=int)
    parser.add_argument(
        "--last-frame", type=Path, help="Optional target for the last generated frame"
    )
    parser.add_argument(
        "--keyframe",
        nargs=2,
        action="append",
        default=[],
        metavar=("INDEX", "IMAGE"),
        help="Zero-based frame index and reference image, up to three extra references in total",
    )
    parser.add_argument(
        "--guide-region",
        type=float,
        nargs=4,
        metavar=("LEFT", "TOP", "RIGHT", "BOTTOM"),
        help="Use only this normalized rectangle of each fitted extra reference (0 to 1)",
    )
    parser.add_argument("--scene-id", type=int, help="Database scene ID within the project")
    parser.add_argument(
        "--prompt", help="Required for files, optional override for reviewed scenes"
    )
    parser.add_argument(
        "--output-dir", type=Path, required=True, help="A new directory outside storage/projects"
    )
    parser.add_argument("--model-dir", type=Path, default=MODEL_DIR)
    parser.add_argument("--device", choices=("mps", "cpu"), default="mps")
    parser.add_argument("--width", type=int, default=512)
    parser.add_argument("--height", type=int, default=288)
    parser.add_argument("--frames", type=int, choices=(25, 49, 73), default=49)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args(argv)
    if (args.project_id is None) != (args.scene_id is None):
        parser.error("Pass --project-id and --scene-id together")
    if args.first_frame is not None and not args.prompt:
        parser.error("--first-frame requires --prompt")
    from src.services.ltx_preview_scene import project_inputs, read_image

    try:
        config = PreviewSettings(args.width, args.height, args.frames, args.seed)
        keys = [(int(i), Path(path)) for i, path in args.keyframe]
        if args.last_frame is not None:
            keys.append((config.frames - 1, args.last_frame))
        validate_reference_frames([i for i, _ in keys], config, args.guide_region)
        if args.first_frame is not None:
            data, prompt, scene = read_image(args.first_frame), args.prompt, None
        else:
            data, direction, scene = project_inputs(args.project_id, args.scene_id)
            prompt = args.prompt if args.prompt is not None else direction
            scene["prompt_override"] = args.prompt is not None
        report = render(
            data,
            prompt,
            args.output_dir,
            config,
            args.model_dir,
            args.device,
            scene=scene,
            references={i: read_image(path) for i, path in keys},
            guide_region=args.guide_region,
        )
    except (OSError, ValueError, RuntimeError, ImportError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    print(
        json.dumps(
            {
                "draft": str(args.output_dir / "preview.mp4"),
                "seconds": report["elapsed_seconds"],
                "motion_energy": report["metrics"]["motion_energy"],
                "first_frame_score": report["first_frame"]["score"],
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
