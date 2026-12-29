import json

from src.services.local_face_identity_audit import audit_video_identity


def test_matching_side_view_cannot_hide_front_identity_failure(monkeypatch):
    from unittest.mock import Mock
    from src.tasks import video_tasks as t
    monkeypatch.setattr(t.settings, "FACE_IDENTITY_AUDIT_ENABLED", True)
    audit = Mock(side_effect=[{"status": "passed"}, {"status": "needs_review", "similarity_p10": .3}])
    monkeypatch.setattr(t, "audit_video_identity", audit)
    metrics = {}
    t._attach_face_identity_evidence(metrics, "clip.mp4", "side.png",
        {"visible_characters": [{"name": "A"}], "front_identity_reference": "front.png"},
        {"shot_role": "dialogue", "framing": "close"})
    assert metrics["face_identity_audit"]["status"] == "needs_review"
    audit.assert_called_with("clip.mp4", "front.png")


def test_local_repair_reenters_review_once(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from src.tasks import video_tasks as t
    from src.services.generation_quality_policy import video_quality_budget
    from dataclasses import replace

    monkeypatch.setattr(t.settings, "FACE_IDENTITY_REPAIR_ENABLED", True)
    monkeypatch.setattr(t.settings, "FACE_IDENTITY_AUDIT_ENABLED", True)
    budget = replace(video_quality_budget(None, None), candidate_count=1, refinement_passes=0)
    monkeypatch.setattr(t, "video_quality_budget", lambda *_: budget)
    monkeypatch.setattr(t, "_scene_review_payload", lambda *_: {"visible_characters": [{"name": "A"}]})
    monkeypatch.setattr(t, "video_candidate_metrics", lambda path: {"status": "available"})
    monkeypatch.setattr(t, "video_start_frame_reference_metrics", lambda *_: {})
    monkeypatch.setattr(t, "_video_candidate_passes", lambda c: c["technical_metrics"]["face_identity_audit"]["status"] == "passed")
    monkeypatch.setattr(t, "_select_best_video_candidate", lambda candidates, *a, **kw: candidates)
    monkeypatch.setattr(t, "GenerationReviewService", lambda: SimpleNamespace(
        review_video=lambda *a: {"status": "passed", "average": 5}))
    scene = SimpleNamespace(scene_number=1, visual_description="close", dialogue="", image_path="first.png")
    plan = SimpleNamespace(as_dict=lambda: {"shot_role": "emotion_reaction", "framing": "close"})
    service = SimpleNamespace(last_result_metadata={"provider_name": "local_comfyui", "video_sha256": "a" * 64},
                              generate_video=lambda **kw: kw["output_path"])
    audit = Mock(side_effect=[{"status": "needs_review", "detection_ratio": 1, "safe_frame_ratio": 1,
                               "blocking_issues": ["identity_drift"]}, {"status": "passed"}])
    monkeypatch.setattr(t, "audit_video_identity", audit)
    (tmp_path / "repaired.mp4").write_bytes(b"repaired")
    repair = Mock(return_value={"status": "candidate", "output": str(tmp_path / "repaired.mp4")})
    monkeypatch.setattr(t, "repair_video_identity", repair)
    candidates = t._generate_quality_video_candidates(
        service, scene, None, str(tmp_path / "out.mp4"), None, num_frames=25, fps=24,
        motion_bucket_id=100, noise_aug_strength=.03, sample_reference="actor.png", shot_plan=plan)
    assert len(candidates) == 2 and audit.call_count == 2 and repair.call_count == 1
    assert candidates[0]["technical_metrics"]["face_identity_audit"]["status"] == "needs_review"
    assert candidates[1]["technical_metrics"]["face_identity_audit"]["status"] == "passed"
    assert candidates[0]["provider_metadata"]["video_sha256"] == "a" * 64
    assert candidates[1]["provider_metadata"]["video_sha256"] == t.file_hash(tmp_path / "repaired.mp4")


def test_jump_requires_motion_regeneration_not_face_swap():
    from src.tasks import video_tasks as t
    audit = {"status": "needs_review", "detection_ratio": 1, "safe_frame_ratio": 1,
             "blocking_issues": ["identity_drift", "face_position_jump"]}
    assert not t._repairable_face(audit)
    action = t._video_repair_action_from_candidates([{"technical_metrics": {"face_identity_audit": audit}}])
    assert action == "lower_motion_and_regenerate_video"
    motion, noise = t._apply_video_repair_action(100, .03, action)
    assert motion < 100 and noise < .03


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


def _run_audit_worker(tmp_path, monkeypatch, capsys, reference_faces, frame_faces):
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock
    import numpy as np
    from scripts import face_identity_audit_worker as worker

    models = tmp_path / "models" / "buffalo_l"
    models.mkdir(parents=True, exist_ok=True)
    for name in ("det_10g.onnx", "w600k_r50.onnx"):
        (models / name).touch()
    frame = np.random.default_rng(10).integers(0, 255, (256, 256, 3), dtype=np.uint8)
    detector = Mock()
    detector.get.side_effect = [reference_faces, *frame_faces]
    capture = Mock()
    capture.get.return_value = len(frame_faces)
    capture.read.return_value = (True, frame)
    monkeypatch.setitem(sys.modules, "insightface.app", SimpleNamespace(FaceAnalysis=lambda **kw: detector))
    monkeypatch.setattr(worker.cv2, "imread", lambda *_: frame)
    monkeypatch.setattr(worker.cv2, "VideoCapture", lambda *_: capture)
    monkeypatch.setattr(sys, "argv", ["audit", "--video", "clip.mp4", "--reference", "ref.jpg",
                                      "--model-root", str(tmp_path)])
    assert worker.main() == 0
    return json.loads(capsys.readouterr().out.split("FACE_AUDIT_RESULT=")[-1])


def _face(vector=(1, 0), bbox=(50, 25, 200, 200)):
    from types import SimpleNamespace
    import numpy as np
    return SimpleNamespace(embedding=np.asarray(vector, dtype=np.float32), bbox=bbox)


def test_background_match_cannot_hide_another_face_in_a_single_actor_shot(tmp_path, monkeypatch, capsys):
    from src.tasks.video_tasks import _repairable_face

    samples = [[_face()] for _ in range(12)]
    normal = _run_audit_worker(tmp_path, monkeypatch, capsys, [_face()], samples)
    assert normal["status"] == "passed"
    samples[7] = [_face((0, 1)), _face(bbox=(15, 15, 49, 49))]
    audit = _run_audit_worker(tmp_path, monkeypatch, capsys, [_face()], samples)
    assert audit["status"] == "needs_review"
    assert audit["blocking_issues"] == ["multiple_faces"]
    assert audit["frame_issues"]["multiple_faces"] == [7]
    assert audit["detected_frames"] == 11
    assert 7 not in [row["index"] for row in audit["face_frame_positions"]]
    assert not _repairable_face({**audit, "similarity_p10": 0.3})


def test_ambiguous_or_corrupt_reference_cannot_certify_a_single_actor(tmp_path, monkeypatch, capsys):
    for refs in ([_face(), _face()], [_face((0, 0))], [_face((float("nan"), 1))]):
        result = _run_audit_worker(tmp_path, monkeypatch, capsys, refs, [[_face()]] * 12)
        assert result["status"] == "unavailable"
        assert "reference" in result["error"]


def test_invalid_embedding_is_excluded_and_does_not_enable_face_repair(tmp_path, monkeypatch, capsys):
    from src.tasks.video_tasks import _repairable_face

    samples = [[_face()]] * 12
    samples[2] = [_face((float("nan"), 1))]
    samples[8] = [_face((1, 0, 0))]
    result = _run_audit_worker(tmp_path, monkeypatch, capsys, [_face()], samples)
    assert result["status"] == "needs_review"
    assert result["frame_issues"]["invalid_embedding"] == [2, 8]
    assert result["detected_frames"] == 10
    assert not _repairable_face({**result, "similarity_p10": None})
    json.dumps(result, allow_nan=False)


def test_face_rejection_blocks_selection_even_if_editorial_review_is_optional(tmp_path, monkeypatch):
    import pytest
    from src.tasks import video_tasks as t

    monkeypatch.setattr(t.settings, "GENERATION_REQUIRE_VIDEO_REVIEW", False)
    monkeypatch.setattr(t.settings, "FACE_IDENTITY_AUDIT_ENABLED", True)
    output = tmp_path / "approved.mp4"
    output.write_bytes(b"previous")
    take = tmp_path / "take.mp4"
    take.write_bytes(b"unexpected extra face")
    report = tmp_path / "quality.json"
    candidate = {"index": 1, "path": str(take), "status": "passed", "average": 5.0,
                 "technical_metrics": {"face_identity_audit": {"status": "needs_review",
                                                              "error": "multiple_faces at 7"}}}
    with pytest.raises(t.ReviewError, match="multiple_faces"):
        t._select_best_video_candidate([candidate], str(output), report)
    assert output.read_bytes() == b"previous"
    assert "multiple_faces" in json.loads(report.read_text())["error"]


def test_normalized_face_rejection_blocks_optional_review(tmp_path, monkeypatch):
    import pytest
    from types import SimpleNamespace
    from src.tasks import video_tasks as t

    monkeypatch.setattr(t.settings, "GENERATION_REQUIRE_VIDEO_REVIEW", False)
    monkeypatch.setattr(t.settings, "FACE_IDENTITY_AUDIT_ENABLED", True)
    monkeypatch.setattr(t, "audit_video_identity", lambda *_: {"status": "needs_review", "error": "face drift"})
    monkeypatch.setattr(t, "_scene_review_payload", lambda *_: {"visible_characters": [{"name": "A"}]})
    monkeypatch.setattr(t, "_scene_end_frame_path", lambda *_: None)
    monkeypatch.setattr(t, "video_candidate_metrics", lambda *_: {"status": "available"})
    monkeypatch.setattr(t, "video_start_frame_reference_metrics", lambda *_: {})
    monkeypatch.setattr(t, "GenerationReviewService", lambda: SimpleNamespace(
        review_video=lambda *a: {"status": "passed", "average": 5}))
    scene = SimpleNamespace(id=1, scene_number=1, image_path="opening.png")
    plan = SimpleNamespace(as_dict=lambda: {"shot_role": "dialogue", "framing": "close"})
    normalized = tmp_path / "normalized.mp4"
    normalized.write_bytes(b"normalized")
    with pytest.raises(t.ReviewError, match="face drift"):
        t._review_final_video_after_postprocess(
            str(normalized), scene, 1, None, quality_report={"status": "passed"},
            reference="a.png", shot_plan=plan)
    report = json.loads(normalized.with_suffix(".quality.json").read_text())
    assert report["status"] == report["generation_run_evidence"]["status"] == "needs_review"
