import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.config import settings
from src.services.atomic_video_motion_audit import AtomicVideoMotionAuditService
from src.services.generation_review import file_hash, ReviewError
from src.tasks import composition_tasks, video_tasks as tasks
from src.tasks.video_tasks import _generate_quality_video_candidates as real_candidate_search


@pytest.mark.parametrize("source", ["endpoints", "adjacent"])
def test_story_mismatch_survives_acceptance_summary(source):
    evidence = "文件夹到末帧仍然敞开"
    report = {"status": "needs_review",
              "scene": {"scene_number": 24, "story_contract": {"single_action": "合上文件夹"}}}
    if source == "endpoints":
        report["action_transition"] = {"status": "needs_review", "story_match": {"evidence": evidence}}
    else:
        report["batches"] = [{"story_mismatch": evidence}]
    message = tasks._story_mismatch_message(report)
    assert "第 24 镜" in message and "合上文件夹" in message and evidence in message
    summary = {"story_mismatch": message, "status": "needs_review", "average": 5}
    assert tasks._final_video_acceptance_error(summary, True, True, True, True, True, 5, 5) == message
    assert tasks._story_mismatch_message({**report, "status": "passed"}) is None


def test_rejected_action_is_explained_without_overwriting_previous_video(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "GENERATION_REQUIRE_VIDEO_REVIEW", True)
    monkeypatch.setattr(tasks, "_attach_video_technical_metrics", lambda *args: None)
    previous, take, report_path = tmp_path / "previous.mp4", tmp_path / "take.mp4", tmp_path / "gate.json"
    previous.write_bytes(b"approved")
    take.write_bytes(b"bad blocking")
    reason = "第 21 镜与画面不符，需复核。演员在签字，笔没有推到桌对面。"
    candidate = {"path": str(take), "index": 1, "status": "needs_review", "average": 4.8,
                 "scene": {"scene_number": 21}, "story_mismatch": reason}
    with pytest.raises(ReviewError, match="笔没有推到桌对面"):
        tasks._select_best_video_candidate([candidate], str(previous), report_path)
    assert json.loads(report_path.read_text("utf8"))["error"] == reason
    assert previous.read_bytes() == b"approved"


@pytest.fixture
def shot(tmp_path, monkeypatch):
    original = tmp_path / "scene.mp4"
    original.write_bytes(b"previous")
    original.with_suffix(".quality.json").write_text('{"original":true}')
    original.with_suffix(".continuity.json").write_text('{"old":true}')
    original.with_suffix(".last_frame.png").write_bytes(b"previous frame")
    scene = SimpleNamespace(id=3, scene_number=1, project_id=4, video_path=str(original),
                            image_path=str(tmp_path / "start.png"), shot_spec=None, dialogue="",
                            audio_path=None, visual_description="actor walking", image_prompt="")
    Path(scene.image_path).write_bytes(b"keyframe")
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = scene
    monkeypatch.setattr(tasks, "_current_scene_story_contract", lambda *a: {})
    monkeypatch.setattr(tasks, "get_db", lambda: iter([db]))
    monkeypatch.setattr(tasks.generate_video_task, "update_state", MagicMock())
    monkeypatch.setattr("src.services.comfyui_service.get_comfyui_service", MagicMock())
    monkeypatch.setattr(tasks, "_visible_characters_for_scene", lambda *a: [])
    monkeypatch.setattr(tasks, "_multimodal_references_for_scene", lambda *a: {})
    monkeypatch.setattr(tasks, "_reference_for_scene", lambda *a: None)
    monkeypatch.setattr(tasks, "_frozen_spatial_contract_for_generation", lambda *a: None)
    monkeypatch.setattr(tasks, "_frozen_continuity_contract_for_generation", lambda *a: None)
    monkeypatch.setattr(tasks, "_build_video_generator", lambda *a, **k: None)
    monkeypatch.setattr(tasks, "draft_fallback_enabled", lambda: True)
    monkeypatch.setattr(settings, "GENERATION_VIDEO_END_FRAME_ENABLED", False)
    monkeypatch.setattr(settings, "GENERATION_REQUIRE_VIDEO_REVIEW", True)
    plan = MagicMock(num_frames=49, fps=24, motion_bucket_id=80, noise_aug_strength=0.05,
                     target_duration_seconds=2)
    plan.as_dict.return_value = {}
    monkeypatch.setattr(tasks.VideoDirectorService, "plan_scene", lambda *a, **kwargs: plan)
    monkeypatch.setattr(tasks, "_extract_video_last_frame", lambda *a: None)

    def select(*args, selection_path, **kwargs):
        assert args[3] == str(original) and Path(selection_path) != original
        Path(selection_path).write_bytes(b"candidate")
        return selection_path, {"status": "passed", "selected_provider_metadata": {"model": "local"}}

    def normalize(source, output, *args, **kwargs):
        assert original.read_bytes() == b"previous"
        Path(output).write_bytes(b"approved")
        return output

    def review(path, *args, quality_report, **kwargs):
        assert original.read_bytes() == b"previous"
        digest = file_hash(Path(path))
        sidecar = Path(path).with_suffix(".final_review.json")
        sidecar.write_text(json.dumps({"video": path, "video_sha256": digest}))
        final = {"status": "passed", "average": 5, "video_sha256": digest, "review_path": str(sidecar),
                 "path": path, "technical_metrics": {"path": path, "status": "available", "motion_energy": 9},
                 **{key: {"status": "passed"} for key in (
                     "video_aesthetic_gate", "platform_reference_gate", "video_performance_gate")}}
        return {**quality_report, "video_sha256": digest, "final_video_review": final}

    monkeypatch.setattr(tasks, "_generate_quality_video_candidates", select)
    monkeypatch.setattr(tasks.get_video_director_service(), "normalize_clip", normalize)
    monkeypatch.setattr(tasks, "_review_final_video_after_postprocess", review)
    return scene, original


@pytest.mark.parametrize("normalize", [True, False])
def test_single_shot_publishes_final_metrics_and_all_paths(shot, monkeypatch, normalize):
    scene, path = shot
    if not normalize:
        monkeypatch.setattr(tasks.get_video_director_service(), "normalize_clip", lambda source, *a, **k: source)
    result = tasks.generate_video_task.run(3, 4, 7, provider="svd", output_path=str(path))
    assert path.read_bytes() == (b"approved" if normalize else b"candidate")
    assert result["video_path"] == scene.video_path == str(path)
    sidecar = path.with_suffix(".final_review.json")
    assert json.loads(sidecar.read_text())["video"] == str(path)
    report = json.loads(path.with_suffix(".quality.json").read_text())
    final = report["final_video_review"]
    assert final["path"] == final["technical_metrics"]["path"] == report["promoted_path"] == str(path)
    assert final["review_path"] == str(sidecar)
    assert report["provider_metadata_path"] == str(path.with_suffix(".provider.json"))
    assert not path.with_suffix(".last_frame.png").exists()
    assert not path.with_suffix(".continuity.json").exists()
    assert AtomicVideoMotionAuditService()._load_metrics(path)["motion_energy"] == 9
    composition_tasks._require_passed_scene_videos([scene])
    path.write_bytes(b"replacement")
    assert AtomicVideoMotionAuditService()._load_metrics(path) is None


def test_publish_failure_restores_previous_clip_and_all_sidecars(shot, monkeypatch):
    scene, path = shot
    original = Path.replace

    def fail_provider(self, target):
        if target == path.with_suffix(".provider.json"):
            raise OSError("simulated rename failure")
        return original(self, target)

    monkeypatch.setattr(Path, "replace", fail_provider)
    with pytest.raises(ReviewError, match="simulated rename failure"):
        tasks.generate_video_task.run(3, 4, 7, provider="svd", output_path=str(path))
    assert path.read_bytes() == b"previous"
    assert json.loads(path.with_suffix(".quality.json").read_text()) == {"original": True}
    assert not path.with_suffix(".final_review.json").exists()
    assert path.with_suffix(".last_frame.png").read_bytes() == b"previous frame"
    assert not list(path.parent.glob("*.bak"))


def test_skipped_candidates_cannot_replace_prior_video_or_trigger_a_repair(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "GENERATION_REQUIRE_VIDEO_REVIEW", False)
    previous = tmp_path / "previous.mp4"
    previous.write_bytes(b"approved")
    stale = tmp_path / "stale-candidate.mp4"
    stale.write_bytes(b"stale")
    skipped = [
        {"path": str(stale), "status": "error", "stage": "generation", "index": 1},
        {"path": str(stale), "status": "duplicate", "index": 2, "duplicate_of": 1,
         "technical_metrics": {"motion_jitter_ratio": 100}},
    ]
    assert tasks._video_repair_action_from_candidates(skipped) is None
    report = tmp_path / "selection.json"
    with pytest.raises(ReviewError, match="All video candidate reviews failed"):
        tasks._select_best_video_candidate(skipped, str(previous), report)
    failed = json.loads(report.read_text())
    assert failed["status"] == "review_unavailable"
    assert failed["generation_run_evidence"]["selected_path"] is None
    assert "promoted_path" not in failed
    assert previous.read_bytes() == b"approved"


@pytest.mark.parametrize("explicit, expected", [
    ("lower_motion_and_regenerate_video", [(87, .036)]),
    ("increase_motion_and_regenerate_video", [(183, .092), (183, .092)]),
    (None, [(150, .08), (183, .092)]),
])
def test_motion_repair_reaches_generator_once_per_pass(shot, monkeypatch, explicit, expected):
    from src.services.generation_quality_policy import QualityBudget

    _, output = shot
    calls = []

    def generate(**kwargs):
        calls.append((kwargs["motion_bucket_id"], kwargs["noise_aug_strength"]))
        Path(kwargs["output_path"]).write_bytes(b"candidate")
        return kwargs["output_path"]

    def metrics(_path):
        if len(calls) < len(expected):
            return {"status": "available", "technical_score": 2, "motion_energy": .1}
        return {"status": "available", "technical_score": 5, "motion_energy": 9}

    monkeypatch.setattr(settings, "GENERATION_REQUIRE_VIDEO_REVIEW", False)
    monkeypatch.setattr(tasks, "_generate_quality_video_candidates", real_candidate_search)
    monkeypatch.setattr(tasks, "_build_video_generator", lambda *_a, **_kw: SimpleNamespace(generate_video=generate))
    monkeypatch.setattr(tasks, "_scene_review_payload", lambda *_: {"scene_number": 1})
    monkeypatch.setattr(tasks, "video_candidate_metrics", metrics)
    monkeypatch.setattr(tasks, "video_start_frame_reference_metrics", lambda *_: {})
    monkeypatch.setattr(tasks, "video_quality_budget", lambda *_: QualityBudget(1, 0, 1, "test"))
    monkeypatch.setattr(tasks, "GenerationReviewService", lambda: SimpleNamespace(
        review_video=lambda *_: {"status": "passed", "average": 5}))
    tasks.generate_video_task.run(3, 4, 7, provider="svd", output_path=str(output),
                                  motion_bucket_id=150, noise_aug_strength=.08, repair_action=explicit)
    assert calls == expected


def test_single_shot_restores_media_if_database_commit_fails(shot):
    _, path = shot
    db = next(tasks.get_db())
    db.commit.side_effect = RuntimeError("database refused commit")
    with pytest.raises((ReviewError, RuntimeError), match="database refused commit"):
        tasks.generate_video_task.run(3, 4, 7, provider="svd", output_path=str(path))
    assert path.read_bytes() == b"previous"
    assert json.loads(path.with_suffix(".quality.json").read_text()) == {"original": True}
    assert path.with_suffix(".last_frame.png").read_bytes() == b"previous frame"
    assert not path.with_suffix(".provider.json").exists()
    assert not list(path.parent.glob("*.bak"))
    db.rollback.assert_called_once()


def test_draft_encoder_failure_keeps_previous_publication(shot, monkeypatch):
    _, path = shot
    monkeypatch.setattr(tasks, "_build_video_generator", MagicMock(side_effect=OSError("offline")))

    def fail_render(*, output_path, **kwargs):
        Path(output_path).write_bytes(b"truncated draft")
        raise RuntimeError("encoder stopped")

    monkeypatch.setattr(tasks, "get_draft_media_service", lambda: SimpleNamespace(
        generate_video_from_image=fail_render, estimate_dialogue_duration=lambda *_: 2,
    ))
    with pytest.raises(RuntimeError, match="encoder stopped"):
        tasks.generate_video_task.run(3, 4, 7, provider="svd", output_path=str(path))
    assert path.read_bytes() == b"previous"
    assert json.loads(path.with_suffix(".quality.json").read_text()) == {"original": True}
    assert not list(path.parent.glob("*.draft.mp4"))


@pytest.mark.parametrize("status", ["error", "unknown", "needs_review", "changed"])
def test_normalized_review_failure_never_inherits_candidate_pass(tmp_path, monkeypatch, status):
    monkeypatch.setattr(settings, "GENERATION_REQUIRE_VIDEO_REVIEW", False)
    monkeypatch.setattr(tasks, "_scene_review_payload", lambda *_: {"scene_number": 1})
    monkeypatch.setattr(tasks, "_scene_end_frame_path", lambda *_: None)
    monkeypatch.setattr(tasks, "video_candidate_metrics", lambda *_: {"status": "available", "technical_score": 5})
    monkeypatch.setattr(tasks, "video_start_frame_reference_metrics", lambda *_: {})
    video = tmp_path / "normalized.mp4"
    video.write_bytes(b"normalized")
    digest = file_hash(video)
    original = {"status": "passed", "selected_path": "before-normalization.mp4"}

    def review(*args):
        if status == "changed":
            video.write_bytes(b"changed since review")
            return {"status": "passed", "average": 5, "video_sha256": digest}
        return {"status": status, "average": 4, "error": "inspect the last shot"}

    monkeypatch.setattr(tasks, "GenerationReviewService", lambda: SimpleNamespace(review_video=review))
    scene = SimpleNamespace(id=1, scene_number=1, image_path="opening.png")
    if status == "needs_review":
        tasks._review_final_video_after_postprocess(str(video), scene, 1, None, quality_report=original)
    else:
        with pytest.raises(ReviewError, match="changed|inspect the last shot"):
            tasks._review_final_video_after_postprocess(str(video), scene, 1, None, quality_report=original)
    report = json.loads(video.with_suffix(".quality.json").read_text())
    assert report["status"] == report["generation_run_evidence"]["status"] == "needs_review"
    assert report["generation_run_evidence"]["accepted_video_sha256"] is None
    assert report["final_video_review"]["status"] != "passed"
    assert report["error"]


@pytest.mark.parametrize("score", [None, True, "high", float("nan"), float("inf"), 5.5])
def test_invalid_review_score_cannot_replace_a_valid_candidate(tmp_path, monkeypatch, score):
    monkeypatch.setattr(settings, "GENERATION_REQUIRE_VIDEO_REVIEW", False)
    invalid, valid = tmp_path / "invalid.mp4", tmp_path / "valid.mp4"
    invalid.write_bytes(b"invalid")
    valid.write_bytes(b"valid")
    candidates = [
        {"index": i, "path": str(p), "status": "passed", "average": average, "technical_metrics": {"status": "available"}}
        for i, p, average in ((1, invalid, score), (2, valid, 4.5))
    ]
    _, report = tasks._select_best_video_candidate(candidates, str(tmp_path / "out.mp4"), tmp_path / "quality.json")
    assert report["selected_path"] == str(valid)
    assert report["candidates"][-1]["status"] == "error"
    assert report["generation_run_evidence"]["promoted_path"] == str(tmp_path / "out.mp4")
    json.dumps(report, allow_nan=False)


def passed_video_review():
    return {
        "status": "passed", "average": 4.5, "platform_score": 4.2,
        "gate_scores": {"facial_identity": 4.5, "identity_consistency": 4.5, "temporal_consistency": 4.5},
        "video_aesthetic_gate": {"status": "passed", "average": 4.5},
        "platform_reference_gate": {"status": "passed", "average": 4.5},
        "video_performance_gate": {"status": "passed", "average": 4.5},
    }


@pytest.mark.parametrize("mutations", [
    {"average": float("nan")}, {"average": "5"}, {"average": 6},
    {"platform_score": float("inf")}, {"platform_score": "4.2"},
    {"gate_scores": []}, {"gate_scores": {}}, {"gate_evidence_complete": False},
    {"gate_scores": {**passed_video_review()["gate_scores"], "facial_identity": float("nan")}},
    {"video_aesthetic_gate": {"status": "passed", "average": 1, "min_score": 4}},
    {"video_performance_gate": {"status": "passed", "min_score": True}},
    {"platform_reference_gate": {"status": "passed", "scores": {"motion": {"score": "5"}}}},
    {"character_distinctiveness_gate": {"status": "passed", "low": {"profile": {"score": 2}}}},
    {"character_distinctiveness_gate": "passed"},
    {"technical_metrics": {"face_identity_audit": {"status": "needs_review"}}},
    {"error": "review unavailable"},
])
def test_failed_evidence_is_rejected_at_composition_and_sample_promotion(monkeypatch, mutations):
    from src.services.controlled_video_review import final_video_reviews_passed

    monkeypatch.setattr(settings, "GENERATION_REQUIRE_VIDEO_REVIEW", True)
    review = passed_video_review()
    report = {"status": "passed", "final_video_review": review}
    assert final_video_reviews_passed([review])
    assert composition_tasks._final_video_review_error(report) is None
    review.update(mutations)
    assert composition_tasks._final_video_review_error(report)
    assert not final_video_reviews_passed([review])


@pytest.mark.parametrize("issue", ["stale", "invalid", "failed"])
def test_composition_refuses_inconsistent_quality_sidecar(tmp_path, monkeypatch, issue):
    monkeypatch.setattr(settings, "GENERATION_REQUIRE_VIDEO_REVIEW", True)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"current")
    review = dict(passed_video_review(), video_sha256="a" * 64 if issue == "stale" else file_hash(clip))
    report = {"status": "passed", "video_sha256": file_hash(clip), "final_video_review": review}
    if issue == "failed":
        report["error"] = "review incomplete"
    clip.with_suffix(".quality.json").write_text(json.dumps([] if issue == "invalid" else report))
    scene = SimpleNamespace(video_path=str(clip), scene_number=3)
    with pytest.raises(ValueError, match="3: .*review|3: invalid video quality"):
        composition_tasks._require_passed_scene_videos([scene])


@pytest.mark.parametrize("field", ["average", "platform_score", "facial_identity", "temporal_consistency", "batch", "total"])
def test_composition_rechecks_all_sampled_batches(monkeypatch, field):
    monkeypatch.setattr(settings, "GENERATION_REQUIRE_VIDEO_REVIEW", True)
    batch = passed_video_review()
    batch["review"] = {key: {"score": value} for key, value in batch.pop("gate_scores").items()}
    batch["episode_continuity_gate"] = {"status": "passed"}
    batch["final_composition_finishing_gate"] = {"status": "passed"}
    report = {"status": "passed", "batches": [batch], "average": 4.5}
    assert composition_tasks._composition_review_error(report) is None
    if field in batch["review"]:
        batch["review"][field]["score"] = float("nan")
    elif field == "batch":
        report["batches"] = [None]
    elif field == "total":
        report["average"] = float("inf")
    else:
        batch[field] = float("nan")
    assert composition_tasks._composition_review_error(report)


def test_changed_highest_scoring_candidate_is_excluded_before_ranking(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "GENERATION_REQUIRE_VIDEO_REVIEW", False)
    paths = [tmp_path / f"candidate-{idx}.mp4" for idx in range(2)]
    candidates = []
    for i, path in enumerate(paths):
        path.write_bytes(f"take {i}".encode())
        candidates.append({"index": i, "path": str(path), "reviewed_sha256": file_hash(path),
                           "status": "passed", "average": 5 - i / 10, "technical_metrics": {"status": "available"}})
    paths[0].write_bytes(b"concurrent render")
    out = tmp_path / "selected.mp4"
    _, report = tasks._select_best_video_candidate(candidates, str(out), tmp_path / "selected.quality.json")
    assert out.read_bytes() == b"take 1"
    assert report["selected_sha256"] == file_hash(out)
    assert report["candidates"][-1]["status"] == "error"


def test_candidate_replaced_during_copy_preserves_prior_take(tmp_path, monkeypatch):
    source, target = tmp_path / "candidate.mp4", tmp_path / "old.mp4"
    source.write_bytes(b"reviewed")
    target.write_bytes(b"previous")
    monkeypatch.setattr(tasks.shutil, "copyfile", lambda _, destination: Path(destination).write_bytes(b"unreviewed"))
    with pytest.raises(ReviewError, match="changed while copying"):
        tasks._copy_reviewed_candidate(source, target, file_hash(source))
    assert target.read_bytes() == b"previous"
    assert not list(tmp_path.glob("*.copy"))
