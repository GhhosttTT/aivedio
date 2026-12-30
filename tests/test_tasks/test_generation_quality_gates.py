from src.services.generation_quality_policy import QualityBudget
from src.tasks.image_tasks import _image_local_repair_plan
from src.tasks.video_tasks import (
    _bind_local_engine_conditioning, _keyframe_reference_metrics,
    _resolve_shot_motion_reference, _uses_configured_video_provider, _driving_motion_gate_passes,
)
from tests.turnaround_fixture import reviewed_views
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.database.models import Base, Character, Project, Scene, Task, TaskStatus, User
from src.config import settings
from src.services.generation_review import PLATFORM_REFERENCE_FEATURES, VIDEO_AESTHETIC_FEATURES, VIDEO_PERFORMANCE_FEATURES, file_hash, fingerprint, write_report, ReviewError
from src.services.generation_provider import GenerationProviderName, GenerationResult
from src.services.shot_prompt_service import ShotPromptService
from src.tasks.image_tasks import _append_terms, _apply_image_repair_action, _character_sheet_generation_contract, _complexity_report, _composition_constraint, _feedback_repair_directive, _generate_quality_candidates, _get_reference_image, _project_complexity_report, _quality_parameters, _repair_action_from_reports, _repair_parameter_profile, _review_feedback, _spatial_image_directive, _turnaround_view_for_scene, _visible_character_payload, _visual_character, _visual_characters, _prepare_prompt
from src.tasks.review_tasks import current_story, generation_signature, require_generation_review, require_story_review
from src.services.video_director_service import VideoShotPlan, get_video_director_service
from src.tasks.video_tasks import _ComfyVideoGenerator, _apply_audio_quality_contract, _apply_video_output_contract_repair, _apply_video_repair_action, _apply_video_repair_prompt, _aspect_ratio_for_size, _build_video_generator, _configured_reference_limit, _continuity_metadata_path, _derive_sequence_segment_provider_metadata, _draft_fallback_allowed, _final_video_acceptance_error, _generate_quality_video_candidates, _multimodal_references_for_scene, _multimodal_references_for_sequence, _native_audio_enabled, _normalization_duration_for_provider, _preserve_generated_audio, _promote_sequence_sidecar, _publish_sequence_artifacts_atomically, _provider_metadata_path, _provider_task_state_is_ambiguous, _read_scene_continuity_reference, _review_final_video_after_postprocess, _scene_review_payload, _select_best_video_candidate, _sequence_segment_quality_report, _video_gate_evidence_complete, _video_gate_passes, _video_performance_gate_passes, _video_repair_action_from_candidates, _write_provider_metadata, _write_scene_continuity_metadata


def test_local_video_registry_counts_as_configured_workflow(monkeypatch):
    monkeypatch.setattr("src.tasks.video_tasks.settings.COMFYUI_VIDEO_WORKFLOW_PATH", "")
    monkeypatch.setattr(
        "src.tasks.video_tasks.settings.COMFYUI_VIDEO_ENGINE_REGISTRY_PATH",
        "configs/local_video_engine_registry.json",
    )

    assert _uses_configured_video_provider("local_comfyui") is True


def test_image_local_repair_plan_uses_review_evidence_and_preserves_stage_scope():
    candidate = {
        "request": {"seed": 99},
        "review": {
            "issues": [
                {"severity": "minor", "reason": "left hand has fused fingers around the prop"},
            ],
            "platform_aesthetic_scores": {
                "skin_texture": {"score": 4, "evidence": "slightly waxy facial skin"},
                "phone_readability": {"score": 5, "evidence": "clear"},
            },
        },
    }

    plan = _image_local_repair_plan(candidate)

    assert [stage["name"] for stage in plan] == ["face_eye_detail", "hand_prop_detail"]
    assert plan[0]["target"] == "face, eyes"
    assert plan[0]["denoise"] < plan[1]["denoise"]
    assert plan[0]["seed"] == 1800
    assert plan[1]["seed"] == 3002


def test_image_local_repair_plan_does_not_modify_clean_candidate():
    candidate = {
        "review": {
            "issues": [],
            "platform_aesthetic_scores": {
                "skin_texture": {"score": 5, "evidence": "natural skin"},
                "phone_readability": {"score": 5, "evidence": "clear face"},
            },
        },
    }

    assert _image_local_repair_plan(candidate) == []


def test_image_repair_plan_routes_continuity_errors_to_semantic_editor():
    candidate = {
        "request": {"seed": 101},
        "review": {
            "issues": [
                {"reason": "identity drift: actor looks like a different person"},
                {"reason": "wardrobe changed from the approved red coat"},
                {"reason": "random text and watermark in the background"},
            ],
        },
    }

    plan = _image_local_repair_plan(candidate)

    assert [stage["engine_task"] for stage in plan[:3]] == [
        "identity_edit", "wardrobe_edit", "text_cleanup",
    ]
    assert all(stage["denoise"] == 1.0 for stage in plan[:3])
    assert plan[-1]["engine_task"] == "local_repair"



def test_middle_keyframe_reference_floor_blocks_performance_drift(monkeypatch):
    monkeypatch.setattr(
        "src.tasks.video_tasks.settings.GENERATION_VIDEO_KEYFRAME_REFERENCE_MIN_SCORE",
        2.5,
    )

    error = _final_video_acceptance_error(
        {
            "status": "passed",
            "average": 4.8,
            "technical_metrics": {
                "keyframe_references": [{
                    "status": "available",
                    "frame_index": 48,
                    "role": "performance_peak",
                    "score": 1.7,
                }],
            },
        },
        True,
        True,
        True,
        True,
        True,
        4.8,
        4.8,
    )

    assert error is not None
    assert "middle-keyframe reference score" in error


def test_keyframe_reference_metrics_preserve_timestamp_after_fps_conversion(monkeypatch):
    calls = []

    def fake_metrics(video_path, reference_path, frame_index):
        calls.append((video_path, reference_path, frame_index))
        return {"status": "available", "score": 4.5}

    monkeypatch.setattr("src.tasks.video_tasks.video_frame_reference_metrics", fake_metrics)

    result = _keyframe_reference_metrics(
        "normalized.mp4",
        [{
            "locator": "middle.png",
            "frame_index": 24,
            "keyframe_role": "performance_peak",
            "strength": 0.85,
        }],
        source_fps=12,
        target_fps=24,
    )

    assert calls == [("normalized.mp4", "middle.png", 48)]
    assert result == [{
        "status": "available",
        "score": 4.5,
        "source_frame_index": 24,
        "frame_index": 48,
        "role": "performance_peak",
        "strength": 0.85,
    }]


def test_avatar_route_requires_audio_conditioning():
    plan = Mock(performance_reference_audio="", motion_reference_video="")
    route = {
        "model_profile": "hunyuanvideo_avatar",
        "requested_capabilities": ["identity_reference", "performance_control"],
    }

    with pytest.raises(ValueError, match="requires generated dialogue audio"):
        _bind_local_engine_conditioning(
            {"images": ["shot.png"], "videos": [], "audios": []}, plan, route,
        )


def test_avatar_route_accepts_generated_dialogue_audio(tmp_path):
    audio = tmp_path / "dialogue.wav"
    audio.write_bytes(b"audio")
    plan = Mock(performance_reference_audio="", motion_reference_video="")
    route = {
        "model_profile": "hunyuanvideo_avatar",
        "requested_capabilities": ["identity_reference", "performance_control"],
    }

    result = _bind_local_engine_conditioning(
        {"images": ["shot.png"], "videos": [], "audios": [str(audio)]}, plan, route,
    )

    assert result["audios"] == [str(audio)]


def test_wan_animate_does_not_treat_previous_shot_as_driving_video():
    plan = Mock(performance_reference_audio="", motion_reference_video="")
    route = {
        "model_profile": "wan_2_2_animate",
        "requested_capabilities": ["identity_reference", "motion_control"],
    }

    with pytest.raises(ValueError, match="previous shot cannot be used"):
        _bind_local_engine_conditioning(
            {"images": ["shot.png"], "videos": ["previous.mp4"], "audios": []}, plan, route,
        )


def test_wan_animate_performance_control_also_requires_driving_video():
    plan = Mock(performance_reference_audio="", motion_reference_video="")
    route = {
        "model_profile": "wan_2_2_animate",
        "requested_capabilities": ["identity_reference", "performance_control"],
    }

    with pytest.raises(ValueError, match="previous shot cannot be used"):
        _bind_local_engine_conditioning(
            {"images": ["shot.png"], "videos": ["previous.mp4"], "audios": []}, plan, route,
        )


def test_wan_animate_binds_explicit_motion_reference(tmp_path):
    previous = tmp_path / "previous.mp4"
    driving = tmp_path / "driving.mp4"
    previous.write_bytes(b"previous")
    driving.write_bytes(b"driving")
    plan = Mock(performance_reference_audio="", motion_reference_video=str(driving))
    route = {
        "model_profile": "wan_2_2_animate",
        "requested_capabilities": ["identity_reference", "motion_control"],
    }

    result = _bind_local_engine_conditioning(
        {"images": ["shot.png"], "videos": [str(previous)], "audios": []}, plan, route,
    )

    assert result["videos"] == [str(driving)]


def test_action_shot_resolves_approved_motion_library_asset(tmp_path):
    driving = tmp_path / "turn.mp4"
    driving.write_bytes(b"approved-turn")
    manifest = tmp_path / "motion-library.json"
    manifest.write_text(json.dumps({"assets": [{
        "id": "turn-medium",
        "path": "turn.mp4",
        "tags": ["turn around", "转身"],
        "shot_roles": ["action"],
        "action_intensities": ["medium"],
        "min_characters": 1,
        "max_characters": 1,
    }]}), encoding="utf-8")
    plan = VideoShotPlan(
        shot_role="action",
        action_intensity="medium",
        target_duration_seconds=3.0,
        fps=24,
        num_frames=72,
        motion_bucket_id=100,
        noise_aug_strength=0.01,
        director_prompt="The heroine will turn around and face the door",
        end_frame_prompt="heroine faces the door",
        negative_prompt="identity drift",
        notes=[],
        visible_character_count=1,
        required_engine_capabilities=["identity_reference", "motion_control"],
        shot_spec={"character_states": [{"character_name": "heroine", "action": "转身"}]},
    )

    resolved = _resolve_shot_motion_reference(plan, str(manifest))

    assert resolved.motion_reference_video == str(driving.resolve())
    assert resolved.motion_reference_source["asset_id"] == "turn-medium"
    assert resolved.motion_reference_source["matched_tags"] == ["turn around", "转身"]
    assert resolved.as_dict()["motion_reference_source"]["sha256"]


def test_explicit_motion_reference_wins_over_automatic_library(tmp_path):
    explicit = tmp_path / "explicit.mp4"
    explicit.write_bytes(b"explicit")
    plan = VideoShotPlan(
        shot_role="action",
        action_intensity="medium",
        target_duration_seconds=3.0,
        fps=24,
        num_frames=72,
        motion_bucket_id=100,
        noise_aug_strength=0.01,
        director_prompt="turn around",
        end_frame_prompt="turned",
        negative_prompt="identity drift",
        notes=[],
        motion_reference_video=str(explicit),
        required_engine_capabilities=["motion_control"],
    )

    resolved = _resolve_shot_motion_reference(plan, str(tmp_path / "missing-library.json"))

    assert resolved is plan
    assert resolved.motion_reference_video == str(explicit)


def test_driven_model_candidate_requires_motion_adherence_score(monkeypatch):
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_DRIVING_MOTION_MIN_SCORE", 2.8)
    candidate = {
        "provider_metadata": {"request_contract": {"local_engine_route": {
            "model_profile": "wan_2_2_animate",
            "requested_capabilities": ["identity_reference", "motion_control"],
        }}},
        "technical_metrics": {"driving_motion_reference": {
            "status": "available", "score": 3.5,
        }},
    }

    assert _driving_motion_gate_passes(candidate) is True
    candidate["technical_metrics"]["driving_motion_reference"]["score"] = 2.0
    assert _driving_motion_gate_passes(candidate) is False
    candidate["technical_metrics"]["driving_motion_reference"] = {"status": "unavailable", "score": None}
    assert _driving_motion_gate_passes(candidate) is False


def test_driven_model_candidate_rejects_opposite_motion_direction(monkeypatch):
    monkeypatch.setattr(
        "src.tasks.video_tasks.settings.GENERATION_VIDEO_DRIVING_MOTION_MIN_DIRECTION_SIMILARITY",
        0.15,
    )
    candidate = {
        "provider_metadata": {"request_contract": {"local_engine_route": {
            "model_profile": "wan_2_2_animate",
            "requested_capabilities": ["identity_reference", "motion_control"],
        }}},
        "technical_metrics": {"driving_motion_reference": {
            "status": "available",
            "score": 4.2,
            "spatial_evidence_status": "available",
            "direction_similarity": -0.8,
        }},
    }

    assert _driving_motion_gate_passes(candidate) is False


def test_video_director_high_action_uses_two_temporal_performance_anchors(project_data, monkeypatch):
    _, project, scene, _, _ = project_data
    scene.dialogue = ""
    scene.visual_description = "Alice runs across the room and fights the attacker"
    monkeypatch.setattr("src.services.video_director_service.settings.GENERATION_VIDEO_TARGET_SECONDS", 4.0)
    monkeypatch.setattr("src.services.video_director_service.settings.GENERATION_VIDEO_MAX_MID_KEYFRAMES", 2)
    monkeypatch.setattr("src.services.video_director_service.settings.GENERATION_VIDEO_MID_KEYFRAME_MIN_SECONDS", 3.0)

    plan = get_video_director_service().plan_scene(scene, project.id, [])

    assert plan.action_intensity == "high"
    assert [item["role"] for item in plan.temporal_keyframes] == [
        "action_commitment",
        "action_peak",
    ]
    assert [item["position"] for item in plan.temporal_keyframes] == [0.32, 0.68]
    assert "weight shift" in plan.temporal_keyframes[0]["prompt"]
    assert "readable consequence" in plan.temporal_keyframes[1]["prompt"]


def test_video_director_simple_shot_keeps_one_configured_temporal_anchor(project_data, monkeypatch):
    _, project, scene, _, _ = project_data
    scene.dialogue = ""
    scene.visual_description = "The empty room remains quiet"
    monkeypatch.setattr("src.services.video_director_service.settings.GENERATION_VIDEO_TARGET_SECONDS", 3.2)
    monkeypatch.setattr("src.services.video_director_service.settings.GENERATION_VIDEO_MID_KEYFRAME_POSITION", 0.55)
    monkeypatch.setattr("src.services.video_director_service.settings.GENERATION_VIDEO_MAX_MID_KEYFRAMES", 2)

    plan = get_video_director_service().plan_scene(scene, project.id, [])

    assert len(plan.temporal_keyframes) == 1
    assert plan.temporal_keyframes[0]["position"] == 0.55
    assert plan.temporal_keyframes[0]["role"] == "performance_peak"


def test_mid_frame_generation_uses_unique_anchor_prompt_path_and_seed(project_data, tmp_path, monkeypatch):
    from src.tasks import video_tasks as module

    _, project, scene, _, _ = project_data
    plan = get_video_director_service().plan_scene(scene, project.id, [])
    captured = []

    monkeypatch.setattr(
        module,
        "_scene_mid_frame_path",
        lambda _project_id, _scene_id, index, role: str(tmp_path / f"{index}_{role}.png"),
    )

    def fake_generate(_provider, request, payload, _reference):
        captured.append((request, payload))
        return request.output_path, {"status": "passed"}

    monkeypatch.setattr("src.tasks.image_tasks._generate_quality_candidates", fake_generate)
    first = {"position": 0.32, "role": "action_commitment", "strength": 0.82, "prompt": "first beat"}
    second = {"position": 0.68, "role": "action_peak", "strength": 0.88, "prompt": "second beat"}

    first_path = module._generate_mid_frame(
        scene,
        project.id,
        plan,
        provider=object(),
        anchor=first,
        anchor_index=1,
        reference_image="opening.png",
    )
    second_path = module._generate_mid_frame(
        scene,
        project.id,
        plan,
        provider=object(),
        anchor=second,
        anchor_index=2,
        reference_image=first_path,
    )

    assert first_path != second_path
    assert [item[0].prompt for item in captured] == ["first beat", "second beat"]
    assert [item[0].reference_image for item in captured] == ["opening.png", first_path]
    assert captured[0][0].seed != captured[1][0].seed
    assert [item[1]["temporal_keyframe"]["role"] for item in captured] == [
        "action_commitment",
        "action_peak",
    ]


def test_end_frame_can_continue_from_last_temporal_anchor(project_data, tmp_path, monkeypatch):
    from src.tasks import video_tasks as module

    _, project, scene, _, _ = project_data
    plan = get_video_director_service().plan_scene(scene, project.id, [])
    captured = []
    monkeypatch.setattr(module, "_scene_end_frame_path", lambda *_args: str(tmp_path / "end.png"))

    def fake_generate(_provider, request, payload, reference):
        captured.append((request, payload, reference))
        return request.output_path, {"status": "passed"}

    monkeypatch.setattr("src.tasks.image_tasks._generate_quality_candidates", fake_generate)

    output = module._generate_end_frame(
        scene,
        project.id,
        plan,
        provider=object(),
        reference_image="last_anchor.png",
    )

    assert output.endswith("end.png")
    assert captured[0][0].reference_image == "last_anchor.png"
    assert captured[0][2] == "last_anchor.png"


def test_opening_state_reaches_compiler_and_spec_changes_invalidate_cache(project_data):
    db, project, scene, _, _ = project_data
    spec = {
        "emotion": "afraid", "continuity_constraints": ["knife in right hand"],
        "character_states": [{"character_name": "Alice", "start_state": "wet coat",
                              "end_state": "beside the door"}],
    }
    data = {"scenes": [{"scene_number": scene.scene_number, "characters": ["Alice"], "shot_spec": spec}]}
    project.script = json.dumps(data)
    db.commit()
    llm = Mock()
    llm.generate.return_value = json.dumps({
        "subject": "the character", "action": "holding a knife in the right hand",
        "setting": "office doorway", "framing": "medium shot", "lighting": "window light",
        "style": "cinematic", "needs_split": False, "reason": "",
    })
    compiler = ShotPromptService(llm)
    first, _ = _prepare_prompt(scene, project.id, scene.visual_description, db, compiler)
    prompt = llm.generate.call_args.kwargs["prompt"]
    assert "wet coat" in prompt
    assert "knife in right hand" in prompt
    assert "beside the door" not in prompt
    original_story = current_story(project, [scene])
    second, _ = _prepare_prompt(scene, project.id, scene.visual_description, db, compiler)
    assert first.source_hash == second.source_hash
    assert llm.generate.call_count == 1
    spec["character_states"][0]["end_state"] = "near the window"
    project.script = json.dumps(data)
    db.commit()
    third, _ = _prepare_prompt(scene, project.id, scene.visual_description, db, compiler)
    assert third.source_hash != first.source_hash
    assert current_story(project, [scene]) != original_story
    assert llm.generate.call_count == 2


def test_video_duplicate_candidate_is_skipped_and_replenished(project_data, tmp_path, monkeypatch):
    db, project, scene, _, _ = project_data
    scene.image_path = str(tmp_path / "source.png")
    Path(scene.image_path).write_bytes(b"image")
    db.commit()

    class FakeSVD:
        def __init__(self):
            self.requests = []

        def generate_video(self, **kwargs):
            self.requests.append(kwargs)
            Path(kwargs["output_path"]).write_bytes(f"video-{len(self.requests)}".encode())
            return kwargs["output_path"]

    class FakeReviewService:
        calls = 0

        def review_video(self, _video, _payload, _report_path, _reference=None):
            type(self).calls += 1
            return {
                "status": "passed",
                "average": 4.7,
                "batches": [{"review": {
                    "facial_identity": {"score": 5, "evidence": "identity matches reference"},
                    "identity_consistency": {"score": 5, "evidence": "identity remains stable"},
                    "temporal_consistency": {"score": 5, "evidence": "motion remains stable"},
                    "video_aesthetic_scores": passed_video_aesthetic_scores(),
                    "platform_reference_scores": passed_platform_reference_scores(),
                    "video_performance_scores": passed_video_performance_scores(),
                }}],
            }

    metrics_calls = 0

    def metrics(path):
        nonlocal metrics_calls
        metrics_calls += 1
        hashes = ["0000000000000000", "0f0f0f0f0f0f0f0f", "ffffffffffffffff"]
        if metrics_calls >= 3:
            hashes = ["aaaaaaaaaaaaaaaa", "5555555555555555", "3333333333333333"]
        return {
            "status": "available",
            "path": str(path),
            "technical_score": 4.5,
            "motion_energy": 8.0,
            "duration_seconds": 3.6,
            "perceptual_fingerprint": {"frame_hashes": hashes},
        }

    fake_svd = FakeSVD()
    monkeypatch.setattr("src.tasks.video_tasks.GenerationReviewService", FakeReviewService)
    monkeypatch.setattr("src.tasks.video_tasks.video_quality_budget", lambda *_args: QualityBudget(2, 0, 4, "hongguo_reference"))
    monkeypatch.setattr("src.tasks.video_tasks.video_candidate_metrics", metrics)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_DEDUP_ENABLED", True)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MAX_ATTEMPT_MULTIPLIER", 2.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)

    _, report = _generate_quality_video_candidates(
        fake_svd, scene, project.id, str(tmp_path / "scene.mp4"), db,
        num_frames=29, fps=8, motion_bucket_id=118, noise_aug_strength=0.018,
    )

    assert len(fake_svd.requests) == 3
    assert FakeReviewService.calls == 2
    assert report["quality_budget"]["generation_attempts"] == 3
    assert report["quality_budget"]["duplicate_candidates"] == 1
    duplicate = next(item for item in report["candidates"] if item["status"] == "duplicate")
    assert duplicate["duplicate_of"] == 1
    assert duplicate["stage"] == "perceptual_dedup"


def test_local_video_candidate_budget_covers_all_eligible_engines(project_data, tmp_path, monkeypatch):
    db, project, scene, _, _ = project_data
    scene.image_path = str(tmp_path / "source.png")
    Path(scene.image_path).write_bytes(b"image")
    db.commit()

    class FakeSVD:
        def __init__(self):
            self.requests = []
            self.local_engine_routes = [
                {"engine_id": "wan-i2v"},
                {"engine_id": "hunyuan-i2v"},
                {"engine_id": "ltx-i2v"},
            ]
            self.last_result_metadata = {}

        def generate_video(self, **kwargs):
            route = self.local_engine_routes[len(self.requests) % len(self.local_engine_routes)]
            self.requests.append(kwargs)
            self.last_local_engine_route = route
            self.last_result_metadata = {
                "request_contract": {"local_engine_route": route},
            }
            Path(kwargs["output_path"]).write_bytes(f"video-{route['engine_id']}".encode())
            return kwargs["output_path"]

    class FakeReviewService:
        def review_video(self, _video, _payload, _report_path, _reference=None):
            return {"status": "passed", "average": 4.7}

    fake_svd = FakeSVD()
    monkeypatch.setattr("src.tasks.video_tasks.GenerationReviewService", FakeReviewService)
    monkeypatch.setattr(
        "src.tasks.video_tasks.video_quality_budget",
        lambda *_args: QualityBudget(2, 0, 4, "hongguo_reference"),
    )
    monkeypatch.setattr(
        "src.tasks.video_tasks.video_candidate_metrics",
        lambda path: {"status": "available", "path": str(path), "technical_score": 4.5},
    )
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", False)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_DEDUP_ENABLED", False)

    _, report = _generate_quality_video_candidates(
        fake_svd, scene, project.id, str(tmp_path / "scene.mp4"), db,
        num_frames=24, fps=8, motion_bucket_id=80, noise_aug_strength=0.01,
    )

    assert len(fake_svd.requests) == 3
    assert report["engine_diversity"] == {
        "eligible_engine_ids": ["wan-i2v", "hunyuan-i2v", "ltx-i2v"],
        "attempted_engine_ids": ["wan-i2v", "hunyuan-i2v", "ltx-i2v"],
        "missing_engine_ids": [],
        "candidate_counts": {"wan-i2v": 1, "hunyuan-i2v": 1, "ltx-i2v": 1},
        "unknown_engine_attempts": 0,
        "coverage_complete": True,
    }
    assert report["quality_budget"]["candidate_count"] == 2


def test_comfy_video_candidates_rotate_across_eligible_local_engines(project_data, tmp_path):
    _, _, scene, _, _ = project_data

    class FakeProvider:
        def __init__(self):
            self.requests = []

        def generate_video(self, request):
            self.requests.append(request)
            Path(request.output_path).write_bytes(b"comfy-video")
            return GenerationResult("local_comfyui", request.output_path, "video", {})

    provider = FakeProvider()
    shot_plan = VideoShotPlan(
        shot_role="establishing",
        action_intensity="low",
        target_duration_seconds=3.0,
        fps=8,
        num_frames=24,
        motion_bucket_id=70,
        noise_aug_strength=0.01,
        director_prompt="stable establishing shot",
        end_frame_prompt="same room",
        negative_prompt="identity drift",
        notes=[],
        required_engine_capabilities=["identity_reference"],
    )
    routes = [{
        "engine_id": "wan-a",
        "model_profile": "wan_2_2_i2v_14b",
        "workflow_path": "wan-a.json",
        "bindings_path": "wan-a.bindings.json",
        "capabilities": {"identity_reference": True},
        "requested_capabilities": ["identity_reference"],
    }, {
        "engine_id": "wan-b",
        "model_profile": "hunyuanvideo_i2v",
        "workflow_path": "wan-b.json",
        "bindings_path": "wan-b.bindings.json",
        "capabilities": {"identity_reference": True},
        "requested_capabilities": ["identity_reference"],
    }]
    generator = _ComfyVideoGenerator(scene, provider, shot_plan).with_local_engine_routes(routes)

    for index in range(3):
        generator.generate_video(
            image_path=str(tmp_path / "source.png"),
            output_path=str(tmp_path / f"candidate-{index}.mp4"),
            num_frames=24,
            fps=8,
            motion_bucket_id=70,
            noise_aug_strength=0.01,
        )

    assert [request.local_engine_route["engine_id"] for request in provider.requests] == [
        "wan-a", "wan-b", "wan-a",
    ]
    assert [request.workflow_path for request in provider.requests] == [
        "wan-a.json", "wan-b.json", "wan-a.json",
    ]


def passed_video_aesthetic_scores(score: int = 5) -> dict:
    return {
        feature: {"score": score, "evidence": "passes short-drama aesthetic gate"}
        for feature in VIDEO_AESTHETIC_FEATURES
    }


def passed_video_performance_scores(score: int = 5) -> dict:
    return {
        feature: {"score": score, "evidence": "acting reads like a short-drama performance"}
        for feature in VIDEO_PERFORMANCE_FEATURES
    }


def test_audio_quality_contract_penalizes_missing_requested_audio():
    metrics = {"technical_score": 4.8, "audio_present": False}

    _apply_audio_quality_contract(metrics, {"requested_generate_audio": True})

    assert metrics["audio_expected"] is True
    assert metrics["audio_quality_status"] == "missing"
    assert metrics["audio_sync_score"] == 0.0
    assert metrics["technical_score"] == 0.0


def test_output_contract_repair_restores_configured_provider_controls(monkeypatch):
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_REQUEST_MODE", "reference_to_video")
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_MODEL", "configured-model")
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_RESOLUTION", "1080p")
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_OUTPUT_FORMAT", "mp4")
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_NATIVE_AUDIO", True)
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_RETURN_LAST_FRAME", True)

    repaired = _apply_video_output_contract_repair(
        "seedance_api",
        {
            "REQUEST_MODE": "reference",
            "MODEL": "wrong-model",
            "RESOLUTION": "480p",
            "OUTPUT_FORMAT": "mov",
            "NATIVE_AUDIO": False,
            "RETURN_LAST_FRAME": False,
        },
    )

    assert repaired["REQUEST_MODE"] == "reference_to_video"
    assert repaired["MODEL"] == "configured-model"
    assert repaired["RESOLUTION"] == "1080p"
    assert repaired["OUTPUT_FORMAT"] == "mp4"
    assert repaired["NATIVE_AUDIO"] is True
    assert repaired["RETURN_LAST_FRAME"] is True


def test_audio_quality_contract_rejects_unmeasurable_requested_audio():
    metrics = {
        "technical_score": 4.8,
        "audio_present": True,
        "audio_duration_delta_seconds": None,
    }

    _apply_audio_quality_contract(metrics, {"requested_generate_audio": True})

    assert metrics["audio_quality_status"] == "unavailable"


@pytest.mark.parametrize("delta", [-0.1, float("nan"), float("inf"), "0.02"])
def test_audio_quality_contract_rejects_invalid_sync_evidence(delta):
    metrics = {
        "technical_score": 4.8,
        "audio_present": True,
        "audio_duration_delta_seconds": delta,
        "audio_signal_status": "usable",
    }

    _apply_audio_quality_contract(metrics, {"requested_generate_audio": True})

    assert metrics["audio_quality_status"] == "unavailable"
    assert metrics["audio_sync_score"] == 0.0


def test_audio_quality_contract_rejects_unknown_signal_status():
    metrics = {
        "technical_score": 4.8,
        "audio_present": True,
        "audio_duration_delta_seconds": 0.02,
        "audio_signal_status": "unknown",
    }

    _apply_audio_quality_contract(metrics, {"requested_generate_audio": True})

    assert metrics["audio_quality_status"] == "unavailable"
    assert metrics["audio_sync_score"] == 0.0


def test_audio_quality_contract_rejects_near_silent_requested_audio():
    metrics = {
        "audio_present": True,
        "audio_duration_delta_seconds": 0.02,
        "audio_signal_status": "near_silent",
        "technical_score": 4.8,
    }

    _apply_audio_quality_contract(metrics, {"requested_generate_audio": True})

    assert metrics["audio_quality_status"] == "needs_review"
    assert metrics["audio_sync_score"] == 0.0
    assert "near-silence" in metrics["audio_signal_error"]


def test_audio_quality_contract_rejects_clipped_requested_audio():
    metrics = {
        "audio_present": True,
        "audio_duration_delta_seconds": 0.0,
        "audio_signal_status": "usable",
        "audio_clipping_status": "clipped",
        "technical_score": 4.5,
    }
    _apply_audio_quality_contract(metrics, {"requested_generate_audio": True})

    assert metrics["audio_quality_status"] == "needs_review"
    assert metrics["audio_sync_score"] == 0.0


def test_audio_quality_contract_rejects_stream_start_offset():
    metrics = {
        "audio_present": True,
        "audio_duration_delta_seconds": 0.02,
        "audio_video_start_delta_seconds": 0.5,
        "audio_signal_status": "usable",
        "technical_score": 4.8,
    }

    _apply_audio_quality_contract(metrics, {"requested_generate_audio": True})

    assert metrics["audio_quality_status"] == "needs_review"
    assert metrics["audio_sync_score"] == 0.0
    assert "start offset" in metrics["audio_sync_error"]


def test_audio_quality_contract_treats_reference_audio_as_expected_output():
    metrics = {
        "audio_present": False,
        "audio_duration_delta_seconds": None,
    }

    _apply_audio_quality_contract(metrics, {"requested_reference_audio": True})

    assert metrics["audio_expected"] is True
    assert metrics["audio_quality_status"] == "missing"


@pytest.mark.parametrize(
    ("audio_signal_status", "expected_text"),
    [("near_silent", "not usable"), ("unavailable", "not usable")],
)
def test_final_video_acceptance_rejects_unusable_audio_even_when_optional(
    audio_signal_status, expected_text
):
    error = _final_video_acceptance_error(
        {
            "status": "passed",
            "average": 4.8,
            "technical_metrics": {
                "audio_present": True,
                "audio_signal_status": audio_signal_status,
            },
        },
        True,
        True,
        True,
        True,
        True,
        4.8,
        4.8,
    )

    assert error is not None
    assert expected_text in error


def test_final_video_acceptance_rejects_clipped_audio_even_when_optional():
    error = _final_video_acceptance_error(
        {
            "status": "passed",
            "average": 4.8,
            "technical_metrics": {
                "audio_present": True,
                "audio_signal_status": "usable",
                "audio_clipping_status": "clipped",
            },
        },
        True,
        True,
        True,
        True,
        True,
        4.8,
        4.8,
    )

    assert error == "Final normalized video audio signal is clipped at digital full scale"


@pytest.mark.parametrize(
    ("metric_name", "metric_value", "expected_text"),
    [
        ("audio_true_peak_db", -0.8, "true peak is too hot"),
        ("audio_integrated_lufs", -11.0, "integrated loudness is too loud"),
        ("audio_integrated_lufs", -25.0, "integrated loudness is too quiet"),
    ],
)
def test_final_video_acceptance_rejects_extreme_audio_loudness(
    metric_name, metric_value, expected_text,
):
    error = _final_video_acceptance_error(
        {
            "status": "passed",
            "average": 4.8,
            "technical_metrics": {
                "audio_present": True,
                "audio_signal_status": "usable",
                metric_name: metric_value,
            },
        },
        True,
        True,
        True,
        True,
        True,
        4.8,
        4.8,
    )

    assert error is not None
    assert expected_text in error


@pytest.mark.parametrize(
    ("metric_name", "metric_value", "expected_text"),
    [
        ("audio_video_start_delta_seconds", -0.6, "audio/video start offset"),
        ("audio_duration_delta_seconds", 0.6, "audio duration"),
    ],
)
def test_final_video_acceptance_rejects_optional_audio_sync_drift(
    metric_name, metric_value, expected_text
):
    error = _final_video_acceptance_error(
        {
            "status": "passed",
            "average": 4.8,
            "technical_metrics": {
                "audio_present": True,
                "audio_signal_status": "usable",
                metric_name: metric_value,
            },
        },
        True,
        True,
        True,
        True,
        True,
        4.8,
        4.8,
    )

    assert error is not None
    assert expected_text in error


def test_final_video_acceptance_rejects_low_audio_visual_alignment(monkeypatch):
    monkeypatch.setattr(
        "src.tasks.video_tasks.settings.GENERATION_VIDEO_AUDIO_VISUAL_ALIGNMENT_MIN_SCORE",
        2.5,
    )

    error = _final_video_acceptance_error(
        {
            "status": "passed",
            "average": 4.8,
            "technical_metrics": {
                "audio_present": True,
                "audio_signal_status": "usable",
                "audio_visual_alignment": {"status": "available", "score": 1.8},
            },
        },
        True,
        True,
        True,
        True,
        True,
        4.8,
        4.8,
    )

    assert error is not None
    assert "audio/visual alignment score" in error


def test_final_video_acceptance_uses_configured_audio_visual_alignment_floor(monkeypatch):
    monkeypatch.setattr(
        "src.tasks.video_tasks.settings.GENERATION_VIDEO_AUDIO_VISUAL_ALIGNMENT_MIN_SCORE",
        1.5,
    )

    error = _final_video_acceptance_error(
        {
            "status": "passed",
            "average": 4.8,
            "technical_metrics": {
                "audio_present": True,
                "audio_signal_status": "usable",
                "audio_visual_alignment": {"status": "available", "score": 1.8},
            },
        },
        True,
        True,
        True,
        True,
        True,
        4.8,
        4.8,
    )

    assert error != "Final normalized video audio/visual alignment score 1.8 is below 1.5"


def test_opening_frame_reference_floor_blocks_obvious_keyframe_drift(monkeypatch):
    monkeypatch.setattr(
        "src.tasks.video_tasks.settings.GENERATION_VIDEO_START_FRAME_REFERENCE_MIN_SCORE",
        2.5,
    )

    error = _final_video_acceptance_error(
        {
            "status": "passed",
            "average": 4.8,
            "technical_metrics": {
                "start_frame_reference": {"status": "available", "score": 1.8},
            },
        },
        True,
        True,
        True,
        True,
        True,
        4.8,
        4.8,
    )

    assert error is not None
    assert "opening frame reference score" in error


def test_opening_frame_reference_unavailable_blocks_reviewed_candidate(monkeypatch):
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)

    error = _final_video_acceptance_error(
        {
            "status": "passed",
            "average": 4.8,
            "technical_metrics": {
                "start_frame_reference": {
                    "status": "unavailable",
                    "error": "video first frame or reference image is unreadable",
                },
            },
        },
        True,
        True,
        True,
        True,
        True,
        4.8,
        4.8,
        enforce_technical_evidence=True,
    )

    assert error is not None
    assert "opening frame reference evidence is unavailable" in error


def test_ending_frame_reference_floor_blocks_obvious_target_drift(monkeypatch):
    monkeypatch.setattr(
        "src.tasks.video_tasks.settings.GENERATION_VIDEO_END_FRAME_REFERENCE_MIN_SCORE",
        2.5,
    )

    error = _final_video_acceptance_error(
        {
            "status": "passed",
            "average": 4.8,
            "technical_metrics": {
                "end_frame_reference": {"status": "available", "score": 1.8},
            },
        },
        True,
        True,
        True,
        True,
        True,
        4.8,
        4.8,
    )

    assert error is not None
    assert "ending frame reference score" in error


def test_black_frame_run_floor_blocks_candidate(monkeypatch):
    monkeypatch.setattr(
        "src.tasks.video_tasks.settings.GENERATION_VIDEO_MAX_BLACK_SECONDS",
        0.2,
    )
    error = _final_video_acceptance_error(
        {
            "status": "passed",
            "average": 4.8,
            "technical_metrics": {"max_black_run_seconds": 0.4},
        },
        True,
        True,
        True,
        True,
        True,
        4.8,
        4.8,
    )
    assert error is not None
    assert "black-frame run" in error


def test_black_frame_ratio_floor_blocks_scattered_black_frames(monkeypatch):
    monkeypatch.setattr(
        "src.tasks.video_tasks.settings.GENERATION_VIDEO_MAX_BLACK_FRAME_RATIO",
        0.05,
    )
    error = _final_video_acceptance_error(
        {
            "status": "passed",
            "average": 4.8,
            "technical_metrics": {"black_frame_ratio": 0.2},
        },
        True, True, True, True, True, 4.8, 4.8,
    )

    assert error is not None
    assert "too many black frames" in error


def test_frozen_static_run_floor_blocks_low_motion_candidate(monkeypatch):
    monkeypatch.setattr(
        "src.tasks.video_tasks.settings.GENERATION_VIDEO_MAX_STATIC_RUN_SECONDS",
        1.8,
    )
    error = _final_video_acceptance_error(
        {
            "status": "passed",
            "average": 4.8,
            "technical_metrics": {
                "max_static_run_seconds": 2.4,
                "motion_energy": 0.1,
            },
        },
        True,
        True,
        True,
        True,
        True,
        4.8,
        4.8,
    )
    assert error is not None
    assert "frozen/static run" in error


def test_temporal_exposure_jumps_are_hard_publish_gate(monkeypatch):
    monkeypatch.setattr(
        "src.tasks.video_tasks.settings.GENERATION_VIDEO_MAX_BRIGHTNESS_STEP_P95",
        36.0,
    )
    error = _final_video_acceptance_error(
        {
            "status": "passed",
            "average": 4.8,
            "technical_metrics": {"brightness_step_p95": 48.0},
        },
        True,
        True,
        True,
        True,
        True,
        4.8,
        4.8,
    )
    assert error is not None
    assert error.startswith("video temporal exposure jumps")


def test_motion_cadence_instability_is_hard_publish_gate(monkeypatch):
    monkeypatch.setattr(
        "src.tasks.video_tasks.settings.GENERATION_VIDEO_MAX_MOTION_JITTER_RATIO",
        1.5,
    )
    error = _final_video_acceptance_error(
        {
            "status": "passed",
            "average": 4.8,
            "technical_metrics": {"motion_jitter_ratio": 2.1},
        },
        True,
        True,
        True,
        True,
        True,
        4.8,
        4.8,
    )
    assert error is not None
    assert error.startswith("video motion cadence is unstable")


def test_final_normalized_video_rejects_repeated_temporal_resets(monkeypatch):
    monkeypatch.setattr(
        "src.tasks.video_tasks.settings.GENERATION_VIDEO_MAX_TEMPORAL_JUMP_RATIO",
        0.35,
    )
    error = _final_video_acceptance_error(
        {
            "status": "passed",
            "average": 4.8,
            "technical_metrics": {"temporal_jump_ratio": 0.5},
        },
        True,
        True,
        True,
        True,
        True,
        4.8,
        4.8,
    )
    assert error == (
        "Final normalized video has repeated temporal visual resets: "
        "temporal_jump_ratio=0.500, limit=0.350"
    )


def test_final_normalized_video_rejects_extreme_temporal_reset(monkeypatch):
    monkeypatch.setattr(
        "src.tasks.video_tasks.settings.GENERATION_VIDEO_MAX_TEMPORAL_JUMP_P95",
        0.75,
    )
    error = _final_video_acceptance_error(
        {
            "status": "passed",
            "average": 4.8,
            "technical_metrics": {"temporal_jump_p95": 0.9},
        },
        True,
        True,
        True,
        True,
        True,
        4.8,
        4.8,
    )
    assert error == (
        "Final normalized video has an extreme temporal visual reset: "
        "temporal_jump_p95=0.900, limit=0.750"
    )


def test_seedance_high_resolution_rejects_lost_high_bit_depth(monkeypatch):
    error = _final_video_acceptance_error(
        {
            "status": "passed",
            "average": 4.8,
            "provider_metadata": {
                "provider_name": "seedance_api",
                "requested_resolution": "1080p",
                "video_high_bit_depth": True,
                "video_pixel_format": "yuv420p10le",
            },
            "technical_metrics": {
                "technical_score": 4.8,
                "high_bit_depth": False,
                "pixel_format": "yuv420p",
            },
        },
        True,
        True,
        True,
        True,
        True,
        4.8,
        4.8,
    )

    assert error is not None
    assert "high-bit-depth" in error


def test_seedance_native_8_bit_1080p_is_not_rejected_without_source_downgrade(monkeypatch):
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", False)
    error = _final_video_acceptance_error(
        {
            "status": "passed",
            "average": 4.8,
            "provider_metadata": {
                "provider_name": "seedance_api",
                "requested_resolution": "1080p",
                "video_high_bit_depth": False,
                "video_pixel_format": "yuv420p",
            },
            "technical_metrics": {
                "technical_score": 4.8,
                "high_bit_depth": False,
                "pixel_format": "yuv420p",
            },
        },
        True,
        True,
        True,
        True,
        True,
        4.8,
        4.8,
    )

    assert error is None


def test_seedance_8_bit_444_output_rejects_chroma_downgrade():
    error = _final_video_acceptance_error(
        {
            "status": "passed",
            "average": 4.8,
            "provider_metadata": {
                "provider_name": "seedance_api",
                "requested_resolution": "1080p",
                "video_high_bit_depth": False,
                "video_pixel_format": "yuv444p",
            },
            "technical_metrics": {
                "technical_score": 4.8,
                "high_bit_depth": False,
                "pixel_format": "yuv420p",
            },
        },
        True,
        True,
        True,
        True,
        True,
        4.8,
        4.8,
    )

    assert error is not None
    assert "chroma fidelity" in error


def test_sequence_segment_quality_report_is_persisted_without_vlm(tmp_path, monkeypatch):
    segment = tmp_path / "scene_2.mp4"
    segment.write_bytes(b"segment")
    scene = Mock(scene_number=2, image_path=None)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", False)
    monkeypatch.setattr("src.tasks.video_tasks.video_candidate_metrics", lambda _path: {
        "status": "available",
        "technical_score": 4.4,
        "max_black_run_seconds": 0.0,
    })

    report = _sequence_segment_quality_report(scene, str(segment), 7, Mock(), {})

    assert report["status"] == "passed"
    assert report["video_sha256"] == file_hash(segment)
    persisted = json.loads(segment.with_suffix(".quality.json").read_text(encoding="utf-8"))
    assert persisted["status"] == "passed"
    assert persisted["video_sha256"] == file_hash(segment)
    assert persisted["technical_metrics"]["technical_score"] == 4.4


def test_sequence_segment_quality_report_rejects_insufficient_temporal_evidence(tmp_path, monkeypatch):
    segment = tmp_path / "scene_2.mp4"
    segment.write_bytes(b"segment")
    scene = Mock(scene_number=2, image_path=None)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", False)
    monkeypatch.setattr("src.tasks.video_tasks.video_candidate_metrics", lambda _path: {
        "status": "available",
        "technical_score": 4.4,
        "temporal_sample_evidence": "insufficient",
        "sampled_frames": 3,
        "temporal_sample_minimum": 4,
        "max_black_run_seconds": 0.0,
    })

    report = _sequence_segment_quality_report(scene, str(segment), 7, Mock(), {})

    assert report["status"] == "needs_review"
    assert "insufficient temporal evidence" in report["error"]


def test_sequence_segment_contract_uses_segment_duration_and_new_hash():
    metadata = {
        "request_contract": {
            "duration_seconds": 30,
            "resolution": "1080p",
            "output_format": "mp4",
            "contract_hash": "aggregate",
        }
    }

    derived = _derive_sequence_segment_provider_metadata(
        metadata,
        expected_duration_seconds=4.25,
    )

    contract = derived["request_contract"]
    assert contract["duration_seconds"] == 4.25
    assert contract["derived_from_sequence"] is True
    assert contract["contract_hash"] != "aggregate"
    assert metadata["request_contract"]["duration_seconds"] == 30


def test_sequence_segment_contract_binds_scene_contract_hash():
    metadata = {
        "request_contract": {
            "duration_seconds": 30,
            "spatial_asset_pack": {"project_signature": "project-hash"},
            "sequence_shot_contracts": [
                {"scene_number": 1, "scene_contract_hash": "scene-1"},
                {"scene_number": 2, "scene_contract_hash": "scene-2"},
            ],
        }
    }

    derived = _derive_sequence_segment_provider_metadata(
        metadata,
        expected_duration_seconds=4.25,
        scene_number=2,
    )

    contract = derived["request_contract"]
    assert contract["sequence_segment_scene_number"] == 2
    assert contract["spatial_asset_pack"] == {
        "project_signature": "project-hash",
        "scene_contract_hash": "scene-2",
    }


def test_promote_sequence_sidecar_rewrites_staged_paths(tmp_path):
    staging = tmp_path / ".scene.sequence-1.part.mp4"
    output = tmp_path / "scene.mp4"
    staging.write_bytes(b"video")
    staging.with_suffix(".quality.json").write_text(json.dumps({
        "path": str(staging),
        "review_path": str(staging.with_suffix(".final_review.json")),
    }), encoding="utf-8")

    _promote_sequence_sidecar(staging, output, ".quality.json")

    promoted = json.loads(output.with_suffix(".quality.json").read_text(encoding="utf-8"))
    assert promoted["path"] == str(output)
    assert promoted["review_path"] == str(output.with_suffix(".final_review.json"))


def test_sequence_artifacts_publish_as_one_batch(tmp_path):
    staging = [tmp_path / ".scene-1.part.mp4", tmp_path / ".scene-2.part.mp4"]
    outputs = [tmp_path / "scene-1.mp4", tmp_path / "scene-2.mp4"]
    for index, path in enumerate(staging, start=1):
        path.write_bytes(f"new-{index}".encode())
        path.with_suffix(".quality.json").write_text(json.dumps({"path": str(path)}), encoding="utf-8")
    outputs[0].write_bytes(b"old-1")
    outputs[0].with_suffix(".quality.json").write_text(json.dumps({"path": str(outputs[0])}), encoding="utf-8")

    _publish_sequence_artifacts_atomically(staging, outputs)

    assert outputs[0].read_bytes() == b"new-1"
    assert outputs[1].read_bytes() == b"new-2"
    assert json.loads(outputs[0].with_suffix(".quality.json").read_text())["path"] == str(outputs[0])
    assert json.loads(outputs[1].with_suffix(".quality.json").read_text())["path"] == str(outputs[1])


def test_sequence_artifacts_publish_continuity_and_provider_sidecars_as_one_batch(tmp_path):
    staging = [tmp_path / ".scene.part.mp4"]
    outputs = [tmp_path / "scene.mp4"]
    staging[0].write_bytes(b"new-video")
    staging[0].with_suffix(".provider.json").write_text(
        json.dumps({"provider_task_id": "task-1"}), encoding="utf-8"
    )
    staging[0].with_suffix(".continuity.json").write_text(
        json.dumps({"last_frame_path": str(outputs[0].with_name("scene.last_frame.png"))}),
        encoding="utf-8",
    )
    staging[0].with_suffix(".last_frame.png").write_bytes(b"frame")

    _publish_sequence_artifacts_atomically(staging, outputs)

    assert outputs[0].with_suffix(".provider.json").is_file()
    continuity = json.loads(outputs[0].with_suffix(".continuity.json").read_text())
    assert continuity["last_frame_path"] == str(outputs[0].with_name("scene.last_frame.png"))
    assert outputs[0].with_name("scene.last_frame.png").read_bytes() == b"frame"


@pytest.mark.parametrize(
    ("metadata", "ambiguous"),
    [
        ({"provider_task_id": "task-1", "provider_status": "running"}, True),
        ({"provider_task_id": "task-1", "provider_status": "queued"}, True),
        ({"provider_task_id": "task-1", "provider_status": "failed"}, False),
        ({"provider_task_id": "task-1", "provider_status": "expired"}, False),
        ({}, False),
    ],
)
def test_provider_task_state_controls_draft_fallback(metadata, ambiguous):
    generator = Mock(last_result_metadata=metadata)
    assert _provider_task_state_is_ambiguous(generator) is ambiguous


def test_quality_review_failure_never_allows_draft_fallback(monkeypatch):
    monkeypatch.setenv("ENABLE_DRAFT_MEDIA_FALLBACK", "true")
    assert _draft_fallback_allowed(ReviewError("low quality"), Mock()) is False


def test_draft_fallback_requires_explicit_draft_run(monkeypatch):
    monkeypatch.setenv("ENABLE_DRAFT_MEDIA_FALLBACK", "true")
    generator = Mock(provider_options={"DRAFT": False})
    assert _draft_fallback_allowed(RuntimeError("provider unavailable"), generator) is False
    generator.provider_options = {"DRAFT": True}
    assert _draft_fallback_allowed(RuntimeError("provider unavailable"), generator) is True


def test_required_video_review_rejects_incomplete_identity_gate(monkeypatch):
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)
    passes, scores = _video_gate_passes({
        "gate_scores": {"facial_identity": 5.0, "identity_consistency": 5.0},
    })
    assert passes is False
    assert "temporal_consistency" not in scores


@pytest.mark.parametrize("invalid_score", [True, float("nan"), float("inf"), 6, -1])
def test_required_video_review_rejects_invalid_identity_scores(monkeypatch, invalid_score):
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)
    passes, _ = _video_gate_passes({
        "gate_scores": {
            "facial_identity": invalid_score,
            "identity_consistency": 5.0,
            "temporal_consistency": 5.0,
        },
    })

    assert passes is False


def test_required_video_review_rejects_missing_performance_gate_for_action_shot(monkeypatch):
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)

    assert _video_performance_gate_passes({
        "shot_plan": {"shot_role": "dialogue_reaction"},
    }) is False
    assert _video_performance_gate_passes({
        "shot_plan": {"shot_role": "establishing"},
    }) is True
    assert _video_performance_gate_passes({
        "dialogue": "你终于来了",
        "shot_plan": {"shot_role": "establishing"},
    }) is False


def test_video_gate_evidence_requires_every_review_batch():
    complete = {
        "facial_identity": {"score": 5, "evidence": "identity matches"},
        "identity_consistency": {"score": 5, "evidence": "identity stable"},
        "temporal_consistency": {"score": 5, "evidence": "motion stable"},
    }
    assert _video_gate_evidence_complete({"batches": [{"review": complete}]}) is True
    assert _video_gate_evidence_complete({
        "batches": [
            {"review": complete},
            {"review": {"facial_identity": {"score": 5}}},
        ],
    }) is False


def test_video_gate_evidence_rejects_short_or_out_of_range_scores():
    assert _video_gate_evidence_complete({"batches": [{"review": {
        "facial_identity": {"score": 5, "evidence": "short"},
        "identity_consistency": {"score": 5, "evidence": "identity remains stable"},
        "temporal_consistency": {"score": 5, "evidence": "motion remains stable"},
    }}]}) is False
    assert _video_gate_evidence_complete({"batches": [{"review": {
        "facial_identity": {"score": 6, "evidence": "identity matches across sampled frames"},
        "identity_consistency": {"score": 5, "evidence": "identity remains stable"},
        "temporal_consistency": {"score": 5, "evidence": "motion remains stable"},
    }}]}) is False


def passed_platform_reference_scores(score: int = 5) -> dict:
    return {
        feature: {"score": score, "evidence": "passes premium platform reference gate"}
        for feature in PLATFORM_REFERENCE_FEATURES
    }


@pytest.fixture(autouse=True)
def stable_quality_profile(monkeypatch):
    monkeypatch.setattr("src.services.generation_quality_policy.settings.GENERATION_QUALITY_PROFILE", "hongguo_reference")


@pytest.fixture
def project_data(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(storage_manager, "base_path", tmp_path / "storage")
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    user = User(username="quality", email="quality@example.com", hashed_password="x")
    db.add(user)
    db.flush()
    project = Project(name="Quality test", user_id=user.id, script=json.dumps({
        "script": "Alice listens to Bob", "scenes": [{"scene_number": 1, "characters": ["Alice"]}]}))
    db.add(project)
    db.flush()
    character = Character(project_id=project.id, name="Alice", appearance="woman, short black hair, green jacket")
    db.add(character)
    scene = Scene(project_id=project.id, scene_number=1, character_name="Bob", dialogue="Listen carefully",
                  visual_description="Alice holds a red letter in the office doorway")
    db.add(scene)
    db.commit()
    yield db, project, scene, character, Session
    db.close()
    engine.dispose()


def test_visible_actor_is_distinct_from_speaker(project_data):
    db, project, scene, character, _ = project_data
    assert _visual_character(scene, project.id, db).id == character.id
    project.script = json.dumps({"scenes": [{"scene_number": 1, "characters": []}]})
    db.commit()
    assert _visual_character(scene, project.id, db) is None


def test_multimodal_references_keep_scene_first_and_previous_motion(project_data, tmp_path, monkeypatch):
    db, project, scene, _character, _ = project_data
    scene_image = tmp_path / "scene.png"
    previous_video = tmp_path / "previous.mp4"
    scene_image.write_bytes(b"scene")
    previous_video.write_bytes(b"previous")
    scene.image_path = str(scene_image)
    previous = Scene(
        project_id=project.id,
        scene_number=0,
        image_path=str(tmp_path / "previous.png"),
        video_path=str(previous_video),
        visual_description="previous shot",
    )
    db.add(previous)
    db.commit()
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_MAX_REFERENCE_IMAGES", 9)
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_MAX_REFERENCE_VIDEOS", 3)
    monkeypatch.setenv("SEEDANCE_MEDIA_URL_TEMPLATE", "https://cdn.example/{filename}")

    references = _multimodal_references_for_scene(scene, project.id, db, "seedance_api")

    assert references["images"] == [str(scene_image)]
    assert references["videos"] == [str(previous_video)]
    assert references["audios"] == []


def test_local_wan_references_keep_previous_tail_without_enabling_omni_inputs(project_data, tmp_path, monkeypatch):
    db, project, scene, _character, _ = project_data
    scene_image = tmp_path / "scene.png"
    previous_video = tmp_path / "previous.mp4"
    previous_tail = tmp_path / "previous.tail.png"
    scene_image.write_bytes(b"scene")
    previous_video.write_bytes(b"previous")
    previous_tail.write_bytes(b"tail")
    scene.image_path = str(scene_image)
    previous = Scene(
        project_id=project.id,
        scene_number=0,
        visual_description="previous shot",
        video_path=str(previous_video),
    )
    db.add(previous)
    db.commit()
    monkeypatch.setattr(
        "src.tasks.video_tasks._read_scene_continuity_reference",
        lambda _path: str(previous_tail),
    )

    references = _multimodal_references_for_scene(scene, project.id, db, "local_comfyui")

    assert references["images"] == [str(scene_image)]
    assert references["videos"] == [str(previous_video)]
    assert references["audios"] == []
    assert references["continuity_image"] == str(previous_tail)


def test_local_video_generator_receives_previous_tail_as_continuity_anchor(project_data, tmp_path):
    _, _, scene, _, _ = project_data
    class FakeProvider:
        name = GenerationProviderName.LOCAL_COMFYUI

        def __init__(self):
            self.request = None

        def generate_video(self, request):
            self.request = request
            Path(request.output_path).write_bytes(b"local-video")
            return GenerationResult("local_comfyui", request.output_path, "video", {})

    provider = FakeProvider()
    generator = _ComfyVideoGenerator(scene, provider, VideoShotPlan(
        shot_role="dialogue", action_intensity="low", target_duration_seconds=2.0,
        fps=8, num_frames=17, motion_bucket_id=80, noise_aug_strength=0.01,
        director_prompt="quiet reaction", end_frame_prompt="held look",
        negative_prompt="identity drift", notes=[],
    )).with_continuity_reference(str(tmp_path / "tail.png"))

    generator.generate_video(
        image_path=str(tmp_path / "scene.png"),
        output_path=str(tmp_path / "scene.mp4"),
        num_frames=17,
        fps=8,
        motion_bucket_id=80,
        noise_aug_strength=0.01,
    )

    assert provider.request.continuity_reference_image == str(tmp_path / "tail.png")


def test_sequence_references_cover_late_shots_and_audio(project_data, tmp_path, monkeypatch):
    db, project, scene, _character, _ = project_data
    scenes = [scene]
    for number in range(2, 13):
        scenes.append(Scene(project_id=project.id, scene_number=number, visual_description=f"shot {number}"))
    db.add_all(scenes[1:])
    for item in scenes:
        image = tmp_path / f"scene-{item.scene_number}.png"
        audio = tmp_path / f"scene-{item.scene_number}.wav"
        image.write_bytes(f"image-{item.scene_number}".encode())
        audio.write_bytes(f"audio-{item.scene_number}".encode())
        item.image_path = str(image)
        item.audio_path = str(audio)
    db.commit()
    monkeypatch.setenv("HTTP_VIDEO_MAX_REFERENCE_IMAGES", "4")
    monkeypatch.setenv("HTTP_VIDEO_MAX_REFERENCE_AUDIOS", "3")

    references = _multimodal_references_for_sequence(scenes, project.id, db, "http_video_api")

    assert len(references["images"]) == 4
    assert str(tmp_path / "scene-1.png") in references["images"]
    assert str(tmp_path / "scene-12.png") in references["images"]
    assert len(references["audios"]) == 3
    assert str(tmp_path / "scene-1.wav") in references["audios"]
    assert str(tmp_path / "scene-12.wav") in references["audios"]
    assert [item["role"] for item in references["sequence_image_bindings"]] == [
        "shot_keyframe", "shot_keyframe", "shot_keyframe", "shot_keyframe",
    ]


def test_native_seedance_skips_untransportable_local_previous_video(
    project_data, tmp_path, monkeypatch,
):
    db, project, scene, _character, _ = project_data
    scene_image = tmp_path / "scene.png"
    previous_video = tmp_path / "previous.mp4"
    scene_image.write_bytes(b"scene")
    previous_video.write_bytes(b"previous")
    scene.image_path = str(scene_image)
    previous = Scene(
        project_id=project.id,
        scene_number=0,
        video_path=str(previous_video),
        visual_description="previous shot",
    )
    db.add(previous)
    db.commit()
    monkeypatch.delenv("SEEDANCE_MEDIA_URL_TEMPLATE", raising=False)
    monkeypatch.setenv("SEEDANCE_API_FORMAT", "ark_v3")
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_MEDIA_URL_TEMPLATE", "")

    references = _multimodal_references_for_scene(scene, project.id, db, "seedance_api")

    assert references["videos"] == []
    assert references["continuity_image"] is None


def test_seedance_10_uses_single_keyframe_without_omni_references(
    project_data, tmp_path, monkeypatch,
):
    db, project, scene, _character, _ = project_data
    scene_image = tmp_path / "scene.png"
    previous_video = tmp_path / "previous.mp4"
    audio = tmp_path / "dialogue.mp3"
    scene_image.write_bytes(b"scene")
    previous_video.write_bytes(b"previous")
    audio.write_bytes(b"audio")
    scene.image_path = str(scene_image)
    scene.audio_path = str(audio)
    previous = Scene(
        project_id=project.id,
        scene_number=0,
        video_path=str(previous_video),
        visual_description="previous shot",
    )
    db.add(previous)
    db.commit()
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_MODEL", "doubao-seedance-1-0-pro-250528")

    references = _multimodal_references_for_scene(
        scene, project.id, db, "seedance_api", "doubao-seedance-1-0-pro-250528",
    )

    assert references["images"] == [str(scene_image)]
    assert references["videos"] == []
    assert references["audios"] == []
    assert references["continuity_image"] is None


def test_multimodal_references_extract_missing_previous_tail_frame(project_data, tmp_path, monkeypatch):
    db, project, scene, _character, _ = project_data
    scene_image = tmp_path / "scene.png"
    previous_video = tmp_path / "previous.mp4"
    extracted = tmp_path / "previous.last_frame.png"
    scene_image.write_bytes(b"scene")
    previous_video.write_bytes(b"previous")
    extracted.write_bytes(b"png")
    scene.image_path = str(scene_image)
    previous = Scene(
        project_id=project.id,
        scene_number=0,
        video_path=str(previous_video),
        visual_description="previous shot",
    )
    db.add(previous)
    db.commit()
    monkeypatch.setattr("src.tasks.video_tasks._extract_video_last_frame", lambda _path: str(extracted))

    references = _multimodal_references_for_scene(scene, project.id, db, "seedance_api")

    assert references["continuity_image"] == str(extracted)
    assert _read_scene_continuity_reference(previous_video) == str(extracted)


def test_seedance_25_uses_native_reference_limits_by_default(monkeypatch):
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_MODEL", "doubao-seedance-2-5-260628")
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_MAX_REFERENCE_IMAGES", 9)
    monkeypatch.delenv("SEEDANCE_MAX_REFERENCE_IMAGES", raising=False)

    assert _configured_reference_limit("seedance_api", "MAX_REFERENCE_IMAGES", 9) == 30
    assert _configured_reference_limit("seedance_api", "MAX_REFERENCE_VIDEOS", 3) == 10
    assert _configured_reference_limit("seedance_api", "MAX_REFERENCE_AUDIOS", 3) == 10


def test_seedance_per_run_model_controls_reference_limits(monkeypatch):
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_MODEL", "doubao-seedance-2-0-260128")
    monkeypatch.delenv("SEEDANCE_MODEL", raising=False)

    assert _configured_reference_limit(
        "seedance_api", "MAX_REFERENCE_IMAGES", 9, "doubao-seedance-2-5-260628",
    ) == 30
    assert _configured_reference_limit(
        "seedance_api", "MAX_REFERENCE_VIDEOS", 3, "doubao-seedance-2-5-260628",
    ) == 10


def test_seedance_reference_limit_environment_override_wins(monkeypatch):
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_MODEL", "doubao-seedance-2-5-260628")
    monkeypatch.setenv("SEEDANCE_MAX_REFERENCE_IMAGES", "4")

    assert _configured_reference_limit("seedance_api", "MAX_REFERENCE_IMAGES", 9) == 4


def test_seedance_20_model_keeps_legacy_reference_limits(monkeypatch):
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_MODEL", "doubao-seedance-2-5-260628")
    monkeypatch.setenv("SEEDANCE_MODEL", "doubao-seedance-2-0-260528")
    monkeypatch.delenv("SEEDANCE_MAX_REFERENCE_IMAGES", raising=False)

    assert _configured_reference_limit("seedance_api", "MAX_REFERENCE_IMAGES", 9) == 9


def test_multiple_visible_characters_are_preserved_in_prompt(project_data):
    db, project, scene, character, _ = project_data
    from src.services.character_identity_service import CharacterIdentityService
    identity_service = CharacterIdentityService()
    alice_spec = identity_service.build_identity_spec("Alice", "lead", project_id=project.id)
    bob_spec = identity_service.build_identity_spec("Bob", "rival", project_id=project.id, existing_specs=[alice_spec])
    character.visual_description = json.dumps(alice_spec)
    character.personality = "restrained but decisive"
    bob = Character(
        project_id=project.id,
        name="Bob",
        appearance="man, square jaw, navy coat",
        visual_description=json.dumps(bob_spec),
    )
    db.add(bob)
    project.script = json.dumps({"scenes": [{"scene_number": 1, "characters": ["Alice", "Bob"]}]})
    db.commit()
    llm = Mock()
    llm.generate.return_value = json.dumps({"subject": "the two characters", "action": "facing each other",
        "setting": "office doorway", "framing": "medium two shot", "lighting": "window light", "style": "cinematic",
        "needs_split": False, "reason": ""})
    compiler = ShotPromptService(llm)

    compiled, reference_character = _prepare_prompt(scene, project.id, "Alice and Bob face each other", db, compiler)

    assert [c.name for c in _visual_characters(scene, project.id, db)] == ["Alice", "Bob"]
    assert reference_character is None
    assert "Alice identity: woman, short black hair, green jacket" in compiled.prompt
    assert "performance personality: restrained but decisive" in compiled.prompt
    assert "Bob identity: man, square jaw, navy coat" in compiled.prompt
    assert "Keep every visible character distinct" in compiled.prompt
    assert "Identity contrast contract" in compiled.prompt
    assert "Alice must not look like Bob" in compiled.prompt
    assert "Alice on frame left and Bob on frame right" in compiled.prompt


def test_visible_character_payload_carries_identity_anchors(project_data):
    db, project, scene, _, _ = project_data
    db.add(Character(project_id=project.id, name="Bob", appearance="man, square jaw, navy coat"))
    project.script = json.dumps({"scenes": [{"scene_number": 1, "characters": ["Alice", "Bob"]}]})
    db.commit()

    payload = _visible_character_payload(scene, project.id, db)

    assert payload == [
        {"name": "Alice", "appearance": "woman, short black hair, green jacket"},
        {"name": "Bob", "appearance": "man, square jaw, navy coat"},
    ]


def test_character_sheet_contract_carries_identity_contrast_matrix(project_data):
    from src.services.character_identity_service import CharacterIdentityService

    db, project, scene, character, _ = project_data
    identity_service = CharacterIdentityService()
    alice_spec = identity_service.build_identity_spec("Alice", "lead", project_id=project.id)
    bob_spec = identity_service.build_identity_spec("Bob", "rival", project_id=project.id, existing_specs=[alice_spec])
    character.appearance = alice_spec["identity_anchor"]
    character.visual_description = json.dumps(alice_spec)
    db.add(Character(
        project_id=project.id,
        name="Bob",
        appearance=bob_spec["identity_anchor"],
        visual_description=json.dumps(bob_spec),
    ))
    project.script = json.dumps({"scenes": [{"scene_number": 1, "characters": ["Alice", "Bob"]}]})
    db.commit()

    contract = _character_sheet_generation_contract(_visible_character_payload(scene, project.id, db))

    assert "Identity contrast contract" in contract["prompt"]
    assert contract["identity_contrast_matrix"]["pairs"][0]["contrast_fields"]
    assert "same facial geometry" in contract["negative"]


def test_turnaround_album_drives_scene_reference_view(project_data, tmp_path, monkeypatch):
    from PIL import Image
    from src.services.character_identity_service import CharacterIdentityService
    from src.services.character_turnaround_album import CharacterTurnaroundAlbumService, PRODUCTION_TURNAROUND_VIEWS
    from src.utils.storage import storage_manager

    db, project, scene, character, _ = project_data
    monkeypatch.setattr(storage_manager, "base_path", tmp_path / "storage")
    spec = CharacterIdentityService().build_identity_spec("Alice", "lead", project_id=project.id)
    character.appearance = spec["identity_anchor"]
    character.visual_description = json.dumps(spec)
    scene.visual_description = "Alice side profile by the office doorway, readable nose silhouette"
    views = reviewed_views(character)
    CharacterTurnaroundAlbumService().freeze_album(character, views)
    db.commit()

    payload = _visible_character_payload(scene, project.id, db)
    reference_image = _get_reference_image(character, project.id, scene)

    assert _turnaround_view_for_scene(scene) == "side"
    assert reference_image == views["side"]
    assert payload[0]["turnaround_reference"]["view"] == "side"
    assert payload[0]["turnaround_reference"]["path"] == views["side"]
    assert "strict side profile" in payload[0]["turnaround_reference"]["control_prompt"]
    assert payload[0]["turnaround_reference"]["expected_features"]["nose_silhouette"] == spec["nose"]
    assert payload[0]["turnaround_reference"]["expected_features"]["wardrobe_side"] == spec["wardrobe"]

    contract = _character_sheet_generation_contract(payload)
    assert "Character sheet contract" in contract["prompt"]
    assert "view=side" in contract["prompt"]
    assert "strict side profile" in contract["prompt"]
    assert "nose_silhouette" in contract["prompt"]
    assert contract["references"][0]["view"] == "side"
    assert contract["references"][0]["path"] == views["side"]
    assert "identity drift" in contract["negative"]


def test_turnaround_view_for_scene_uses_production_character_sheet_assets():
    assert _turnaround_view_for_scene(None, "left 45 degree three-quarter close shot") == "three_quarter_left"
    assert _turnaround_view_for_scene(None, "right 45 degree reaction shot") == "three_quarter_right"
    assert _turnaround_view_for_scene(None, "full body head-to-toe reveal") == "full_body"
    assert _turnaround_view_for_scene(None, "crying close-up with intense expression") == "expression_intense"
    assert _turnaround_view_for_scene(None, "neutral expression reference close-up") == "expression_neutral"


def test_spatial_contract_drives_keyframe_composition_directive():
    directive = _spatial_image_directive({
        "scene_contract_hash": "scene-hash",
        "spatial_plan": {
            "shot_scale": "medium two-shot",
            "camera_angle": "eye level",
            "camera_axis": "north-south axis",
            "character_positions": {"Alice": "frame left", "Bob": "frame right"},
            "prop_focus": "sealed letter on table",
        },
    })

    assert "medium two-shot" in directive
    assert "Alice=frame left" in directive
    assert "Bob=frame right" in directive
    assert "sealed letter on table" in directive
    assert "Preserve screen direction" in directive


def test_video_review_payload_carries_visible_character_anchors(project_data):
    db, project, scene, _, _ = project_data
    db.add(Character(project_id=project.id, name="Bob", appearance="man, square jaw, navy coat"))
    project.script = json.dumps({"scenes": [{"scene_number": 1, "characters": ["Alice", "Bob"]}]})
    db.commit()

    payload = _scene_review_payload(scene, project.id, db)

    assert payload["visible_characters"] == [
        {"name": "Alice", "appearance": "woman, short black hair, green jacket"},
        {"name": "Bob", "appearance": "man, square jaw, navy coat"},
    ]


def test_video_review_payload_carries_character_sheet_contract(project_data, tmp_path, monkeypatch):
    from PIL import Image
    from src.services.character_identity_service import CharacterIdentityService
    from src.services.character_turnaround_album import CharacterTurnaroundAlbumService, PRODUCTION_TURNAROUND_VIEWS
    from src.utils.storage import storage_manager

    db, project, scene, character, _ = project_data
    monkeypatch.setattr(storage_manager, "base_path", tmp_path / "storage")
    spec = CharacterIdentityService().build_identity_spec("Alice", "lead", project_id=project.id)
    character.appearance = spec["identity_anchor"]
    character.visual_description = json.dumps(spec)
    scene.visual_description = "Alice side profile by the office doorway"
    views = reviewed_views(character)
    CharacterTurnaroundAlbumService().freeze_album(character, views)
    db.commit()

    payload = _scene_review_payload(scene, project.id, db)

    assert "Character sheet contract" in payload["character_sheet_contract"]
    assert "view=side" in payload["character_sheet_contract"]
    assert payload["character_sheet_references"][0]["view"] == "side"
    assert payload["character_sheet_references"][0]["path"] == views["side"]
    assert payload["identity_contrast_matrix"] == {}


def test_video_review_payload_carries_identity_contrast_matrix(project_data):
    from src.services.character_identity_service import CharacterIdentityService

    db, project, scene, character, _ = project_data
    identity_service = CharacterIdentityService()
    alice_spec = identity_service.build_identity_spec("Alice", "lead", project_id=project.id)
    bob_spec = identity_service.build_identity_spec("Bob", "rival", project_id=project.id, existing_specs=[alice_spec])
    character.appearance = alice_spec["identity_anchor"]
    character.visual_description = json.dumps(alice_spec)
    db.add(Character(
        project_id=project.id,
        name="Bob",
        appearance=bob_spec["identity_anchor"],
        visual_description=json.dumps(bob_spec),
    ))
    project.script = json.dumps({"scenes": [{"scene_number": 1, "characters": ["Alice", "Bob"]}]})
    db.commit()

    payload = _scene_review_payload(scene, project.id, db)

    assert payload["identity_contrast_matrix"]["pairs"][0]["left"] == "Alice"
    assert payload["identity_contrast_matrix"]["pairs"][0]["right"] == "Bob"
    assert payload["identity_contrast_matrix"]["pairs"][0]["contrast_fields"]


def test_video_review_payload_carries_platform_aesthetic_contract(project_data):
    db, project, scene, _, _ = project_data

    payload = _scene_review_payload(scene, project.id, db)

    assert "Platform aesthetic contract" in payload["platform_aesthetic_contract"]["prompt"]
    assert "phone_readability" in payload["platform_aesthetic_contract"]["image_features"]
    assert "motion_smoothness" in payload["platform_aesthetic_contract"]["video_features"]
    assert payload["shot_aesthetic_profile"]["id"] in {
        "close_up",
        "two_shot",
        "full_body",
        "establishing",
        "prop_interaction",
        "reaction",
    }
    assert payload["shot_aesthetic_profile"]["prompt"]


def test_seed_dance_profile_reaches_video_review_payload(project_data, monkeypatch):
    db, project, scene, _, _ = project_data
    monkeypatch.setattr("src.services.visual_style_assets.settings.GENERATION_QUALITY_PROFILE", "seed_dance_reference")

    payload = _scene_review_payload(scene, project.id, db)

    contract = payload["platform_aesthetic_contract"]
    assert contract["quality_profile"] == "seed_dance_reference"
    assert "Seed Dance reference target" in contract["prompt"]
    assert "AI generated gloss" in contract["negative_prompt"]


def test_video_director_plan_turns_atomic_scene_into_motion_contract(project_data, monkeypatch):
    _, project, scene, _, _ = project_data
    # This test exercises an on-camera line. The shared fixture otherwise has Bob speaking offscreen.
    scene.character_name = "Alice"
    scene.dialogue = "你把那封信递给我。"
    scene.visual_description = "Alice reaches across the bar and takes the red letter"
    monkeypatch.setattr("src.services.video_director_service.settings.GENERATION_VIDEO_TARGET_SECONDS", 3.6)
    monkeypatch.setattr("src.services.video_director_service.settings.GENERATION_VIDEO_MODEL_FPS", 8)

    plan = get_video_director_service().plan_scene(
        scene,
        project.id,
        [{"name": "Alice", "appearance": "woman, short black hair, green jacket", "personality": "restrained but decisive"}],
    )

    assert plan.shot_role in {"action", "prop_interaction"}
    assert plan.target_duration_seconds >= 3.6
    assert plan.num_frames >= 25
    assert "Visible character identity anchors" in plan.director_prompt
    assert "performance personality: restrained but decisive" in plan.director_prompt
    assert "Spatial continuity contract" in plan.director_prompt
    assert "Shot aesthetic profile prop_interaction" in plan.director_prompt
    assert "Subject and setting:" in plan.director_prompt
    assert "Camera direction:" in plan.director_prompt
    assert "Dialogue and lip sync:" in plan.director_prompt
    assert "你把那封信递给我" in plan.director_prompt
    assert "continuous real-time motion" in plan.director_prompt
    assert "Shot aesthetic profile prop_interaction" in plan.end_frame_prompt
    assert plan.spatial_plan["shot_scale"] in {"medium shot", "medium two-shot", "wide establishing shot", "close-up"}
    assert plan.spatial_plan["character_positions"]["Alice"] == "center foreground"
    assert set(plan.spatial_plan["control_references"]) == {
        "pose_reference_prompt",
        "depth_reference_prompt",
        "camera_reference_prompt",
    }
    assert "End frame:" in plan.end_frame_prompt
    assert "identity drift" in plan.negative_prompt
    assert "disappearing prop" in plan.negative_prompt


def test_video_director_normalize_clip_uses_production_frame_contract(tmp_path, monkeypatch):
    source = tmp_path / "source.mp4"
    output = tmp_path / "normalized.mp4"
    source.write_bytes(b"video")
    director = get_video_director_service()
    commands = []

    monkeypatch.setattr("src.services.video_director_service.shutil.which", lambda _name: "ffmpeg")
    monkeypatch.setattr(director, "_probe_duration", lambda _path: 3.5)

    def fake_run(command, **_kwargs):
        commands.append(command)
        output.write_bytes(b"normalized video")
        return Mock(returncode=0)

    monkeypatch.setattr("src.services.video_director_service.subprocess.run", fake_run)

    result = director.normalize_clip(str(source), str(output), target_duration=3.6)

    assert result == str(output)
    command = commands[0]
    vf = command[command.index("-vf") + 1]
    assert "scale=768:1344:force_original_aspect_ratio=increase" in vf
    assert "crop=768:1344:(iw-ow)/2:(ih-oh)/2" in vf
    assert "setsar=1" in vf
    assert f"fps={settings.GENERATION_VIDEO_OUTPUT_FPS}" in vf
    assert "tpad=stop_mode=clone:stop_duration=0.100" in vf
    assert "format=yuv420p" in vf
    assert command[command.index("-c:v") + 1] == "libx264"
    assert command[command.index("-preset") + 1] == "slow"
    assert command[command.index("-crf") + 1] == "18"
    assert command[command.index("-movflags") + 1] == "+faststart"


def test_video_director_normalize_clip_preserves_native_audio_when_requested(tmp_path, monkeypatch):
    source = tmp_path / "source_with_audio.mp4"
    output = tmp_path / "normalized_with_audio.mp4"
    source.write_bytes(b"video")
    director = get_video_director_service()
    commands = []

    monkeypatch.setattr("src.services.video_director_service.shutil.which", lambda _name: "ffmpeg")
    monkeypatch.setattr(director, "_probe_duration", lambda _path: 3.6)

    def fake_run(command, **_kwargs):
        commands.append(command)
        output.write_bytes(b"normalized video with audio")
        return Mock(returncode=0)

    monkeypatch.setattr("src.services.video_director_service.subprocess.run", fake_run)

    assert director.normalize_clip(str(source), str(output), 3.6, preserve_audio=True) == str(output)
    command = commands[0]
    assert "-an" not in command
    assert command[command.index("-map") + 1] == "0:v:0"
    assert "0:a?" in command
    assert command[command.index("-c:a") + 1] == "aac"


def test_native_audio_per_run_override_wins_over_global_setting(monkeypatch):
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_NATIVE_AUDIO", False)

    assert _native_audio_enabled("seedance_api", True) is True
    assert _native_audio_enabled("seedance_api", False) is False
    assert _native_audio_enabled("seedance_api", None) is False
    assert _native_audio_enabled("local_comfyui", True) is False


def test_reference_audio_is_preserved_during_video_normalization():
    assert _preserve_generated_audio(
        "seedance_api", False, {"audios": ["dialogue.wav"]}
    ) is True
    assert _preserve_generated_audio(
        "seedance_api", False, {"audios": []}
    ) is False


def test_video_director_prompt_uses_turnaround_reference_contract(project_data):
    _, project, scene, _, _ = project_data

    plan = get_video_director_service().plan_scene(
        scene,
        project.id,
        [{
            "name": "Alice",
            "appearance": "woman, short black hair, green jacket",
            "turnaround_reference": {
                "view": "side",
                "path": "side.png",
                "control_prompt": "strict side profile view, nose silhouette, stable wardrobe",
            },
        }],
    )

    assert "Turnaround reference contract" in plan.director_prompt
    assert "Alice side reference locked" in plan.director_prompt
    assert "strict side profile view" in plan.director_prompt


def test_video_director_prompt_includes_identity_contrast(project_data):
    _, project, scene, _, _ = project_data
    from src.services.character_identity_service import CharacterIdentityService
    identity_service = CharacterIdentityService()
    alice_spec = identity_service.build_identity_spec("Alice", "lead", project_id=project.id)
    bob_spec = identity_service.build_identity_spec("Bob", "rival", project_id=project.id, existing_specs=[alice_spec])

    plan = get_video_director_service().plan_scene(
        scene,
        project.id,
        [
            {"name": "Alice", "appearance": alice_spec["identity_anchor"], "identity_spec": alice_spec},
            {"name": "Bob", "appearance": bob_spec["identity_anchor"], "identity_spec": bob_spec},
        ],
    )

    assert "Identity contrast contract" in plan.director_prompt
    assert "Alice must not look like Bob" in plan.director_prompt
    assert "No same-face cast" in plan.end_frame_prompt


def test_video_director_prompt_includes_project_visual_style(project_data):
    _, project, scene, _, _ = project_data
    from src.services.visual_style_assets import VisualStyleAssetService
    VisualStyleAssetService().freeze_project_style(
        project,
        [scene],
        style_prompt="consistent premium red-and-teal short drama look",
        negative_prompt="random color grade",
    )

    plan = get_video_director_service().plan_scene(
        scene,
        project.id,
        [{"name": "Alice", "appearance": "woman, short black hair, green jacket"}],
    )

    assert "consistent premium red-and-teal short drama look" in plan.director_prompt
    assert "Platform aesthetic contract" in plan.director_prompt
    assert "consistent premium red-and-teal short drama look" in plan.end_frame_prompt
    assert "Platform aesthetic contract" in plan.end_frame_prompt
    assert "random color grade" in plan.negative_prompt
    assert "plastic skin" in plan.negative_prompt


def test_composition_constraint_tracks_visible_actor_count(project_data):
    db, project, scene, _, _ = project_data
    assert "Alice is the only visible person" in _composition_constraint(scene, project.id, db)
    project.script = json.dumps({"scenes": [{"scene_number": 1, "characters": ["Alice", "Bob", "Cara"]}]})
    db.commit()
    hint = _composition_constraint(scene, project.id, db)
    assert "group layout" in hint
    assert "Alice at frame left" in hint
    assert "Bob at center" in hint
    assert "Cara at frame right" in hint


def test_complexity_constraint_is_added_to_prompt(project_data):
    db, project, scene, _, _ = project_data
    llm = Mock()
    llm.generate.return_value = json.dumps({"subject": "the character", "action": "holding a red letter",
        "setting": "office doorway", "framing": "medium shot", "lighting": "window light", "style": "cinematic",
        "needs_split": False, "reason": ""})
    compiled, _ = _prepare_prompt(scene, project.id, scene.visual_description, db, ShotPromptService(llm))

    assert "one frozen instant" in compiled.prompt
    assert _complexity_report(scene, project.id, db)["status"] == "ok"


def test_visual_style_pack_is_added_to_image_prompt(project_data):
    db, project, scene, _, _ = project_data
    from src.services.visual_style_assets import VisualStyleAssetService
    VisualStyleAssetService().freeze_project_style(
        project,
        [scene],
        style_prompt="consistent premium red-and-teal short drama look",
        negative_prompt="random color grade",
    )
    llm = Mock()
    llm.generate.return_value = json.dumps({"subject": "the character", "action": "holding a red letter",
        "setting": "office doorway", "framing": "medium shot", "lighting": "window light", "style": "cinematic",
        "needs_split": False, "reason": ""})

    compiled, _ = _prepare_prompt(scene, project.id, scene.visual_description, db, ShotPromptService(llm))

    assert "consistent premium red-and-teal short drama look" in compiled.prompt
    assert "Platform aesthetic contract" in compiled.prompt
    assert "random color grade" in compiled.negative_prompt
    assert "plastic skin" in compiled.negative_prompt


def test_visual_style_negative_prompt_edit_invalidates_cached_prompt(project_data):
    db, project, scene, _, _ = project_data
    from src.services.visual_style_assets import VisualStyleAssetService
    style_service = VisualStyleAssetService()
    style_service.freeze_project_style(
        project,
        [scene],
        style_prompt="consistent premium red-and-teal short drama look",
        negative_prompt="old random color grade",
    )
    llm = Mock()
    llm.generate.return_value = json.dumps({"subject": "the character", "action": "holding a red letter",
        "setting": "office doorway", "framing": "medium shot", "lighting": "window light", "style": "cinematic",
        "needs_split": False, "reason": ""})
    compiler = ShotPromptService(llm)
    first, _ = _prepare_prompt(scene, project.id, scene.visual_description, db, compiler)
    style_service.freeze_project_style(
        project,
        [scene],
        style_prompt="consistent premium red-and-teal short drama look",
        negative_prompt="new random color grade",
    )

    second, _ = _prepare_prompt(scene, project.id, scene.visual_description, db, compiler)

    assert "old random color grade" in first.negative_prompt
    assert "new random color grade" in second.negative_prompt
    assert second.source_hash != first.source_hash
    assert llm.generate.call_count == 2


def test_complex_shot_can_be_blocked_before_generation(project_data, monkeypatch):
    db, project, scene, _, _ = project_data
    project.script = json.dumps({"scenes": [{"scene_number": 1, "characters": ["Alice", "Bob", "Cara"]}]})
    db.add(Character(project_id=project.id, name="Bob", appearance="man, navy coat"))
    db.add(Character(project_id=project.id, name="Cara", appearance="woman, red dress"))
    scene.visual_description = "Alice enters and then sits while Bob and Cara fight as the camera pans around them"
    db.commit()
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_BLOCK_COMPLEX_SHOTS", True)

    with pytest.raises(ValueError, match="too complex"):
        _prepare_prompt(scene, project.id, scene.visual_description, db, ShotPromptService(Mock()))


def test_project_complexity_report_marks_split_scenes(project_data):
    db, project, scene, _, _ = project_data
    project.script = json.dumps({"scenes": [{"scene_number": 1, "characters": ["Alice", "Bob", "Cara"]}]})
    scene.visual_description = "Alice enters and then sits while Bob and Cara fight as the camera pans around them"
    db.commit()

    report = _project_complexity_report([scene], project.id, db)

    assert report["status"] == "needs_split"
    assert report["summary"]["needs_split"] == 1
    assert report["scenes"][0]["scene_number"] == 1


def test_prompt_is_cached_but_identity_edit_invalidates_it(project_data):
    db, project, scene, character, _ = project_data
    llm = Mock()
    llm.generate.return_value = json.dumps({"subject": "the character", "action": "holding a red letter",
        "setting": "office doorway", "framing": "medium shot", "lighting": "window light", "style": "anime",
        "needs_split": False, "reason": ""})
    compiler = ShotPromptService(llm)
    first, _ = _prepare_prompt(scene, project.id, scene.visual_description, db, compiler)
    second, _ = _prepare_prompt(scene, project.id, scene.visual_description, db, compiler)
    assert first == second
    assert llm.generate.call_count == 1
    character.appearance = "woman, short black hair, blue jacket"
    db.commit()
    third, _ = _prepare_prompt(scene, project.id, scene.visual_description, db, compiler)
    assert third.source_hash != first.source_hash
    assert third.prompt.startswith(character.appearance)
    assert llm.generate.call_count == 2


def test_review_becomes_invalid_after_media_or_story_changes(project_data):
    _, project, scene, _, _ = project_data
    from src.utils.storage import storage_manager
    path = Path("clip.mp4")
    path.write_bytes(b"first video")
    scene.video_path = str(path)
    root = storage_manager.get_project_path(project.id) / "reviews"
    write_report(root / "production_story.json", {
        "status": "passed",
        "input_hash": fingerprint(current_story(project, [scene])),
        "review": {"reviewed_scenes": [scene.scene_number]},
    })
    write_report(root / "generation.json", {
        "status": "passed",
        "input_hash": generation_signature(project, [scene]),
        "scenes": [{
            "scene_id": scene.id,
            "scene_number": scene.scene_number,
            "status": "passed",
            "report": str(root / f"scene_{scene.id}.json"),
        }],
    })
    write_report(root / f"scene_{scene.id}.json", {
        "status": "passed", "video_sha256": file_hash(path),
    })
    assert require_generation_review(project, [scene])["status"] == "passed"
    path.write_bytes(b"changed video")
    with pytest.raises(ReviewError, match="media changed"):
        require_generation_review(project, [scene])
    scene.dialogue = "A different plot"
    with pytest.raises(ReviewError, match="Story changed"):
        require_generation_review(project, [scene])


def test_prepare_generation_writes_project_complexity_report(project_data, monkeypatch):
    db, project, scene, _, Session = project_data
    import src.tasks.image_tasks as tasks
    from src.utils.storage import storage_manager
    write_report(
        storage_manager.get_project_path(project.id) / "reviews" / "production_story.json",
        {"status": "passed", "input_hash": fingerprint(current_story(project, [scene]))},
    )
    monkeypatch.setattr(tasks, "get_db", lambda: iter([Session()]))
    monkeypatch.setattr(tasks.prepare_generation_task, "update_state", Mock())

    result = tasks.prepare_generation_task.run(project.id, 1, compile_images=False)

    report = json.loads((storage_manager.get_project_path(project.id) / "reviews" / "shot_complexity.json").read_text())
    assert result["complexity"]["status"] == "passed"
    assert report["scenes"][0]["scene_number"] == scene.scene_number
    db.expire_all()


def test_prepare_generation_allows_single_shot_without_story_reviewer(project_data, monkeypatch):
    db, project, scene, _, Session = project_data
    import src.tasks.image_tasks as tasks
    from src.utils.storage import storage_manager
    monkeypatch.setattr(tasks, "get_db", lambda: iter([Session()]))
    monkeypatch.setattr(tasks.prepare_generation_task, "update_state", Mock())

    result = tasks.prepare_generation_task.run(project.id, 1, compile_images=False)

    report = json.loads((storage_manager.get_project_path(project.id) / "reviews" / "production_story.json").read_text())
    assert result["prepared"] == 1
    assert report["status"] == "passed"
    assert report["mode"] == "single_shot_smoke_test"
    assert report["review"]["reviewed_scenes"] == [scene.scene_number]
    db.expire_all()


def test_prepare_generation_blocks_complex_project_when_required(project_data, monkeypatch):
    db, project, scene, _, Session = project_data
    import src.tasks.image_tasks as tasks
    from src.utils.storage import storage_manager
    project.script = json.dumps({"scenes": [{"scene_number": 1, "characters": ["Alice", "Bob", "Cara"]}]})
    scene.visual_description = "Alice enters and then sits while Bob and Cara fight as the camera pans around them"
    db.commit()
    write_report(
        storage_manager.get_project_path(project.id) / "reviews" / "production_story.json",
        {"status": "passed", "input_hash": fingerprint(current_story(project, [scene]))},
    )
    monkeypatch.setattr(tasks, "get_db", lambda: iter([Session()]))
    monkeypatch.setattr(tasks.prepare_generation_task, "update_state", Mock())
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_BLOCK_COMPLEX_SHOTS", True)

    with pytest.raises(ValueError, match="need splitting"):
        tasks.prepare_generation_task.run(project.id, 1, compile_images=False)


def test_image_failure_is_not_replaced_by_draft_by_default(project_data, monkeypatch):
    db, project, scene, _, Session = project_data
    import src.tasks.image_tasks as tasks
    from src.services.shot_prompt_service import CompiledShot
    monkeypatch.delenv("ENABLE_DRAFT_MEDIA_FALLBACK", raising=False)
    monkeypatch.setattr(tasks, "get_db", lambda: iter([Session()]))
    monkeypatch.setattr(tasks, "_prepare_prompt", lambda *args: (CompiledShot("woman holding a letter", "blurry", "hash", 4), None))
    monkeypatch.setattr(tasks.generate_image_task, "update_state", Mock())
    provider = Mock()
    provider.generate_image.side_effect = RuntimeError("CUDA out of memory")
    monkeypatch.setattr(tasks, "get_generation_provider", lambda *args: provider)
    draft = Mock()
    monkeypatch.setattr(tasks, "get_draft_media_service", draft)
    with pytest.raises(RuntimeError, match="CUDA"):
        tasks.generate_image_task.run(scene.id, "woman holding a letter", project.id, 1)
    draft.assert_not_called()
    db.refresh(scene)
    assert scene.image_path is None


def test_composition_cannot_bypass_missing_review(project_data):
    _, project, scene, _, _ = project_data
    with pytest.raises(ReviewError, match="Missing production story"):
        require_generation_review(project, [scene])


def test_composition_rejects_incomplete_story_review_coverage(project_data):
    _, project, scene, _, _ = project_data
    from src.utils.storage import storage_manager
    root = storage_manager.get_project_path(project.id) / "reviews"
    write_report(root / "production_story.json", {
        "status": "passed",
        "input_hash": fingerprint(current_story(project, [scene])),
        "review": {"reviewed_scenes": []},
    })
    with pytest.raises(ReviewError, match="Story review does not cover every scene"):
        require_story_review(project, [scene])


def test_composition_rejects_incomplete_generation_review_coverage(project_data):
    _, project, scene, _, _ = project_data
    from src.utils.storage import storage_manager
    root = storage_manager.get_project_path(project.id) / "reviews"
    write_report(root / "production_story.json", {
        "status": "passed", "input_hash": fingerprint(current_story(project, [scene])),
    })
    write_report(root / "generation.json", {
        "status": "passed",
        "input_hash": "coverage-check-only",
        "scenes": [],
    })
    with pytest.raises(ReviewError, match="does not cover every scene"):
        require_generation_review(project, [scene])


def test_image_generation_uses_multiple_quality_candidates(tmp_path, monkeypatch):
    from PIL import Image
    from src.services.generation_provider import ImageGenerationRequest, GenerationResult

    class FakeProvider:
        name = GenerationProviderName.LOCAL_COMFYUI

        def __init__(self):
            self.requests = []

        def generate_image(self, request):
            self.requests.append(request)
            shade = 90 + len(self.requests) * 20
            Image.new("RGB", (request.width, request.height), (shade, shade, shade)).save(request.output_path)
            return GenerationResult("local_comfyui", request.output_path, "image", {})

    provider = FakeProvider()

    def fake_review(self, index, image_path, scene, prompt, reference_image=None):
        score = 4.0 + (index * 0.1)
        return {
            "index": index,
            "path": image_path,
            "status": "passed",
            "average": score,
            "review": {
                "composition": {"score": 5, "evidence": "strong framing"},
                "aesthetic_quality": {"score": 5, "evidence": "commercial lighting"},
                "visual_integrity": {"score": 5, "evidence": "clean render"},
                "facial_identity": {"score": 5, "evidence": "face matches"},
                "identity_consistency": {"score": 5, "evidence": "wardrobe stable"},
                "platform_aesthetic_scores": {
                    "skin_texture": {"score": 5, "evidence": "natural skin"},
                    "lighting_quality": {"score": 5, "evidence": "commercial lighting"},
                    "color_grade": {"score": 5, "evidence": "clean color grade"},
                    "phone_readability": {"score": 5, "evidence": "face readable"},
                    "background_separation": {"score": 5, "evidence": "clear separation"},
                    "production_polish": {"score": 5, "evidence": "premium look"},
                    "repair_artifacts_absent": {"score": 5, "evidence": "no repair scar"},
                },
            },
            "metrics": {"technical_score": score},
        }

    monkeypatch.setattr("src.tasks.image_tasks.ImageQualitySelector.review_candidate", fake_review)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_IMAGE_CANDIDATES", 3)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_IMAGE_REFINEMENT_PASSES", 0)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_IMAGE_MIN_SCORE", 0.0)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_REQUIRE_IMAGE_REVIEW", False)
    request = ImageGenerationRequest(
        prompt="cinematic short drama still",
        negative_prompt="blurry",
        output_path=str(tmp_path / "scene.png"),
        width=512,
        height=512,
        steps=28,
        cfg_scale=6.0,
        seed=123,
    )

    final_path, report = _generate_quality_candidates(
        provider,
        request,
        {"scene_number": 1, "visual_description": "A woman opens a letter"},
        reference_image=None,
    )

    assert final_path == request.output_path
    assert Path(final_path).is_file()
    assert len(provider.requests) == 3
    assert len({item.seed for item in provider.requests}) == 3
    assert report["kind"] == "image_candidate_selection"
    assert report["postprocess"]["status"] == "skipped"


def test_image_generation_reviews_postprocessed_final_image(tmp_path, monkeypatch):
    from PIL import Image
    from src.services.generation_provider import ImageGenerationRequest, GenerationResult

    class FakeProvider:
        name = GenerationProviderName.LOCAL_COMFYUI

        def generate_image(self, request):
            Image.new("RGB", (request.width, request.height), (120, 120, 120)).save(request.output_path)
            return GenerationResult("local_comfyui", request.output_path, "image", {})

    reviewed_indices = []

    def fake_review(self, index, image_path, scene, prompt, reference_image=None):
        reviewed_indices.append(index)
        return {
            "index": index,
            "path": image_path,
            "status": "passed",
            "average": 4.6,
            "review": {
                "composition": {"score": 5, "evidence": "strong framing"},
                "aesthetic_quality": {"score": 5, "evidence": "commercial lighting"},
                "visual_integrity": {"score": 5, "evidence": "clean render"},
                "facial_identity": {"score": 5, "evidence": "face matches"},
                "identity_consistency": {"score": 5, "evidence": "wardrobe stable"},
                "platform_aesthetic_scores": {
                    "skin_texture": {"score": 5, "evidence": "natural skin"},
                    "lighting_quality": {"score": 5, "evidence": "commercial lighting"},
                    "color_grade": {"score": 5, "evidence": "clean color grade"},
                    "phone_readability": {"score": 5, "evidence": "face readable"},
                    "background_separation": {"score": 5, "evidence": "clear separation"},
                    "production_polish": {"score": 5, "evidence": "premium look"},
                    "repair_artifacts_absent": {"score": 5, "evidence": "no repair scar"},
                },
                "platform_reference_scores": passed_platform_reference_scores(),
            },
            "metrics": {"technical_score": 4.6},
        }

    monkeypatch.setattr("src.tasks.image_tasks.ImageQualitySelector.review_candidate", fake_review)
    monkeypatch.setattr("src.tasks.image_tasks.ImagePostprocessor.process", lambda *args, **kwargs: {"status": "passed"})
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_IMAGE_CANDIDATES", 1)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_IMAGE_REFINEMENT_PASSES", 0)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_REQUIRE_IMAGE_REVIEW", True)
    request = ImageGenerationRequest(
        prompt="cinematic short drama still",
        negative_prompt="blurry",
        output_path=str(tmp_path / "scene.png"),
        width=512,
        height=512,
        steps=28,
        cfg_scale=6.0,
        seed=123,
    )

    _, report = _generate_quality_candidates(FakeProvider(), request, {"scene_number": 1}, None)

    assert reviewed_indices == [1, 0]
    assert report["postprocess_review"]["stage"] == "postprocess_review"
    assert report["postprocess_review"]["status"] == "passed"


def test_postprocess_review_blocks_degraded_final_image(tmp_path, monkeypatch):
    from PIL import Image
    from src.services.generation_provider import ImageGenerationRequest, GenerationResult

    class FakeProvider:
        name = GenerationProviderName.LOCAL_COMFYUI

        def generate_image(self, request):
            Image.new("RGB", (request.width, request.height), (120, 120, 120)).save(request.output_path)
            return GenerationResult("local_comfyui", request.output_path, "image", {})

    def fake_review(self, index, image_path, scene, prompt, reference_image=None):
        if index == 0:
            return {
                "index": index,
                "path": image_path,
                "status": "needs_review",
                "average": 2.0,
                "review": {
                    "composition": {"score": 4, "evidence": "usable framing"},
                    "aesthetic_quality": {"score": 2, "evidence": "plastic skin after face repair"},
                    "visual_integrity": {"score": 2, "evidence": "visible face repair scar"},
                    "facial_identity": {"score": 4, "evidence": "face mostly matches"},
                    "identity_consistency": {"score": 4, "evidence": "wardrobe stable"},
                    "issues": [],
                },
                "platform_aesthetic_gate": {
                    "status": "needs_review",
                    "low": {
                        "skin_texture": {"score": 2, "evidence": "plastic skin after face repair"},
                        "repair_artifacts_absent": {"score": 2, "evidence": "visible face repair scar"},
                    },
                },
                "metrics": {"technical_score": 2.0},
            }
        return {
            "index": index,
            "path": image_path,
            "status": "passed",
            "average": 4.6,
            "review": {
                "composition": {"score": 5, "evidence": "strong framing"},
                "aesthetic_quality": {"score": 5, "evidence": "commercial lighting"},
                "visual_integrity": {"score": 5, "evidence": "clean render"},
                "facial_identity": {"score": 5, "evidence": "face matches"},
                "identity_consistency": {"score": 5, "evidence": "wardrobe stable"},
                "platform_aesthetic_scores": {
                    "skin_texture": {"score": 5, "evidence": "natural skin"},
                    "lighting_quality": {"score": 5, "evidence": "commercial lighting"},
                    "color_grade": {"score": 5, "evidence": "clean color grade"},
                    "phone_readability": {"score": 5, "evidence": "face readable"},
                    "background_separation": {"score": 5, "evidence": "clear separation"},
                    "production_polish": {"score": 5, "evidence": "premium look"},
                    "repair_artifacts_absent": {"score": 5, "evidence": "no repair scar"},
                },
                "platform_reference_scores": passed_platform_reference_scores(),
            },
            "metrics": {"technical_score": 4.6},
        }

    monkeypatch.setattr("src.tasks.image_tasks.ImageQualitySelector.review_candidate", fake_review)
    monkeypatch.setattr("src.tasks.image_tasks.ImagePostprocessor.process", lambda *args, **kwargs: {"status": "passed"})
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_IMAGE_CANDIDATES", 1)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_IMAGE_REFINEMENT_PASSES", 0)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_REQUIRE_IMAGE_REVIEW", True)
    request = ImageGenerationRequest(
        prompt="cinematic short drama still",
        negative_prompt="blurry",
        output_path=str(tmp_path / "scene.png"),
        width=512,
        height=512,
        steps=28,
        cfg_scale=6.0,
        seed=123,
    )

    with pytest.raises(ReviewError, match="Postprocessed image failed"):
        _generate_quality_candidates(FakeProvider(), request, {"scene_number": 1}, None)

    quality_report = json.loads((tmp_path / "scene.quality.json").read_text(encoding="utf-8"))
    assert quality_report["postprocess_review"]["status"] == "needs_review"
    assert quality_report["repair_queue"][0]["action"] == "fix_workflow_profile"


def test_image_repair_action_boosts_quality_parameters(monkeypatch):
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_STEP_VARIATION", 0)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_CFG_VARIATION", 0)

    steps, cfg = _quality_parameters(
        0,
        0,
        28,
        6.0,
        repair_action="refine_prompt_composition",
    )

    assert steps == 36
    assert cfg == 5.7
    assert _repair_parameter_profile("refine_prompt_composition")["reason"] == "composition_aesthetic_repair"


def test_image_repair_action_is_recorded_in_candidate_request(tmp_path, monkeypatch):
    from PIL import Image
    from src.services.generation_provider import ImageGenerationRequest

    class FakeProvider:
        name = GenerationProviderName.LOCAL_COMFYUI

        def __init__(self):
            self.requests = []

        def generate_image(self, request):
            self.requests.append(request)
            Image.new("RGB", (request.width, request.height), (130, 130, 130)).save(request.output_path)
            return GenerationResult(
                "local_comfyui",
                request.output_path,
                "image",
                {"workflow": {"steps": 45, "cfg": 7.0, "sampler_name": "dpmpp_2m"}},
            )

    def fake_review(self, index, image_path, scene, prompt, reference_image=None):
        scene["review_prompt"] = prompt
        return {
            "index": index,
            "path": image_path,
            "status": "passed",
            "average": 4.8,
            "review": {"composition": {"score": 5, "evidence": "clean framing"}},
            "metrics": {"technical_score": 4.8},
        }

    monkeypatch.setattr("src.tasks.image_tasks.ImageQualitySelector.review_candidate", fake_review)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_IMAGE_CANDIDATES", 1)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_IMAGE_REFINEMENT_PASSES", 0)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_STEP_VARIATION", 0)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_CFG_VARIATION", 0)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_REQUIRE_IMAGE_REVIEW", False)
    request = ImageGenerationRequest(
        prompt="cinematic short drama still",
        negative_prompt="blurry",
        output_path=str(tmp_path / "scene.png"),
        width=512,
        height=512,
        steps=28,
        cfg_scale=6.0,
        seed=123,
    )
    provider = FakeProvider()

    _, report = _generate_quality_candidates(
        provider,
        request,
        {
            "scene_number": 1,
            "visual_description": "A woman opens a letter",
            "repair_action": "refine_prompt_composition",
            "shot_aesthetic_profile": {
                "id": "prop_interaction",
                "prompt": "Shot aesthetic profile prop_interaction: important prop visible",
                "negative_prompt": "disappearing prop",
                "review_focus": ["visual_integrity"],
            },
        },
        reference_image=None,
        repair_action="refine_prompt_composition",
    )

    assert provider.requests[0].steps == 36
    assert provider.requests[0].cfg_scale == 5.7
    candidate_request = report["candidates"][0]["request"]
    assert candidate_request["repair_action"] == "refine_prompt_composition"
    assert candidate_request["repair_parameter_profile"]["reason"] == "composition_aesthetic_repair"
    assert candidate_request["shot_aesthetic_profile"]["id"] == "prop_interaction"
    assert candidate_request["quality_pipeline"]["shot_profile_id"] == "prop_interaction"
    assert "hand_prop_integrity" in candidate_request["quality_pipeline"]["stages"]
    assert "composition_vlm_review" in candidate_request["quality_pipeline"]["stages"]
    assert "important prop visible" in provider.requests[0].prompt
    assert "firm hand-object contact" in provider.requests[0].prompt
    assert "disappearing prop" in provider.requests[0].negative_prompt
    assert report["candidates"][0]["scene"]["scene_number"] == 1
    assert report["candidates"][0]["scene"]["repair_action"] == "refine_prompt_composition"
    assert report["candidates"][0]["scene"]["shot_aesthetic_profile"]["id"] == "prop_interaction"
    assert report["candidates"][0]["scene"]["quality_pipeline"]["repair_action"] == "refine_prompt_composition"
    assert report["candidates"][0]["provider_metadata"]["workflow"]["steps"] == 45
    assert report["candidates"][0]["provider_metadata"]["workflow"]["sampler_name"] == "dpmpp_2m"


def test_image_repair_generation_expands_quality_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "GENERATION_QUALITY_PROFILE", 'high_quality')
    monkeypatch.setattr(settings, "GENERATION_IMAGE_DEDUP_ENABLED", True)
    monkeypatch.setattr(settings, "GENERATION_IMAGE_MAX_ATTEMPT_MULTIPLIER", 2.0)
    from PIL import Image
    from src.services.generation_provider import ImageGenerationRequest

    class FakeProvider:
        name = GenerationProviderName.LOCAL_COMFYUI

        def __init__(self):
            self.requests = []

        def generate_image(self, request):
            self.requests.append(request)
            Image.new("RGB", (request.width, request.height), (120, 120, 120)).save(request.output_path)
            return GenerationResult("local_comfyui", request.output_path, "image", {})

    def fake_review(self, index, image_path, scene, prompt, reference_image=None):
        return {
            "index": index,
            "path": image_path,
            "status": "passed",
            "average": 4.6,
            "review": {"composition": {"score": 5, "evidence": "clean framing"}},
            "metrics": {"technical_score": 4.6},
        }

    monkeypatch.setattr("src.tasks.image_tasks.ImageQualitySelector.review_candidate", fake_review)
    monkeypatch.setattr("src.services.generation_quality_policy.settings.GENERATION_IMAGE_CANDIDATES", 2)
    monkeypatch.setattr("src.services.generation_quality_policy.settings.GENERATION_IMAGE_REFINEMENT_PASSES", 0)
    monkeypatch.setattr("src.services.generation_quality_policy.settings.GENERATION_MAX_IMAGE_CANDIDATES", 6)
    monkeypatch.setattr("src.services.generation_quality_policy.settings.GENERATION_REPAIR_IMAGE_CANDIDATE_MULTIPLIER", 2.0)
    monkeypatch.setattr("src.services.generation_quality_policy.settings.GENERATION_REPAIR_EXTRA_REFINEMENT_PASSES", 0)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_REQUIRE_IMAGE_REVIEW", False)

    request = ImageGenerationRequest(
        prompt="short drama still",
        negative_prompt="blurry",
        output_path=str(tmp_path / "scene.png"),
        width=512,
        height=512,
        steps=28,
        cfg_scale=6.0,
        seed=123,
    )
    provider = FakeProvider()

    _, report = _generate_quality_candidates(
        provider,
        request,
        {"scene_number": 1},
        reference_image=None,
        repair_action="regenerate_keyframe_with_identity_lock",
    )

    # All attempts have identical pixels. Only the first reaches the reviewer.
    assert report["quality_budget"]["candidate_count"] == 6
    assert report["search"]["generated_candidates"] == len(provider.requests) == 12
    assert report["search"]["duplicate_candidates"] == 11
    assert report["search"]["reviewed_candidates"] == 1
    assert report["quality_budget"]["reason"] == "repair_generation_budget"
    assert report["quality_budget"]["action_profile"] == "identity_lock"
    assert report["candidates"][0]["request"]["quality_budget"]["repair_action"] == "regenerate_keyframe_with_identity_lock"


def test_video_generation_selects_best_reviewed_candidate(project_data, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "GENERATION_MAX_VIDEO_CANDIDATES", 2)
    monkeypatch.setattr(settings, "GENERATION_QUALITY_PROFILE", 'high_quality')
    db, project, scene, _, _ = project_data
    scene.image_path = str(tmp_path / "source.png")
    Path(scene.image_path).write_bytes(b"image")
    db.commit()

    class FakeSVD:
        def __init__(self):
            self.requests = []

        def generate_video(self, **kwargs):
            self.requests.append(kwargs)
            Path(kwargs["output_path"]).write_bytes(f"video-{len(self.requests)}".encode())
            return kwargs["output_path"]

    class FakeReviewService:
        def review_video(self, _video, payload, _report_path, _reference=None):
            if payload["candidate_index"] == 1:
                return {"status": "needs_review", "average": 2.8}
            return {
                "status": "passed",
                "average": 4.7,
                "batches": [{
                    "review": {
                        "facial_identity": {"score": 5, "evidence": "identity matches reference"},
                        "identity_consistency": {"score": 5, "evidence": "identity remains stable"},
                        "temporal_consistency": {"score": 5, "evidence": "motion remains temporally stable"},
                        "video_aesthetic_scores": passed_video_aesthetic_scores(),
                        "platform_reference_scores": passed_platform_reference_scores(),
                        "video_performance_scores": {
                            **passed_video_performance_scores(),
                            "visible_mouth_articulation": {"score": 5, "evidence": "visible articulation stays clear"},
                            "speech_timing": {"score": 5, "evidence": "speech follows the dialogue beat"},
                        },
                        "video_performance_gate": {
                            "status": "passed",
                            "average": 5.0,
                            "min_score": 5.0,
                            "low": {},
                            "missing": [],
                        },
                    }
                }],
            }

    fake_svd = FakeSVD()
    monkeypatch.setattr("src.tasks.video_tasks.GenerationReviewService", FakeReviewService)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_CANDIDATES", 2)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)
    monkeypatch.setattr(
        "src.tasks.video_tasks.video_candidate_metrics",
        lambda path: {"status": "available", "path": str(path), "technical_score": 4.5},
    )

    shot_plan = VideoShotPlan(
        shot_role="prop_interaction",
        action_intensity="medium",
        target_duration_seconds=3.6,
        fps=8,
        num_frames=29,
        motion_bucket_id=118,
        noise_aug_strength=0.018,
        director_prompt="directed short-drama prop handoff",
        end_frame_prompt="end frame after the prop handoff",
        negative_prompt="identity drift",
        notes=["test"],
    )

    final_path, report = _generate_quality_video_candidates(
        fake_svd, scene, project.id, str(tmp_path / "scene.mp4"), db,
        num_frames=29, fps=8, motion_bucket_id=118, noise_aug_strength=0.018, shot_plan=shot_plan,
    )

    assert Path(final_path).read_bytes() == b"video-2"
    assert report["status"] == "passed"
    assert report["selected_average"] == 4.7
    assert report["candidates"][0]["shot_plan"]["shot_role"] == "prop_interaction"
    assert report["candidates"][0]["scene"]["scene_number"] == scene.scene_number
    assert report["candidates"][0]["request"]["num_frames"] == 29
    assert report["candidates"][0]["request"]["fps"] == 8
    assert report["candidates"][0]["request"]["motion_bucket_id"] == report["candidates"][0]["motion_bucket_id"]
    assert report["candidates"][0]["request"]["noise_aug_strength"] == report["candidates"][0]["noise_aug_strength"]
    assert [candidate["index"] for candidate in report["candidates"]] == [2, 1]
    assert fake_svd.requests[0]["motion_bucket_id"] != fake_svd.requests[1]["motion_bucket_id"]


def test_video_selection_prefers_identity_safe_candidate(project_data, tmp_path, monkeypatch):
    db, project, scene, _, _ = project_data
    scene.image_path = str(tmp_path / "source.png")
    Path(scene.image_path).write_bytes(b"image")
    db.commit()

    class FakeSVD:
        def generate_video(self, **kwargs):
            Path(kwargs["output_path"]).write_bytes(f"video-{kwargs['output_path']}".encode())
            return kwargs["output_path"]

    class FakeReviewService:
        def review_video(self, _video, payload, _report_path, _reference=None):
            if payload["candidate_index"] == 1:
                return {
                    "status": "passed",
                    "average": 4.9,
                    "batches": [{
                        "review": {
                            "story_match": {"score": 5, "evidence": "scene matches"},
                            "composition": {"score": 5, "evidence": "strong framing"},
                            "aesthetic_quality": {"score": 5, "evidence": "commercial lighting"},
                            "visual_integrity": {"score": 5, "evidence": "clean render"},
                            "facial_identity": {"score": 2, "evidence": "face drift"},
                            "identity_consistency": {"score": 5, "evidence": "wardrobe stable"},
                            "temporal_consistency": {"score": 5, "evidence": "motion stable"},
                            "video_aesthetic_scores": passed_video_aesthetic_scores(),
                            "platform_reference_scores": passed_platform_reference_scores(),
                        }
                    }],
                }
            return {
                "status": "passed",
                "average": 4.3,
                "batches": [{
                        "review": {
                            "story_match": {"score": 5, "evidence": "scene matches"},
                            "composition": {"score": 5, "evidence": "strong framing"},
                            "aesthetic_quality": {"score": 5, "evidence": "commercial lighting"},
                            "visual_integrity": {"score": 5, "evidence": "clean render"},
                            "facial_identity": {"score": 4, "evidence": "face matches"},
                            "identity_consistency": {"score": 4, "evidence": "identity stable"},
                            "temporal_consistency": {"score": 4, "evidence": "motion stable"},
                            "video_aesthetic_scores": passed_video_aesthetic_scores(),
                            "platform_reference_scores": passed_platform_reference_scores(),
                    }
                }],
            }

    monkeypatch.setattr("src.tasks.video_tasks.GenerationReviewService", FakeReviewService)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_CANDIDATES", 2)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_IDENTITY_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_TEMPORAL_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)
    monkeypatch.setattr(
        "src.tasks.video_tasks.video_candidate_metrics",
        lambda path: {"status": "available", "path": str(path), "technical_score": 4.5},
    )

    final_path, report = _generate_quality_video_candidates(
        FakeSVD(), scene, project.id, str(tmp_path / "scene.mp4"), db,
        num_frames=16, fps=8, motion_bucket_id=127, noise_aug_strength=0.02,
    )

    assert report["status"] == "passed"
    assert report["candidates"][0]["index"] == 2
    assert report["selected_gate_scores"] == {
        "facial_identity": 4.0,
        "identity_consistency": 4.0,
        "temporal_consistency": 4.0,
    }
    assert Path(final_path).read_bytes() == Path(report["selected_path"]).read_bytes()


def test_required_video_review_blocks_low_identity_scores(project_data, tmp_path, monkeypatch):
    db, project, scene, _, _ = project_data
    scene.image_path = str(tmp_path / "source.png")
    Path(scene.image_path).write_bytes(b"image")
    db.commit()

    class FakeSVD:
        def generate_video(self, **kwargs):
            Path(kwargs["output_path"]).write_bytes(b"identity-drift")
            return kwargs["output_path"]

    class FakeReviewService:
        def review_video(self, *_args, **_kwargs):
            return {
                "status": "passed",
                "average": 4.8,
                "batches": [{
                    "review": {
                        "facial_identity": {"score": 2, "evidence": "face drift"},
                        "identity_consistency": {"score": 3, "evidence": "same-face issue"},
                        "temporal_consistency": {"score": 4, "evidence": "motion stable"},
                    }
                }],
            }

    output = tmp_path / "scene.mp4"
    monkeypatch.setattr("src.tasks.video_tasks.GenerationReviewService", FakeReviewService)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_CANDIDATES", 1)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_REFINEMENT_PASSES", 1)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_IDENTITY_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_TEMPORAL_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)

    with pytest.raises(ReviewError, match="failed quality gate"):
        _generate_quality_video_candidates(
            FakeSVD(), scene, project.id, str(output), db,
            num_frames=16, fps=8, motion_bucket_id=127, noise_aug_strength=0.02,
        )

    report = json.loads(output.with_suffix(".quality.json").read_text(encoding="utf-8"))
    assert report["status"] == "needs_review"
    assert report["selected_gate_scores"]["facial_identity"] == 2.0


def test_required_video_review_blocks_low_platform_score(project_data, tmp_path, monkeypatch):
    db, project, scene, _, _ = project_data
    scene.image_path = str(tmp_path / "source.png")
    Path(scene.image_path).write_bytes(b"image")
    db.commit()

    class FakeSVD:
        def generate_video(self, **kwargs):
            Path(kwargs["output_path"]).write_bytes(b"cheap-filter-video")
            return kwargs["output_path"]

    class FakeReviewService:
        def review_video(self, *_args, **_kwargs):
            return {
                "status": "passed",
                "average": 4.6,
                "batches": [{
                    "review": {
                        "story_match": {"score": 5, "evidence": "scene matches"},
                        "composition": {"score": 4, "evidence": "framing is usable"},
                        "aesthetic_quality": {"score": 0, "evidence": "cheap filter look and plastic skin"},
                        "visual_integrity": {"score": 3, "evidence": "visible repair scar"},
                        "facial_identity": {"score": 5, "evidence": "face matches"},
                        "identity_consistency": {"score": 5, "evidence": "wardrobe stable"},
                        "temporal_consistency": {"score": 5, "evidence": "motion stable"},
                    }
                }],
            }

    output = tmp_path / "scene.mp4"
    monkeypatch.setattr("src.tasks.video_tasks.GenerationReviewService", FakeReviewService)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_CANDIDATES", 1)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_REFINEMENT_PASSES", 0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_PLATFORM_MIN_SCORE", 4.1)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)
    monkeypatch.setattr(
        "src.tasks.video_tasks.video_candidate_metrics",
        lambda path: {"status": "available", "path": str(path), "technical_score": 4.5},
    )

    with pytest.raises(ReviewError, match="platform score"):
        _generate_quality_video_candidates(
            FakeSVD(), scene, project.id, str(output), db,
            num_frames=16, fps=8, motion_bucket_id=127, noise_aug_strength=0.02,
        )

    report = json.loads(output.with_suffix(".quality.json").read_text(encoding="utf-8"))
    assert report["status"] == "needs_review"
    assert report["selected_platform_score"] < 4.1
    assert report["repair_queue"][0]["action"] == "refine_video_commercial_aesthetic"


def test_video_selection_uses_aesthetic_breakdown(project_data, tmp_path, monkeypatch):
    db, project, scene, _, _ = project_data
    scene.image_path = str(tmp_path / "source.png")
    Path(scene.image_path).write_bytes(b"image")
    db.commit()

    class FakeSVD:
        def generate_video(self, **kwargs):
            Path(kwargs["output_path"]).write_bytes(f"video-{kwargs['output_path']}".encode())
            return kwargs["output_path"]

    low_breakdown = {
        "skin_texture_stability": {"score": 4, "evidence": "skin remains stable"},
        "lighting_consistency": {"score": 1, "evidence": "light jumps"},
        "color_grade_consistency": {"score": 4, "evidence": "color stable"},
        "phone_readability": {"score": 4, "evidence": "face readable"},
        "motion_smoothness": {"score": 2, "evidence": "stutter"},
        "background_stability": {"score": 4, "evidence": "background stable"},
        "artifact_absence": {"score": 2, "evidence": "repair scar flickers"},
    }
    high_breakdown = {
        feature: {"score": 4, "evidence": "sampled video frames satisfy this feature"}
        for feature in low_breakdown
    }

    class FakeReviewService:
        def review_video(self, _video, payload, _report_path, _reference=None):
            review = {
                "story_match": {"score": 5, "evidence": "scene matches"},
                "composition": {"score": 5, "evidence": "strong framing"},
                "aesthetic_quality": {"score": 5, "evidence": "commercial lighting"},
                "visual_integrity": {"score": 5, "evidence": "clean render"},
                "facial_identity": {"score": 5, "evidence": "face matches"},
                "identity_consistency": {"score": 5, "evidence": "wardrobe stable"},
                "temporal_consistency": {"score": 5, "evidence": "motion stable"},
                "video_aesthetic_scores": low_breakdown if payload["candidate_index"] == 1 else high_breakdown,
                "platform_reference_scores": passed_platform_reference_scores(),
            }
            return {"status": "passed", "average": 4.8 if payload["candidate_index"] == 1 else 4.2, "batches": [{"review": review}]}

    monkeypatch.setattr("src.tasks.video_tasks.GenerationReviewService", FakeReviewService)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_CANDIDATES", 2)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_PLATFORM_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_AESTHETIC_FEATURE_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)
    monkeypatch.setattr(
        "src.tasks.video_tasks.video_candidate_metrics",
        lambda path: {"status": "available", "path": str(path), "technical_score": 4.5},
    )

    _, report = _generate_quality_video_candidates(
        FakeSVD(), scene, project.id, str(tmp_path / "scene.mp4"), db,
        num_frames=16, fps=8, motion_bucket_id=127, noise_aug_strength=0.02,
    )

    assert report["status"] == "passed"
    assert report["candidates"][0]["index"] == 2
    assert report["candidates"][1]["video_aesthetic_gate"]["status"] == "needs_review"
    assert set(report["candidates"][1]["video_aesthetic_gate"]["low"]) == {
        "lighting_consistency",
        "motion_smoothness",
        "artifact_absence",
    }


def test_video_selection_prefers_character_distinctiveness(project_data, tmp_path, monkeypatch):
    db, project, scene, _, _ = project_data
    scene.image_path = str(tmp_path / "source.png")
    scene.visual_description = "Alice and Bob argue in a premium office doorway"
    project.script = json.dumps({
        "scenes": [{"scene_number": scene.scene_number, "characters": ["Alice", "Bob"]}]
    })
    from src.database.models import Character
    from src.services.character_identity_service import CharacterIdentityService
    identity_service = CharacterIdentityService()
    alice = identity_service.build_identity_spec("Alice", "lead", project_id=project.id)
    bob = identity_service.build_identity_spec("Bob", "rival", project_id=project.id, existing_specs=[alice])
    db.add(Character(project_id=project.id, name="Alice", appearance=alice["identity_anchor"], visual_description=json.dumps(alice)))
    db.add(Character(project_id=project.id, name="Bob", appearance=bob["identity_anchor"], visual_description=json.dumps(bob)))
    Path(scene.image_path).write_bytes(b"image")
    db.commit()

    class FakeSVD:
        def generate_video(self, **kwargs):
            marker = b"same-face-video" if kwargs["output_path"].endswith("candidate_01.mp4") else b"distinct-video"
            Path(kwargs["output_path"]).write_bytes(marker)
            return kwargs["output_path"]

    weak_distinctiveness = {
        "face_geometry_separation": {"score": 2, "evidence": "copied facial geometry"},
        "hair_separation": {"score": 4, "evidence": "hair mostly separate"},
        "wardrobe_separation": {"score": 4, "evidence": "wardrobe mostly separate"},
        "role_readability": {"score": 3, "evidence": "roles are unclear during motion"},
        "no_same_face_casting": {"score": 2, "evidence": "same-face casting between Alice and Bob"},
    }
    strong_distinctiveness = {
        feature: {"score": 4, "evidence": "characters remain visually distinct"}
        for feature in weak_distinctiveness
    }
    video_aesthetic_scores = {
        "skin_texture_stability": {"score": 4, "evidence": "skin remains stable"},
        "lighting_consistency": {"score": 4, "evidence": "lighting stable"},
        "color_grade_consistency": {"score": 4, "evidence": "color stable"},
        "phone_readability": {"score": 4, "evidence": "faces readable"},
        "motion_smoothness": {"score": 4, "evidence": "motion smooth"},
        "background_stability": {"score": 4, "evidence": "background stable"},
        "artifact_absence": {"score": 4, "evidence": "no artifacts"},
    }

    class FakeReviewService:
        def review_video(self, _video, payload, _report_path, _reference=None):
            assert payload["visible_characters"]
            assert payload["identity_contrast_matrix"]["pairs"]
            review = {
                "story_match": {"score": 5, "evidence": "scene matches"},
                "composition": {"score": 5, "evidence": "strong framing"},
                "aesthetic_quality": {"score": 5, "evidence": "commercial lighting"},
                "visual_integrity": {"score": 5, "evidence": "clean render"},
                "facial_identity": {"score": 5, "evidence": "faces match across sampled frames"},
                "identity_consistency": {"score": 5, "evidence": "wardrobe stable"},
                "temporal_consistency": {"score": 5, "evidence": "motion stable"},
                "video_aesthetic_scores": video_aesthetic_scores,
                "platform_reference_scores": passed_platform_reference_scores(),
                "character_distinctiveness_scores": (
                    weak_distinctiveness if payload["candidate_index"] == 1 else strong_distinctiveness
                ),
            }
            return {"status": "passed", "average": 4.9 if payload["candidate_index"] == 1 else 4.3, "batches": [{"review": review}]}

    monkeypatch.setattr("src.tasks.video_tasks.GenerationReviewService", FakeReviewService)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_CANDIDATES", 2)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_PLATFORM_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_CHARACTER_DISTINCTIVENESS_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)
    monkeypatch.setattr(
        "src.tasks.video_tasks.video_candidate_metrics",
        lambda path: {"status": "available", "path": str(path), "technical_score": 4.5},
    )

    final_path, report = _generate_quality_video_candidates(
        FakeSVD(), scene, project.id, str(tmp_path / "scene.mp4"), db,
        num_frames=16, fps=8, motion_bucket_id=127, noise_aug_strength=0.02,
    )

    assert Path(final_path).read_bytes() == b"distinct-video"
    assert report["status"] == "passed"
    assert report["candidates"][0]["index"] == 2
    assert report["selected_character_distinctiveness_gate"]["status"] == "passed"
    assert report["candidates"][1]["character_distinctiveness_gate"]["status"] == "needs_review"
    assert report["candidates"][1]["scene"]["identity_contrast_matrix"]["pairs"]


def test_video_selection_uses_technical_score_when_review_scores_tie(tmp_path, monkeypatch):
    weak = tmp_path / "weak.mp4"
    strong = tmp_path / "strong.mp4"
    weak.write_bytes(b"weak")
    strong.write_bytes(b"strong")

    def fake_metrics(path):
        score = 4.8 if Path(path).name == "strong.mp4" else 2.2
        return {
            "status": "available",
            "path": str(path),
            "technical_score": score,
            "motion_energy": 8.0 if score > 4 else 1.0,
            "sharpness": 90.0 if score > 4 else 5.0,
        }

    monkeypatch.setattr("src.tasks.video_tasks.video_candidate_metrics", fake_metrics)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", False)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_PLATFORM_MIN_SCORE", 4.0)

    final_path, report = _select_best_video_candidate(
        [
            {"index": 1, "path": str(weak), "status": "passed", "average": 4.4, "platform_score": 4.4},
            {"index": 2, "path": str(strong), "status": "passed", "average": 4.4, "platform_score": 4.4},
        ],
        str(tmp_path / "final.mp4"),
        tmp_path / "final.quality.json",
    )

    assert Path(final_path).read_bytes() == b"strong"
    assert report["status"] == "passed"
    assert report["candidates"][0]["index"] == 2
    assert report["selected_technical_score"] == 4.8
    assert report["selected_selection_score"] > report["candidates"][1]["selection_score"]
    assert set(report["candidates"][0]["selection_components"]) == {
        "platform", "review_average", "technical", "character_distinctiveness",
        "performance", "aesthetic", "platform_reference", "critical_floor",
    }


def test_video_selection_prefers_measured_cross_shot_continuity_on_tie(tmp_path, monkeypatch):
    weaker = tmp_path / "weaker.mp4"
    stronger = tmp_path / "stronger.mp4"
    weaker.write_bytes(b"weaker")
    stronger.write_bytes(b"stronger")
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", False)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_PLATFORM_MIN_SCORE", 4.0)

    def candidate(index, path, continuity_score):
        return {
            "index": index,
            "path": str(path),
            "status": "passed",
            "average": 4.5,
            "platform_score": 4.5,
            "technical_score": 4.5,
            "technical_metrics": {
                "status": "available",
                "technical_score": 4.5,
                "continuity_reference": {"status": "available", "score": continuity_score},
            },
        }

    final_path, report = _select_best_video_candidate(
        [candidate(1, weaker, 1.6), candidate(2, stronger, 4.4)],
        str(tmp_path / "final.mp4"),
        tmp_path / "final.quality.json",
    )

    assert Path(final_path).read_bytes() == b"stronger"
    assert report["candidates"][0]["index"] == 2
    assert report["candidates"][0]["technical_metrics"]["continuity_reference"]["score"] == 4.4


def test_video_selection_rejects_candidate_below_technical_floor(tmp_path, monkeypatch):
    candidate_path = tmp_path / "static.mp4"
    candidate_path.write_bytes(b"static")
    monkeypatch.setattr(
        "src.tasks.video_tasks.video_candidate_metrics",
        lambda _path: {"status": "available", "technical_score": 2.1, "motion_energy": 0.1},
    )
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_PLATFORM_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_TECHNICAL_MIN_SCORE", 3.0)

    with pytest.raises(ReviewError, match="technical score"):
        _select_best_video_candidate(
            [{
                "index": 1,
                "path": str(candidate_path),
                "status": "passed",
                "average": 4.8,
                "platform_score": 4.8,
                "gate_scores": {
                    "facial_identity": 5.0,
                    "identity_consistency": 5.0,
                    "temporal_consistency": 5.0,
                },
            }],
            str(tmp_path / "final.mp4"),
            tmp_path / "quality.json",
        )


def test_video_selection_rejects_candidate_with_unavailable_technical_evidence(tmp_path, monkeypatch):
    candidate_path = tmp_path / "unreadable.mp4"
    candidate_path.write_bytes(b"not-a-video")
    monkeypatch.setattr(
        "src.tasks.video_tasks.video_candidate_metrics",
        lambda _path: {"status": "unavailable", "technical_score": None, "error": "invalid media"},
    )
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)

    with pytest.raises(ReviewError, match="technical metrics are unavailable"):
        _select_best_video_candidate(
            [{
                "index": 1,
                "path": str(candidate_path),
                "status": "passed",
                "average": 4.8,
                "platform_score": 4.8,
                "gate_scores": {
                    "facial_identity": 5.0,
                    "identity_consistency": 5.0,
                    "temporal_consistency": 5.0,
                },
            }],
            str(tmp_path / "final.mp4"),
            tmp_path / "quality.json",
        )


def test_required_video_review_blocks_low_scoring_candidates(project_data, tmp_path, monkeypatch):
    db, project, scene, _, _ = project_data
    scene.image_path = str(tmp_path / "source.png")
    Path(scene.image_path).write_bytes(b"image")
    db.commit()

    class FakeSVD:
        def generate_video(self, **kwargs):
            Path(kwargs["output_path"]).write_bytes(b"bad-video")
            return kwargs["output_path"]

    class FakeReviewService:
        def review_video(self, *_args, **_kwargs):
            return {"status": "needs_review", "average": 2.0}

    output = tmp_path / "scene.mp4"
    monkeypatch.setattr("src.tasks.video_tasks.GenerationReviewService", FakeReviewService)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_CANDIDATES", 1)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)

    with pytest.raises(ReviewError, match="Video candidates failed quality gate"):
        _generate_quality_video_candidates(
            FakeSVD(), scene, project.id, str(output), db,
            num_frames=16, fps=8, motion_bucket_id=127, noise_aug_strength=0.02,
        )

    assert not output.exists()
    assert output.with_suffix(".quality.json").is_file()
    report = json.loads(output.with_suffix(".quality.json").read_text(encoding="utf-8"))
    assert report["repair_queue"]
    assert report["repair_queue"][0]["action"] in {"manual_review", "lower_motion_and_regenerate_video"}
    assert report["repair_queue"][0]["scene_number"] == scene.scene_number


def test_pending_comfy_job_does_not_start_another_candidate(project_data, tmp_path, monkeypatch):
    from src.services.comfyui_service import ComfyUIRecoverableWaitTimeout

    db, project, scene, _, _ = project_data
    scene.image_path = str(tmp_path / "source.png")
    Path(scene.image_path).write_bytes(b"image")
    db.commit()
    generator = Mock()
    generator.generate_video.side_effect = ComfyUIRecoverableWaitTimeout("pending", prompt_id="job-1")
    monkeypatch.setattr("src.tasks.video_tasks.release_generation_resources", lambda *_args: None)
    monkeypatch.setattr("src.services.svd_service.cleanup_svd_service", lambda: None)
    with pytest.raises(ComfyUIRecoverableWaitTimeout):
        _generate_quality_video_candidates(
            generator, scene, project.id, str(tmp_path / "final.mp4"), db,
            num_frames=16, fps=8, motion_bucket_id=127, noise_aug_strength=0.02,
        )
    generator.generate_video.assert_called_once()


@pytest.mark.parametrize("deduplicate", [False, True])
def test_video_generation_blocks_when_all_candidate_reviews_error_even_if_review_not_required(
    project_data, tmp_path, monkeypatch, deduplicate,
):
    db, project, scene, _, _ = project_data
    scene.image_path = str(tmp_path / "source.png")
    Path(scene.image_path).write_bytes(b"image")
    db.commit()

    class FakeSVD:
        def generate_video(self, **kwargs):
            Path(kwargs["output_path"]).write_bytes(b"unreviewed-video")
            return kwargs["output_path"]

    class FakeReviewService:
        def review_video(self, *_args, **_kwargs):
            return {"status": "error", "average": 0, "error": "review service unavailable"}

    output = tmp_path / "scene.mp4"
    monkeypatch.setattr("src.tasks.video_tasks.GenerationReviewService", FakeReviewService)
    monkeypatch.setattr("src.tasks.video_tasks.video_quality_budget", lambda *_: QualityBudget(2, 0, 2, "test"))
    monkeypatch.setattr(settings, "GENERATION_VIDEO_DEDUP_ENABLED", deduplicate)
    monkeypatch.setattr(settings, "GENERATION_VIDEO_MAX_ATTEMPT_MULTIPLIER", 1)
    monkeypatch.setattr("src.tasks.video_tasks.video_candidate_metrics", lambda _: {"status": "available"})
    monkeypatch.setattr("src.tasks.video_tasks.video_metrics_are_near_duplicate", lambda *_a, **_k: (True, 0.0))
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", False)

    with pytest.raises(ReviewError, match="All video candidate reviews failed"):
        _generate_quality_video_candidates(
            FakeSVD(), scene, project.id, str(output), db,
            num_frames=16, fps=8, motion_bucket_id=127, noise_aug_strength=0.02,
        )

    assert not output.exists()
    report = json.loads(output.with_suffix(".quality.json").read_text(encoding="utf-8"))
    assert report["status"] == "review_unavailable"
    assert report["repair_queue"]
    assert "promoted_path" not in report
    if deduplicate:
        assert sorted(c["status"] for c in report["candidates"]) == ["duplicate", "error"]
        assert report["quality_budget"]["duplicate_candidates"] == 1
        assert not report.get("selected_path")


@pytest.mark.parametrize("skipped", ["error", "duplicate", None, "unknown"])
def test_only_reviewed_video_can_be_a_draft_even_if_its_score_is_lower(tmp_path, monkeypatch, skipped):
    monkeypatch.setattr(settings, "GENERATION_REQUIRE_VIDEO_REVIEW", False)
    bad, good = tmp_path / "unreviewed.mp4", tmp_path / "reviewed.mp4"
    bad.write_bytes(b"unreviewed")
    good.write_bytes(b"reviewed draft")
    candidates = [
        {"index": 1, "status": skipped, "average": 5, "platform_score": 5, "path": str(bad),
         "technical_metrics": {"status": "available", "technical_score": 5}},
        {"index": 2, "status": "needs_review", "average": 1, "path": str(good),
         "technical_metrics": {"status": "available", "technical_score": 1}},
    ]
    out = tmp_path / "out.mp4"
    _, report = _select_best_video_candidate(candidates, str(out), tmp_path / "report.json")
    assert out.read_bytes() == b"reviewed draft"
    assert report["status"] == "needs_review" and report["selected_path"] == str(good)
    assert [row["index"] for row in report["candidates"]] == [2, 1]


def test_video_refinement_pass_reduces_motion_after_low_score(project_data, tmp_path, monkeypatch):
    db, project, scene, _, _ = project_data
    scene.image_path = str(tmp_path / "source.png")
    Path(scene.image_path).write_bytes(b"image")
    db.commit()

    class FakeSVD:
        def __init__(self):
            self.requests = []

        def generate_video(self, **kwargs):
            self.requests.append(kwargs)
            Path(kwargs["output_path"]).write_bytes(f"video-{len(self.requests)}".encode())
            return kwargs["output_path"]

    class FakeReviewService:
        def review_video(self, _video, payload, _report_path, _reference=None):
            if payload["refinement_pass"] == 0:
                return {"status": "needs_review", "average": 2.5}
            return {
                "status": "passed",
                "average": 4.5,
                "batches": [{
                    "review": {
                        "facial_identity": {"score": 5, "evidence": "identity matches reference"},
                        "identity_consistency": {"score": 5, "evidence": "identity remains stable"},
                        "temporal_consistency": {"score": 5, "evidence": "motion remains temporally stable"},
                        "video_aesthetic_scores": passed_video_aesthetic_scores(),
                        "platform_reference_scores": passed_platform_reference_scores(),
                    }
                }],
            }

    fake_svd = FakeSVD()
    monkeypatch.setattr("src.tasks.video_tasks.GenerationReviewService", FakeReviewService)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_CANDIDATES", 1)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_REFINEMENT_PASSES", 1)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)
    monkeypatch.setattr(
        "src.tasks.video_tasks.video_candidate_metrics",
        lambda path: {"status": "available", "path": str(path), "technical_score": 4.5},
    )

    final_path, report = _generate_quality_video_candidates(
        fake_svd, scene, project.id, str(tmp_path / "scene.mp4"), db,
        num_frames=16, fps=8, motion_bucket_id=150, noise_aug_strength=0.05,
    )

    assert Path(final_path).read_bytes() == b"video-2"
    assert len(fake_svd.requests) == 2
    assert fake_svd.requests[1]["motion_bucket_id"] < fake_svd.requests[0]["motion_bucket_id"]
    assert fake_svd.requests[1]["noise_aug_strength"] < fake_svd.requests[0]["noise_aug_strength"]
    assert report["candidates"][0]["pass"] == 1
    assert report["status"] == "passed"


def test_video_repair_action_from_candidates_promotes_motion_repair():
    action = _video_repair_action_from_candidates([
        {
            "average": 2.2,
            "status": "needs_review",
            "scene": {"scene_number": 1},
            "video_aesthetic_gate": {
                "low": {
                    "motion_smoothness": {"score": 2, "evidence": "stutter and camera jump"},
                    "artifact_absence": {"score": 2, "evidence": "repair scar flickers"},
                }
            },
        }
    ])

    assert action == "lower_motion_and_regenerate_video"


def test_video_repair_action_from_candidates_promotes_static_motion_repair():
    action = _video_repair_action_from_candidates([
        {
            "average": 2.8,
            "status": "needs_review",
            "scene": {"scene_number": 1},
            "technical_metrics": {
                "technical_score": 2.4,
                "motion_energy": 0.3,
                "sharpness": 42.0,
                "brightness": 128.0,
                "brightness_variance": 20.0,
            },
        }
    ])

    assert action == "increase_motion_and_regenerate_video"


def test_video_repair_action_promotes_video_aesthetic_repairs():
    action = _video_repair_action_from_candidates([
        {
            "average": 2.3,
            "status": "needs_review",
            "scene": {"scene_number": 1},
            "video_aesthetic_gate": {
                "low": {
                    "skin_texture_stability": {"score": 2, "evidence": "plastic skin and AI generated gloss"},
                    "lighting_consistency": {"score": 2, "evidence": "muddy low-budget set lighting"},
                    "phone_readability": {"score": 2, "evidence": "cheap filter look hides face"},
                }
            },
        }
    ])

    assert action == "refine_video_commercial_aesthetic"


def test_video_refinement_converts_motion_failure_into_repair_action(project_data, tmp_path, monkeypatch):
    db, project, scene, _, _ = project_data
    scene.image_path = str(tmp_path / "source.png")
    Path(scene.image_path).write_bytes(b"image")
    db.commit()

    class FakeSVD:
        def __init__(self):
            self.requests = []

        def generate_video(self, **kwargs):
            self.requests.append(kwargs)
            Path(kwargs["output_path"]).write_bytes(f"video-{len(self.requests)}".encode())
            return kwargs["output_path"]

    class FakeReviewService:
        def review_video(self, _video, payload, _report_path, _reference=None):
            if payload["refinement_pass"] == 0:
                return {
                    "status": "needs_review",
                    "average": 2.5,
                    "batches": [{
                        "review": {
                            "story_match": {"score": 4, "evidence": "scene matches"},
                            "composition": {"score": 4, "evidence": "usable framing"},
                            "aesthetic_quality": {"score": 3, "evidence": "motion artifacts weaken polish"},
                            "visual_integrity": {"score": 3, "evidence": "minor warping"},
                            "facial_identity": {"score": 4, "evidence": "face matches"},
                            "identity_consistency": {"score": 4, "evidence": "wardrobe stable"},
                            "temporal_consistency": {"score": 2, "evidence": "stutter and camera jump"},
                            "video_aesthetic_scores": {
                                "skin_texture_stability": {"score": 4, "evidence": "skin stable"},
                                "lighting_consistency": {"score": 4, "evidence": "lighting stable"},
                                "color_grade_consistency": {"score": 4, "evidence": "color stable"},
                                "phone_readability": {"score": 4, "evidence": "face readable"},
                                "motion_smoothness": {"score": 2, "evidence": "stutter"},
                                "background_stability": {"score": 3, "evidence": "background wobbles"},
                                "artifact_absence": {"score": 2, "evidence": "repair scar flickers"},
                            },
                        }
                    }],
                }
            assert payload["repair_action"] == "lower_motion_and_regenerate_video"
            return {
                "status": "passed",
                "average": 4.5,
                "batches": [{
                    "review": {
                        "facial_identity": {"score": 5, "evidence": "identity matches reference"},
                        "identity_consistency": {"score": 5, "evidence": "identity remains stable"},
                        "temporal_consistency": {"score": 5, "evidence": "motion remains temporally stable"},
                        "video_aesthetic_scores": passed_video_aesthetic_scores(),
                        "platform_reference_scores": passed_platform_reference_scores(),
                    }
                }],
            }

    fake_svd = FakeSVD()
    monkeypatch.setattr("src.tasks.video_tasks.GenerationReviewService", FakeReviewService)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_CANDIDATES", 1)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_REFINEMENT_PASSES", 0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_AESTHETIC_FEATURE_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)
    monkeypatch.setattr(
        "src.tasks.video_tasks.video_candidate_metrics",
        lambda path: {"status": "available", "path": str(path), "technical_score": 4.5},
    )

    _, report = _generate_quality_video_candidates(
        fake_svd, scene, project.id, str(tmp_path / "scene.mp4"), db,
        num_frames=16, fps=8, motion_bucket_id=150, noise_aug_strength=0.08,
    )

    assert len(fake_svd.requests) == 5
    assert fake_svd.requests[1]["motion_bucket_id"] < int(fake_svd.requests[0]["motion_bucket_id"] * 0.72)
    assert fake_svd.requests[1]["noise_aug_strength"] < round(fake_svd.requests[0]["noise_aug_strength"] * 0.6, 4)
    assert report["quality_budget"]["repair_action"] == "lower_motion_and_regenerate_video"
    assert report["quality_budget"]["candidate_count"] == 4
    assert report["candidates"][0]["request"]["repair_action"] == "lower_motion_and_regenerate_video"
    assert report["candidates"][0]["request"]["quality_budget"]["candidate_count"] == 4
    assert report["status"] == "passed"


def test_video_repair_generation_expands_quality_budget(project_data, tmp_path, monkeypatch):
    db, project, scene, _, _ = project_data
    scene.image_path = str(tmp_path / "source.png")
    Path(scene.image_path).write_bytes(b"image")
    db.commit()

    class FakeSVD:
        def __init__(self):
            self.requests = []

        def generate_video(self, **kwargs):
            self.requests.append(kwargs)
            Path(kwargs["output_path"]).write_bytes(f"video-{len(self.requests)}".encode())
            return kwargs["output_path"]

    class FakeReviewService:
        def review_video(self, _video, payload, _report_path, _reference=None):
            return {
                "status": "passed",
                "average": 4.6,
                "batches": [{
                    "review": {
                        "facial_identity": {"score": 5, "evidence": "face matches"},
                        "identity_consistency": {"score": 5, "evidence": "wardrobe stable"},
                        "temporal_consistency": {"score": 5, "evidence": "motion stable"},
                        "video_aesthetic_scores": passed_video_aesthetic_scores(),
                        "platform_reference_scores": passed_platform_reference_scores(),
                    }
                }],
            }

    fake_svd = FakeSVD()
    monkeypatch.setattr("src.tasks.video_tasks.GenerationReviewService", FakeReviewService)
    monkeypatch.setattr("src.services.generation_quality_policy.settings.GENERATION_VIDEO_CANDIDATES", 2)
    monkeypatch.setattr("src.services.generation_quality_policy.settings.GENERATION_VIDEO_REFINEMENT_PASSES", 0)
    monkeypatch.setattr("src.services.generation_quality_policy.settings.GENERATION_MAX_VIDEO_CANDIDATES", 6)
    monkeypatch.setattr("src.services.generation_quality_policy.settings.GENERATION_REPAIR_VIDEO_CANDIDATE_MULTIPLIER", 2.0)
    monkeypatch.setattr("src.services.generation_quality_policy.settings.GENERATION_REPAIR_EXTRA_REFINEMENT_PASSES", 0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_PLATFORM_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_AESTHETIC_FEATURE_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)
    monkeypatch.setattr(
        "src.tasks.video_tasks.video_candidate_metrics",
        lambda path: {"status": "available", "path": str(path), "technical_score": 4.5},
    )

    _, report = _generate_quality_video_candidates(
        fake_svd, scene, project.id, str(tmp_path / "scene.mp4"), db,
        num_frames=16, fps=8, motion_bucket_id=150, noise_aug_strength=0.08,
        repair_action="lower_motion_and_regenerate_video",
    )

    assert len(fake_svd.requests) == 6
    assert report["quality_budget"]["candidate_count"] == 6
    assert report["quality_budget"]["reason"] == "repair_generation_budget"
    assert report["quality_budget"]["action_profile"] == "temporal_identity_stabilization"
    assert report["candidates"][0]["request"]["quality_budget"]["repair_action"] == "lower_motion_and_regenerate_video"
    assert report["candidates"][0]["request"]["quality_pipeline"]["repair_action"] == "lower_motion_and_regenerate_video"
    assert "temporal_identity_stabilization" in report["candidates"][0]["request"]["quality_pipeline"]["stages"]
    assert report["candidates"][0]["scene"]["quality_pipeline"]["repair_action"] == "lower_motion_and_regenerate_video"


def test_video_candidate_selection_prefers_passing_performance_gate(tmp_path, monkeypatch):
    weak = tmp_path / "weak.mp4"
    strong = tmp_path / "strong.mp4"
    weak.write_bytes(b"weak")
    strong.write_bytes(b"strong")
    monkeypatch.setattr("src.tasks.video_tasks.video_candidate_metrics", lambda _path: {"technical_score": 4.5})
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_PLATFORM_MIN_SCORE", 4.0)

    final_path, report = _select_best_video_candidate(
        [
            {
                "index": 1,
                "path": str(weak),
                "status": "passed",
                "average": 4.8,
                "platform_score": 4.8,
                "gate_scores": {"facial_identity": 5, "identity_consistency": 5, "temporal_consistency": 5},
                "video_aesthetic_gate": {"status": "passed", "average": 5},
                "platform_reference_gate": {"status": "passed", "average": 4.8, "low": {}, "missing": []},
                "platform_reference_score": 4.8,
                "video_performance_gate": {
                    "status": "needs_review",
                    "average": 0,
                    "low": {"emotion_readability": {"score": 2, "evidence": "flat acting"}},
                    "missing": [],
                },
                "video_performance_score": 0,
            },
            {
                "index": 2,
                "path": str(strong),
                "status": "passed",
                "average": 4.2,
                "platform_score": 4.2,
                "gate_scores": {"facial_identity": 4.2, "identity_consistency": 4.2, "temporal_consistency": 4.2},
                "video_aesthetic_gate": {"status": "passed", "average": 4.2},
                "platform_reference_gate": {"status": "passed", "average": 4.2, "low": {}, "missing": []},
                "platform_reference_score": 4.2,
                "video_performance_gate": {"status": "passed", "average": 4.2, "low": {}, "missing": []},
                "video_performance_score": 4.2,
            },
        ],
        str(tmp_path / "final.mp4"),
        tmp_path / "quality.json",
    )

    assert final_path.endswith("final.mp4")
    assert Path(final_path).read_bytes() == b"strong"
    assert report["selected_path"] == str(strong)
    assert report["selected_video_performance_gate"]["status"] == "passed"


def test_video_candidate_selection_blocks_missing_platform_reference_gate(tmp_path, monkeypatch):
    candidate_path = tmp_path / "missing_reference_gate.mp4"
    candidate_path.write_bytes(b"missing-reference-gate")
    monkeypatch.setattr("src.tasks.video_tasks.video_candidate_metrics", lambda _path: {"technical_score": 4.5})
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_PLATFORM_MIN_SCORE", 4.0)

    with pytest.raises(ReviewError, match="Video candidates failed quality gate"):
        _select_best_video_candidate(
            [{
                "index": 1,
                "path": str(candidate_path),
                "status": "passed",
                "average": 4.8,
                "platform_score": 4.8,
                "gate_scores": {"facial_identity": 4.8, "identity_consistency": 4.8, "temporal_consistency": 4.8},
                "video_aesthetic_gate": {"status": "passed", "average": 4.8, "low": {}, "missing": []},
                "character_distinctiveness_gate": {"status": "passed", "average": 4.8, "low": {}, "missing": []},
                "character_distinctiveness_score": 4.8,
                "video_performance_gate": {"status": "passed", "average": 4.8, "low": {}, "missing": []},
                "video_performance_score": 4.8,
            }],
            str(tmp_path / "final.mp4"),
            tmp_path / "quality.json",
        )

    report = json.loads((tmp_path / "quality.json").read_text(encoding="utf-8"))
    assert report["status"] == "needs_review"
    assert report["error"] == "Selected video is missing platform reference feature scores from local VLM review"
    assert report["repair_queue"][0]["action"] == "start_local_reviewer"


def test_video_selection_prefers_stronger_short_drama_floor_over_average(tmp_path, monkeypatch):
    average_heavy = tmp_path / "average_heavy.mp4"
    floor_strong = tmp_path / "floor_strong.mp4"
    average_heavy.write_bytes(b"average-heavy")
    floor_strong.write_bytes(b"floor-strong")
    monkeypatch.setattr("src.tasks.video_tasks.video_candidate_metrics", lambda _path: {"technical_score": 4.5})
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_PLATFORM_MIN_SCORE", 4.0)

    final_path, report = _select_best_video_candidate(
        [
            {
                "index": 1,
                "path": str(average_heavy),
                "status": "passed",
                "average": 4.9,
                "platform_score": 4.9,
                "gate_scores": {"facial_identity": 4.0, "identity_consistency": 4.0, "temporal_consistency": 4.0},
                "video_aesthetic_gate": {"status": "passed", "average": 4.0, "low": {}, "missing": []},
                "platform_reference_gate": {"status": "passed", "average": 4.0, "low": {}, "missing": []},
                "platform_reference_score": 4.0,
                "character_distinctiveness_gate": {"status": "passed", "average": 4.0, "low": {}, "missing": []},
                "character_distinctiveness_score": 4.0,
                "video_performance_gate": {"status": "passed", "average": 4.0, "low": {}, "missing": []},
                "video_performance_score": 4.0,
            },
            {
                "index": 2,
                "path": str(floor_strong),
                "status": "passed",
                "average": 4.4,
                "platform_score": 4.4,
                "gate_scores": {"facial_identity": 4.8, "identity_consistency": 4.8, "temporal_consistency": 4.8},
                "video_aesthetic_gate": {"status": "passed", "average": 4.8, "low": {}, "missing": []},
                "platform_reference_gate": {"status": "passed", "average": 4.8, "low": {}, "missing": []},
                "platform_reference_score": 4.8,
                "character_distinctiveness_gate": {"status": "passed", "average": 4.8, "low": {}, "missing": []},
                "character_distinctiveness_score": 4.8,
                "video_performance_gate": {"status": "passed", "average": 4.8, "low": {}, "missing": []},
                "video_performance_score": 4.8,
            },
        ],
        str(tmp_path / "final.mp4"),
        tmp_path / "quality.json",
    )

    assert Path(final_path).read_bytes() == b"floor-strong"
    assert report["selected_path"] == str(floor_strong)
    assert report["selected_critical_floor_score"] == 4.4
    assert report["candidates"][0]["critical_floor_score"] == 4.4
    assert report["candidates"][1]["critical_floor_score"] == 4.0
    assert report["selected_selection_score"] > report["candidates"][1]["selection_score"]


def test_video_candidate_selection_prefers_passing_platform_reference_gate(tmp_path, monkeypatch):
    weak_reference = tmp_path / "weak_reference.mp4"
    strong_reference = tmp_path / "strong_reference.mp4"
    weak_reference.write_bytes(b"weak-reference")
    strong_reference.write_bytes(b"strong-reference")
    monkeypatch.setattr("src.tasks.video_tasks.video_candidate_metrics", lambda _path: {"technical_score": 4.5})
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_PLATFORM_MIN_SCORE", 4.0)

    final_path, report = _select_best_video_candidate(
        [
            {
                "index": 1,
                "path": str(weak_reference),
                "status": "passed",
                "average": 4.8,
                "platform_score": 4.8,
                "gate_scores": {"facial_identity": 5, "identity_consistency": 5, "temporal_consistency": 5},
                "video_aesthetic_gate": {"status": "passed", "average": 4.8, "low": {}, "missing": []},
                "platform_reference_gate": {
                    "status": "needs_review",
                    "average": 0,
                    "low": {"seed_dance_gap": {"score": 2, "evidence": "large gap versus reference"}},
                    "missing": [],
                },
                "platform_reference_score": 0,
                "video_performance_gate": {"status": "passed", "average": 4.8, "low": {}, "missing": []},
                "video_performance_score": 4.8,
            },
            {
                "index": 2,
                "path": str(strong_reference),
                "status": "passed",
                "average": 4.2,
                "platform_score": 4.2,
                "gate_scores": {"facial_identity": 4.2, "identity_consistency": 4.2, "temporal_consistency": 4.2},
                "video_aesthetic_gate": {"status": "passed", "average": 4.2, "low": {}, "missing": []},
                "platform_reference_gate": {"status": "passed", "average": 4.2, "low": {}, "missing": []},
                "platform_reference_score": 4.2,
                "video_performance_gate": {"status": "passed", "average": 4.2, "low": {}, "missing": []},
                "video_performance_score": 4.2,
            },
        ],
        str(tmp_path / "final.mp4"),
        tmp_path / "quality.json",
    )

    assert Path(final_path).read_bytes() == b"strong-reference"
    assert report["selected_path"] == str(strong_reference)
    assert report["selected_platform_reference_gate"]["status"] == "passed"


def test_video_candidate_selection_weights_platform_reference_among_passing_candidates(tmp_path, monkeypatch):
    average_heavy = tmp_path / "average_heavy_reference_ok.mp4"
    reference_strong = tmp_path / "reference_strong.mp4"
    average_heavy.write_bytes(b"average-heavy")
    reference_strong.write_bytes(b"reference-strong")
    monkeypatch.setattr("src.tasks.video_tasks.video_candidate_metrics", lambda _path: {"technical_score": 4.5})
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_PLATFORM_MIN_SCORE", 4.0)

    final_path, report = _select_best_video_candidate(
        [
            {
                "index": 1,
                "path": str(average_heavy),
                "status": "passed",
                "average": 4.8,
                "platform_score": 4.8,
                "gate_scores": {"facial_identity": 4.3, "identity_consistency": 4.3, "temporal_consistency": 4.3},
                "video_aesthetic_gate": {"status": "passed", "average": 4.3, "low": {}, "missing": []},
                "platform_reference_gate": {"status": "passed", "average": 4.0, "low": {}, "missing": []},
                "platform_reference_score": 4.0,
                "character_distinctiveness_gate": {"status": "passed", "average": 4.3, "low": {}, "missing": []},
                "character_distinctiveness_score": 4.3,
                "video_performance_gate": {"status": "passed", "average": 4.3, "low": {}, "missing": []},
                "video_performance_score": 4.3,
            },
            {
                "index": 2,
                "path": str(reference_strong),
                "status": "passed",
                "average": 4.35,
                "platform_score": 4.35,
                "gate_scores": {"facial_identity": 4.35, "identity_consistency": 4.35, "temporal_consistency": 4.35},
                "video_aesthetic_gate": {"status": "passed", "average": 4.35, "low": {}, "missing": []},
                "platform_reference_gate": {"status": "passed", "average": 4.9, "low": {}, "missing": []},
                "platform_reference_score": 4.9,
                "character_distinctiveness_gate": {"status": "passed", "average": 4.35, "low": {}, "missing": []},
                "character_distinctiveness_score": 4.35,
                "video_performance_gate": {"status": "passed", "average": 4.35, "low": {}, "missing": []},
                "video_performance_score": 4.35,
            },
        ],
        str(tmp_path / "final.mp4"),
        tmp_path / "quality.json",
    )

    assert Path(final_path).read_bytes() == b"reference-strong"
    assert report["selected_path"] == str(reference_strong)
    assert report["selected_platform_reference_gate"]["average"] == 4.9
    assert report["selected_selection_score"] > report["candidates"][1]["selection_score"]


def test_video_candidate_report_records_character_sheet_reference(project_data, tmp_path, monkeypatch):
    from PIL import Image
    from src.services.character_identity_service import CharacterIdentityService
    from src.services.character_turnaround_album import CharacterTurnaroundAlbumService, PRODUCTION_TURNAROUND_VIEWS
    from src.utils.storage import storage_manager

    db, project, scene, character, _ = project_data
    monkeypatch.setattr(storage_manager, "base_path", tmp_path / "storage")
    spec = CharacterIdentityService().build_identity_spec("Alice", "lead", project_id=project.id)
    character.appearance = spec["identity_anchor"]
    character.visual_description = json.dumps(spec)
    scene.visual_description = "Alice side profile holding the letter"
    scene.image_path = str(tmp_path / "source.png")
    Image.new("RGB", (32, 32), "white").save(scene.image_path)
    views = reviewed_views(character)
    CharacterTurnaroundAlbumService().freeze_album(character, views)
    db.commit()

    class FakeSVD:
        def generate_video(self, **kwargs):
            Path(kwargs["output_path"]).write_bytes(b"video")
            return kwargs["output_path"]

    class FakeReviewService:
        def review_video(self, _video, payload, _report_path, _reference=None):
            assert "Character sheet contract" in payload["character_sheet_contract"]
            assert payload["character_sheet_references"][0]["view"] == "side"
            assert "motion_smoothness" in payload["platform_aesthetic_contract"]["video_features"]
            return {
                "status": "passed",
                "average": 4.6,
                "batches": [{
                    "review": {
                        "facial_identity": {"score": 5, "evidence": "identity matches reference"},
                        "identity_consistency": {"score": 5, "evidence": "identity remains stable"},
                        "temporal_consistency": {"score": 5, "evidence": "motion remains temporally stable"},
                        "video_aesthetic_scores": passed_video_aesthetic_scores(),
                        "platform_reference_scores": passed_platform_reference_scores(),
                    }
                }],
            }

    monkeypatch.setattr("src.tasks.video_tasks.GenerationReviewService", FakeReviewService)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_CANDIDATES", 1)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_REFINEMENT_PASSES", 0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_AESTHETIC_FEATURE_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)
    monkeypatch.setattr(
        "src.tasks.video_tasks.video_candidate_metrics",
        lambda path: {"status": "available", "path": str(path), "technical_score": 4.5},
    )

    _, report = _generate_quality_video_candidates(
        FakeSVD(), scene, project.id, str(tmp_path / "scene.mp4"), db,
        num_frames=16, fps=8, motion_bucket_id=127, noise_aug_strength=0.02,
    )

    candidate = report["candidates"][0]
    assert candidate["request"]["character_sheet_references"][0]["view"] == "side"
    assert candidate["request"]["character_sheet_references"][0]["path"] == views["side"]
    assert "motion_smoothness" in candidate["request"]["platform_aesthetic_contract"]["video_features"]


def test_final_normalized_video_is_reviewed_before_acceptance(project_data, tmp_path, monkeypatch):
    db, project, scene, _, _ = project_data
    scene.image_path = str(tmp_path / "source.png")
    video = tmp_path / "scene.mp4"
    Path(scene.image_path).write_bytes(b"image")
    video.write_bytes(b"video")
    db.commit()

    class FakeReviewService:
        def review_video(self, _video, payload, _report_path, _reference=None):
            assert payload["final_stage"] == "postprocess_normalized_clip"
            return {
                "status": "passed",
                "average": 4.6,
                "batches": [{
                    "review": {
                        "facial_identity": {"score": 5, "evidence": "face matches"},
                        "identity_consistency": {"score": 5, "evidence": "wardrobe stable"},
                        "temporal_consistency": {"score": 5, "evidence": "motion stable"},
                        "video_aesthetic_scores": passed_video_aesthetic_scores(),
                        "platform_reference_scores": passed_platform_reference_scores(),
                    }
                }],
            }

    monkeypatch.setattr("src.tasks.video_tasks.GenerationReviewService", FakeReviewService)
    monkeypatch.setattr("src.tasks.video_tasks.video_candidate_metrics", lambda _path: {
        "status": "available", "technical_score": 4.5,
    })
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)

    report = _review_final_video_after_postprocess(
        str(video),
        scene,
        project.id,
        db,
        quality_report={"kind": "video_candidate_selection", "status": "passed"},
    )

    assert report["final_video_review"]["status"] == "passed"
    assert report["final_video_review"]["video_aesthetic_gate"]["status"] == "passed"
    assert json.loads(video.with_suffix(".quality.json").read_text(encoding="utf-8"))["final_video_review"]["status"] == "passed"


def test_final_normalized_video_blocks_unavailable_technical_metrics(project_data, tmp_path, monkeypatch):
    db, project, scene, _, _ = project_data
    scene.image_path = str(tmp_path / "source.png")
    video = tmp_path / "scene.mp4"
    Path(scene.image_path).write_bytes(b"image")
    video.write_bytes(b"video")
    db.commit()

    class FakeReviewService:
        def review_video(self, _video, _payload, _report_path, _reference=None):
            return {
                "status": "passed",
                "average": 4.8,
                "batches": [{"review": {
                    "facial_identity": {"score": 5, "evidence": "face matches"},
                    "identity_consistency": {"score": 5, "evidence": "identity stable"},
                    "temporal_consistency": {"score": 5, "evidence": "motion stable"},
                    "video_aesthetic_scores": passed_video_aesthetic_scores(),
                    "platform_reference_scores": passed_platform_reference_scores(),
                }}],
            }

    monkeypatch.setattr("src.tasks.video_tasks.GenerationReviewService", FakeReviewService)
    monkeypatch.setattr("src.tasks.video_tasks.video_candidate_metrics", lambda _path: {
        "status": "unavailable", "technical_score": None, "error": "invalid media",
    })
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)

    with pytest.raises(ReviewError, match="technical metrics are unavailable"):
        _review_final_video_after_postprocess(
            str(video), scene, project.id, db,
            quality_report={"kind": "video_candidate_selection", "status": "passed"},
        )

    report = json.loads(video.with_suffix(".quality.json").read_text(encoding="utf-8"))
    assert report["status"] == "needs_review"
    assert report["final_video_review"]["error"] == (
        "Final normalized video technical metrics are unavailable: invalid media"
    )


def test_final_normalized_video_blocks_low_technical_score(project_data, tmp_path, monkeypatch):
    db, project, scene, _, _ = project_data
    scene.image_path = str(tmp_path / "source.png")
    video = tmp_path / "scene.mp4"
    Path(scene.image_path).write_bytes(b"image")
    video.write_bytes(b"video")
    db.commit()

    class FakeReviewService:
        def review_video(self, _video, _payload, _report_path, _reference=None):
            return {
                "status": "passed",
                "average": 4.8,
                "batches": [{"review": {
                    "facial_identity": {"score": 5, "evidence": "face matches"},
                    "identity_consistency": {"score": 5, "evidence": "identity stable"},
                    "temporal_consistency": {"score": 5, "evidence": "motion stable"},
                    "video_aesthetic_scores": passed_video_aesthetic_scores(),
                    "platform_reference_scores": passed_platform_reference_scores(),
                }}],
            }

    monkeypatch.setattr("src.tasks.video_tasks.GenerationReviewService", FakeReviewService)
    monkeypatch.setattr("src.tasks.video_tasks.video_candidate_metrics", lambda _path: {
        "status": "available", "technical_score": 2.4,
    })
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_TECHNICAL_MIN_SCORE", 3.0)

    with pytest.raises(ReviewError, match="technical score"):
        _review_final_video_after_postprocess(
            str(video), scene, project.id, db,
            quality_report={"kind": "video_candidate_selection", "status": "passed"},
        )

    report = json.loads(video.with_suffix(".quality.json").read_text(encoding="utf-8"))
    assert report["final_video_review"]["technical_score"] == 2.4


def test_final_normalized_video_blocks_missing_platform_reference_review(project_data, tmp_path, monkeypatch):
    db, project, scene, _, _ = project_data
    scene.image_path = str(tmp_path / "source.png")
    video = tmp_path / "scene.mp4"
    Path(scene.image_path).write_bytes(b"image")
    video.write_bytes(b"video")
    db.commit()

    class FakeReviewService:
        def review_video(self, _video, payload, _report_path, _reference=None):
            assert payload["final_stage"] == "postprocess_normalized_clip"
            return {
                "status": "passed",
                "average": 4.6,
                "batches": [{
                    "review": {
                        "facial_identity": {"score": 5, "evidence": "face matches"},
                        "identity_consistency": {"score": 5, "evidence": "wardrobe stable"},
                        "temporal_consistency": {"score": 5, "evidence": "motion stable"},
                        "video_aesthetic_scores": passed_video_aesthetic_scores(),
                    }
                }],
            }

    monkeypatch.setattr("src.tasks.video_tasks.GenerationReviewService", FakeReviewService)
    monkeypatch.setattr("src.tasks.video_tasks.video_candidate_metrics", lambda _path: {
        "status": "available", "technical_score": 4.5,
    })
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)

    with pytest.raises(ReviewError, match="missing platform reference"):
        _review_final_video_after_postprocess(
            str(video),
            scene,
            project.id,
            db,
            quality_report={"kind": "video_candidate_selection", "status": "passed"},
        )

    report = json.loads(video.with_suffix(".quality.json").read_text(encoding="utf-8"))
    assert report["status"] == "needs_review"
    assert report["error"] == "Final normalized video is missing platform reference feature scores from local VLM review"
    assert report["final_video_review"]["error"] == report["error"]
    assert report["repair_queue"][0]["action"] == "start_local_reviewer"


def test_final_normalized_video_review_blocks_flat_performance(project_data, tmp_path, monkeypatch):
    db, project, scene, _, _ = project_data
    scene.image_path = str(tmp_path / "source.png")
    video = tmp_path / "scene.mp4"
    Path(scene.image_path).write_bytes(b"image")
    video.write_bytes(b"video")
    db.commit()

    class FakeReviewService:
        def review_video(self, _video, _payload, _report_path, _reference=None):
            return {
                "status": "passed",
                "average": 4.6,
                "batches": [{
                    "review": {
                        "facial_identity": {"score": 5, "evidence": "face matches"},
                        "identity_consistency": {"score": 5, "evidence": "wardrobe stable"},
                        "temporal_consistency": {"score": 5, "evidence": "motion stable"},
                        "video_aesthetic_scores": passed_video_aesthetic_scores(),
                        "platform_reference_scores": passed_platform_reference_scores(),
                        "video_performance_scores": {
                            "emotion_readability": {"score": 2, "evidence": "flat acting and unreadable emotion"},
                            "gaze_intent": {"score": 3, "evidence": "dead eyes"},
                            "dialogue_reaction": {"score": 2, "evidence": "no reaction to dialogue"},
                            "body_language": {"score": 4, "evidence": "posture is readable"},
                            "action_intent": {"score": 4, "evidence": "gesture is readable"},
                        },
                    }
                }],
            }

    shot_plan = VideoShotPlan(
        shot_role="dialogue_reaction",
        action_intensity="low",
        target_duration_seconds=4.0,
        fps=8,
        num_frames=32,
        motion_bucket_id=96,
        noise_aug_strength=0.012,
        director_prompt="dialogue reaction",
        end_frame_prompt="end frame",
        negative_prompt="identity drift",
        notes=[],
    )
    monkeypatch.setattr("src.tasks.video_tasks.GenerationReviewService", FakeReviewService)
    monkeypatch.setattr("src.tasks.video_tasks.video_candidate_metrics", lambda _path: {
        "status": "available", "technical_score": 4.5,
    })
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_PERFORMANCE_MIN_SCORE", 4.0)

    with pytest.raises(ReviewError, match="performance gate did not pass"):
        _review_final_video_after_postprocess(
            str(video),
            scene,
            project.id,
            db,
            quality_report={"kind": "video_candidate_selection", "status": "passed"},
            shot_plan=shot_plan,
        )

    report = json.loads(video.with_suffix(".quality.json").read_text(encoding="utf-8"))
    assert report["final_video_review"]["video_performance_gate"]["status"] == "needs_review"
    assert report["repair_queue"][0]["action"] == "regenerate_video_with_performance_direction"


def test_final_normalized_video_review_blocks_temporal_regression(project_data, tmp_path, monkeypatch):
    db, project, scene, _, _ = project_data
    scene.image_path = str(tmp_path / "source.png")
    video = tmp_path / "scene.mp4"
    Path(scene.image_path).write_bytes(b"image")
    video.write_bytes(b"video")
    db.commit()

    class FakeReviewService:
        def review_video(self, _video, _payload, _report_path, _reference=None):
            return {
                "status": "needs_review",
                "average": 2.8,
                "batches": [{
                    "review": {
                        "facial_identity": {"score": 5, "evidence": "face matches"},
                        "identity_consistency": {"score": 5, "evidence": "wardrobe stable"},
                        "temporal_consistency": {"score": 2, "evidence": "normalized clip stutters and camera jumps"},
                        "video_aesthetic_scores": {
                            "skin_texture_stability": {"score": 4, "evidence": "skin remains stable"},
                            "lighting_consistency": {"score": 4, "evidence": "lighting stable"},
                            "color_grade_consistency": {"score": 4, "evidence": "color stable"},
                            "phone_readability": {"score": 4, "evidence": "face readable"},
                            "motion_smoothness": {"score": 2, "evidence": "stutter after padding"},
                            "background_stability": {"score": 3, "evidence": "background jumps"},
                            "artifact_absence": {"score": 4, "evidence": "no visible repair scars"},
                        },
                        "platform_reference_scores": passed_platform_reference_scores(),
                    }
                }],
            }

    monkeypatch.setattr("src.tasks.video_tasks.GenerationReviewService", FakeReviewService)
    monkeypatch.setattr("src.tasks.video_tasks.video_candidate_metrics", lambda _path: {
        "status": "available", "technical_score": 4.5,
    })
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_REQUIRE_VIDEO_REVIEW", True)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_TEMPORAL_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.video_tasks.settings.GENERATION_VIDEO_AESTHETIC_FEATURE_MIN_SCORE", 4.0)

    with pytest.raises(ReviewError, match="review status=needs_review"):
        _review_final_video_after_postprocess(
            str(video),
            scene,
            project.id,
            db,
            quality_report={"kind": "video_candidate_selection", "status": "passed"},
        )

    report = json.loads(video.with_suffix(".quality.json").read_text(encoding="utf-8"))
    assert report["status"] == "needs_review"
    assert report["final_video_review"]["status"] == "needs_review"
    assert report["repair_queue"][0]["action"] == "lower_motion_and_regenerate_video"


def test_comfy_video_generator_uses_scene_prompt_and_reference(project_data, tmp_path):
    _, project, scene, _, _ = project_data
    from src.services.visual_style_assets import VisualStyleAssetService
    VisualStyleAssetService().freeze_project_style(
        project,
        [scene],
        style_prompt="premium red-and-teal mobile drama look",
        negative_prompt="random color grade",
    )
    scene.image_prompt = "cinematic woman holding a red letter"

    class FakeProvider:
        def __init__(self):
            self.request = None

        def generate_video(self, request):
            self.request = request
            Path(request.output_path).write_bytes(b"comfy-video")
            return GenerationResult("local_comfyui", request.output_path, "video", {})

    provider = FakeProvider()
    output = tmp_path / "scene.mp4"
    shot_plan = VideoShotPlan(
        shot_role="emotion_reaction",
        action_intensity="low",
        target_duration_seconds=4.2,
        fps=8,
        num_frames=34,
        motion_bucket_id=92,
        noise_aug_strength=0.012,
        director_prompt="directed emotional reaction",
        end_frame_prompt="end frame emotional reaction",
        negative_prompt="identity drift",
        notes=[],
    )

    result = _ComfyVideoGenerator(scene, provider, shot_plan).with_end_image(str(tmp_path / "end.png")).generate_video(
        image_path=str(tmp_path / "source.png"),
        output_path=str(output),
        num_frames=16,
        fps=8,
        motion_bucket_id=120,
        noise_aug_strength=0.02,
    )

    assert result == str(output)
    assert provider.request.prompt.startswith("directed emotional reaction")
    assert "End frame target: end frame emotional reaction" in provider.request.prompt
    assert "subtle facial micro-expressions" in provider.request.prompt
    assert "identity drift" in provider.request.negative_prompt
    assert "flat acting" in provider.request.negative_prompt
    assert "random color grade" in provider.request.negative_prompt
    assert "plastic skin" in provider.request.negative_prompt
    assert provider.request.reference_image.endswith("source.png")
    assert provider.request.end_image.endswith("end.png")
    assert provider.request.duration_seconds == 4.2
    assert provider.request.aspect_ratio == "4:7"
    assert provider.request.fps == 8
    assert provider.request.motion_bucket_id == 120
    assert provider.request.noise_aug_strength == 0.02
    assert provider.request.quality_mode
    assert provider.request.quality_pipeline["shot_profile_id"] == "emotion_reaction"
    assert "micro_expression_pass" in provider.request.quality_pipeline["stages"]


def test_explicit_frame_mode_drops_omni_identity_images(project_data, tmp_path, monkeypatch):
    _, _, scene, _, _ = project_data

    class FakeProvider:
        name = GenerationProviderName.SEEDANCE_API

        def __init__(self):
            self.request = None

        def generate_video(self, request):
            self.request = request
            Path(request.output_path).write_bytes(b"seedance-video")
            return GenerationResult("seedance_api", request.output_path, "video", {})

    provider = FakeProvider()
    monkeypatch.setenv("SEEDANCE_REQUEST_MODE", "first_last_frame")
    shot_plan = VideoShotPlan(
        shot_role="emotion_reaction", action_intensity="low", target_duration_seconds=4.0,
        fps=8, num_frames=32, motion_bucket_id=92, noise_aug_strength=0.012,
        director_prompt="locked frame reaction", end_frame_prompt="held ending pose",
        negative_prompt="identity drift", notes=[],
    )
    generator = _ComfyVideoGenerator(scene, provider, shot_plan).with_end_image(
        str(tmp_path / "end.png")
    ).with_multimodal_references(
        images=[str(tmp_path / "source.png"), str(tmp_path / "character.png")],
    )

    generator.generate_video(
        image_path=str(tmp_path / "source.png"),
        output_path=str(tmp_path / "scene.mp4"),
        num_frames=32,
        fps=8,
        motion_bucket_id=92,
        noise_aug_strength=0.012,
    )

    assert provider.request.request_mode == "first_last_frame"
    assert provider.request.reference_image.endswith("source.png")
    assert provider.request.reference_images is None


def test_seedance_multi_shot_generator_emits_bounded_plan_and_long_duration(project_data, tmp_path, monkeypatch):
    _, _, scene, _, _ = project_data

    class FakeProvider:
        name = GenerationProviderName.SEEDANCE_API

        def __init__(self):
            self.request = None

        def generate_video(self, request):
            self.request = request
            Path(request.output_path).write_bytes(b"seedance-video")
            return GenerationResult("seedance_api", request.output_path, "video", {})

    provider = FakeProvider()
    monkeypatch.setenv("SEEDANCE_REQUEST_MODE", "multi_shot")
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_REQUEST_MODE", "multi_shot")
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_MULTI_SHOT", True)
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_SEQUENCE_LEVEL_MULTI_SHOT", True)
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_MULTI_SHOT_DURATION_SECONDS", 15)
    context = {
        "sequence_id": "project-1",
        "previous": {"scene_number": 1, "role": "establishing", "visual_summary": "door opens"},
        "current": {"scene_number": 2, "role": "dialogue_reaction", "character_name": "Alice", "visual_summary": "Alice looks up", "dialogue": "Who is there?"},
        "next": {"scene_number": 3, "role": "action", "visual_summary": "Alice steps back"},
        "continuity_contract": ["preserve screen direction"],
    }
    shot_plan = VideoShotPlan(
        shot_role="dialogue_reaction", action_intensity="low", target_duration_seconds=4.0,
        fps=8, num_frames=32, motion_bucket_id=92, noise_aug_strength=0.012,
        director_prompt="dialogue reaction", end_frame_prompt="end frame",
        negative_prompt="identity drift", notes=[],
    )

    generator = _ComfyVideoGenerator(
        scene,
        provider,
        shot_plan,
        provider_options={
            "SEQUENCE_TIMELINE": [
                {"scene_number": 1, "start_seconds": 0.0, "end_seconds": 4.25, "duration_seconds": 4.25},
                {"scene_number": 2, "start_seconds": 4.25, "end_seconds": 8.5, "duration_seconds": 4.25},
                {"scene_number": 3, "start_seconds": 8.5, "end_seconds": 12.0, "duration_seconds": 3.5},
            ],
        },
    ).with_sequence_context(context)
    generator.generate_video(
        image_path=str(tmp_path / "source.png"), output_path=str(tmp_path / "scene.mp4"),
        num_frames=32, fps=8, motion_bucket_id=92, noise_aug_strength=0.012,
    )

    assert provider.request.multi_shot is True
    assert provider.request.duration_seconds == 15
    assert [shot["scene_number"] for shot in provider.request.shot_plan["shots"]] == [1, 2, 3]
    assert provider.request.shot_plan["shots"][1]["character"] == "Alice"
    assert provider.request.shot_plan["sequence_timeline"][1] == {
        "scene_number": 2,
        "start_seconds": 4.25,
        "end_seconds": 8.5,
        "duration_seconds": 4.25,
    }
    assert provider.request.shot_plan["sequence_timeline"][-1] == {
        "scene_number": 3,
        "start_seconds": 8.5,
        "end_seconds": 15.0,
        "duration_seconds": 6.5,
    }
    assert "scene 2 4.250-8.500s" in provider.request.prompt


def test_sequence_level_multi_shot_resolution_matches_provider_environment(monkeypatch):
    from src.tasks.video_tasks import _sequence_level_multi_shot_enabled

    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_MULTI_SHOT", False)
    monkeypatch.setattr("src.tasks.video_tasks.settings.SEEDANCE_SEQUENCE_LEVEL_MULTI_SHOT", False)
    monkeypatch.setenv("SEEDANCE_MULTI_SHOT", "true")
    monkeypatch.setenv("SEEDANCE_SEQUENCE_LEVEL_MULTI_SHOT", "true")

    assert _sequence_level_multi_shot_enabled("seedance_api", {}) is True
    assert _sequence_level_multi_shot_enabled(
        "seedance_api",
        {"MULTI_SHOT": False, "SEQUENCE_LEVEL_MULTI_SHOT": True},
    ) is False


def test_video_generator_applies_per_run_seedance_controls(project_data, tmp_path):
    _, _, scene, _, _ = project_data

    class FakeProvider:
        name = GenerationProviderName.SEEDANCE_API

        def __init__(self):
            self.request = None

        def generate_video(self, request):
            self.request = request
            Path(request.output_path).write_bytes(b"seedance-video")
            return GenerationResult("seedance_api", request.output_path, "video", {})

    provider = FakeProvider()
    generator = _ComfyVideoGenerator(
        scene,
        provider,
        provider_options={
            "REQUEST_MODE": "reference",
            "RESOLUTION": "1080p",
            "OUTPUT_FORMAT": "mov",
            "RETURN_LAST_FRAME": False,
            "CAMERA_FIXED": True,
            "WATERMARK": True,
            "DURATION_SECONDS": 10,
        },
    )
    generator.generate_video(
        image_path=str(tmp_path / "source.png"),
        output_path=str(tmp_path / "scene.mov"),
        num_frames=32,
        fps=8,
        motion_bucket_id=92,
        noise_aug_strength=0.012,
    )

    assert provider.request.resolution == "1080p"
    assert provider.request.output_format == "mov"
    assert provider.request.return_last_frame is False
    assert provider.request.camera_fixed is True
    assert provider.request.watermark is True
    assert provider.request.duration_seconds == 10


def test_video_generator_explicit_multi_shot_override_wins_over_reference_mode(project_data, tmp_path):
    _, _, scene, _, _ = project_data

    class FakeProvider:
        name = GenerationProviderName.SEEDANCE_API

        def __init__(self):
            self.request = None

        def generate_video(self, request):
            self.request = request
            Path(request.output_path).write_bytes(b"seedance-video")
            return GenerationResult("seedance_api", request.output_path, "video", {})

    provider = FakeProvider()
    _ComfyVideoGenerator(
        scene,
        provider,
        provider_options={"REQUEST_MODE": "reference", "MULTI_SHOT": True, "DURATION_SECONDS": 10},
    ).with_sequence_context({
        "previous": {"scene_number": 1},
        "current": {"scene_number": 2},
        "next": {"scene_number": 3},
    }).generate_video(
        image_path=str(tmp_path / "source.png"),
        output_path=str(tmp_path / "scene.mp4"),
        num_frames=32,
        fps=8,
        motion_bucket_id=92,
        noise_aug_strength=0.012,
    )

    assert provider.request.multi_shot is True
    assert provider.request.request_mode == "multi_shot"
    assert provider.request.duration_seconds == 10


def test_video_generator_preserves_auto_mode_with_multi_shot_context(project_data, tmp_path):
    _, _, scene, _, _ = project_data

    class FakeProvider:
        name = GenerationProviderName.SEEDANCE_API

        def __init__(self):
            self.request = None

        def generate_video(self, request):
            self.request = request
            Path(request.output_path).write_bytes(b"seedance-video")
            return GenerationResult("seedance_api", request.output_path, "video", {})

    provider = FakeProvider()
    _ComfyVideoGenerator(
        scene,
        provider,
        provider_options={"REQUEST_MODE": "auto", "MULTI_SHOT": True, "DURATION_SECONDS": 10},
    ).with_sequence_context({
        "previous": {"scene_number": 1},
        "current": {"scene_number": 2},
        "next": {"scene_number": 3},
    }).generate_video(
        image_path=str(tmp_path / "source.png"),
        output_path=str(tmp_path / "scene.mp4"),
        num_frames=32,
        fps=8,
        motion_bucket_id=92,
        noise_aug_strength=0.012,
    )

    assert provider.request.multi_shot is True
    assert provider.request.request_mode == "auto"


def test_continuity_metadata_round_trips_last_frame_anchor(tmp_path):
    video = tmp_path / "scene_001.mp4"
    video.write_bytes(b"current video")
    path = _write_scene_continuity_metadata(video, {
        "last_frame_url": "https://cdn.example/scene-001-last.png",
        "endpoint": "https://ark.example/tasks",
    })

    assert path == str(_continuity_metadata_path(video))
    assert _read_scene_continuity_reference(video) == "https://cdn.example/scene-001-last.png"


def test_continuity_metadata_prefers_local_extracted_frame(tmp_path):
    video = tmp_path / "scene_001.mp4"
    video.write_bytes(b"current video")
    local_frame = tmp_path / "scene_001.last_frame.png"
    local_frame.write_bytes(b"png")
    _write_scene_continuity_metadata(video, {
        "last_frame_url": "https://cdn.example/remote-last.png",
        "last_frame_path": str(local_frame),
    })

    assert _read_scene_continuity_reference(video) == str(local_frame)


def test_continuity_metadata_rejects_anchor_from_replaced_video(tmp_path):
    video = tmp_path / "scene_001.mp4"
    video.write_bytes(b"original video")
    local_frame = tmp_path / "scene_001.last_frame.png"
    local_frame.write_bytes(b"png")
    _write_scene_continuity_metadata(video, {"last_frame_path": str(local_frame)})

    video.write_bytes(b"replacement video")

    assert _read_scene_continuity_reference(video) is None


def test_provider_metadata_persists_draft_task_and_duration(tmp_path):
    video = tmp_path / "scene_001.mp4"
    path = _write_provider_metadata(video, {
        "provider_task_id": "draft-123",
        "provider_duration_seconds": 8.0,
        "provider_status": "succeeded",
    })

    assert path == str(_provider_metadata_path(video))
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    assert data["provider_task_id"] == "draft-123"
    assert data["provider_duration_seconds"] == 8.0


def test_sidecar_metadata_is_published_without_temporary_files(tmp_path):
    video = tmp_path / "scene.mp4"
    path = _write_provider_metadata(video, {
        "provider_task_id": "task-1",
        "requested_output_format": "mp4",
    })

    assert path == str(_provider_metadata_path(video))
    assert json.loads(Path(path).read_text(encoding="utf-8"))["provider_task_id"] == "task-1"
    assert list(tmp_path.glob("*.tmp")) == []


def test_seedance_multishot_normalization_preserves_provider_duration():
    plan = VideoShotPlan(
        shot_role="dialogue_reaction", action_intensity="low", target_duration_seconds=4.0,
        fps=24, num_frames=96, motion_bucket_id=90, noise_aug_strength=0.01,
        director_prompt="reaction", end_frame_prompt="end", negative_prompt="", notes=[],
    )

    assert _normalization_duration_for_provider(
        "seedance_api", "multi_shot", True, plan,
        {"selected_provider_metadata": {"provider_duration_seconds": 30}},
    ) == 30
    assert _normalization_duration_for_provider(
        "seedance_api", "reference", False, plan, {},
    ) == 4.0
    assert _normalization_duration_for_provider(
        "seedance_api", "multi_shot", True, plan,
        {"selected_provider_metadata": {"requested_duration_seconds": 30}},
    ) == 30
    assert _normalization_duration_for_provider(
        "seedance_api", "multi_shot", True, plan, {}, sequence_level_multi_shot=True,
    ) == 30


def test_seedance_normalization_prefers_downloaded_media_duration(monkeypatch, tmp_path):
    plan = VideoShotPlan(
        shot_role="dialogue_reaction", action_intensity="low", target_duration_seconds=4.0,
        fps=24, num_frames=96, motion_bucket_id=90, noise_aug_strength=0.01,
        director_prompt="reaction", end_frame_prompt="end", negative_prompt="", notes=[],
    )
    source = tmp_path / "provider.mp4"
    source.write_bytes(b"video")
    monkeypatch.setattr(
        "src.tasks.video_tasks.video_candidate_metrics",
        lambda _path: {"duration_seconds": 5.54, "status": "available"},
    )

    assert _normalization_duration_for_provider(
        "seedance_api", "multi_shot", True, plan,
        {"selected_provider_metadata": {"provider_duration_seconds": 5}},
        source_path=source,
    ) == 5.54


def test_comfy_video_generator_applies_performance_repair_prompt(project_data, tmp_path):
    _, _, scene, _, _ = project_data

    class FakeProvider:
        def __init__(self):
            self.request = None

        def generate_video(self, request):
            self.request = request
            Path(request.output_path).write_bytes(b"comfy-video")
            return GenerationResult("local_comfyui", request.output_path, "video", {})

    provider = FakeProvider()
    shot_plan = VideoShotPlan(
        shot_role="dialogue_reaction",
        action_intensity="low",
        target_duration_seconds=4.0,
        fps=8,
        num_frames=32,
        motion_bucket_id=92,
        noise_aug_strength=0.012,
        director_prompt="directed dialogue reaction",
        end_frame_prompt="end frame",
        negative_prompt="identity drift",
        notes=[],
    )

    _ComfyVideoGenerator(scene, provider, shot_plan).with_repair_action(
        "regenerate_video_with_performance_direction"
    ).generate_video(
        image_path=str(tmp_path / "source.png"),
        output_path=str(tmp_path / "scene.mp4"),
        num_frames=16,
        fps=8,
        motion_bucket_id=120,
        noise_aug_strength=0.02,
    )

    assert "Strengthen short-drama acting performance" in provider.request.prompt
    assert "visible reaction to dialogue" in provider.request.prompt
    assert "flat acting" in provider.request.negative_prompt
    assert "dead eyes" in provider.request.negative_prompt
    assert "identity drift" in provider.request.negative_prompt
    assert provider.request.repair_action == "regenerate_video_with_performance_direction"
    assert "performance_direction" in provider.request.quality_pipeline["stages"]


def test_video_generator_routes_external_provider_instead_of_svd(project_data, monkeypatch):
    _, _, scene, _, _ = project_data
    shot_plan = get_video_director_service().plan_scene(scene)

    class FakeProvider:
        name = GenerationProviderName.HTTP_VIDEO_API

        def generate_video(self, _request):
            return GenerationResult("http_video_api", "out.mp4", "video", {})

    monkeypatch.setattr("src.tasks.video_tasks.get_generation_provider", lambda provider_name: FakeProvider())
    monkeypatch.setattr("src.tasks.video_tasks.get_svd_service", lambda: (_ for _ in ()).throw(AssertionError("SVD should not be used")))

    generator = _build_video_generator(scene, shot_plan, "http_video_api", "end.png")

    assert isinstance(generator, _ComfyVideoGenerator)
    assert generator.provider.name == GenerationProviderName.HTTP_VIDEO_API


def test_video_generator_uses_svd_for_local_comfy_without_workflow(project_data, monkeypatch):
    _, _, scene, _, _ = project_data
    shot_plan = get_video_director_service().plan_scene(scene)
    fake_svd = object()
    monkeypatch.setattr("src.tasks.video_tasks.settings.COMFYUI_VIDEO_WORKFLOW_PATH", "")
    monkeypatch.setattr("src.tasks.video_tasks.get_svd_service", lambda: fake_svd)

    generator = _build_video_generator(scene, shot_plan, "local_comfyui", None)

    assert generator is fake_svd


def test_video_aspect_ratio_is_derived_from_generation_size():
    assert _aspect_ratio_for_size(768, 1344) == "4:7"
    assert _aspect_ratio_for_size(1344, 768) == "7:4"
    assert _aspect_ratio_for_size(0, 768) == "unknown"


def test_quality_refinement_uses_previous_review_feedback(tmp_path, monkeypatch):
    from PIL import Image
    from src.services.generation_provider import ImageGenerationRequest, GenerationResult

    class FakeProvider:
        name = GenerationProviderName.LOCAL_COMFYUI

        def __init__(self):
            self.requests = []

        def generate_image(self, request):
            self.requests.append(request)
            shade = 110 + len(self.requests) * 10
            Image.new("RGB", (request.width, request.height), (shade, shade, shade)).save(request.output_path)
            return GenerationResult("local_comfyui", request.output_path, "image", {})

    review_calls = []

    def fake_review(self, index, image_path, scene, prompt, reference_image=None):
        review_calls.append((index, prompt))
        score = 2.0 if index == 1 else 4.6
        return {
            "index": index,
            "path": image_path,
            "status": "needs_review" if index == 1 else "passed",
            "average": score,
            "review": {
                "composition": {"score": 2 if index == 1 else 5, "evidence": "face is cropped and lighting is muddy" if index == 1 else "strong framing"},
                "aesthetic_quality": {"score": 2 if index == 1 else 5, "evidence": "cheap filter look" if index == 1 else "commercial lighting"},
                "visual_integrity": {"score": 2 if index == 1 else 5, "evidence": "broken rendering" if index == 1 else "clean render"},
                "facial_identity": {"score": 4, "evidence": "face matches"},
                "identity_consistency": {"score": 4, "evidence": "wardrobe stable"},
                "issues": [{"severity": "major", "reason": "bad crop on the main actor", "scene_number": 1}],
            },
            "metrics": {"technical_score": score},
        }

    monkeypatch.setattr("src.tasks.image_tasks.ImageQualitySelector.review_candidate", fake_review)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_IMAGE_CANDIDATES", 1)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_IMAGE_REFINEMENT_PASSES", 0)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_IMAGE_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_REQUIRE_IMAGE_REVIEW", False)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_QUALITY_PROMPT_APPEND", "balanced lighting")
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_QUALITY_NEGATIVE_APPEND", "bad crop")
    request = ImageGenerationRequest(
        prompt="short drama still",
        negative_prompt="blurry",
        output_path=str(tmp_path / "scene.png"),
        width=512,
        height=512,
        steps=28,
        cfg_scale=6.0,
        seed=123,
    )

    provider = FakeProvider()
    _, report = _generate_quality_candidates(provider, request, {"scene_number": 1}, None)

    assert "balanced lighting" in review_calls[0][1]
    assert "bad crop on the main actor" not in review_calls[1][1]
    assert "face is cropped" not in review_calls[1][1]
    assert "complete head inside frame" in review_calls[1][1]
    assert "bad crop" in provider.requests[1].negative_prompt
    assert any("face is cropped" in item["request"]["feedback"] for item in report["candidates"])


def test_image_candidate_report_records_reference_contract(tmp_path, monkeypatch):
    from PIL import Image
    from src.services.generation_provider import ImageGenerationRequest, GenerationResult

    class FakeProvider:
        name = GenerationProviderName.LOCAL_COMFYUI

        def __init__(self):
            self.requests = []

        def generate_image(self, request):
            self.requests.append(request)
            Image.new("RGB", (request.width, request.height), (120, 120, 120)).save(request.output_path)
            return GenerationResult("local_comfyui", request.output_path, "image", {"workflow": {"steps": request.steps}})

    def fake_review(self, index, image_path, scene, prompt, reference_image=None):
        from src.services.turnaround_quality import TURNAROUND_FEATURES
        scene["review_prompt"] = prompt
        return {
            "index": index,
            "path": image_path,
            "status": "passed",
            "average": 4.6,
            "review": {"turnaround_feature_scores": {
                feature: {"score": 5, "evidence": "strict side profile matches the frozen reference features"}
                for feature in TURNAROUND_FEATURES["side"]
            }},
            "metrics": {"technical_score": 4.6},
        }

    monkeypatch.setattr("src.tasks.image_tasks.ImageQualitySelector.review_candidate", fake_review)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_IMAGE_CANDIDATES", 1)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_IMAGE_REFINEMENT_PASSES", 0)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_IMAGE_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_REQUIRE_IMAGE_REVIEW", False)
    reference = str(tmp_path / "side.png")
    Image.new("RGB", (32, 32), (20, 120, 20)).save(reference)
    request = ImageGenerationRequest(
        prompt="short drama side profile keyframe",
        negative_prompt="blurry",
        output_path=str(tmp_path / "scene.png"),
        width=512,
        height=512,
        steps=28,
        cfg_scale=6.0,
        seed=123,
        reference_image=reference,
        use_ipadapter=True,
    )
    scene_payload = {
        "scene_number": 1,
        "character_sheet_contract": "Character sheet contract: Alice character-sheet reference view=side; strict side profile",
        "character_sheet_references": [{
            "name": "Alice",
            "view": "side",
            "path": reference,
            "expected_features": {"nose_silhouette": "straight nose bridge"},
        }],
        "visible_characters": [{
            "name": "Alice",
            "appearance": "Alice identity",
            "turnaround_reference": {
                "view": "side",
                "path": reference,
                "expected_features": {"nose_silhouette": "straight nose bridge"},
            },
        }],
        "platform_aesthetic_contract": {
            "prompt": "Platform aesthetic contract: premium mobile short-drama finish",
            "negative_prompt": "AI generated gloss, plastic skin",
            "image_features": ["skin_texture", "phone_readability"],
            "video_features": ["motion_smoothness"],
            "review_instruction": "score platform polish",
        },
    }

    provider = FakeProvider()
    _, report = _generate_quality_candidates(provider, request, scene_payload, reference)

    candidate = report["candidates"][0]
    assert candidate["request"]["reference_image"] == reference
    assert candidate["request"]["use_ipadapter"] is True
    assert candidate["request"]["character_sheet_references"][0]["view"] == "side"
    assert candidate["request"]["identity_contrast_matrix"] == {}
    assert candidate["request"]["platform_aesthetic_contract"]["image_features"] == ["skin_texture", "phone_readability"]
    assert "Platform aesthetic contract: premium mobile short-drama finish" in scene_payload["review_prompt"]
    assert "Character sheet contract" in scene_payload["review_prompt"]
    assert "AI generated gloss" in provider.requests[0].negative_prompt
    assert "plastic skin" in provider.requests[0].negative_prompt
    assert candidate["scene"]["visible_characters"][0]["turnaround_reference"]["view"] == "side"
    assert candidate["scene"]["platform_aesthetic_contract"]["review_instruction"] == "score platform polish"
    assert candidate["scene"]["visible_characters"][0]["turnaround_reference"]["expected_features"]["nose_silhouette"] == "straight nose bridge"


def test_review_feedback_deduplicates_low_score_evidence():
    feedback = _review_feedback([
        {"average": 2, "review": {
            "issues": [{"reason": "bad crop", "scene_number": 1, "severity": "major"}],
            "composition": {"score": 2, "evidence": "bad crop"},
            "visual_integrity": {"score": 1, "evidence": "broken fingers"},
        }}
    ])

    assert "bad crop" in feedback
    assert "broken fingers" in feedback


def test_review_feedback_reads_nested_aesthetic_gate_evidence():
    feedback = _review_feedback([
        {
            "average": 2,
            "review": {
                "platform_aesthetic_scores": {
                    "skin_texture": {"score": 2, "evidence": "plastic skin"},
                    "lighting_quality": {"score": 2, "evidence": "muddy light"},
                },
            },
            "platform_aesthetic_gate": {
                "low": {
                    "production_polish": {"score": 2, "evidence": "low production value"},
                }
            },
        }
    ])

    assert "plastic skin" in feedback
    assert "muddy light" in feedback
    assert "production_polish: low production value" in feedback
    assert "low production value" in feedback


def test_feedback_repair_directive_maps_aesthetic_evidence_to_generation_strategy():
    prompt, negative = _feedback_repair_directive(
        "skin_texture: plastic skin; lighting_quality: muddy light; phone_readability: tiny unreadable face"
    )

    assert "natural skin texture" in prompt
    assert "controlled soft key light" in prompt
    assert "phone-readable face" in prompt
    assert "plastic skin" in negative
    assert "muddy lighting" in negative
    assert "tiny face" in negative


def test_feedback_repair_directive_maps_seed_dance_profile_defects():
    prompt, negative = _feedback_repair_directive(
        "AI generated gloss; wax museum face; messy wardrobe; low-budget set dressing"
    )

    assert "natural skin texture" in prompt
    assert "styled but believable wardrobe" in prompt
    assert "AI generated gloss" in negative
    assert "messy wardrobe" in negative


def test_review_feedback_reads_image_platform_reference_gate():
    feedback = _review_feedback([
        {
            "average": 2,
            "platform_reference_gate": {
                "low": {
                    "seed_dance_gap": {
                        "score": 2,
                        "evidence": "large Seed Dance gap versus premium keyframe reference",
                    },
                    "viewer_scroll_stop_appeal": {
                        "score": 2,
                        "evidence": "first frame lacks scroll-stop appeal",
                    },
                }
            },
        }
    ])

    assert "seed_dance_gap" in feedback
    assert "viewer_scroll_stop_appeal" in feedback


def test_feedback_repair_directive_maps_platform_reference_defects():
    prompt, negative = _feedback_repair_directive(
        "seed_dance_gap: large quality gap versus reference; premium_casting: generic AI portrait; "
        "mobile_frame_value: flat mobile framing; production_design: low-budget locations; "
        "viewer_scroll_stop_appeal: weak first-second hook"
    )

    assert "close the Seed Dance-style platform reference gap" in prompt
    assert "intentionally cast premium drama face" in prompt
    assert "phone-first vertical frame" in prompt
    assert "production-designed practical location" in prompt
    assert "scroll-stopping first-frame appeal" in prompt
    assert "generic AI portrait" in negative
    assert "flat mobile framing" in negative
    assert "low-budget location" in negative


def test_repair_action_from_reports_promotes_auto_image_repair():
    action = _repair_action_from_reports([
        {
            "average": 2,
            "review": {
                "composition": {"score": 2, "evidence": "bad crop on the main actor"},
                "aesthetic_quality": {"score": 2, "evidence": "cheap filter look"},
            },
            "platform_aesthetic_gate": {
                "low": {
                    "production_polish": {"score": 2, "evidence": "low production value"},
                }
            },
        }
    ])

    assert action == "refine_prompt_composition"


def test_quality_refinement_converts_review_failure_into_repair_action(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "GENERATION_QUALITY_PROFILE", 'standard')
    monkeypatch.setattr(settings, "GENERATION_REPAIR_IMAGE_CANDIDATE_MULTIPLIER", 1.5)
    monkeypatch.setattr(settings, "GENERATION_IMAGE_DEDUP_COLOR_DISTANCE", 12.0)
    from PIL import Image
    from src.services.generation_provider import ImageGenerationRequest, GenerationResult

    class FakeProvider:
        name = GenerationProviderName.LOCAL_COMFYUI

        def __init__(self):
            self.requests = []

        def generate_image(self, request):
            self.requests.append(request)
            shade = 40 + len(self.requests) * 30
            Image.new("RGB", (request.width, request.height), (shade, shade, shade)).save(request.output_path)
            return GenerationResult("local_comfyui", request.output_path, "image", {})

    def fake_review(self, index, image_path, scene, prompt, reference_image=None):
        if index == 1:
            return {
                "index": index,
                "path": image_path,
                "status": "needs_review",
                "average": 2.0,
                "review": {
                    "composition": {"score": 2, "evidence": "bad crop on the main actor"},
                    "aesthetic_quality": {"score": 2, "evidence": "cheap filter look"},
                    "visual_integrity": {"score": 3, "evidence": "render is usable but weak"},
                    "facial_identity": {"score": 4, "evidence": "face matches"},
                    "identity_consistency": {"score": 4, "evidence": "wardrobe stable"},
                    "issues": [],
                },
                "metrics": {"technical_score": 2.0},
            }
        return {
            "index": index,
            "path": image_path,
            "status": "passed",
            "average": 4.6,
            "review": {
                "composition": {"score": 5, "evidence": "strong framing"},
                "aesthetic_quality": {"score": 5, "evidence": "commercial lighting"},
                "visual_integrity": {"score": 5, "evidence": "clean render"},
                "facial_identity": {"score": 4, "evidence": "face matches"},
                "identity_consistency": {"score": 4, "evidence": "wardrobe stable"},
                "issues": [],
            },
            "metrics": {"technical_score": 4.6},
        }

    fake_provider = FakeProvider()
    monkeypatch.setattr("src.tasks.image_tasks.ImageQualitySelector.review_candidate", fake_review)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_IMAGE_CANDIDATES", 1)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_IMAGE_REFINEMENT_PASSES", 1)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_IMAGE_MIN_SCORE", 4.0)
    monkeypatch.setattr("src.tasks.image_tasks.settings.GENERATION_REQUIRE_IMAGE_REVIEW", False)
    request = ImageGenerationRequest(
        prompt="short drama still",
        negative_prompt="blurry",
        output_path=str(tmp_path / "scene.png"),
        width=512,
        height=512,
        steps=28,
        cfg_scale=6.0,
        seed=123,
    )

    _, report = _generate_quality_candidates(fake_provider, request, {"scene_number": 1}, None)

    repaired_request = fake_provider.requests[1]
    repaired_candidate = report["candidates"][0]
    # One failed initial image plus a new four-candidate composition pass.
    assert report["search"]["completed_passes"] == 2
    assert report["search"]["generated_candidates"] == len(fake_provider.requests) == 5
    assert "balanced composition" in repaired_request.prompt
    assert "cinematic lighting" in repaired_request.prompt
    assert "tasteful commercial color grade" in repaired_request.prompt
    assert "bad crop" in repaired_request.negative_prompt
    assert "cheap filter look" in repaired_request.negative_prompt
    assert report["quality_budget"]["repair_action"] == "refine_prompt_composition"
    assert report["quality_budget"]["candidate_count"] == 4
    assert repaired_candidate["request"]["repair_action"] == "refine_prompt_composition"
    assert repaired_candidate["request"]["quality_budget"]["candidate_count"] == 4
    assert repaired_candidate["request"]["repair_parameter_profile"]["reason"] == "composition_aesthetic_repair"


def test_append_terms_does_not_duplicate_terms():
    assert _append_terms("blurry, bad crop", "bad crop, watermark") == "blurry, bad crop, watermark"


def test_image_repair_action_adds_targeted_generation_constraints():
    prompt, negative = _apply_image_repair_action(
        "short drama close-up",
        "blurry",
        "regenerate_keyframe_with_prop_constraints",
    )

    assert "readable hands" in prompt
    assert "stable prop color" in prompt
    assert "clean local anatomy" in prompt
    assert "premium commercial still finish" in prompt
    assert "broken fingers" in negative
    assert "disappearing prop" in negative
    assert "twisted wrist" in negative
    assert "random text" in negative
    assert "inpaint scar" in negative
    profile = _repair_parameter_profile("regenerate_keyframe_with_prop_constraints")
    steps, cfg = _quality_parameters(1, 0, 40, 6.0, "regenerate_keyframe_with_prop_constraints")
    assert profile["reason"] == "prop_hand_anatomy_integrity_repair"
    assert steps > 40
    assert cfg < 6.0


def test_image_composition_repair_adds_commercial_framing_constraints():
    prompt, negative = _apply_image_repair_action(
        "short drama still",
        "blurry",
        "refine_prompt_composition",
    )

    assert "balanced composition" in prompt
    assert "cinematic lighting" in prompt
    assert "bad crop" in negative
    assert "low production value" in negative


def test_image_face_aesthetic_repair_adds_natural_skin_constraints():
    prompt, negative = _apply_image_repair_action(
        "short drama close-up",
        "blurry",
        "refine_face_aesthetic_detail",
    )

    assert "natural skin texture with subtle pores" in prompt
    assert "clean catchlights" in prompt
    assert "plastic skin" in negative
    assert "AI generated gloss" in negative
    assert "cheap beauty filter" in negative
    profile = _repair_parameter_profile("refine_face_aesthetic_detail")
    assert profile["reason"] == "face_aesthetic_detail_repair"
    steps, cfg = _quality_parameters(1, 0, 40, 6.0, "refine_face_aesthetic_detail")
    assert steps > 40
    assert cfg < 6.0


def test_image_identity_lock_repair_adds_character_sheet_constraints():
    prompt, negative = _apply_image_repair_action(
        "short drama close-up",
        "blurry",
        "regenerate_keyframe_with_identity_lock",
    )

    assert "lock the approved character-sheet identity" in prompt
    assert "preserve exact face geometry" in prompt
    assert "wardrobe color and silhouette" in prompt
    assert "wrong view angle" in negative
    assert "same-face cast" in negative


def test_image_role_separation_repair_adds_identity_contrast_constraints():
    prompt, negative = _apply_image_repair_action(
        "two characters argue in a hallway",
        "blurry",
        "regenerate_keyframe_with_role_separation",
    )
    profile = _repair_parameter_profile("regenerate_keyframe_with_role_separation")
    steps, cfg = _quality_parameters(1, 0, 40, 6.0, "regenerate_keyframe_with_role_separation")

    assert "multi-character role separation" in prompt
    assert "identity contrast matrix" in prompt
    assert "each named character's unique face geometry" in prompt
    assert "same-face casting" in negative
    assert "copied facial geometry" in negative
    assert profile["reason"] == "multi_character_role_separation_repair"
    assert steps > 40
    assert cfg < 6.0


def test_image_project_style_repair_adds_visual_bible_constraints():
    prompt, negative = _apply_image_repair_action(
        "short drama hallway confrontation",
        "blurry",
        "refine_project_style_consistency",
    )
    profile = _repair_parameter_profile("refine_project_style_consistency")
    steps, cfg = _quality_parameters(1, 0, 40, 6.0, "refine_project_style_consistency")

    assert "project visual style bible" in prompt
    assert "commercial color grade" in prompt
    assert "wardrobe palette" in prompt
    assert "style drift between shots" in negative
    assert "random color grade" in negative
    assert profile["reason"] == "project_style_consistency_repair"
    assert steps > 40
    assert cfg < 6.0


def test_unknown_image_repair_action_keeps_prompt_unchanged():
    assert _apply_image_repair_action("prompt", "negative", "unknown_action") == ("prompt", "negative")


def test_video_repair_action_lowers_motion_and_noise():
    motion, noise = _apply_video_repair_action(150, 0.08, "lower_motion_and_regenerate_video")

    assert motion == 87
    assert noise == 0.036


def test_video_repair_action_raises_motion_floor():
    motion, noise = _apply_video_repair_action(120, 0.02, "increase_motion_and_regenerate_video")

    assert motion == 146
    assert noise == 0.026


def test_video_repair_action_raises_performance_direction_slightly():
    motion, noise = _apply_video_repair_action(120, 0.02, "regenerate_video_with_performance_direction")

    assert motion == 129
    assert noise == 0.024


def test_video_repair_action_stabilizes_commercial_aesthetic_pass():
    motion, noise = _apply_video_repair_action(120, 0.02, "refine_video_commercial_aesthetic")
    prompt, negative = _apply_video_repair_prompt(
        "directed short-drama clip",
        "identity drift",
        "refine_video_commercial_aesthetic",
    )

    assert motion == 103
    assert noise == 0.013
    assert "platform-reference gap" in prompt
    assert "scroll-stopping" in prompt
    assert "premium lighting" in prompt
    assert "temporal skin texture" in prompt
    assert "low mobile frame value" in negative
    assert "washed-out color grade" in negative
    assert "waxy skin in motion" in negative
    assert "face morphing" in negative


def test_video_repair_action_stabilizes_final_composition_finish():
    motion, noise = _apply_video_repair_action(120, 0.04, "refine_final_composition_finish")
    prompt, negative = _apply_video_repair_prompt(
        "directed short-drama episode",
        "identity drift",
        "refine_final_composition_finish",
    )

    assert motion == 105
    assert noise == 0.037
    assert "Unify the final episode finish" in prompt
    assert "skin tone mismatch" in negative


def test_video_repair_action_from_candidates_detects_flat_performance():
    action = _video_repair_action_from_candidates([
        {
            "index": 1,
            "status": "needs_review",
            "average": 4.4,
            "scene": {"scene_number": 1},
            "video_performance_gate": {
                "status": "needs_review",
                "low": {
                    "emotion_readability": {"score": 2, "evidence": "flat acting and unreadable emotion"},
                    "dialogue_reaction": {"score": 2, "evidence": "no reaction to dialogue"},
                },
                "missing": [],
            },
        }
    ])

    assert action == "regenerate_video_with_performance_direction"


def test_video_repair_action_from_candidates_detects_commercial_aesthetic_failure():
    action = _video_repair_action_from_candidates([
        {
            "index": 1,
            "status": "needs_review",
            "average": 4.4,
            "scene": {"scene_number": 1},
            "video_aesthetic_gate": {
                "status": "needs_review",
                "low": {
                    "commercial_aesthetic": {
                        "score": 2,
                        "evidence": "commercial_aesthetic low: muddy lighting and weak production value",
                    },
                },
                "missing": [],
            },
        }
    ])

    assert action == "refine_video_commercial_aesthetic"


def test_unknown_video_repair_action_keeps_parameters_unchanged():
    assert _apply_video_repair_action(150, 0.08, "manual_review") == (150, 0.08)


def test_unknown_video_repair_prompt_keeps_text_unchanged():
    assert _apply_video_repair_prompt("prompt", "negative", "manual_review") == ("prompt", "negative")


@pytest.mark.parametrize('sequence', [False, True])
def test_formal_video_rejects_media_smoke_before_gpu(project_data,tmp_path,monkeypatch,sequence):
    from src.tasks import video_tasks
    db, project, scene, _, _ = project_data
    source = tmp_path / 'Media_Smoke' / 'probe.png'
    source.parent.mkdir(); source.write_bytes(b'preview')
    scene.image_path = str(source)
    scene.video_path = str(tmp_path / 'old.mp4')
    Path(scene.video_path).write_bytes(b'old')
    db.commit(); sid,pid=scene.id,project.id
    monkeypatch.setattr(video_tasks,'get_db',lambda: iter([db]))
    monkeypatch.setattr(video_tasks,'_configured_video_provider_name', Mock(side_effect=AssertionError('provider called')))
    task=video_tasks.generate_sequence_video_task if sequence else video_tasks.generate_video_task
    monkeypatch.setattr(task,'update_state',Mock())
    with pytest.raises(ValueError,match='preview-only'):
        task.run([sid] if sequence else sid,pid,123)
    assert db.query(Scene).filter(Scene.id==sid).one().video_path==str(tmp_path/'old.mp4')
    assert (tmp_path/'old.mp4').read_bytes()==b'old'
    video_tasks._configured_video_provider_name.assert_not_called()


def test_formal_composition_does_not_accept_preview_even_with_quality_sidecar(tmp_path):
    from types import SimpleNamespace
    from src.tasks.composition_tasks import _read_scene_image_quality_report
    for directory in ('media_smoke','images'):
        p=tmp_path/directory/'image.png';p.parent.mkdir();p.write_bytes(b'test')
        payload={'status':'passed','image_sha256':file_hash(p)}
        write_report(p.with_suffix('.quality.json'),payload)
        actual=_read_scene_image_quality_report(SimpleNamespace(image_path=str(p)))
        assert actual == (None if directory=='media_smoke' else payload)
        if directory=='images':
            p.write_bytes(b'changed');assert _read_scene_image_quality_report(SimpleNamespace(image_path=str(p))) is None


def test_full_body_framing_preserves_explicit_character_angle():
    assert _turnaround_view_for_scene(None, "全身背影") == "back"
    assert _turnaround_view_for_scene(None, "full body side profile") == "side"
    assert _turnaround_view_for_scene(None, "全身右侧45度侧脸") == "three_quarter_right"
