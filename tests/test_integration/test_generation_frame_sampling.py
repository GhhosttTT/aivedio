"""Real media decoding tests. These do not claim to test an AI model's quality."""

import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
from PIL import Image, ImageStat

from src.services.generation_review import GenerationReviewService


pytestmark = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="FFmpeg and ffprobe are required"
)


@pytest.fixture
def real_video(tmp_path):
    path = tmp_path / "test_pattern.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=160x90:rate=12", "-t", "2.2", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", str(path)], check=True, capture_output=True, timeout=60)
    return path


def test_real_frames_are_nonblank_and_cover_clip(real_video, tmp_path):
    frames = GenerationReviewService.sample_frames(real_video, tmp_path / "frames")
    assert len(frames) == 4
    assert frames[0]["timestamp"] < 0.2
    assert frames[-1]["timestamp"] > 2.0
    assert len({frame["sha256"] for frame in frames}) > 1
    for frame in frames:
        with Image.open(frame["path"]) as image:
            assert max(ImageStat.Stat(image).stddev) > 10
            assert image.width <= 768 and image.height <= 768


def test_real_decoding_then_unavailable_model_retains_evidence(real_video, tmp_path):
    reviewer = Mock()
    reviewer.evaluate.side_effect = RuntimeError("review model offline")
    path = tmp_path / "review.json"
    report = GenerationReviewService(reviewer).review_video(
        str(real_video), {"scene_number": 1, "description": "Moving test pattern"}, path,
    )
    assert report["status"] == "error"
    assert len(report["frames"]) == 4
    assert "average" not in report
    assert json.loads(path.read_text())["error"] == "review model offline"


def test_corrupt_video_fails_before_model(tmp_path):
    path = tmp_path / "bad.mp4"
    path.write_bytes(b"not a video")
    reviewer = Mock()
    report = GenerationReviewService(reviewer).review_video(str(path), {"scene_number": 1}, tmp_path / "review.json")
    assert report["status"] == "error"
    reviewer.evaluate.assert_not_called()


def test_video_stream_controls_sampling_with_audio_first_and_longer_audio(tmp_path):
    video = tmp_path / "trailing-audio.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:d=3",
        "-f", "lavfi", "-i", "testsrc2=duration=1:size=160x90:rate=12",
        "-map", "0:a", "-map", "1:v", "-c:a", "aac", "-c:v", "libx264", str(video),
    ], check=True, capture_output=True, timeout=30)
    reviewer = Mock()
    reviewer.evaluate.side_effect = RuntimeError("offline after sampling")
    report = GenerationReviewService(reviewer).review_video(str(video), {}, tmp_path / "review.json")
    assert report["error"] == "offline after sampling"
    assert report["sampling_contract"]["duration_seconds"] == 1
    assert report["sampling_contract"]["complete_clip_evidence"] is True
    frames = report["frames"]
    assert [f["timestamp"] for f in frames] == pytest.approx([0, 0.5, 11 / 12], abs=1e-5)
    assert [f["source_frame_index"] for f in frames] == [0, 6, 11]


def test_one_decode_per_review_and_no_shared_evidence_between_attempts(real_video, tmp_path, monkeypatch):
    original = subprocess.run
    calls = []

    def count(command, **kwargs):
        calls.append(command[0])
        return original(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", count)
    previous = GenerationReviewService.sample_frames(real_video, tmp_path / "review")
    again = GenerationReviewService.sample_frames(real_video, tmp_path / "review")
    assert calls.count("ffmpeg") == 2
    assert {item["path"] for item in previous}.isdisjoint(item["path"] for item in again)
    assert [item["sha256"] for item in previous] == [item["sha256"] for item in again]
    assert all(Path(item["path"]).is_file() for item in previous + again)


def test_zero_output_decoder_cannot_reuse_a_previous_review(real_video, tmp_path, monkeypatch):
    from src.services.generation_review import ReviewError

    folder = tmp_path / "review"
    folder.mkdir()
    for i in range(4):
        Image.new("RGB", (40, 40), "red").save(folder / f"frame_{i:03d}.jpg")
    original = subprocess.run

    def empty(command, **kwargs):
        if command[0] == "ffmpeg":
            return subprocess.CompletedProcess(command, 0, stdout=b"", stderr=b"")
        return original(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", empty)
    with pytest.raises(ReviewError, match="sample"):
        GenerationReviewService.sample_frames(real_video, folder)
    assert len(list(folder.iterdir())) == 4


def test_two_frame_input_has_insufficient_temporal_evidence(tmp_path):
    path = tmp_path / "two.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=2",
                    "-frames:v", "2", "-c:v", "libx264", str(path)], check=True, capture_output=True, timeout=30)
    reviewer = Mock()
    report = GenerationReviewService(reviewer).review_video(str(path), {}, tmp_path / "short.json")
    assert report["status"] == "error"
    assert "three" in report["error"]
    reviewer.evaluate.assert_not_called()


def test_variable_frame_rate_uses_real_display_times_not_frame_numbers(tmp_path):
    path = tmp_path / "variable.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=duration=4:size=160x90:rate=12",
        "-vf", "select='lt(n,6)+gte(n,6)*not(mod(n,5))'", "-fps_mode", "vfr",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
    ], check=True, capture_output=True, timeout=30)
    frames = GenerationReviewService.sample_frames(path, tmp_path / "vfr")
    # Six opening frames at 12 fps, followed by every fifth source frame.
    displays = [i / 12 for i in [*range(6), *range(10, 46, 5)]]
    assert frames[0]["timestamp"] == 0
    assert frames[-1]["timestamp"] == pytest.approx(displays[-1])
    assert len(frames) == 5
    for frame in frames:
        assert frame["timestamp"] == pytest.approx(displays[frame["source_frame_index"]], abs=1e-6)
    assert [f["timestamp"] for f in frames] == sorted({f["timestamp"] for f in frames})


def test_changing_the_video_during_review_invalidates_the_decision(real_video, tmp_path):
    from src.services.generation_review import FrameReview

    original = real_video.read_bytes()
    reviewer = Mock()

    def replace_media(_instruction, payload, _schema, _images):
        real_video.write_bytes(b"changed after sampling")
        scores = {key: {"score": 5, "evidence": "This describes the original samples only"} for key in (
            "story_match", "composition", "aesthetic_quality", "visual_integrity", "facial_identity",
            "identity_consistency", "temporal_consistency")}
        return FrameReview(**scores, reviewed_frames=payload["temporal_window"]["sample_indices"], issues=[])

    reviewer.evaluate.side_effect = replace_media
    result = GenerationReviewService(reviewer).review_video(str(real_video), {}, tmp_path / "report.json")
    assert real_video.read_bytes() != original
    assert result["status"] == "error"
    assert "changed" in result["error"]
    assert "average" not in result
