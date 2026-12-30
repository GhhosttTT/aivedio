import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from starlette.datastructures import UploadFile

from src.api.routes.projects import (
    SeedDanceBaselineRequest,
    _generation_review_summary,
    _effective_review_status,
    record_human_review,
    compare_seed_dance_baseline,
    create_delivery_package,
    get_generation_review,
    get_production_readiness,
    upload_seed_dance_baseline,
)
from src.services.generation_review import file_hash, write_report
from src.api.routes.projects import _video_version_signature
from src.api.routes.projects import _accepted_video_evidence_error
from src.tasks.composition_tasks import composition_input_signature
from src.services.delivery_package import _sha256


def test_review_requires_owned_project():
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = None
    with pytest.raises(HTTPException) as exc:
        get_generation_review(1, SimpleNamespace(id=2), db)
    assert exc.value.status_code == 404
    conditions = db.query.return_value.filter.call_args.args
    assert len(conditions) == 2


def test_review_api_returns_score_evidence(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    root = storage_manager.get_project_path(1) / "reviews"
    write_report(root / "story.json", {"status": "needs_review", "average": 2.5, "reason": "prop continuity"})
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(id=1, script=None, scenes=[])
    result = get_generation_review(1, SimpleNamespace(id=2), db)
    assert result["reports"]["story"]["status"] == "needs_review"
    assert result["reports"]["story"]["average"] == 2.5
    assert result["summary"]["status"] == "blocked"


def test_review_api_audit_fingerprint_changes_when_quality_gate_changes(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=1, final_video_path=None, scenes=[], script=None
    )

    monkeypatch.setattr(
        "src.api.routes.projects.settings.GENERATION_RHYTHM_MAX_HOOK_LATENCY_SECONDS",
        8.0,
    )
    first = get_generation_review(1, SimpleNamespace(id=2), db)
    first_hash = first["reports"]["story_room_quality"]["input_hash"]

    monkeypatch.setattr(
        "src.api.routes.projects.settings.GENERATION_RHYTHM_MAX_HOOK_LATENCY_SECONDS",
        6.0,
    )
    second = get_generation_review(1, SimpleNamespace(id=2), db)
    second_hash = second["reports"]["story_room_quality"]["input_hash"]

    assert first_hash != second_hash


def test_review_api_includes_final_composition_report(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    project_root = storage_manager.get_project_path(1)
    final_video = project_root / "final.mp4"
    final_video.write_bytes(b"video")
    final_video.with_suffix(".composition_review.json").write_text(
        json.dumps({"status": "needs_review", "average": 3.1, "error": "audio drift"}),
        encoding="utf-8",
    )
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=1, final_video_path=str(final_video), scenes=[], script=None,
    )

    result = get_generation_review(1, SimpleNamespace(id=2), db)

    assert result["reports"]["final_composition"]["average"] == 3.1
    assert result["summary"]["status"] == "blocked"
    assert any("final composition quality gate" in item for item in result["summary"]["action_items"])


def test_review_api_blocks_final_video_without_composition_evidence(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    project_root = storage_manager.get_project_path(1)
    final_video = project_root / "final.mp4"
    final_video.write_bytes(b"video")
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=1, final_video_path=str(final_video), scenes=[], script=None,
    )

    result = get_generation_review(1, SimpleNamespace(id=2), db)

    assert result["reports"]["final_composition"]["status"] == "needs_review"
    assert result["summary"]["status"] == "blocked"
    assert result["summary"]["human_final_review_required"] is True
    assert any("final composition quality gate" in item for item in result["summary"]["action_items"])


def test_review_api_persists_version_bound_project_audits(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    scenes = [
        SimpleNamespace(
            scene_number=1, visual_description="A room", dialogue="Hello", character_name="A",
            location="room", audio_duration=1.5, image_path=None, video_path=None,
        ),
        SimpleNamespace(
            scene_number=2, visual_description="A room", dialogue="Bye", character_name="A",
            location="room", audio_duration=1.5, image_path=None, video_path=None,
        ),
    ]
    monkeypatch.setattr(
        "src.api.routes.projects.ContinuityAuditService.audit",
        lambda self, project, scenes: SimpleNamespace(
            to_dict=lambda: {"kind": "continuity_audit", "status": "passed", "pair_count": 1}
        ),
    )
    monkeypatch.setattr(
        "src.api.routes.projects.RhythmAuditService.audit",
        lambda self, project, scenes: SimpleNamespace(
            to_dict=lambda: {"kind": "rhythm_audit", "status": "passed", "scene_count": 2}
        ),
    )
    monkeypatch.setattr(
        "src.api.routes.projects.EpisodeStyleConsistencyService.audit",
        lambda self, project, scenes: SimpleNamespace(
            to_dict=lambda: {
                "kind": "episode_style_consistency",
                "status": "passed",
                "sampled_count": 2,
                "issues": [],
                "repair_queue": [],
            }
        ),
    )
    monkeypatch.setattr(
        "src.api.routes.projects.CharacterIdentityConsistencyService.audit",
        lambda self, scenes, reports: SimpleNamespace(
            to_dict=lambda: {
                "kind": "character_identity_consistency",
                "status": "passed",
                "character_count": 1,
                "observation_count": 2,
                "issues": [],
                "repair_queue": [],
            }
        ),
    )
    monkeypatch.setattr(
        "src.api.routes.projects.DialogueDeliveryAuditService.audit",
        lambda self, scenes: SimpleNamespace(
            to_dict=lambda: {
                "kind": "dialogue_delivery_audit",
                "status": "passed",
                "dialogue_scene_count": 2,
                "checked_scene_count": 2,
                "cues_count": 2,
                "issues": [],
                "repair_queue": [],
            }
        ),
    )
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=1, user_id=2, script="{}", scenes=scenes, final_video_path=None,
    )

    result = get_generation_review(1, SimpleNamespace(id=2), db)

    assert result["reports"]["continuity_audit"]["evidence_schema_version"] == 1
    assert result["reports"]["rhythm_audit"]["input_hash"]
    assert result["reports"]["episode_style_consistency"]["evidence_schema_version"] == 1
    assert result["reports"]["episode_style_consistency"]["input_hash"]
    assert result["reports"]["character_identity_consistency"]["evidence_schema_version"] == 1
    assert result["reports"]["character_identity_consistency"]["input_hash"]
    assert result["reports"]["dialogue_delivery_audit"]["evidence_schema_version"] == 1
    assert result["reports"]["dialogue_delivery_audit"]["input_hash"]
    assert result["reports"]["story_room_quality"]["evidence_schema_version"] == 1
    assert result["reports"]["story_room_quality"]["input_hash"]
    assert (storage_manager.get_project_path(1) / "reviews" / "continuity_audit.json").is_file()
    assert (storage_manager.get_project_path(1) / "reviews" / "rhythm_audit.json").is_file()
    assert (storage_manager.get_project_path(1) / "reviews" / "episode_style_consistency.json").is_file()
    assert (storage_manager.get_project_path(1) / "reviews" / "character_identity_consistency.json").is_file()
    assert (storage_manager.get_project_path(1) / "reviews" / "dialogue_delivery_audit.json").is_file()
    assert (storage_manager.get_project_path(1) / "reviews" / "story_room_quality.json").is_file()


def test_review_api_marks_final_composition_stale_after_video_changes(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    project_root = storage_manager.get_project_path(1)
    final_video = project_root / "final.mp4"
    final_video.write_bytes(b"new-final-video")
    project = SimpleNamespace(id=1, final_video_path=str(final_video), scenes=[], script=None)
    final_video.with_suffix(".composition_review.json").write_text(
        json.dumps({
            "status": "passed",
            "video_path": str(final_video),
            "video_signature": "old-final-version",
        }),
        encoding="utf-8",
    )
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = project

    result = get_generation_review(1, SimpleNamespace(id=2), db)

    assert result["reports"]["final_composition"]["status"] == "stale"
    assert any("final composition quality gate" in item for item in result["summary"]["action_items"])


def test_review_api_marks_final_composition_stale_when_content_hash_changes(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    project_root = storage_manager.get_project_path(1)
    final_video = project_root / "final.mp4"
    final_video.write_bytes(b"current-final-video")
    project = SimpleNamespace(id=1, final_video_path=str(final_video), scenes=[], script=None)
    final_video.with_suffix(".composition_review.json").write_text(
        json.dumps({
            "status": "passed",
            "video_path": str(final_video),
            "video_signature": _video_version_signature(final_video),
            "video_sha256": "0" * 64,
            "composition_input_signature": composition_input_signature(project, []),
        }),
        encoding="utf-8",
    )
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=1, final_video_path=str(final_video), scenes=[], script=None,
    )

    result = get_generation_review(1, SimpleNamespace(id=2), db)

    assert result["reports"]["final_composition"]["status"] == "stale"


def test_review_api_revalidates_manually_approved_final_composition(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    project_root = storage_manager.get_project_path(1)
    final_video = project_root / "final.mp4"
    final_video.write_bytes(b"current-final-video")
    project = SimpleNamespace(id=1, final_video_path=str(final_video), scenes=[], script=None)
    final_video.with_suffix(".composition_review.json").write_text(
        json.dumps({
            "status": "needs_review",
            "video_path": str(final_video),
            "video_sha256": _sha256(final_video),
            "human_decision": {"decision": "approved"},
            "final_technical_metrics": {
                "status": "available",
                "temporal_sample_evidence": "sufficient",
            },
        }),
        encoding="utf-8",
    )
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = project

    result = get_generation_review(1, SimpleNamespace(id=2), db)

    assert result["reports"]["final_composition"]["status"] == "stale"


def test_review_api_marks_old_final_composition_stale_without_temporal_evidence(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    project_root = storage_manager.get_project_path(1)
    final_video = project_root / "final.mp4"
    final_video.write_bytes(b"current-final-video")
    project = SimpleNamespace(id=1, final_video_path=str(final_video), scenes=[], script=None)
    final_video.with_suffix(".composition_review.json").write_text(
        json.dumps({
            "status": "passed",
            "video_path": str(final_video),
            "video_signature": _video_version_signature(final_video),
            "video_sha256": _sha256(final_video),
            "composition_input_signature": composition_input_signature(project, []),
            "final_technical_metrics": {
                "status": "available",
                "sampled_frames": 3,
            },
        }),
        encoding="utf-8",
    )
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=1, final_video_path=str(final_video), scenes=[], script=None,
    )

    result = get_generation_review(1, SimpleNamespace(id=2), db)

    assert result["reports"]["final_composition"]["status"] == "stale"


def test_human_review_endpoint_records_decision_for_owned_report(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    root = storage_manager.get_project_path(1) / "reviews"
    write_report(root / "generation.json", {"status": "needs_review", "average": 3.0})
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=1, user_id=2, final_video_path=None, scenes=[], script=None,
    )

    result = record_human_review(
        1,
        SimpleNamespace(report_key="generation", decision="approved", note="人工通过"),
        SimpleNamespace(id=2),
        db,
    )

    assert result["decision"]["decision"] == "approved"
    review = get_generation_review(1, SimpleNamespace(id=2), db)
    assert review["human_decisions"]["generation"]["note"] == "人工通过"


def test_generation_review_summary_honors_current_human_approval():
    summary = _generation_review_summary({
        "production_story": {"status": "passed"},
        "generation": {
            "status": "needs_review",
            "human_decision": {"decision": "approved"},
        },
        "seed_dance_baseline_comparison": {"status": "passed"},
    })

    assert summary["status"] == "ready"
    assert "generation" in summary["human_approved_reports"]


def test_delivery_package_endpoint_exports_approved_project(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    project_root = storage_manager.get_project_path(1)
    final_video = project_root / "final.mp4"
    final_video.write_bytes(b"approved-video")
    (project_root / "reviews").mkdir(parents=True, exist_ok=True)
    (project_root / "reviews" / "production_readiness_latest.json").write_text(json.dumps({
        "kind": "production_readiness_snapshot",
        "project_id": 1,
        "task_record_id": 1,
        "readiness": {
            "status": "ready",
            "video_engine": {"status": "ready_for_production_video_test"},
        },
    }), encoding="utf-8")
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=1, user_id=2, name="Pilot", theme="悬疑", outline="outline", script="{}",
        final_video_path=str(final_video), scenes=[],
    )
    def approved_review(*_args, **_kwargs):
        return {
                "reports": {
                    "production_story": {"status": "passed"},
                    "generation": {"status": "passed"},
                    "seed_dance_baseline_comparison": {"status": "passed"},
                    "final_composition": {
                        "status": "passed",
                        "video_path": str(final_video),
                        "video_sha256": _sha256(final_video),
                        "video_signature": f"{final_video.resolve()}:{final_video.stat().st_size}:{final_video.stat().st_mtime_ns}",
                        "final_technical_metrics": {
                        "status": "available",
                        "temporal_sample_evidence": "sufficient",
                    },
                },
            },
            "summary": {
                "status": "ready",
                "reports": {
                    "production_story": "passed",
                    "generation": "passed",
                    "seed_dance_baseline_comparison": "passed",
                },
            },
        }

    monkeypatch.setattr("src.api.routes.projects._build_generation_review", approved_review)

    result = create_delivery_package(1, SimpleNamespace(id=2), db)

    assert result["status"] == "ready"
    assert (project_root / "delivery" / "delivery_package.zip").is_file()


def test_delivery_package_endpoint_requires_production_readiness_snapshot(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=1, user_id=2, final_video_path=None,
    )

    with pytest.raises(HTTPException) as exc:
        create_delivery_package(1, SimpleNamespace(id=2), db)

    assert exc.value.status_code == 409
    assert "readiness snapshot" in exc.value.detail


def test_production_readiness_exposes_delivery_evidence_status(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    monkeypatch.setattr(
        "src.services.production_readiness.ProductionReadinessService.build_report",
        lambda _self, _project_id, **_kwargs: {"project_id": 1, "status": "ready", "checks": {}},
    )
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(id=1, user_id=2)

    missing = get_production_readiness(
        1, False, None, None, None, None, None, None,
        current_user=SimpleNamespace(id=2), db_session=db,
    )
    assert missing["delivery_evidence"]["status"] == "missing"

    snapshot = storage_manager.get_project_path(1) / "reviews" / "production_readiness_latest.json"
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_text(json.dumps({
        "kind": "production_readiness_snapshot",
        "project_id": 1,
        "task_record_id": 4,
        "readiness": {"status": "ready", "video_engine": {"status": "ready_for_production_video_test"}},
    }), encoding="utf-8")
    ready = get_production_readiness(
        1, False, None, None, None, None, None, None,
        current_user=SimpleNamespace(id=2), db_session=db,
    )
    assert ready["delivery_evidence"]["status"] == "ready"
    assert ready["delivery_evidence"]["task_record_id"] == 4


def test_review_api_marks_old_seedance_baseline_stale_after_candidate_changes(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    project_root = storage_manager.get_project_path(1)
    candidate = project_root / "final.mp4"
    candidate.write_bytes(b"new-candidate")
    write_report(project_root / "reviews" / "seed_dance_baseline_comparison.json", {
        "kind": "seed_dance_baseline_comparison",
        "status": "passed",
        "candidate_video_path": str(candidate),
        "candidate_signature": "old-version",
        "baseline_video_path": str(project_root / "baseline.mp4"),
        "baseline_signature": "old-baseline-version",
    })
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=1, final_video_path=str(candidate), scenes=[], script=None,
    )

    result = get_generation_review(1, SimpleNamespace(id=2), db)

    assert result["reports"]["seed_dance_baseline_comparison"]["status"] == "stale"
    assert any("Seed Dance baseline comparison" in item for item in result["summary"]["action_items"])


def test_review_api_rejects_mismatched_accepted_video_evidence(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    project_root = storage_manager.get_project_path(1)
    write_report(project_root / "reviews" / "quality_scene_1.json", {
        "kind": "video_candidate_selection",
        "status": "passed",
        "video_sha256": "a" * 64,
        "generation_run_evidence": {"accepted_video_sha256": "b" * 64},
    })
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=1, final_video_path=None, scenes=[], script=None,
    )

    result = get_generation_review(1, SimpleNamespace(id=2), db)

    report = result["reports"]["quality_scene_1"]
    assert report["status"] == "needs_review"
    assert "does not match" in report["error"]
    assert _accepted_video_evidence_error(report) == "accepted video evidence does not match the report video hash"


def test_review_api_contains_corrupt_report_as_unavailable(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    project_root = storage_manager.get_project_path(1)
    corrupt = project_root / "reviews" / "generation.json"
    corrupt.parent.mkdir(parents=True, exist_ok=True)
    corrupt.write_text("{not-json", encoding="utf-8")
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=1, final_video_path=None, scenes=[], script=None,
    )

    result = get_generation_review(1, SimpleNamespace(id=2), db)

    report = result["reports"]["generation"]
    assert report["status"] == "review_unavailable"
    assert report["report_path"] == str(corrupt)
    assert result["summary"]["status"] == "blocked"


def test_review_api_marks_baseline_stale_when_project_has_no_current_candidate(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    project_root = storage_manager.get_project_path(1)
    candidate = project_root / "old-final.mp4"
    baseline = project_root / "baseline.mp4"
    candidate.write_bytes(b"old-candidate")
    baseline.write_bytes(b"baseline")
    write_report(project_root / "reviews" / "seed_dance_baseline_comparison.json", {
        "kind": "seed_dance_baseline_comparison",
        "status": "passed",
        "candidate_video_path": str(candidate),
        "baseline_video_path": str(baseline),
        "candidate_signature": "old-version",
        "baseline_signature": "old-baseline",
    })
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=1, final_video_path=None, scenes=[], script=None,
    )

    result = get_generation_review(1, SimpleNamespace(id=2), db)

    assert result["reports"]["seed_dance_baseline_comparison"]["status"] == "stale"


def test_review_api_rejects_incomplete_passed_baseline_evidence(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    project_root = storage_manager.get_project_path(1)
    candidate = project_root / "final.mp4"
    baseline = project_root / "baseline.mp4"
    candidate.write_bytes(b"candidate")
    baseline.write_bytes(b"baseline")
    write_report(project_root / "reviews" / "seed_dance_baseline_comparison.json", {
        "kind": "seed_dance_baseline_comparison",
        "status": "passed",
        "candidate_video_path": str(candidate),
        "baseline_video_path": str(baseline),
        "candidate_signature": _video_version_signature(candidate),
        "baseline_signature": _video_version_signature(baseline),
        "gates": {"duration_close": True},
        "score": 5.0,
        "min_score": 4.0,
    })
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=1, final_video_path=str(candidate), scenes=[], script=None,
    )

    result = get_generation_review(1, SimpleNamespace(id=2), db)

    assert result["reports"]["seed_dance_baseline_comparison"]["status"] == "stale"


def test_review_api_summarizes_repair_queue_from_quality_reports(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    project_root = storage_manager.get_project_path(1)
    quality_path = project_root / "images" / "scene_1.quality.json"
    write_report(quality_path, {
        "kind": "image_candidate_selection",
        "status": "needs_review",
        "repair_queue": [
            {
                "priority": "high",
                "stage": "image",
                "action": "refine_prompt_composition",
                "reason": "bad crop",
                "recommendation": "Tighten composition",
            }
        ],
    })
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(id=1, script=None, scenes=[])

    result = get_generation_review(1, SimpleNamespace(id=2), db)

    assert result["summary"]["repair_queue"]["total"] == 1
    assert result["summary"]["repair_queue"]["actions"] == {"refine_prompt_composition": 1}
    assert result["summary"]["repair_queue"]["items"][0]["source_report"].startswith("quality_images_scene_1")
    plan = result["summary"]["repair_execution_plan"]
    assert plan["manual"][0]["action"] == "refine_prompt_composition"
    assert any("review-images" in command for command in plan["rerun_validation_commands"])
    assert any(str(project_root / "reviews") in command for command in plan["rerun_validation_commands"])
    assert any("Repair queue has 1" in item for item in result["summary"]["action_items"])


def test_generation_review_summary_blocks_complex_shots():
    summary = _generation_review_summary({
        "production_story": {"status": "passed"},
        "generation": {"status": "passed"},
        "shot_complexity": {"status": "needs_split", "summary": {"needs_split": 2, "warn": 1}},
    })

    assert summary["status"] == "blocked"
    assert summary["shot_complexity"]["needs_split"] == 2
    assert any("Split or simplify" in item for item in summary["action_items"])


def test_generation_review_summary_includes_repair_queue():
    summary = _generation_review_summary({
        "production_story": {"status": "passed"},
        "generation": {"status": "passed"},
        "seed_dance_baseline_comparison": {"status": "passed"},
        "shot_complexity": {"status": "passed", "summary": {"needs_split": 0, "warn": 0}},
        "quality_scene_1": {
            "status": "needs_review",
            "repair_queue": [{"priority": "high", "stage": "video", "action": "lower_motion_and_regenerate_video", "execution": "auto"}],
        },
        "quality_scene_2": {
            "status": "needs_review",
            "repair_queue": [{"priority": "high", "stage": "video", "action": "increase_motion_and_regenerate_video", "execution": "auto"}],
        },
        "quality_scene_3": {
            "status": "needs_review",
            "repair_queue": [{"priority": "high", "stage": "workflow", "action": "fix_workflow_profile", "execution": "setup_required"}],
        },
    })

    assert summary["repair_queue"]["total"] == 3
    assert summary["repair_queue"]["actions"]["lower_motion_and_regenerate_video"] == 1
    assert summary["repair_queue"]["actions"]["increase_motion_and_regenerate_video"] == 1
    assert summary["repair_queue"]["execution"]["auto"] == 2
    assert summary["repair_queue"]["execution"]["setup_required"] == 1
    assert {
        item["action"] for item in summary["repair_queue"]["auto_actions"]
    } == {"lower_motion_and_regenerate_video", "increase_motion_and_regenerate_video"}
    assert summary["repair_queue"]["setup_required"][0]["action"] == "fix_workflow_profile"
    assert {
        item["action"] for item in summary["repair_execution_plan"]["auto"]
    } == {"lower_motion_and_regenerate_video", "increase_motion_and_regenerate_video"}
    assert summary["repair_execution_plan"]["setup_required"][0]["action"] == "fix_workflow_profile"
    assert any("compare-baseline" in command for command in summary["repair_execution_plan"]["rerun_validation_commands"])


def test_generation_review_summary_ready_when_reviews_pass():
    summary = _generation_review_summary({
        "production_story": {"status": "passed"},
        "generation": {"status": "passed"},
        "seed_dance_baseline_comparison": {"status": "passed"},
        "shot_complexity": {"status": "passed", "summary": {"needs_split": 0, "warn": 0}},
    })

    assert summary["status"] == "ready"
    assert summary["action_items"] == []


def test_generation_review_summary_blocks_failed_composition():
    summary = _generation_review_summary({
        "production_story": {"status": "passed"},
        "generation": {"status": "passed"},
        "seed_dance_baseline_comparison": {"status": "passed"},
        "final_composition": {"status": "needs_review"},
    })

    assert summary["status"] == "blocked"


def test_human_approval_cannot_override_story_room_failure():
    report = {
        "kind": "story_room_quality",
        "status": "warn",
        "human_decision": {"decision": "approved"},
    }

    assert _effective_review_status(report) == "warn"


def test_human_approval_cannot_override_baseline_failure():
    report = {
        "kind": "seed_dance_baseline_comparison",
        "status": "needs_review",
        "human_decision": {"decision": "approved"},
    }

    assert _effective_review_status(report) == "needs_review"


def test_human_approval_cannot_override_missing_generation_evidence():
    report = {
        "status": "needs_review",
        "evidence": {"passed": False, "invalid": [1]},
        "human_decision": {"decision": "approved"},
    }

    assert _effective_review_status(report) == "needs_review"


def test_generation_review_summary_requires_final_human_approval():
    summary = _generation_review_summary({
        "production_story": {"status": "passed"},
        "generation": {"status": "passed"},
        "seed_dance_baseline_comparison": {"status": "passed"},
        "final_composition": {"status": "passed"},
    })

    assert summary["status"] == "blocked"
    assert summary["human_final_review_required"] is True
    assert summary["human_final_review_status"] is None
    assert any("final episode human review" in item for item in summary["action_items"])


def test_generation_review_summary_accepts_approved_final_human_review():
    summary = _generation_review_summary({
        "production_story": {"status": "passed"},
        "generation": {"status": "passed"},
        "seed_dance_baseline_comparison": {"status": "passed"},
        "final_composition": {
            "status": "passed",
            "human_decision": {"decision": "approved", "note": "人工通过"},
        },
    })

    assert summary["status"] == "ready"
    assert summary["human_final_review_status"] == "approved"
    assert "final_composition" in summary["human_approved_reports"]


def test_generation_review_summary_requires_seed_dance_baseline():
    summary = _generation_review_summary({
        "production_story": {"status": "passed"},
        "generation": {"status": "passed"},
        "shot_complexity": {"status": "passed", "summary": {"needs_split": 0, "warn": 0}},
    })

    assert summary["status"] == "blocked"
    assert any("Seed Dance baseline" in item for item in summary["action_items"])


def test_generation_review_summary_blocks_baseline_regression_beyond_tolerance():
    summary = _generation_review_summary({
        "production_story": {"status": "passed"},
        "generation": {"status": "passed"},
        "seed_dance_baseline_comparison": {
            "status": "passed",
            "history_summary": {"regression": True, "score_delta": -0.12},
        },
    })

    assert summary["status"] == "blocked"
    assert summary["baseline_regression"] is True
    assert any("regressed beyond tolerance" in item for item in summary["action_items"])
    assert any(
        item["source_report"] == "seed_dance_baseline_comparison"
        for item in summary["repair_queue"]["manual_actions"]
    )


def test_generation_review_summary_blocks_failed_sequence_boundary_evidence():
    summary = _generation_review_summary({
        "production_story": {"status": "passed"},
        "generation": {"status": "passed"},
        "seed_dance_baseline_comparison": {"status": "passed"},
        "final_composition": {"status": "passed"},
        "sequence_boundary_42": {
            "kind": "sequence_boundary_continuity",
            "status": "available",
            "severe_transition_count": 1,
            "geometry_mismatch_count": 0,
        },
    })

    assert summary["status"] == "blocked"
    assert summary["sequence_boundary"] == {"status": "blocked", "reports": 1}
    assert any("sequence boundary" in item for item in summary["action_items"])


def test_generation_review_summary_blocks_severe_style_boundary_evidence():
    summary = _generation_review_summary({
        "production_story": {"status": "passed"},
        "generation": {"status": "passed"},
        "seed_dance_baseline_comparison": {"status": "passed"},
        "final_composition": {"status": "passed"},
        "sequence_boundary_42": {
            "kind": "sequence_boundary_continuity",
            "status": "available",
            "severe_transition_count": 0,
            "severe_style_transition_count": 1,
            "geometry_mismatch_count": 0,
        },
    })

    assert summary["status"] == "blocked"
    assert summary["sequence_boundary"] == {"status": "blocked", "reports": 1}
    assert any("sequence boundary" in item for item in summary["action_items"])


def test_generation_review_summary_blocks_audio_format_boundary_evidence():
    summary = _generation_review_summary({
        "production_story": {"status": "passed"},
        "generation": {"status": "passed"},
        "seed_dance_baseline_comparison": {"status": "passed"},
        "final_composition": {"status": "passed"},
        "sequence_boundary_42": {
            "kind": "sequence_boundary_continuity",
            "status": "available",
            "severe_transition_count": 0,
            "severe_style_transition_count": 0,
            "geometry_mismatch_count": 0,
            "fps_mismatch_count": 0,
            "pixel_format_mismatch_count": 0,
            "audio_format_mismatch_count": 1,
        },
    })

    assert summary["status"] == "blocked"
    assert summary["sequence_boundary"] == {"status": "blocked", "reports": 1}
    assert any("sequence boundary" in item for item in summary["action_items"])


def test_generation_review_summary_blocks_incomplete_sequence_manifest():
    summary = _generation_review_summary({
        "production_story": {"status": "passed"},
        "generation": {"status": "passed"},
        "seed_dance_baseline_comparison": {"status": "passed"},
        "final_composition": {"status": "passed"},
        "sequence_source_videos_sequence_42": {
            "kind": "sequence_source_manifest",
            "status": "failed",
        },
    })

    assert summary["status"] == "blocked"
    assert summary["sequence_source"] == {"status": "blocked", "reports": 1}
    assert any("incomplete multi-shot sequence" in item for item in summary["action_items"])


def test_generation_review_api_loads_sequence_manifest(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager

    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    manifest = storage_manager.get_project_path(1) / "videos" / "sequence_42.sequence.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({
        "kind": "sequence_source_manifest",
        "status": "completed",
        "sequence_output_path": str(manifest.with_suffix(".mp4")),
    }), encoding="utf-8")
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=1, scenes=[], final_video_path=None, script=None,
    )

    result = get_generation_review(1, SimpleNamespace(id=2), db)

    assert result["reports"]["sequence_source_videos_sequence_42"]["status"] == "completed"
    assert result["summary"]["sequence_source"] == {"status": "passed", "reports": 1}


def test_seed_dance_baseline_endpoint_writes_project_review(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    from scripts import compare_video_baseline

    monkeypatch.setattr(storage_manager, "base_path", tmp_path / "storage")
    candidate = storage_manager.get_project_path(1) / "candidate.mp4"
    baseline = storage_manager.get_project_path(1) / "baseline.mp4"
    candidate.write_bytes(b"candidate")
    baseline.write_bytes(b"baseline")
    monkeypatch.setattr(compare_video_baseline, "compare", lambda *_args, **_kwargs: {
        "kind": "seed_dance_baseline_comparison",
        "status": "passed",
        "contact_sheet_path": str(storage_manager.get_project_path(1) / "reviews" / "seed_dance_contact_sheet.png"),
        "gates": {"duration_close": True},
    })
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=1,
        user_id=2,
        final_video_path=str(candidate),
    )

    result = compare_seed_dance_baseline(
        1,
        SeedDanceBaselineRequest(baseline_path=str(baseline)),
        SimpleNamespace(id=2),
        db,
    )

    assert result["status"] == "passed"
    assert result["candidate_video_path"] == str(candidate)
    assert result["baseline_video_path"] == str(baseline)
    assert result["candidate_signature"]
    assert result["baseline_signature"]
    assert result["candidate_sha256"] == file_hash(candidate)
    assert result["baseline_sha256"] == file_hash(baseline)
    assert result["contact_sheet_path"].endswith("seed_dance_contact_sheet.png")
    report = storage_manager.get_project_path(1) / "reviews" / "seed_dance_baseline_comparison.json"
    assert json.loads(report.read_text(encoding="utf-8"))["kind"] == "seed_dance_baseline_comparison"


def test_seed_dance_baseline_upload_writes_project_review(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    from scripts import compare_video_baseline

    monkeypatch.setattr(storage_manager, "base_path", tmp_path / "storage")
    candidate = storage_manager.get_project_path(1) / "candidate.mp4"
    candidate.write_bytes(b"candidate")
    monkeypatch.setattr(compare_video_baseline, "compare", lambda candidate_path, baseline_path, **_kwargs: {
        "kind": "seed_dance_baseline_comparison",
        "status": "passed",
        "candidate_seen": str(candidate_path),
        "baseline_seen": str(baseline_path),
        "contact_sheet_path": str(storage_manager.get_project_path(1) / "reviews" / "seed_dance_contact_sheet.png"),
        "gates": {"duration_close": True},
    })
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=1,
        user_id=2,
        final_video_path=str(candidate),
    )
    upload = UploadFile(filename="baseline.mp4", file=BytesIO(b"baseline-video"))

    result = upload_seed_dance_baseline(1, upload, SimpleNamespace(id=2), db)

    assert result["status"] == "passed"
    saved_baseline = storage_manager.get_project_path(1) / "reviews" / "baselines" / "seed_dance_baseline.mp4"
    assert saved_baseline.read_bytes() == b"baseline-video"
    assert result["candidate_video_path"] == str(candidate)
    assert result["baseline_video_path"] == str(saved_baseline)
    assert result["candidate_signature"]
    assert result["baseline_signature"]
    assert result["candidate_sha256"] == file_hash(candidate)
    assert result["baseline_sha256"] == file_hash(saved_baseline)
    assert result["contact_sheet_path"].endswith("seed_dance_contact_sheet.png")
    report = storage_manager.get_project_path(1) / "reviews" / "seed_dance_baseline_comparison.json"
    assert json.loads(report.read_text(encoding="utf-8"))["uploaded_baseline_path"] == str(saved_baseline)


def test_seed_dance_baseline_upload_rejects_non_video(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager

    monkeypatch.setattr(storage_manager, "base_path", tmp_path / "storage")
    candidate = storage_manager.get_project_path(1) / "candidate.mp4"
    candidate.write_bytes(b"candidate")
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=1,
        user_id=2,
        final_video_path=str(candidate),
    )
    upload = UploadFile(filename="baseline.txt", file=BytesIO(b"not-video"))

    with pytest.raises(HTTPException) as exc:
        upload_seed_dance_baseline(1, upload, SimpleNamespace(id=2), db)

    assert exc.value.status_code == 400


def test_review_reuses_audits_while_inputs_are_unchanged(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager

    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    project = SimpleNamespace(id=1, final_video_path=None, scenes=[], script=None)
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = project

    calls = []
    written = []
    from pathlib import Path
    from src.services.generation_review import write_report as real_write_report

    def recording_write(path, payload, *args, **kwargs):
        written.append(Path(path).name)
        return real_write_report(path, payload, *args, **kwargs)

    monkeypatch.setattr(
        "src.services.generation_review.write_report", recording_write
    )

    class FakeStyleService:
        def audit(self, _project, _scenes):
            calls.append(1)
            return SimpleNamespace(
                to_dict=lambda: {"status": "passed", "score": 4.0}
            )

    continuity_calls = []

    class FakeContinuityService:
        def audit(self, _project, _scenes):
            continuity_calls.append(1)
            return SimpleNamespace(
                to_dict=lambda: {"status": "passed", "score": 3.0}
            )

    monkeypatch.setattr(
        "src.api.routes.projects.EpisodeStyleConsistencyService",
        FakeStyleService,
    )
    monkeypatch.setattr(
        "src.api.routes.projects.ContinuityAuditService",
        FakeContinuityService,
    )

    first = get_generation_review(1, SimpleNamespace(id=2), db)
    second = get_generation_review(1, SimpleNamespace(id=2), db)

    assert len(calls) == 1
    assert len(continuity_calls) == 1
    assert first["reports"]["episode_style_consistency"]["score"] == 4.0
    assert second["reports"]["episode_style_consistency"]["score"] == 4.0
    assert written.count("episode_style_consistency.json") == 1
    assert written.count("continuity_audit.json") == 1
    assert written.count("story_room_quality.json") == 1


def test_seed_dance_baseline_upload_failure_leaves_no_partial_file(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager

    monkeypatch.setattr(storage_manager, "base_path", tmp_path / "storage")
    candidate = storage_manager.get_project_path(1) / "candidate.mp4"
    candidate.write_bytes(b"candidate")
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=1,
        user_id=2,
        final_video_path=str(candidate),
    )
    upload = UploadFile(filename="baseline.mp4", file=BytesIO(b"baseline-video"))

    def fail_copy(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("src.api.routes.projects.shutil.copyfileobj", fail_copy)
    with pytest.raises(OSError):
        upload_seed_dance_baseline(1, upload, SimpleNamespace(id=2), db)

    assert not (storage_manager.get_project_path(1) / "reviews" / "baselines" / "seed_dance_baseline.mp4").exists()

@pytest.mark.parametrize("role", ["baseline", "candidate", "linked", "final", "private"])
def test_comparison_never_reads_outside_project(tmp_path, monkeypatch, role):
    from src.utils.storage import storage_manager
    from scripts import compare_video_baseline

    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    own = storage_manager.get_project_path(1) / "clip.mp4"
    foreign = storage_manager.get_project_path(2) / "clip.mp4"
    if role == "private":
        foreign = tmp_path / "ltx-previews" / "private.mp4"
        foreign.parent.mkdir()
    own.write_bytes(b"own")
    foreign.write_bytes(b"other")
    if role == "linked":
        link = own.with_name("link.mp4")
        try:
            link.symlink_to(foreign)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows symlink privilege is unavailable")
            raise
        foreign = link
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        final_video_path=str(foreign if role == "final" else own)
    )
    compare = Mock()
    monkeypatch.setattr(compare_video_baseline, "compare", compare)
    with pytest.raises(HTTPException) as exc:
        if role == "final":
            upload_seed_dance_baseline(
                1, UploadFile(filename="baseline.mp4", file=BytesIO(b"clip")), SimpleNamespace(id=3), db
            )
        else:
            request = SeedDanceBaselineRequest(
                baseline_path=str(own if role == "candidate" else foreign),
                candidate_path=str(foreign) if role == "candidate" else None,
            )
            compare_seed_dance_baseline(1, request, SimpleNamespace(id=3), db)
    assert exc.value.status_code == 400
    compare.assert_not_called()


@pytest.mark.parametrize("invalid", ["outer", "inner", "missing", "score", "malformed", "non_hex"])
def test_nested_video_evidence_must_agree_at_every_level(tmp_path, invalid):
    path = tmp_path / "scene.mp4"
    path.write_bytes(b"current media")
    digest = file_hash(path)
    final = {"video_sha256": digest, "status": "passed", "average": 5, "path": str(path),
             **{key: {"status": "passed"} for key in (
                 "video_aesthetic_gate", "platform_reference_gate", "video_performance_gate")}}
    report = {"status": "passed", "video_sha256": digest, "final_video_review": final,
              "generation_run_evidence": {"accepted_video_sha256": digest}}
    assert _accepted_video_evidence_error(report) is None
    if invalid == "outer":
        report["video_sha256"] = "f" * 64
    elif invalid == "inner":
        final["video_sha256"] = "f" * 64
    elif invalid == "missing":
        path.unlink()
    elif invalid == "score":
        final["average"] = float("nan")
    elif invalid == "malformed":
        report["final_video_review"] = None
    else:
        report["generation_run_evidence"]["accepted_video_sha256"] = "z" * 64
    assert _accepted_video_evidence_error(report)


def test_nested_sidecars_are_checked_and_staging_is_excluded(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    root = storage_manager.get_project_path(1) / "videos"
    root.mkdir(parents=True, exist_ok=True)
    report = {"kind": "video_candidate_selection", "status": "passed", "video_sha256": "a" * 64,
              "generation_run_evidence": {"accepted_video_sha256": "b" * 64}}
    write_report(root / "shot.quality.json", report)
    write_report(root / ".temporary.take.quality.json", report)
    (root / "broken.quality.json").write_text("{")
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
        id=1, final_video_path=None, scenes=[], script=None,
    )
    result = get_generation_review(1, SimpleNamespace(id=2), db)
    reviewed = result["reports"]["quality_videos_shot.quality"]
    assert reviewed["status"] == "needs_review" and "does not match" in reviewed["error"]
    assert result["reports"]["quality_videos_broken.quality"]["status"] == "review_unavailable"
    assert not any("temporary" in name for name in result["reports"])
    reviewed["human_decision"] = {"decision": "approved"}
    assert _effective_review_status(reviewed) == "needs_review"
    ready = {key: {"status": "passed"} for key in ("production_story", "generation", "seed_dance_baseline_comparison")}
    assert _generation_review_summary(ready)["status"] == "ready"
    assert _generation_review_summary({**ready, "quality_shot": reviewed})["status"] == "blocked"
