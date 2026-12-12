"""Offline performance review uses only verified local drafts and explicit single-face evidence."""

import hashlib
import io
import json
import shutil
from dataclasses import asdict
from types import SimpleNamespace

import pytest
from PIL import Image

from scripts import review_ltx_performance as cli
from scripts import render_ltx_preview as render
from src.services import ltx_performance as review
from src.services.ltx_preview import PreviewSettings


def _sample(yaw, smile):
    return dict(yaw_degrees=yaw, smile=smile, blink_left=0.15, blink_right=0.25)


def _detected():
    return SimpleNamespace(
        face_landmarks=[object()],
        face_blendshapes=[
            [
                SimpleNamespace(category_name=k, score=v)
                for k, v in [
                    ("eyeBlinkLeft", 0.15),
                    ("eyeBlinkRight", 0.25),
                    ("mouthSmileLeft", 0.7),
                    ("mouthSmileRight", 0.9),
                ]
            ]
        ],
        facial_transformation_matrixes=[{(0, 2): 1, (2, 2): 1}],
    )


def test_eye_and_smile_coefficients_and_yaw():
    assert review._extract(_detected(), "take") == _sample(45, 0.8)


@pytest.mark.parametrize("defect", ["two", "none", "nan", "missing", "pose"])
def test_missing_ambiguous_or_invalid_measurements_fail(defect):
    row = _detected()
    if defect == "two":
        row.face_landmarks *= 2
    elif defect == "none":
        row.face_landmarks = []
    elif defect == "nan":
        row.face_blendshapes[0][0].score = float("nan")
    elif defect == "missing":
        row.face_blendshapes[0].pop()
    else:
        row.facial_transformation_matrixes[0][0, 2] = float("inf")
    with pytest.raises(ValueError, match="frame 4"):
        review._extract(row, "frame 4")


def test_measure_separates_single_frame_from_window_and_locates_jump():
    samples = [_sample(-35, 0.1)] * 8 + [_sample(-10, 0.9)]
    result = review._measure(samples, {8: samples[8]})
    end = result["checkpoints"][0]
    assert end["error"]["smile"] == 0
    assert end["median_error"]["smile"] == 0.8
    assert end["window_start"] == 4
    assert result["largest_step"]["yaw_degrees"] == {"frame_index": 8, "change": 25}
    assert review._differences(_sample(179, 0.2), _sample(-179, 0.2))["yaw_degrees"] == 2


@pytest.mark.parametrize(
    "key",
    ["prompt", "settings", "device", "scene", "source_sha256", "keyframe_sha256", "asset_sha256"],
)
def test_non_matching_baselines_rejected(key):
    with pytest.raises(ValueError, match=key):
        review._paired({key: "a"}, {key: "b", "guidance": [{}]})


def test_guides_only_on_treatment():
    review._paired({}, {"guidance": [{}]})
    with pytest.raises(ValueError, match="Baseline"):
        review._paired({"guidance": [{}]}, {"guidance": [{}]})
    with pytest.raises(ValueError, match="additional"):
        review._paired({}, {})


def test_offline_installer_rejects_corrupt_data(monkeypatch, tmp_path):
    model = tmp_path / "model"
    response = io.BytesIO(b"not a model")
    monkeypatch.setattr(cli.urllib.request, "urlopen", lambda *a, **kw: response)
    with pytest.raises(ValueError, match="SHA-256"):
        cli.install(model)
    assert not model.exists()
    model.write_bytes(b"user")
    with pytest.raises(ValueError, match="SHA-256"):
        cli.install(model)
    assert model.read_bytes() == b"user"


def test_wrong_model_or_non_draft_is_rejected_before_inference(tmp_path):
    for doc in (
        {"kind": "ltx_preview", "draft": False},
        {"kind": "ltx_preview", "draft": True, "model": "unknown"},
    ):
        (tmp_path / "preview.json").write_text(json.dumps(doc))
        with pytest.raises(ValueError):
            review.review(tmp_path)


def test_refuse_production_evidence_and_overwrites(tmp_path, monkeypatch):
    from src.config import settings

    monkeypatch.setattr(settings, "STORAGE_PATH", str(tmp_path))
    existing = tmp_path / "existing.json"
    existing.write_bytes(b"user")
    for output in (
        existing,
        tmp_path / "projects/12/results.json",
        tmp_path / "result.quality.json",
    ):
        with pytest.raises(SystemExit) as exc:
            cli.main(["--take", str(tmp_path), "--output", str(output)])
        assert exc.value.code == 2
    assert existing.read_bytes() == b"user"


def test_low_motion_duration_uses_intervals():
    np = pytest.importorskip("numpy")
    pytest.importorskip("cv2")
    frames = np.zeros((25, 192, 320, 3), dtype=np.uint8)
    frames[5:] = 80
    result = review._low_motion(frames, 24)
    assert result["transitions"] == 19 and result["start_frame"] == 5
    assert result["seconds"] == round(19 / 24, 3)


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="Requires FFmpeg"
)
def test_review_unmodified_mp4_and_guide_hashes(tmp_path):
    np = pytest.importorskip("numpy")
    cfg = PreviewSettings(320, 192, 25)
    frames = np.zeros((25, 192, 320, 3), dtype=np.uint8)
    for i, frame in enumerate(frames):
        frame.fill(8 * i)
    video = tmp_path / "preview.mp4"
    render._encode_video(frames, cfg, video)

    def make(i, filename):
        path = tmp_path / filename
        Image.fromarray(frames[i]).save(path)
        return hashlib.sha256(path.read_bytes()).hexdigest()

    last = "keyframe-024.png"
    report = {
        "kind": "ltx_preview",
        "draft": True,
        "model": review.LTX_WEIGHTS,
        "settings": asdict(cfg),
        "device": "mps",
        "prompt": "test",
        "source_sha256": "a" * 64,
        "asset_sha256": {a.name: a.sha256 for a in review.ASSETS},
        "video_sha256": hashlib.sha256(video.read_bytes()).hexdigest(),
        "keyframe_sha256": make(0, "keyframe.png"),
        "guidance": [
            {
                "frame_index": 24,
                "time_seconds": 1.0,
                "keyframe": last,
                "keyframe_sha256": make(24, last),
            }
        ],
    }
    path = tmp_path / "preview.json"
    path.write_text(json.dumps({**report, "guide_region": [0, 0, 0.01, 0.01]}))
    with pytest.raises(ValueError, match="Guide region"):
        review._report(tmp_path)
    path.write_text(json.dumps(report))
    doc, validated = review._report(tmp_path)
    targets, blob = review._samples(tmp_path, doc, validated)
    assert list(targets) == [0, 24]
    decoded = review._decode(blob, cfg)
    assert decoded.shape == frames.shape
    assert np.abs(decoded.astype(float) - frames).max() < 5
    with pytest.raises(ValueError, match="disagrees"):
        review._decode(blob, PreviewSettings(320, 192, 49))
    video.write_bytes(b"replaced")
    with pytest.raises(ValueError, match="preview.mp4"):
        review.review(tmp_path)
    (tmp_path / last).write_bytes(b"replaced")
    with pytest.raises(ValueError, match="keyframe-024.png"):
        review.review(tmp_path)
    report["guidance"][0]["keyframe"] = "../file"
    path.write_text(json.dumps(report))
    with pytest.raises(ValueError, match="filename"):
        review.review(tmp_path)
    report["guidance"][0]["time_seconds"] = 0
    path.write_text(json.dumps(report))
    with pytest.raises(ValueError, match="timing"):
        review.review(tmp_path)
