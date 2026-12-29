import json

from src.services.local_face_identity_audit import audit_video_identity


def test_video_reference_tracks_view_without_using_back_as_face(monkeypatch):
    from types import SimpleNamespace
    from src.tasks import image_tasks, video_tasks
    monkeypatch.setattr(image_tasks, "_visual_character", lambda *_: SimpleNamespace(id=3))
    monkeypatch.setattr(image_tasks, "_turnaround_control_for_character",
                        lambda character, project, view: {"path": view + ".png"})
    for prompt, expected in [("侧脸", "side"), ("右45", "three_quarter_right"),
                             ("哭泣特写", "expression_intense"), ("背影", "front"), ("全身", "front")]:
        scene = SimpleNamespace(image_prompt=prompt, image_path="opening.png")
        assert video_tasks._reference_for_scene(scene, 1, None) == expected + ".png"


def test_face_detail_separates_blur_and_background():
    import numpy as np
    import cv2
    from scripts.face_identity_audit_worker import _face_detail
    image = np.random.default_rng(42).integers(0, 255, (128, 128, 3), dtype=np.uint8)
    box = (16, 16, 112, 112)
    assert _face_detail(image, box) > 5 * _face_detail(cv2.GaussianBlur(image, (11, 11), 3), box)
    image[16:112, 16:112] = 100
    assert _face_detail(image, box) == 0


def test_face_audit_flags_isolated_swaps_blur_and_return_jumps():
    from scripts.face_identity_audit_worker import _temporal_issues
    indices = list(range(12))
    rows = [dict(index=i, center_x=.2+i*.02, center_y=.5, width_ratio=.2, height_ratio=.3,
                 detail=80, similarity=.8) for i in indices]
    assert not any(_temporal_issues(rows, indices, .58).values())
    rows[4].update(center_x=.8, similarity=.2)
    for i in (6, 7, 8):
        rows[i]["detail"] = 3
    assert _temporal_issues(rows, indices, .58) == {
        "identity_drift": [4], "face_position_jump": [4], "low_face_detail": [6, 7, 8],
    }
    del rows[3]
    assert not _temporal_issues(rows, indices, .58)["face_position_jump"]


def test_face_identity_audit_returns_worker_evidence(tmp_path, monkeypatch):
    video = tmp_path / "clip.mp4"
    reference = tmp_path / "reference.png"
    video.write_bytes(b"video")
    reference.write_bytes(b"image")
    monkeypatch.setattr("src.services.local_face_identity_audit.settings.FACE_IDENTITY_AUDIT_ENABLED", True)
    monkeypatch.setattr("src.services.local_face_identity_audit.settings.FACE_IDENTITY_RUNTIME", "python")
    monkeypatch.setattr("src.services.local_face_identity_audit.subprocess.run", lambda *args, **kwargs: type(
        "Completed", (), {"stdout": "FACE_AUDIT_RESULT=" + json.dumps({"status": "needs_review", "similarity_p10": 0.48}), "stderr": "", "returncode": 0}
    )())

    result = audit_video_identity(str(video), str(reference))

    assert result["status"] == "needs_review"
    assert result["similarity_p10"] == 0.48


def test_face_identity_audit_is_disabled_by_default(monkeypatch):
    monkeypatch.setattr("src.services.local_face_identity_audit.settings.FACE_IDENTITY_AUDIT_ENABLED", False)
    assert audit_video_identity("missing.mp4", None)["status"] == "disabled"


def test_single_person_reaction_requires_local_face_evidence(monkeypatch):
    from unittest.mock import Mock
    from src.tasks.video_tasks import _attach_face_identity_evidence, _final_video_acceptance_error

    monkeypatch.setattr("src.tasks.video_tasks.settings.FACE_IDENTITY_AUDIT_ENABLED", True)
    audit = Mock(return_value={"status": "needs_review", "missing_frame_indices": [20, 30]})
    monkeypatch.setattr("src.tasks.video_tasks.audit_video_identity", audit)
    metrics = {}
    plan = {"shot_role": "emotion_reaction", "framing": "medium shot"}
    scene = {"visible_characters": [{"name": "Lin"}]}
    _attach_face_identity_evidence(metrics, "clip.mp4", "reference.png", scene, plan)
    assert metrics["face_identity_audit"]["missing_frame_indices"] == [20, 30]
    assert "Face identity audit" in _final_video_acceptance_error(
        {"technical_metrics": metrics}, True, True, True, True, True, 5.0,
    )
    audit.reset_mock()
    _attach_face_identity_evidence({}, "clip.mp4", "reference.png", scene,
                                   {"shot_role": "establishing", "framing": "wide shot"})
    _attach_face_identity_evidence({}, "clip.mp4", "reference.png",
                                   {"visible_characters": [{"name": "A"}, {"name": "B"}]}, plan)
    audit.assert_not_called()


def test_unavailable_face_audit_cannot_promote_candidate():
    from src.tasks.video_tasks import _final_video_acceptance_error
    result = _final_video_acceptance_error(
        {"technical_metrics": {"face_identity_audit": {"status": "unavailable", "error": "model missing"}}},
        True, True, True, True, True, 5.0,
    )
    assert "model missing" in result
