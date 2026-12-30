"""Bounded, timestamp-aware frame evidence for the visual reviewer."""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
from bisect import bisect_left
from pathlib import Path
from tempfile import mkdtemp

from PIL import Image


class SamplingError(ValueError):
    """The decoder could not establish a reliable sample timeline."""


def _seconds(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _video_timeline(video: Path, *, max_seconds: int = 59) -> tuple[list[float], float]:
    # Inspect compressed packets, not the duration of audio or cover art. PTS
    # order can differ from decoding order when the encoder uses B-frames.
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "V:0", "-read_intervals", f"%+{max_seconds + 2}",
         "-show_entries", "stream=duration:packet=pts_time,duration_time,flags", "-of", "json", str(video)],
        capture_output=True, text=True, check=True, timeout=60,
    )
    data = json.loads(probe.stdout)
    streams = data.get("streams") or []
    if not streams:
        raise SamplingError("Cannot sample a clip without a video stream")
    packets = []
    for item in data.get("packets") or []:
        if "D" in (item.get("flags") or ""):
            continue
        pts = _seconds(item.get("pts_time"))
        if pts is None:
            raise SamplingError("Missing video sample presentation timestamp")
        packets.append((pts, _seconds(item.get("duration_time"))))
    packets.sort(key=lambda item: item[0])
    if len(packets) < 3:
        raise SamplingError("Video review needs at least three distinct frames")
    times = [round(pts - packets[0][0], 6) for pts, _ in packets]
    if any(a >= b for a, b in zip(times, times[1:])):
        raise SamplingError("Video sample timestamps must be strictly increasing")
    duration = _seconds(streams[0].get("duration"))
    if duration is None or duration <= times[-1]:
        duration = round(times[-1] + (packets[-1][1] or times[-1] - times[-2]), 6)
    if duration <= times[-1]:
        raise SamplingError("Video sample duration is invalid")
    if duration > max_seconds:
        raise SamplingError(f"Clip exceeds {max_seconds} seconds; split it for complete bounded review")
    return times, duration


def _sample_indices(times: list[float], duration: float) -> list[int]:
    # Include both actual endpoints. Reserve a distinct source frame for each
    # later sample even on variable-frame-rate clips with long held frames.
    count = min(len(times), max(3, math.ceil(duration) + 1))
    indices = [0]
    for index in range(1, count - 1):
        target = duration * index / (count - 1)
        low = indices[-1] + 1
        high = len(times) - (count - index)
        right = min(high, bisect_left(times, target, lo=low, hi=high + 1))
        if right > low and target - times[right - 1] < times[right] - target:
            right -= 1
        indices.append(right)
    return [*indices, len(times) - 1]


def sample_video_frames(video: Path, output_dir: Path) -> list[dict]:
    times, duration = _video_timeline(video)
    indices = _sample_indices(times, duration)
    return _decode_samples(video, output_dir, times, duration, indices)


def _frame_selector(indices: list[int]) -> str:
    # FFmpeg limits evaluation depth. A balanced expression scales to hundreds
    # of cuts without a linear scan of every sample for each decoded frame.
    if len(indices) <= 8:
        return "+".join(f"eq(n,{index})" for index in indices)
    middle = len(indices) // 2
    left, right = _frame_selector(indices[:middle]), _frame_selector(indices[middle:])
    return f"if(lt(n,{indices[middle]}),{left},{right})"


def sample_episode_frames(video: Path, output_dir: Path, edit: dict, shots: list[dict]) -> list[dict]:
    """Decode an edited episode once, preserving both clean frames at every boundary."""
    times, duration = _video_timeline(video, max_seconds=900)
    fps = edit["fps"]
    if (len(times) != edit["video_frames"] or abs(duration * fps - len(times)) > 0.5
            or any(abs(pts * fps - index) > 0.01 for index, pts in enumerate(times))):
        raise SamplingError("Episode video timestamps do not match the rendered edit")
    indices = []
    owners = []
    for shot in shots:
        start = shot["start_frame"]
        length = shot["end_frame_exclusive"] - start
        # Roughly one observation per second plus endpoints, with at least
        # three for short shots when the original supplies enough pictures.
        count = min(length, max(3, math.ceil(length / fps) + 1))
        indices.extend(start + round((length - 1) * i / max(1, count - 1)) for i in range(count))
        owners.extend([shot["scene_number"]] * count)
    if len(indices) < 3 or len(indices) > 2400:
        raise SamplingError("Episode needs between 3 and 2400 unblended review samples")
    frames = _decode_samples(video, output_dir, times, duration, indices, timeout=600)
    for frame, number in zip(frames, owners):
        frame["scene_number"] = number
    return frames


def _decode_samples(video: Path, output_dir: Path, times: list[float], duration: float,
                    indices: list[int], *, timeout: int = 120) -> list[dict]:
    output_dir.mkdir(parents=True, exist_ok=True)
    # A retry cannot consume stale JPEGs or overwrite a concurrent review.
    attempt = Path(mkdtemp(prefix="samples-", dir=output_dir))
    try:
        selector = _frame_selector(indices)
        # The metadata filter writes selected frame timestamps directly. Avoid
        # parsing version-dependent diagnostic output or logging full paths.
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(video.resolve()),
             "-map", "0:V:0", "-an", "-vf",
             f"setpts=PTS-STARTPTS,select='{selector}',metadata=mode=add:key=lavfi.sample:value=1,"
             "metadata=mode=print:key=lavfi.sample:file=sample_times.txt,"
             "scale=768:768:force_original_aspect_ratio=decrease",
             "-fps_mode", "passthrough", "-start_number", "0", "frame_%03d.jpg"],
            cwd=attempt, capture_output=True, check=True, timeout=timeout,
        )
        time_log = attempt / "sample_times.txt"
        timestamps = time_log.read_text(encoding="utf-8") if time_log.is_file() else ""
        decoded = re.findall(r"^frame:\d+\s+pts:\s*-?\d+\s+pts_time:(\S+)", timestamps, re.MULTILINE)
        time_log.unlink(missing_ok=True)
        if len(decoded) != len(indices):
            raise SamplingError("Decoder did not produce the requested video samples")
        frames = []
        for index, (source_index, pts) in enumerate(zip(indices, decoded)):
            path = attempt / f"frame_{index:03d}.jpg"
            timestamp = times[source_index]
            actual = _seconds(pts)
            if actual is None or abs(actual - timestamp) > 0.001 or not path.is_file():
                raise SamplingError(f"Missing or mistimed video sample {index}")
            with Image.open(path) as image:
                image.verify()
            frames.append({
                "index": index, "source_frame_index": source_index, "timestamp": timestamp,
                "relative_time": round(timestamp / duration, 6),
                "duration_seconds": duration, "source_frame_count": len(times),
                "position": "opening" if index == 0 else "ending" if index == len(indices) - 1 else "middle",
                "path": str(path),
            })
        return frames
    except Exception:
        shutil.rmtree(attempt, ignore_errors=True)
        raise
