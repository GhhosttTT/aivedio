"""Decode real sequence cuts to check frame coverage and audio presentation timestamps."""

import json
import shutil
import subprocess

import pytest

from src.services.sequence_plan import SequenceSegment
from src.services.sequence_video_service import split_sequence_video

pytestmark = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg and ffprobe required",
)


def _timestamps(path):
    raw = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,start_time,duration,nb_frames",
         "-of", "json", str(path)], timeout=30, capture_output=True, check=True,
    ).stdout
    return {item["codec_type"]: item for item in json.loads(raw)["streams"]}


def _frame_levels(path):
    # One mean luma sample per frame. Source brightness encodes frame number.
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-an", "-vf", "extractplanes=y,scale=1:1:flags=area",
         "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        timeout=30, check=True, capture_output=True,
    ).stdout


@pytest.mark.parametrize("audio,points", [
    (True, [0, 1.25, 2.5, 4]),
    (True, [0, 1.31, 2.622, 4]),
    (False, [0, 1.31, 2.622, 4]),
])
def test_sequence_cuts_present_from_zero_and_cover_each_frame_once(tmp_path, audio, points):
    source = tmp_path / "sequence.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
        "nullsrc=size=160x90:rate=24:duration=4,geq=lum='16+2*N':cb=128:cr=128",
        *(["-f", "lavfi", "-i", "sine=frequency=960:sample_rate=48000:duration=4", "-c:a", "aac"] if audio else []),
        "-c:v", "libx264", "-crf", "0", "-pix_fmt", "yuv420p", str(source),
    ], check=True, timeout=30, capture_output=True)
    segments = [SequenceSegment(i, start, end) for i, (start, end) in enumerate(zip(points, points[1:]), 1)]
    outputs = [tmp_path / f"shot-{s.scene_number}.mp4" for s in segments]
    split_sequence_video(source, segments, outputs)
    frames = b""
    for path, segment in zip(outputs, segments):
        streams = _timestamps(path)
        assert set(streams) == ({"video", "audio"} if audio else {"video"})
        assert abs(float(streams["video"]["start_time"])) < 0.001
        assert abs(float(streams["video"]["duration"]) - segment.duration_seconds) <= 1 / 24
        if audio:
            assert abs(float(streams["audio"]["start_time"])) < 0.001
            assert abs(float(streams["audio"]["duration"]) - segment.duration_seconds) <= 0.001
        frames += _frame_levels(path)
    original = _frame_levels(source)
    assert len(original) == len(frames) == 96
    assert max(abs(a - b) for a, b in zip(frames, original)) <= 1
