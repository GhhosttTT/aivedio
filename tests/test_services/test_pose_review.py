from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest

from scripts import setup_pose_review as setup
from src.services import pose_review as pose


def dance():
    points = np.zeros((12, 17, 3))
    points[:, :, :2] = (160, 100)
    points[:, (5, 6), 1] = 50
    points[:, :, 2] = 0.9
    points[:, 9, 0] += np.linspace(-40, 40, 12)
    points[:, 7, 0] += np.linspace(-20, 20, 12)
    return points


def test_synchronized_arm_action_survives_camera_motion_and_scaling():
    reference = dance()
    candidate = reference.copy()
    candidate[:, :, :2] = candidate[:, :, :2] * 1.2 + np.arange(12)[:, None, None] * 4
    result = pose.compare(reference, candidate)
    assert result["status"] == "passed"
    assert result["moving_joints"] == 2 and result["similarity"] == 1
    assert result["p90_error"] == 0
    assert pose.compare(reference, candidate[::-1])["status"] == "failed"
    candidate[:] = reference[0]
    candidate[:, :, 0] += np.arange(12)[:, None] * 5
    assert pose.compare(reference, candidate)["status"] == "failed"
    with pytest.raises(ValueError, match="肢体动作"):
        pose.compare(candidate, reference)


def test_only_visible_joints_can_supply_evidence():
    a = dance()
    b = a.copy()
    b[:3, 9, 2] = 0
    assert pose.compare(a, b)["status"] == "passed"
    b[3, 9, 2] = 0
    with pytest.raises(ValueError, match="丢失"):
        pose.compare(a, b)
    b[:, 5, 0] = np.nan
    with pytest.raises(ValueError, match="关节不足"):
        pose.compare(b, a)
    with pytest.raises(ValueError, match="6 帧"):
        pose.sample_count(5, 24)
    assert pose.sample_count(1200, 24) == 32


@pytest.mark.parametrize("property,value", [
    ("samples", True), ("matched_samples", 0), ("moving_joints", 0),
    ("mean_error", -1), ("p90_error", float("nan")), ("similarity", 1.1),
    ("model_sha256", "stale"), ("method", "old"),
])
def test_untrusted_metrics_are_rechecked(property, value):
    evidence = pose.compare(dance(), dance())
    assert pose._passes(evidence)
    assert not pose._passes({**evidence, property: value})


def test_detector_counts_subjects_by_skeleton_not_overlapping_boxes():
    import cv2
    frame = np.zeros((320, 640, 3), np.uint8)
    frame[:, :, 0] = 65
    boxes = np.array([[[90, 10, 190, 200, .85], [20, 5, 255, 195, .74]]])
    poses = np.array([dance()[:2].copy()])
    detector = Mock()
    detector.run.return_value = (boxes, poses)
    found = pose._detect(frame, detector, cv2, np)
    assert np.array_equal(found, poses[0, 0])
    tensor = detector.run.call_args.args[1]["input"]
    assert tensor.shape == (1, 3, 640, 640)
    assert tensor[0, :, 0, 0].tolist() == [65, 0, 0]
    assert (tensor[:, :, 320:] == 114).all()
    poses[0, 1, :, 0] += 25
    with pytest.raises(ValueError, match="多个主体"):
        pose._detect(frame, detector, cv2, np)
    boxes[:, :, 4] = .2
    assert not pose._detect(frame, detector, cv2, np).any()


def test_installer_respects_existing_files_and_pins_both_digests(tmp_path, monkeypatch):
    import hashlib
    from zipfile import ZipFile

    target = tmp_path / "models" / "rtmo.onnx"
    archive = tmp_path / "model.zip"
    monkeypatch.setattr(pose.settings, "GENERATION_VIDEO_POSE_MODEL_PATH", str(target))
    with pytest.raises(ValueError, match="setup_pose_review"):
        pose.session()
    with ZipFile(archive, "w") as z:
        z.writestr("end2end.onnx", b"test")
        z.writestr("../malicious", "never extract")
    with pytest.raises(ValueError, match="archive SHA"):
        setup.install(archive)
    monkeypatch.setattr(setup, "ARCHIVE_SHA256", hashlib.sha256(archive.read_bytes()).hexdigest())
    with pytest.raises(ValueError, match="model SHA"):
        setup.install(archive)
    assert not target.exists()
    monkeypatch.setattr(pose, "MODEL_SHA256", hashlib.sha256(b"test").hexdigest())
    setup.install(archive)
    setup.install(None)
    assert target.read_bytes() == b"test" and not (target.parent / "malicious").exists()
    target.write_bytes(b"other")
    with pytest.raises(ValueError, match="overwrite"):
        setup.install(None)
    assert target.read_bytes() == b"other"


def test_offline_cli_rejects_timing_drift_before_sampling(monkeypatch):
    monkeypatch.setattr(setup, "_probe", Mock(side_effect=[
        {"fps": 24, "video_frame_count": n} for n in (48, 37)
    ]))
    with pytest.raises(ValueError, match="durations"):
        setup.compare(Path("driver.mp4"), Path("short.mp4"))
