import json

from src.services.local_face_identity_audit import audit_video_identity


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
