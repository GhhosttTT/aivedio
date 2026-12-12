import json
import numpy as np
import pytest

from src.services.video_quality_metrics import (
    _audio_formats_match,
    _audio_signal_metrics,
    _audio_visual_alignment_metrics,
    _probe,
    _sample_frames,
    temporal_sample_evidence_error,
    video_boundary_continuity,
    video_continuity_reference_metrics,
    video_end_frame_reference_metrics,
    video_frame_reference_metrics,
    video_start_frame_reference_metrics,
    video_metrics_are_near_duplicate,
    video_motion_reference_metrics,
    video_technical_score,
    _is_abrupt_visual_jump,
)


def test_driving_motion_metric_rewards_matching_temporal_trajectory():
    reference = {
        "status": "available", "duration_seconds": 4.0, "motion_energy": 5.0,
        "motion_profile": [1.0, 2.0, 6.0, 3.0, 1.5],
    }
    matching = {
        "status": "available", "duration_seconds": 4.0, "motion_energy": 5.2,
        "motion_profile": [0.8, 2.2, 6.4, 3.1, 1.2],
    }
    reversed_motion = {
        "status": "available", "duration_seconds": 4.0, "motion_energy": 5.0,
        "motion_profile": [6.0, 5.0, 1.0, 4.0, 5.5],
    }

    good = video_motion_reference_metrics(matching, reference)
    poor = video_motion_reference_metrics(reversed_motion, reference)

    assert good["status"] == "available"
    assert good["score"] >= 4.5
    assert good["trajectory_correlation"] > 0.9
    assert poor["score"] < good["score"]


def test_driving_motion_metric_rejects_opposite_spatial_direction():
    reference = {
        "status": "available", "duration_seconds": 4.0, "motion_energy": 5.0,
        "motion_profile": [1.0, 2.0, 6.0, 3.0, 1.5],
        "motion_direction_profile": [[1.0, 0.0]] * 5,
        "motion_centroid_profile": [[0.4, 0.5], [0.45, 0.5], [0.5, 0.5], [0.55, 0.5], [0.6, 0.5]],
    }
    matching = {
        **reference,
        "motion_energy": 5.2,
        "motion_profile": [0.8, 2.2, 6.4, 3.1, 1.2],
    }
    opposite = {
        **matching,
        "motion_direction_profile": [[-1.0, 0.0]] * 5,
    }

    good = video_motion_reference_metrics(matching, reference)
    poor = video_motion_reference_metrics(opposite, reference)

    assert good["spatial_evidence_status"] == "available"
    assert good["direction_similarity"] > 0.99
    assert poor["direction_similarity"] < -0.99
    assert poor["score"] < good["score"]


def test_video_perceptual_dedup_requires_visual_motion_and_duration_match():
    baseline = {
        "perceptual_fingerprint": {"frame_hashes": ["0000000000000000", "0f0f0f0f0f0f0f0f", "ffffffffffffffff"]},
        "motion_energy": 8.0,
        "duration_seconds": 3.6,
    }
    near = {
        "perceptual_fingerprint": {"frame_hashes": ["0000000000000001", "0f0f0f0f0f0f0f0e", "fffffffffffffffe"]},
        "motion_energy": 8.5,
        "duration_seconds": 3.7,
    }
    different_motion = {**near, "motion_energy": 15.0}

    duplicate, distance = video_metrics_are_near_duplicate(
        baseline, near,
        max_average_hamming=2.0,
        max_motion_energy_delta=1.5,
        max_duration_delta_seconds=0.25,
    )
    assert duplicate is True
    assert distance["compared_samples"] == 3
    assert video_metrics_are_near_duplicate(
        baseline, different_motion,
        max_average_hamming=2.0,
        max_motion_energy_delta=1.5,
        max_duration_delta_seconds=0.25,
    )[0] is False


def test_internal_frame_reference_metrics_reads_requested_frame(tmp_path):
    cv2 = pytest.importorskip("cv2")
    video = tmp_path / "three_frames.avi"
    reference = tmp_path / "middle.png"
    writer = cv2.VideoWriter(
        str(video), cv2.VideoWriter_fourcc(*"MJPG"), 3.0, (64, 64),
    )
    if not writer.isOpened():
        pytest.skip("OpenCV MJPG writer unavailable")
    frames = [
        np.full((64, 64, 3), (10, 10, 10), dtype=np.uint8),
        np.full((64, 64, 3), (40, 180, 220), dtype=np.uint8),
        np.full((64, 64, 3), (220, 30, 30), dtype=np.uint8),
    ]
    for frame in frames:
        writer.write(frame)
    writer.release()
    cv2.imwrite(str(reference), frames[1])

    metrics = video_frame_reference_metrics(video, reference, 1)

    assert metrics["status"] == "available"
    assert metrics["boundary"] == "internal"
    assert metrics["frame_index"] == 1
    assert metrics["score"] >= 4.5


def test_audio_signal_metrics_reports_loudness_and_true_peak(monkeypatch, tmp_path):
    class Result:
        returncode = 0
        stdout = ""
        stderr = """
        [Parsed_astats_0] Peak level dB: -1.20
        [Parsed_astats_0] RMS level dB: -18.40
        [Parsed_ebur128_1] I: -16.10 LUFS
        [Parsed_ebur128_1] Peak: -0.80 dBFS
        """

    monkeypatch.setattr(
        "src.services.video_quality_metrics.subprocess.run",
        lambda *args, **kwargs: Result(),
    )

    metrics = _audio_signal_metrics(tmp_path / "final.mp4", 10.0)

    assert metrics["audio_integrated_lufs"] == -16.10
    assert metrics["audio_true_peak_db"] == -0.80
    assert metrics["audio_signal_status"] == "usable"


def test_audio_formats_match_rejects_audio_presence_drop_at_boundary():
    with_audio = {
        "audio_present": True,
        "audio_codec": "aac",
        "audio_channels": 2,
        "audio_sample_rate": 48000,
    }
    without_audio = {"audio_present": False}

    assert _audio_formats_match(with_audio, with_audio) is True
    assert _audio_formats_match(with_audio, without_audio) is False
    assert _audio_formats_match(without_audio, without_audio) is True


def test_adaptive_sampling_scales_with_duration_and_stays_bounded(monkeypatch, tmp_path):
    class FakeCapture:
        def __init__(self):
            self.positions = []
            self.position = 0

        def isOpened(self):
            return True

        def get(self, property_id):
            return 2400 if property_id == 7 else self.position

        def set(self, property_id, value):
            self.positions.append(value)
            self.position = value
            return True

        def read(self):
            self.position += 1
            return True, object()

        def release(self):
            pass

    capture = FakeCapture()
    class FakeCV2:
        CAP_PROP_FRAME_COUNT = 7
        CAP_PROP_POS_FRAMES = 1
        INTER_AREA = 3

        @staticmethod
        def VideoCapture(_path):
            return capture

        @staticmethod
        def resize(frame, _size, interpolation=None):
            return frame

    frames = _sample_frames(
        tmp_path / "long.mp4", None, FakeCV2, np, duration_seconds=30.0,
    )

    assert len(frames) == 96
    assert len(capture.positions) == 95  # Frame zero needs no seek.


def test_explicit_sampling_budget_is_preserved(monkeypatch, tmp_path):
    class FakeCapture:
        def isOpened(self):
            return True

        position = 0

        def get(self, property_id):
            return 2400 if property_id == 7 else self.position

        def set(self, property_id, value):
            self.position = value
            return True

        def read(self):
            self.position += 1
            return True, object()

        def release(self):
            pass

    class FakeCV2:
        CAP_PROP_FRAME_COUNT = 7
        CAP_PROP_POS_FRAMES = 1
        INTER_AREA = 3

        @staticmethod
        def VideoCapture(_path):
            return FakeCapture()

        @staticmethod
        def resize(frame, _size, interpolation=None):
            return frame

    frames = _sample_frames(
        tmp_path / "comparison.mp4", 6, FakeCV2, np, duration_seconds=30.0,
    )

    assert len(frames) == 6


def test_video_boundary_continuity_is_not_applicable_for_one_clip(tmp_path):
    report = video_boundary_continuity([tmp_path / "only.mp4"])
    assert report == {"status": "not_applicable", "boundary_count": 0, "boundaries": []}


def test_boundary_visual_jump_classifier_is_conservative_for_normal_cuts():
    assert _is_abrupt_visual_jump(0.72, 0.72) is True
    assert _is_abrupt_visual_jump(0.71, 0.90) is False
    assert _is_abrupt_visual_jump(0.90, 0.71) is False


def test_video_start_frame_reference_is_not_applicable_without_reference(tmp_path):
    assert video_start_frame_reference_metrics(tmp_path / "clip.mp4", None) == {
        "status": "not_applicable"
    }


def test_video_end_frame_reference_is_not_applicable_without_reference(tmp_path):
    assert video_end_frame_reference_metrics(tmp_path / "clip.mp4", None) == {
        "status": "not_applicable"
    }


def test_video_continuity_reference_is_not_applicable_without_reference(tmp_path):
    assert video_continuity_reference_metrics(tmp_path / "clip.mp4", None) == {
        "status": "not_applicable"
    }


def test_audio_visual_alignment_reports_high_score_for_aligned_activity(monkeypatch, tmp_path):
    import numpy as np

    samples = np.asarray([0.0, 0.1, 0.8, 0.2, 0.0, 0.7, 0.3, 0.0], dtype=np.float32)

    class Completed:
        stdout = np.repeat(samples, 1000).tobytes()

    monkeypatch.setattr(
        "src.services.video_quality_metrics.subprocess.run",
        lambda *args, **kwargs: Completed(),
    )
    report = _audio_visual_alignment_metrics(
        tmp_path / "clip.mp4",
        [0.0, 0.1, 0.8, 0.2, 0.0, 0.7, 0.3, 0.0],
        8.0,
    )

    assert report["status"] == "available"
    assert report["correlation"] > 0.9
    assert report["score"] > 4.7


def test_video_technical_score_prefers_readable_motion_and_sharpness():
    weak = video_technical_score({
        "duration_seconds": 3.0,
        "width": 768,
        "height": 1344,
        "fps": 24,
        "sampled_frames": 8,
        "motion_energy": 0.2,
        "sharpness": 2.0,
        "brightness": 40.0,
        "brightness_variance": 900.0,
    })
    strong = video_technical_score({
        "duration_seconds": 3.0,
        "width": 768,
        "height": 1344,
        "fps": 24,
        "sampled_frames": 8,
        "motion_energy": 10.0,
        "sharpness": 80.0,
        "brightness": 128.0,
        "brightness_variance": 12.0,
    })

    assert strong > weak
    assert strong >= 4.0
    assert weak < 3.0


def test_video_technical_score_does_not_penalize_valid_long_form_duration():
    metrics = {
        "duration_seconds": 30.0,
        "width": 768,
        "height": 1344,
        "fps": 24,
        "sampled_frames": 8,
        "motion_energy": 10.0,
        "sharpness": 80.0,
        "brightness": 128.0,
        "brightness_variance": 12.0,
    }

    score = video_technical_score(
        metrics,
        duration_low=4.0,
        duration_high=30.0,
        duration_soft_low=2.0,
        duration_soft_high=32.0,
    )

    assert score >= 4.0


def test_video_technical_score_penalizes_frozen_transitions():
    shared = {
        "duration_seconds": 3.0,
        "width": 768,
        "height": 1344,
        "fps": 24,
        "sampled_frames": 8,
        "motion_energy": 8.0,
        "sharpness": 80.0,
        "brightness": 128.0,
        "brightness_variance": 12.0,
    }
    dynamic = video_technical_score({**shared, "static_transition_ratio": 0.0})
    frozen = video_technical_score({**shared, "static_transition_ratio": 1.0})
    assert dynamic - frozen >= 0.5


def test_video_technical_score_penalizes_black_frame_runs():
    shared = {
        "duration_seconds": 3.0,
        "width": 768,
        "height": 1344,
        "fps": 24,
        "sampled_frames": 8,
        "motion_energy": 8.0,
        "sharpness": 80.0,
        "brightness": 128.0,
        "brightness_variance": 12.0,
        "static_transition_ratio": 0.0,
    }
    clean = video_technical_score({**shared, "max_black_run_seconds": 0.0})
    black = video_technical_score({**shared, "max_black_run_seconds": 0.6})
    assert clean - black >= 0.2


def test_video_technical_score_penalizes_temporal_instability():
    shared = {
        "duration_seconds": 3.0,
        "width": 768,
        "height": 1344,
        "fps": 24,
        "sampled_frames": 8,
        "motion_energy": 8.0,
        "sharpness": 80.0,
        "brightness": 128.0,
        "brightness_variance": 12.0,
        "static_transition_ratio": 0.0,
        "max_black_run_seconds": 0.0,
    }
    stable = video_technical_score({
        **shared, "brightness_step_p95": 4.0, "motion_jitter_ratio": 0.1,
    })
    unstable = video_technical_score({
        **shared, "brightness_step_p95": 60.0, "motion_jitter_ratio": 2.0,
    })
    assert stable - unstable >= 0.2


def test_video_technical_score_penalizes_repeated_temporal_visual_jumps():
    shared = {
        "duration_seconds": 3.0,
        "width": 768,
        "height": 1344,
        "fps": 24,
        "sampled_frames": 8,
        "motion_energy": 8.0,
        "sharpness": 80.0,
        "brightness": 128.0,
        "brightness_variance": 12.0,
        "static_transition_ratio": 0.0,
        "max_black_run_seconds": 0.0,
    }
    stable = video_technical_score({**shared, "temporal_jump_ratio": 0.0})
    reset_heavy = video_technical_score({**shared, "temporal_jump_ratio": 0.6})
    assert stable - reset_heavy >= 0.15


def test_temporal_sample_evidence_error_rejects_insufficient_samples():
    error = temporal_sample_evidence_error({
        "status": "available",
        "sampled_frames": 3,
        "temporal_sample_evidence": "insufficient",
        "temporal_sample_minimum": 4,
    }, context="final composed video")

    assert error == "final composed video has insufficient temporal evidence: sampled_frames=3, minimum=4"


def test_temporal_sample_evidence_error_allows_sufficient_samples():
    assert temporal_sample_evidence_error({
        "status": "available",
        "sampled_frames": 4,
        "temporal_sample_evidence": "sufficient",
        "temporal_sample_minimum": 4,
    }) is None


def test_probe_reports_audio_stream_and_duration(monkeypatch, tmp_path):
    class Result:
        stdout = json.dumps({
            "streams": [
                {
                    "codec_type": "video", "codec_name": "hevc", "pix_fmt": "yuv420p10le",
                    "width": 1920, "height": 1080, "r_frame_rate": "24/1",
                    "start_time": "0.000",
                },
                {"codec_type": "audio", "codec_name": "aac", "channels": 2, "sample_rate": "48000", "duration": "5.02", "start_time": "0.420"},
            ],
            "format": {"duration": "5.00"},
        })

    monkeypatch.setattr("src.services.video_quality_metrics.subprocess.run", lambda *args, **kwargs: Result())

    metrics = _probe(tmp_path / "scene.mp4")

    assert metrics["audio_present"] is True
    assert metrics["audio_duration_seconds"] == 5.02
    assert metrics["audio_codec"] == "aac"
    assert metrics["audio_channels"] == 2
    assert metrics["audio_sample_rate"] == 48000
    assert metrics["video_codec"] == "hevc"
    assert metrics["pixel_format"] == "yuv420p10le"
    assert metrics["high_bit_depth"] is True
    assert metrics["audio_video_start_delta_seconds"] == 0.42


@pytest.mark.parametrize(
    ("format_data", "stream", "message"),
    [
        ({"duration": "0"}, {"codec_type": "video", "width": 1920, "height": 1080, "r_frame_rate": "24/1"}, "duration"),
        ({"duration": "5"}, {"codec_type": "video", "width": 0, "height": 1080, "r_frame_rate": "24/1"}, "geometry"),
        ({"duration": "5"}, {"codec_type": "video", "width": 1920, "height": 1080, "r_frame_rate": "0/1"}, "frame rate"),
    ],
)
def test_probe_rejects_unverifiable_video_metadata(
    monkeypatch, tmp_path, format_data, stream, message,
):
    class Result:
        stdout = json.dumps({"streams": [stream], "format": format_data})

    monkeypatch.setattr("src.services.video_quality_metrics.subprocess.run", lambda *args, **kwargs: Result())

    with pytest.raises(ValueError, match=message):
        _probe(tmp_path / "invalid.mp4")


def test_video_candidate_metrics_returns_available_metrics(tmp_path):
    import shutil
    import subprocess

    from src.services.video_quality_metrics import (
        clear_video_candidate_metrics_cache,
        video_candidate_metrics,
    )

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is required for the metrics integration test")

    clip = tmp_path / "clip.mp4"
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=size=160x96:rate=12:duration=1",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-c:v", "mpeg4", "-q:v", "5", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(clip),
        ],
        check=True,
    )

    clear_video_candidate_metrics_cache()
    metrics = video_candidate_metrics(clip)

    assert metrics["status"] == "available"
    assert metrics["sampled_frames"] > 0
    assert metrics["duration_seconds"] > 0
    assert metrics["technical_score"] is not None


def _make_clip_and_reference(tmp_path):
    import shutil
    import subprocess

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is required for the frame reference test")
    clip = tmp_path / "clip.mp4"
    reference = tmp_path / "reference.png"
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=size=160x96:rate=12:duration=1",
            "-c:v", "mpeg4", "-q:v", "5", "-pix_fmt", "yuv420p", str(clip),
        ],
        check=True,
    )
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(clip), "-frames:v", "1", str(reference),
        ],
        check=True,
    )
    return clip, reference


def test_video_frame_reference_metrics_compare_boundaries(tmp_path):
    from src.services.video_quality_metrics import (
        video_continuity_reference_metrics,
        video_end_frame_reference_metrics,
        video_start_frame_reference_metrics,
    )

    clip, reference = _make_clip_and_reference(tmp_path)

    start = video_start_frame_reference_metrics(clip, reference)
    end = video_end_frame_reference_metrics(clip, reference)
    continuity = video_continuity_reference_metrics(clip, reference)

    assert start["status"] == "available"
    assert start["boundary"] == "start"
    assert 0.0 <= start["score"] <= 5.0
    assert end["status"] == "available"
    assert end["boundary"] == "end"
    assert continuity["boundary"] == "continuity_start"


def test_video_frame_reference_metrics_without_reference_are_not_applicable(tmp_path):
    from src.services.video_quality_metrics import video_start_frame_reference_metrics

    clip, _reference = _make_clip_and_reference(tmp_path)

    assert video_start_frame_reference_metrics(clip, None) == {"status": "not_applicable"}


def test_video_boundary_continuity_reports_adjacent_clip_boundary(tmp_path):
    from src.services.video_quality_metrics import video_boundary_continuity

    clip, _reference = _make_clip_and_reference(tmp_path)
    second = tmp_path / "second.mp4"
    second.write_bytes(clip.read_bytes())

    report = video_boundary_continuity([clip, second])

    assert report["status"] == "available"
    assert report["boundary_count"] == 1
    assert len(report["boundaries"]) == 1


def test_audio_signal_metrics_ignores_negative_inf_values(monkeypatch, tmp_path):
    class Result:
        returncode = 0
        stdout = ""
        stderr = """
        Peak level dB: -inf
        RMS level dB: -inf
        Peak level dB: -6.80
        RMS level dB: -13.20
        I: -14.0 LUFS
        Peak: -1.0 dBFS
        """

    monkeypatch.setattr(
        "src.services.video_quality_metrics.subprocess.run",
        lambda *args, **kwargs: Result(),
    )

    metrics = _audio_signal_metrics(tmp_path / "clip.mp4", 2.0)

    assert metrics["audio_signal_status"] == "usable"
    assert metrics["audio_peak_db"] == -6.80
    assert metrics["audio_rms_db"] == -13.20

@pytest.mark.parametrize("failed_at", ["set", "position", "decode"])
def test_wrong_frame_cannot_be_reported_as_requested(monkeypatch, tmp_path, failed_at):
    from unittest.mock import Mock

    cv2 = pytest.importorskip("cv2")
    cap = Mock()
    cap.isOpened.return_value = True
    positions = iter([0, 3 if failed_at == "position" else 4, 7])
    cap.get.side_effect = lambda prop: 5 if prop == cv2.CAP_PROP_FRAME_COUNT else next(positions)
    cap.set.return_value = failed_at != "set"
    cap.read.return_value = True, np.full((20, 20, 3), 55, dtype=np.uint8)
    monkeypatch.setattr(cv2, "VideoCapture", lambda _: cap)
    result = video_frame_reference_metrics(tmp_path / "test.mp4", tmp_path / "frame.png", 4)
    assert result["status"] == "unavailable"
    assert "frame 4" in result["error"]
    cap.release.assert_called_once()
    assert cap.read.call_count == int(failed_at == "decode")


def test_reference_and_temporal_histograms_detect_red_only_change(tmp_path):
    from src.services.video_quality_metrics import _frame_histogram_distances, _frame_reference_metrics

    cv2 = pytest.importorskip("cv2")
    black = np.zeros((64, 64, 3), np.uint8)
    red = black.copy()
    red[:, :, 2] = 255
    path = tmp_path / "red.png"
    assert cv2.imwrite(str(path), red)
    assert _frame_reference_metrics(black, path, cv2, np)["score"] < 2.5
    assert _frame_reference_metrics(red, path, cv2, np)["score"] == 5
    assert _frame_histogram_distances([black, red, red], cv2) == pytest.approx([1, 0])
    almost = np.full_like(red, 127)
    assert _frame_histogram_distances([almost, almost + 1], cv2)[0] < 0.55
