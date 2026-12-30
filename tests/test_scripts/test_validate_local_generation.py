import hashlib
import json
import sys

from scripts import validate_local_generation as validator
from src.services import video_engine_preflight
from src.services.generation_quality_policy import IMAGE_REPAIR_ACTIONS

PRODUCTION_CASE_IDS = ("establishing", "discovery", "prop", "reaction", "reverse_shot", "stylized", "two_character_confrontation")

CASE_CATEGORIES = {
    "establishing": ["establishing"],
    "discovery": ["single_character_identity", "prop_story_evidence"],
    "prop": ["prop_story_evidence"],
    "reaction": ["single_character_identity", "reaction_closeup"],
    "reverse_shot": ["distinct_role_reverse_shot"],
    "stylized": ["single_character_identity", "stylized_generated_source"],
    "two_character_confrontation": ["two_character_regional_identity"],
}


def test_cli_repair_actions_cover_every_image_repair_profile():
    assert set(validator.IMAGE_REPAIR_ACTIONS) == set(IMAGE_REPAIR_ACTIONS) == {
        "regenerate_keyframe_with_identity_lock",
        "regenerate_keyframe_with_role_separation",
        "refine_prompt_composition",
        "refine_project_style_consistency",
        "refine_face_aesthetic_detail",
        "regenerate_keyframe_with_prop_constraints",
    }


def write_json(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")


def rendered_cases(*ids, render_profile=None):
    return {
        "status": "rendered_pending_human_review",
        "render_profile": render_profile or {
            "quality_mode": "ultra",
            "optimization_mode": "quality",
            "prompt_optimization": True,
            "parameter_optimization": True,
        },
        "cases": [
            {
                "id": item,
                "image": f"{item}.png",
                "scene": {"scene_number": index + 1, "visual_description": f"{item} validation scene", **({
                    "visible_characters": [{"name": "Alice"}, {"name": "Victor"}],
                    "character_sheet_references": [{"name": "Alice", "path": "alice.png"}, {"name": "Victor", "path": "victor.png"}],
                } if item == "two_character_confrontation" else {})},
                "validation_categories": CASE_CATEGORIES.get(item, []),
                "actual_workflow": {"steps": 45, "cfg": 7.0, "sampler_name": "dpmpp_2m", **({
                    "identity_bindings": [{"regional_mask": True}, {"regional_mask": True}],
                } if item == "two_character_confrontation" else {})},
            }
            for index, item in enumerate(ids)
        ],
    }


def passed_video_review():
    return {
        "status": "passed",
        "batches": [{
            "platform_score": 4.2,
            "video_aesthetic_gate": {
                "status": "passed",
                "average": 4.2,
                "missing": [],
                "low": {},
            },
            "platform_reference_gate": {
                "status": "passed",
                "average": 4.2,
                "missing": [],
                "low": {},
            },
            "character_distinctiveness_gate": {
                "status": "passed",
                "average": 4.2,
                "missing": [],
                "low": {},
            },
            "video_performance_gate": {
                "status": "passed",
                "average": 4.2,
                "missing": [],
                "low": {},
            },
            "review": {
                "story_match": {"score": 4, "evidence": "scene matches"},
                "composition": {"score": 4, "evidence": "framing is usable"},
                "aesthetic_quality": {"score": 4, "evidence": "commercial short-drama look"},
                "visual_integrity": {"score": 4, "evidence": "no broken anatomy"},
                "facial_identity": {"score": 4, "evidence": "face matches"},
                "identity_consistency": {"score": 4, "evidence": "identity stable"},
                "temporal_consistency": {"score": 4, "evidence": "motion stable"},
            }
        }],
    }


def passed_final_video_review(engine_id, *, average=4.5, status="passed"):
    return {
        "status": status,
        "average": average,
        "provider_metadata": {
            "local_engine_route": {"engine_id": engine_id},
        },
        "gate_scores": {
            "facial_identity": 4.4,
            "identity_consistency": 4.4,
            "temporal_consistency": 4.3,
        },
        "platform_score": 4.3,
        "video_aesthetic_gate": {"status": "passed"},
        "video_performance_gate": {"status": "passed"},
    }


def passed_seed_dance_baseline(tmp_path):
    contact_sheet = tmp_path / "seed_dance_contact_sheet.png"
    contact_sheet.write_bytes(b"visual comparison evidence")
    candidate = tmp_path / "candidate.mp4"
    baseline = tmp_path / "baseline.mp4"
    candidate.write_bytes(b"candidate video")
    baseline.write_bytes(b"baseline video")
    return {
        "kind": "seed_dance_baseline_comparison",
        "status": "passed",
        "score": 4.2,
        "min_score": 4.0,
        "contact_sheet_path": str(contact_sheet),
        "candidate_video_path": str(candidate),
        "baseline_video_path": str(baseline),
        "candidate_sha256": hashlib.sha256(candidate.read_bytes()).hexdigest(),
        "baseline_sha256": hashlib.sha256(baseline.read_bytes()).hexdigest(),
        "gates": {name: True for name in validator.REQUIRED_BASELINE_GATES},
    }


def passed_image_review(*ids):
    return {
        "status": "passed",
        "cases": [
            {
                "id": item,
                "status": "passed",
                "average": 4.4,
                "platform_score": 4.3,
                "review": {
                    "facial_identity": {"score": 4, "evidence": "face matches"},
                    "identity_consistency": {"score": 4, "evidence": "wardrobe stable"},
                },
                "platform_aesthetic_gate": {
                    "status": "passed",
                    "scores": {},
                    "low": {},
                    "missing": [],
                },
                "platform_reference_gate": {
                    "status": "passed",
                    "scores": {},
                    "low": {},
                    "missing": [],
                },
            }
            for item in ids
        ],
    }


def passed_manual_review(*ids):
    return {
        "cases": [
            {
                "id": item,
                "score": 4.5 if index == 0 else 4.0,
                "decision": "accept",
                "dimension_scores": {
                    "identity_match": 4.3,
                    "character_distinctiveness": 4.2,
                    "phone_readability": 4.2,
                    "platform_aesthetic": 4.1,
                    "visual_integrity": 4.2,
                    "story_match": 4.4,
                },
                "note": "case passes human review",
            }
            for index, item in enumerate(ids)
        ],
        "clip": {
            "score": 4.3,
            "decision": "accept",
            "dimension_scores": {
                "identity_stability": {"score": 4.2, "evidence": "identity and wardrobe stay stable in the full clip"},
                "temporal_motion": {"score": 4.1, "evidence": "motion remains smooth with no major flicker"},
                "acting_performance": {"score": 4.0, "evidence": "gaze and reaction read clearly enough for dialogue"},
                "commercial_aesthetic": {"score": 4.1, "evidence": "lighting and color hold premium short-drama value"},
                "seed_dance_gap": {"score": 4.0, "evidence": "reference contact sheet gap is acceptable for review"},
                "composition_continuity": {"score": 4.2, "evidence": "frame direction and crop stay consistent enough"},
            },
            "watched_full_clip": True,
            "watched_seed_dance_contact_sheet": True,
            "candidate_video": "https://example.test/candidate.mp4",
            "seed_dance_contact_sheet": "seed_dance_contact_sheet.png",
            "note": "full clip is stable enough for candidate review against the contact sheet",
        },
    }


def test_review_models_endpoint_uses_llama_cpp_openai_contract(monkeypatch):
    monkeypatch.setattr(validator.settings, "LOCAL_REVIEW_BASE_URL", "http://127.0.0.1:8080")

    assert validator._review_models_endpoint() == "http://127.0.0.1:8080/v1/models"


def test_default_validation_cases_carry_scene_review_context():
    cases = json.loads((validator.Path("examples") / "local_generation_cases.json").read_text(encoding="utf-8"))

    assert cases
    assert all(case.get("scene", {}).get("scene_number") for case in cases)
    assert all(case.get("scene", {}).get("visual_description") for case in cases)
    assert all(case.get("scene", {}).get("reference_requirements") for case in cases)
    character_cases = [
        case for case in cases
        if case["id"] in {"discovery", "reaction", "reverse_shot", "stylized"}
    ]
    assert all(case["scene"]["visible_characters"] for case in character_cases)
    assert any(case["scene"]["visible_characters"][0]["name"] == "Victor" for case in character_cases)
    coverage = validator._sample_coverage({"cases": cases})
    declared = set().union(*(set(case["validation_categories"]) for case in cases))
    assert declared == set(validator.REQUIRED_SAMPLE_COVERAGE)
    assert coverage["passed"] is False
    assert coverage["missing"] == ["two_character_regional_identity"]


def test_installed_review_models_reads_openai_models(monkeypatch):
    calls = []

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": [{"id": "qwen2.5-vl"}, {"name": "fallback-vlm"}]}

    class FakeClient:
        def __init__(self, **kwargs):
            calls.append(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def get(self, url):
            calls.append({"url": url})
            return FakeResponse()

    monkeypatch.setattr(validator.settings, "LOCAL_REVIEW_BASE_URL", "http://127.0.0.1:8080/v1")
    monkeypatch.setattr(validator.httpx, "Client", FakeClient)

    assert validator._installed_review_models() == ["qwen2.5-vl", "fallback-vlm"]
    assert calls[0]["trust_env"] is False
    assert calls[1]["url"] == "http://127.0.0.1:8080/v1/models"


def test_video_workflow_preflight_skips_when_unconfigured(monkeypatch):
    monkeypatch.setattr(validator.settings, "COMFYUI_VIDEO_WORKFLOW_PATH", "")

    report = validator.preflight_video_workflow()

    assert report["status"] == "skipped"
    assert report["checks"]["configured"] is False


def test_production_video_preflight_blocks_svd_only(monkeypatch):
    monkeypatch.setattr(validator.settings, "COMFYUI_VIDEO_WORKFLOW_PATH", "")

    report = validator.preflight_production_video_engine()

    assert report["status"] == "production_not_ready"
    assert "COMFYUI_VIDEO_WORKFLOW_PATH" in report["action_items"][0]


def test_production_video_preflight_accepts_configured_http_provider(monkeypatch):
    monkeypatch.setattr(validator.settings, "GENERATION_PROVIDER", "http_video_api")
    monkeypatch.setenv("HTTP_VIDEO_ENDPOINT", "https://gateway.example/video")
    monkeypatch.setenv("HTTP_VIDEO_API_KEY", "secret")
    monkeypatch.setattr(video_engine_preflight, "preflight_video_workflow", lambda *_args, **_kwargs: {"status": "skipped"})

    report = validator.preflight_production_video_engine()

    assert report["status"] == "ready_for_production_video_test"
    assert report["provider"]["status"] == "configured"


def test_video_workflow_preflight_blocks_missing_video_contract(tmp_path, monkeypatch):
    workflow = tmp_path / "video.json"
    workflow.write_text(json.dumps({
        "1": {"class_type": "LoadImage", "inputs": {"image": "literal.png"}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": "literal prompt"}},
    }), encoding="utf-8")

    class FakeService:
        def __init__(self, *args, **kwargs):
            self.client = type("Client", (), {"close": lambda _self: None})()

        def _replace_workflow_placeholders(self, workflow, _replacements):
            return workflow

        def preflight(self, _workflow):
            return None

    monkeypatch.setattr(video_engine_preflight, "ComfyUIService", FakeService)

    report = validator.preflight_video_workflow(workflow_path=str(workflow))

    assert report["status"] == "blocked"
    assert report["checks"]["has_reference_placeholder"] is False
    assert report["checks"]["has_prompt_placeholder"] is False
    assert report["checks"]["has_quality_profile_placeholder"] is False
    assert report["checks"]["has_repair_action_placeholder"] is False
    assert report["checks"]["has_quality_pipeline_placeholder"] is False
    assert report["checks"]["has_continuity_reference_placeholder"] is False
    assert report["checks"]["has_likely_video_output"] is False
    assert any("{reference_image}" in item for item in report["action_items"])
    assert any("positive CLIP" in item for item in report["action_items"])
    assert any("frame_count" in item for item in report["action_items"])
    assert any("video output node" in item for item in report["action_items"])


def test_video_workflow_preflight_blocks_missing_quality_placeholders(tmp_path, monkeypatch):
    workflow = tmp_path / "video.json"
    workflow.write_text(json.dumps({
        "1": {"class_type": "LoadImage", "inputs": {"image": "{reference_image}"}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": "{prompt}"}},
        "3": {"class_type": "VHS_VideoCombine", "inputs": {"filename_prefix": "{output_prefix}"}},
    }), encoding="utf-8")

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"devices": [{"name": "RTX 3060"}]}

    class FakeClient:
        def get(self, _url):
            return FakeResponse()

        def close(self):
            return None

    class FakeService:
        def __init__(self, *args, **kwargs):
            self.client = FakeClient()
            self.base_url = "http://127.0.0.1:8188"

        def _replace_workflow_placeholders(self, workflow, _replacements):
            return workflow

        def preflight(self, _workflow):
            return None

    monkeypatch.setattr(video_engine_preflight, "ComfyUIService", FakeService)

    report = validator.preflight_video_workflow(workflow_path=str(workflow))

    assert report["status"] == "blocked"
    assert report["checks"]["has_reference_placeholder"] is True
    assert report["checks"]["has_prompt_placeholder"] is True
    assert report["checks"]["has_quality_profile_placeholder"] is False
    assert report["checks"]["has_repair_action_placeholder"] is False
    assert report["checks"]["has_quality_pipeline_placeholder"] is False
    assert any("negative_prompt" in item for item in report["action_items"])
    assert any("width and height" in item for item in report["action_items"])
    assert any("native video length" in item for item in report["action_items"])
    assert any("Bind seed" in item for item in report["action_items"])


def test_video_workflow_preflight_accepts_placeholder_contract(tmp_path, monkeypatch):
    workflow = tmp_path / "video.json"
    workflow.write_text(json.dumps({
        "1": {"class_type": "LoadImage", "inputs": {"image": "{reference_image}"}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": "{prompt}"}},
        "2b": {"class_type": "CLIPTextEncode", "inputs": {"text": "{negative_prompt}"}},
        "3": {"class_type": "LoadImage", "inputs": {"image": "{last_frame}"}},
        "3b": {"class_type": "LoadImage", "inputs": {"image": "{continuity_reference_image}"}},
        "3c": {"class_type": "ReferenceStack", "inputs": {"images": "{reference_images_json}"}},
        "4": {
            "class_type": "VideoQualitySwitch",
            "inputs": {
                "quality_mode": "{quality_mode}",
                "repair_action": "{repair_action}",
                "pipeline": "{quality_pipeline_json}",
                "spatial_plan": "{spatial_plan_json}",
                "spatial_references": "{spatial_control_references_json}",
                "spatial_contract": "{spatial_asset_pack_json}",
            },
        },
        "4b": {"class_type": "EmptyHunyuanLatentVideo", "inputs": {
            "width": "{width}", "height": "{height}", "length": "{num_frames}",
        }},
        "4c": {"class_type": "KSamplerAdvanced", "inputs": {"noise_seed": "{seed}"}},
        "5": {"class_type": "VHS_VideoCombine", "inputs": {
            "filename_prefix": "{output_prefix}", "fps": "{fps}",
        }},
    }), encoding="utf-8")

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"devices": [{"name": "RTX 3060"}]}

    class FakeClient:
        def get(self, _url):
            return FakeResponse()

        def close(self):
            return None

    class FakeService:
        def __init__(self, *args, **kwargs):
            self.client = FakeClient()
            self.base_url = "http://127.0.0.1:8188"

        def _replace_workflow_placeholders(self, workflow, _replacements):
            return workflow

        def preflight(self, _workflow):
            return None

    monkeypatch.setattr(video_engine_preflight, "ComfyUIService", FakeService)

    report = validator.preflight_video_workflow(workflow_path=str(workflow))

    assert report["status"] == "ready_for_live_test"
    assert report["checks"]["has_end_frame_placeholder"] is True
    assert report["checks"]["has_quality_profile_placeholder"] is True
    assert report["checks"]["has_repair_action_placeholder"] is True
    assert report["checks"]["has_quality_pipeline_placeholder"] is True
    assert report["checks"]["has_spatial_plan_placeholder"] is True
    assert report["checks"]["has_spatial_control_references_placeholder"] is True
    assert report["checks"]["has_spatial_asset_contract_placeholder"] is True
    assert report["checks"]["has_continuity_reference_placeholder"] is True
    assert report["checks"]["has_reference_images_placeholder"] is True
    assert report["placeholders"] == [
        "continuity_reference_image", "fps", "height", "last_frame", "negative_prompt", "num_frames",
        "output_prefix", "prompt", "quality_mode",
        "quality_pipeline_json", "reference_image", "reference_images_json", "repair_action",
        "seed", "spatial_asset_pack_json", "spatial_control_references_json", "spatial_plan_json", "width",
    ]
    assert report["likely_output_nodes"][0]["class_type"] == "VHS_VideoCombine"
    assert report["action_items"] == []


def test_render_images_uses_production_quality_profile(tmp_path, monkeypatch):
    calls = []

    class FakeClient:
        def close(self):
            return None

    class FakeComfyUIService:
        def __init__(self, *args, **kwargs):
            self.client = FakeClient()

        def generate_image(self, **kwargs):
            calls.append(kwargs)
            path = tmp_path / "rendered.png"
            path.write_bytes(b"image")
            (tmp_path / "rendered.workflow.json").write_text(json.dumps({
                "8": {"class_type": "KSampler", "inputs": {"steps": 45, "cfg": 7.0, "seed": 123}},
                "7": {"class_type": "EmptyLatentImage", "inputs": {"width": 1344, "height": 768}},
            }), encoding="utf-8")
            return str(path)

    monkeypatch.setattr(validator, "ComfyUIService", FakeComfyUIService)

    report = validator.render_images(
        [{
            "id": "case_1",
            "prompt": "woman reads a letter in a cinematic office",
            "seed": 123,
            "reference_image": "alice_front.png",
            "scene": {
                "scene_number": 3,
                "visual_description": "Alice reads a letter in a cinematic office",
                "visible_characters": [{"name": "Alice", "appearance": "Alice identity"}],
            },
        }],
        tmp_path,
    )

    assert report["status"] == "rendered_pending_human_review"
    assert calls[0]["reference_image"] == "alice_front.png"
    assert calls[0]["use_ipadapter"] is True
    assert calls[0]["quality_mode"] == "ultra"
    assert calls[0]["optimization_mode"] == "quality"
    assert calls[0]["enable_prompt_optimization"] is True
    assert calls[0]["enable_parameter_optimization"] is True
    assert report["render_profile"]["quality_mode"] == "ultra"
    assert report["cases"][0]["source_prompt"] == "woman reads a letter in a cinematic office"
    assert report["cases"][0]["scene"]["scene_number"] == 3
    assert report["cases"][0]["scene"]["visible_characters"][0]["name"] == "Alice"
    assert report["cases"][0]["actual_workflow"]["steps"] == 45
    assert report["cases"][0]["request"]["quality_mode"] == "ultra"
    assert report["cases"][0]["request"]["reference_image"] == "alice_front.png"
    assert report["cases"][0]["request"]["enable_parameter_optimization"] is True


def test_render_images_applies_repair_action_constraints(tmp_path, monkeypatch):
    calls = []

    class FakeClient:
        def close(self):
            return None

    class FakeComfyUIService:
        def __init__(self, *args, **kwargs):
            self.client = FakeClient()

        def generate_image(self, **kwargs):
            calls.append(kwargs)
            path = tmp_path / "repair.png"
            path.write_bytes(b"image")
            (tmp_path / "repair.workflow.json").write_text(json.dumps({
                "8": {"class_type": "KSampler", "inputs": {"steps": kwargs["steps"], "cfg": kwargs["cfg_scale"], "seed": 321}},
            }), encoding="utf-8")
            return str(path)

    monkeypatch.setattr(validator, "ComfyUIService", FakeComfyUIService)
    monkeypatch.setattr(validator.settings, "GENERATION_STEP_VARIATION", 0)
    monkeypatch.setattr(validator.settings, "GENERATION_CFG_VARIATION", 0)

    report = validator.render_images(
        [{"id": "face", "prompt": "premium short drama close-up", "seed": 321}],
        tmp_path,
        repair_action="refine_face_aesthetic_detail",
    )

    assert report["status"] == "rendered_pending_human_review"
    assert calls[0]["steps"] == validator.settings.GENERATION_STEPS + 12
    assert calls[0]["cfg_scale"] == round(validator.settings.GENERATION_CFG - 0.35, 2)
    assert "natural skin texture" in calls[0]["prompt"]
    assert "plastic skin" in calls[0]["negative_prompt"]
    assert report["render_profile"]["repair_action"] == "refine_face_aesthetic_detail"
    assert report["cases"][0]["request"]["repair_action"] == "refine_face_aesthetic_detail"
    assert report["cases"][0]["request"]["repair_parameter_profile"]["reason"] == "face_aesthetic_detail_repair"


def test_render_images_can_target_one_scene_number(tmp_path, monkeypatch):
    calls = []

    class FakeClient:
        def close(self):
            return None

    class FakeComfyUIService:
        def __init__(self, *args, **kwargs):
            self.client = FakeClient()

        def generate_image(self, **kwargs):
            calls.append(kwargs)
            path = tmp_path / f"rendered_{len(calls)}.png"
            path.write_bytes(b"image")
            return str(path)

    monkeypatch.setattr(validator, "ComfyUIService", FakeComfyUIService)

    report = validator.render_images(
        [
            {"id": "first", "prompt": "first scene", "seed": 1, "scene": {"scene_number": 1}},
            {"id": "second", "prompt": "second scene", "seed": 2, "scene": {"scene_number": 2}},
        ],
        tmp_path,
        repair_action="refine_prompt_composition",
        scene_number=2,
    )

    assert report["status"] == "rendered_pending_human_review"
    assert len(calls) == 1
    assert report["render_profile"]["target_scene_number"] == 2
    assert report["cases"][0]["id"] == "second"
    assert report["cases"][0]["request"]["repair_action"] == "refine_prompt_composition"
    assert report["skipped_cases"] == [{
        "id": "first",
        "scene_number": 1,
        "reason": "scene_number_filter",
    }]


def test_render_images_reports_error_when_scene_filter_matches_nothing(tmp_path, monkeypatch):
    class FakeClient:
        def close(self):
            return None

    class FakeComfyUIService:
        def __init__(self, *args, **kwargs):
            self.client = FakeClient()

        def generate_image(self, **_kwargs):
            raise AssertionError("generate_image should not be called")

    monkeypatch.setattr(validator, "ComfyUIService", FakeComfyUIService)

    report = validator.render_images(
        [{"id": "first", "prompt": "first scene", "seed": 1, "scene": {"scene_number": 1}}],
        tmp_path,
        scene_number=9,
    )

    assert report["status"] == "error"
    assert "scene_number=9" in report["error"]
    assert report["cases"] == []


def test_review_images_builds_repair_queue_for_failed_keyframes(tmp_path, monkeypatch):
    write_json(tmp_path / "render.json", {
        "status": "rendered_pending_human_review",
        "cases": [{
            "id": "discovery",
            "image": "discovery.png",
            "prompt": "Alice reacts in a premium office",
            "scene": {"scene_number": 7, "visual_description": "Alice reacts in a premium office"},
        }],
    })

    class FakeSelector:
        def review_candidate(self, index, image_path, scene, prompt, reference=None):
            return {
                "index": index,
                "path": str(image_path),
                "status": "passed",
                "average": 4.4,
                "platform_score": 3.0,
                "review": {
                    "facial_identity": {"score": 4, "evidence": "face matches"},
                    "identity_consistency": {"score": 4, "evidence": "wardrobe stable"},
                },
                "platform_aesthetic_gate": {
                    "status": "needs_review",
                    "low": {
                        "skin_texture": {"score": 2, "evidence": "plastic skin"},
                    },
                },
            }

    monkeypatch.setattr(validator, "ImageQualitySelector", lambda: FakeSelector())

    report = validator.review_images(tmp_path)

    assert report["status"] == "needs_review"
    assert report["repair_queue"][0]["action"] == "refine_face_aesthetic_detail"
    assert report["repair_queue"][0]["scene_number"] == 7


def test_review_images_uses_per_case_reference_and_scene_contract(tmp_path, monkeypatch):
    write_json(tmp_path / "render.json", {
        "status": "rendered_pending_human_review",
        "cases": [{
            "id": "side_profile",
            "image": "side_profile.png",
            "prompt": "Alice side profile in a premium office",
            "scene": {
                "scene_number": 4,
                "visual_description": "Alice side profile in a premium office",
                "turnaround_view": "side",
                "turnaround_expected_features": {"nose_silhouette": "straight nose bridge"},
                "visible_characters": [{"name": "Alice", "appearance": "Alice identity"}],
            },
            "request": {"reference_image": "alice_side.png"},
        }],
    })

    class FakeSelector:
        def review_candidate(self, index, image_path, scene, prompt, reference=None):
            assert reference == "alice_side.png"
            assert scene["turnaround_view"] == "side"
            assert scene["turnaround_expected_features"]["nose_silhouette"] == "straight nose bridge"
            assert scene["visible_characters"][0]["name"] == "Alice"
            return {
                "index": index,
                "path": str(image_path),
                "status": "passed",
                "average": 4.4,
                "platform_score": 4.2,
                "review": {
                    "facial_identity": {"score": 4, "evidence": "profile matches"},
                    "identity_consistency": {"score": 4, "evidence": "wardrobe stable"},
                },
                "platform_aesthetic_gate": {"status": "passed", "low": {}, "missing": []},
            }

    monkeypatch.setattr(validator, "ImageQualitySelector", lambda: FakeSelector())

    report = validator.review_images(tmp_path)

    assert report["status"] == "passed"
    assert report["repair_queue"] == []


def test_validation_summary_requires_manual_scores(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["manual_review_present"] is False
    assert any("manual_review.json" in item for item in report["action_items"])


def test_manual_review_template_writes_dimension_scaffold(tmp_path):
    write_json(tmp_path / "render.json", rendered_cases("discovery", "reaction"))
    write_json(tmp_path / "seed_dance_baseline_comparison.json", {
        "status": "passed",
        "contact_sheet_path": str(tmp_path / "seed_dance_contact_sheet.png"),
    })

    template = validator.build_manual_review_template(tmp_path)

    assert template["status"] == "template"
    assert template["target_path"].endswith("manual_review.json")
    assert len(template["cases"]) == 2
    assert template["cases"][0]["dimension_scores"] == {
        "identity_match": None,
        "character_distinctiveness": None,
        "phone_readability": None,
        "platform_aesthetic": None,
        "visual_integrity": None,
        "story_match": None,
    }
    assert template["clip"]["dimension_scores"]["acting_performance"] is None
    assert template["clip"]["dimension_scores"]["seed_dance_gap"] is None
    assert template["clip"]["dimension_evidence"]["acting_performance"] is None
    assert template["clip"]["seed_dance_contact_sheet"].endswith("seed_dance_contact_sheet.png")
    assert (tmp_path / "manual_review_template.json").is_file()
    markdown = (tmp_path / "manual_review_template.md").read_text(encoding="utf-8")
    assert "Manual Review Template" in markdown
    assert "Overall evidence note" in markdown
    assert "identity_match" in markdown


def test_compare_baseline_cli_writes_contact_sheet_to_output(tmp_path, monkeypatch, capsys):
    seen = {}
    (tmp_path / "candidate.mp4").write_bytes(b"candidate")
    (tmp_path / "baseline.mp4").write_bytes(b"baseline")

    def fake_compare(candidate, baseline, artifact_dir=None):
        seen["candidate"] = candidate
        seen["baseline"] = baseline
        seen["artifact_dir"] = artifact_dir
        return {
            "kind": "seed_dance_baseline_comparison",
            "status": "passed",
            "contact_sheet_path": str(artifact_dir / "seed_dance_contact_sheet.png"),
        }

    monkeypatch.setattr(validator, "compare_video_baseline", fake_compare)
    monkeypatch.setattr(sys, "argv", [
        "validate_local_generation.py",
        "compare-baseline",
        "--output",
        str(tmp_path),
        "--candidate",
        str(tmp_path / "candidate.mp4"),
        "--baseline",
        str(tmp_path / "baseline.mp4"),
    ])

    assert validator.main() == 0
    capsys.readouterr()
    assert seen["artifact_dir"] == tmp_path
    report = json.loads((tmp_path / "seed_dance_baseline_comparison.json").read_text(encoding="utf-8"))
    assert report["contact_sheet_path"].endswith("seed_dance_contact_sheet.png")


def test_omni_summary_requires_matching_worker_output_and_reviews(tmp_path, monkeypatch):
    from src.services.local_omni_provider import LTX_MODEL, omni_configuration_fingerprint

    monkeypatch.setenv("LOCAL_OMNI_ENDPOINT", "http://worker.test/v1/videos")
    monkeypatch.setattr(validator.settings, "GENERATION_VIDEO_MID_KEYFRAME_ENABLED", True)
    model = omni_configuration_fingerprint("480p")
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "image_review.json", passed_image_review(*PRODUCTION_CASE_IDS))
    baseline = passed_seed_dance_baseline(tmp_path)
    digest = baseline["candidate_sha256"]
    clip = tmp_path / "omni-shot" / "clip.mp4"
    clip.parent.mkdir()
    validator.Path(baseline["candidate_video_path"]).rename(clip)
    baseline["candidate_video_path"] = str(clip)
    write_json(tmp_path / "seed_dance_baseline_comparison.json", baseline)
    manual = passed_manual_review(*PRODUCTION_CASE_IDS)
    manual["clip"]["candidate_video"] = "omni-shot/clip.mp4"
    write_json(tmp_path / "manual_review.json", manual)
    write_json(tmp_path / "video_review.json", {**passed_video_review(), "video_sha256": digest})
    engine = {
        "status": "ready_for_production_video_test",
        "provider": {
            "provider": "local_omni", "status": "configured", "checks": {"model_served": True},
            "configuration": {"resolution": "480p", "local_video_model": model},
        },
    }
    write_json(tmp_path / "production_video_engine_preflight.json", engine)
    summary = validator.summarize_validation(tmp_path)
    assert not summary["checks"]["local_engine_sample_coverage_passed"]
    assert summary["status"] != "ready_for_seed_dance_candidate"
    metadata = {
        "provider_name": "local_omni", "provider_status": "completed", "provider_model": LTX_MODEL,
        "requested_num_frames": 49, "local_video_model": model, "output_validation_status": "passed",
        "request_contract": {
            "model": LTX_MODEL, "width": 480, "height": 832, "duration_seconds": 2, "fps": 24,
            "request_mode": "first_frame", "resolution": "480p", "output_format": "mp4", "has_reference_image": True,
        },
    }
    quality = {
        "status": "passed", "video_sha256": digest, "selected_provider_metadata": metadata,
        "final_video_review": {
            **passed_final_video_review(None), "video_sha256": digest,
            "provider_metadata": metadata, "gate_evidence_complete": True,
            "request_contract_audit": {"status": "passed"},
            "technical_metrics": {
                "status": "available", "fps": 24, "width": 480, "height": 832, "video_frame_count": 49,
            },
        },
    }
    write_json(clip.with_suffix(".quality.json"), quality)
    assert validator.summarize_validation(tmp_path)["status"] == "ready_for_seed_dance_candidate"
    metadata["local_video_model"] = omni_configuration_fingerprint("720p")
    write_json(clip.with_suffix(".quality.json"), quality)
    assert not validator.summarize_validation(tmp_path)["checks"]["local_engine_sample_coverage_passed"]
    metadata["local_video_model"] = model
    write_json(clip.with_suffix(".quality.json"), quality)
    write_json(tmp_path / "video_review.json", {**passed_video_review(), "video_sha256": "other"})
    assert not validator.summarize_validation(tmp_path)["checks"]["local_engine_sample_coverage_passed"]
    (tmp_path / "production_video_engine_preflight.json").unlink()
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    assert not validator.summarize_validation(tmp_path)["checks"]["video_workflow_ready"]


def write_sample_reports(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "image_review.json", passed_image_review(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", passed_manual_review(*PRODUCTION_CASE_IDS))


def test_validation_summary_accepts_seed_dance_candidate(tmp_path):
    write_sample_reports(tmp_path)
    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "ready_for_seed_dance_candidate"
    assert report["checks"]["manual_average_score"] == 4.07
    assert report["checks"]["baseline_comparison_passed"] is True
    assert report["checks"]["baseline_contact_sheet_present"] is True
    assert report["checks"]["video_identity_gate_passed"] is True
    assert report["checks"]["video_temporal_gate_passed"] is True
    assert report["checks"]["video_platform_gate_passed"] is True
    assert report["checks"]["video_aesthetic_gate_passed"] is True
    assert report["checks"]["video_platform_reference_gate_passed"] is True
    assert report["checks"]["video_character_distinctiveness_gate_passed"] is True
    assert report["checks"]["render_profile_passed"] is True
    assert report["checks"]["render_workflow_parameters_passed"] is True
    assert report["checks"]["sample_coverage_passed"] is True
    assert report["checks"]["sample_coverage"]["missing"] == []
    assert report["checks"]["image_review_passed"] is True
    assert report["checks"]["image_platform_reference_gate_passed"] is True
    assert report["checks"]["image_review_covers_rendered_cases"] is True
    assert report["checks"]["image_review_missing_case_ids"] == []
    assert report["checks"]["manual_review_covers_rendered_cases"] is True
    assert report["checks"]["manual_clip_review_passed"] is True
    assert report["checks"]["manual_blocking_issues_passed"] is True
    assert report["checks"]["repair_queue_empty"] is True
    assert report["action_items"] == []


def test_temporal_keyframe_evidence_requires_every_final_anchor_to_pass(monkeypatch):
    monkeypatch.setattr(validator.settings, "GENERATION_VIDEO_KEYFRAME_REFERENCE_MIN_SCORE", 2.5)

    assert validator._temporal_keyframe_final_evidence_passed([{
        "technical_metrics": {
            "keyframe_references": [
                {"status": "available", "score": 4.2},
                {"status": "available", "score": 3.8},
            ],
        },
    }]) is True
    assert validator._temporal_keyframe_final_evidence_passed([{
        "technical_metrics": {
            "keyframe_references": [
                {"status": "available", "score": 4.2},
                {"status": "available", "score": 2.4},
            ],
        },
    }]) is False


def test_verified_temporal_registry_engine_requires_one_engine_to_prove_full_contract():
    report = {
        "engine_registry": {
            "engines": [
                {
                    "engine_id": "wan_identity",
                    "status": "ready",
                    "declared_capabilities": {"temporal_keyframes": False},
                    "model": {"supports_temporal_keyframes": False},
                    "workflow": {"checks": {"has_temporal_keyframe_control": False}},
                },
                {
                    "engine_id": "ltx_temporal",
                    "status": "ready",
                    "declared_capabilities": {"temporal_keyframes": True},
                    "model": {"supports_temporal_keyframes": True},
                    "workflow": {"checks": {"has_temporal_keyframe_control": True}},
                },
            ],
        },
    }

    assert validator._verified_temporal_registry_engines(report) == ["ltx_temporal"]

    report["engine_registry"]["engines"][1]["workflow"]["checks"]["has_temporal_keyframe_control"] = False
    assert validator._verified_temporal_registry_engines(report) == []


def test_local_engine_sample_coverage_requires_a_passing_final_clip_per_engine():
    fingerprint = {
        "profile": "engine_registry",
        "engines": [
            {"engine_id": "wan_identity"},
            {"engine_id": "ltx_temporal"},
            {"engine_id": "wan_motion"},
        ],
    }
    reports = {
        "identity.quality.json": {
            "selected_provider_metadata": {
                "request_contract": {
                    "local_engine_route": {"engine_id": "wan_identity"},
                },
            },
            "final_video_review": {
                **passed_final_video_review("wan_identity"),
                "provider_metadata": {},
            },
        },
        "temporal.quality.json": {
            "final_video_review": passed_final_video_review(
                "ltx_temporal", average=2.5, status="needs_review"
            ),
        },
    }

    coverage = validator._local_engine_sample_coverage(fingerprint, reports)

    assert coverage == {
        "applicable": True,
        "required": ["ltx_temporal", "wan_identity", "wan_motion"],
        "required_capabilities": {
            "ltx_temporal": [],
            "wan_identity": [],
            "wan_motion": [],
        },
        "observed": ["ltx_temporal", "wan_identity"],
        "passed_engines": ["wan_identity"],
        "exercised_capabilities": {
            "ltx_temporal": [],
            "wan_identity": [],
            "wan_motion": [],
        },
        "uncovered_capabilities": {},
        "missing": ["wan_motion"],
        "failed": ["ltx_temporal"],
        "passed": False,
    }


def test_local_engine_sample_coverage_aggregates_exercised_capabilities():
    fingerprint = {
        "profile": "engine_registry",
        "engines": [{
            "engine_id": "wan_performance",
            "capabilities": {
                "identity_reference": True,
                "performance_control": True,
                "motion_control": True,
            },
        }],
    }
    reports = {
        "dialogue.quality.json": {
            "final_video_review": {
                **passed_final_video_review("wan_performance"),
                "provider_metadata": {
                    "local_engine_route": {
                        "engine_id": "wan_performance",
                        "selection_reasons": [
                            "preferred:identity_reference",
                            "preferred:performance_control",
                        ],
                    },
                },
            },
        },
        "action.quality.json": {
            "final_video_review": {
                **passed_final_video_review("wan_performance"),
                "provider_metadata": {
                    "local_engine_route": {
                        "engine_id": "wan_performance",
                        "selection_reasons": ["preferred:motion_control"],
                    },
                },
            },
        },
    }

    coverage = validator._local_engine_sample_coverage(fingerprint, reports)

    assert coverage["passed"] is True
    assert coverage["passed_engines"] == ["wan_performance"]
    assert coverage["exercised_capabilities"]["wan_performance"] == [
        "identity_reference", "motion_control", "performance_control",
    ]
    assert coverage["uncovered_capabilities"] == {}

    reports.pop("action.quality.json")
    coverage = validator._local_engine_sample_coverage(fingerprint, reports)
    assert coverage["passed"] is False
    assert coverage["uncovered_capabilities"] == {
        "wan_performance": ["motion_control"],
    }


def test_validation_summary_blocks_unvalidated_registered_engine(tmp_path, monkeypatch):
    monkeypatch.setattr(validator, "local_video_configuration_fingerprint", lambda _path=None: {
        "profile": "engine_registry",
        "fingerprint": "registry-v1",
        "engines": [
            {"engine_id": "wan_identity"},
            {"engine_id": "ltx_temporal"},
        ],
    })
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "production_video_engine_preflight.json", {
        "provider": {"provider": "local_comfyui"},
        "workflow": {},
        "local_model": {"status": "ready"},
    })
    write_json(tmp_path / "render.json", rendered_cases(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "image_review.json", passed_image_review(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", passed_manual_review(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "identity.quality.json", {
        "final_video_review": passed_final_video_review("wan_identity"),
    })

    report = validator.summarize_validation(tmp_path)

    coverage = report["checks"]["local_engine_sample_coverage"]
    assert report["status"] != "ready_for_seed_dance_candidate"
    assert coverage["passed"] is False
    assert coverage["passed_engines"] == ["wan_identity"]
    assert coverage["missing"] == ["ltx_temporal"]
    assert any("ltx_temporal" in item for item in report["action_items"])


def test_validation_summary_blocks_missing_temporal_keyframe_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(validator.settings, "GENERATION_VIDEO_MID_KEYFRAME_ENABLED", True)
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {
        "status": "ready_for_live_test",
        "checks": {"has_temporal_keyframe_control": True},
    })
    write_json(tmp_path / "production_video_engine_preflight.json", {
        "provider": {"provider": "local_comfyui"},
        "local_model": {"supports_temporal_keyframes": True},
        "workflow": {"workflow_path": ""},
    })
    write_json(tmp_path / "render.json", rendered_cases(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "image_review.json", passed_image_review(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", passed_manual_review(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "scene.quality.json", {
        "final_video_review": {
            "status": "passed",
            "average": 4.8,
            "technical_metrics": {"keyframe_references": []},
        },
    })

    report = validator.summarize_validation(tmp_path)

    assert report["status"] != "ready_for_seed_dance_candidate"
    assert report["checks"]["temporal_keyframe_model_capability_passed"] is True
    assert report["checks"]["temporal_keyframe_workflow_control_passed"] is True
    assert report["checks"]["temporal_keyframe_final_evidence_passed"] is False
    assert any("every requested temporal keyframe" in item for item in report["action_items"])


def test_validation_summary_blocks_clean_scorecard_below_commercial_candidate_score(tmp_path, monkeypatch):
    monkeypatch.setattr(validator, "build_generation_quality_scorecard", lambda reports: {
        "status": "clean",
        "production_score": 3.9,
        "next_focus": None,
        "weakest_dimensions": [],
    })
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "image_review.json", passed_image_review(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", passed_manual_review(*PRODUCTION_CASE_IDS))

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["quality_scorecard_production_score"] == 3.9
    assert report["checks"]["quality_scorecard_production_score_passed"] is False
    assert any("production_score is at least 4.2" in item for item in report["action_items"])


def test_validation_summary_requires_production_sample_coverage(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery", "reaction"))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery", "reaction"))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", passed_manual_review("discovery", "reaction"))

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["sample_coverage_passed"] is False
    assert "establishing" in report["checks"]["sample_coverage"]["missing"]
    assert "distinct_role_reverse_shot" in report["checks"]["sample_coverage"]["missing"]
    assert any("missing coverage" in item for item in report["action_items"])


def test_validation_summary_requires_image_review(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", {
        "cases": [{"id": "discovery", "score": 4.5, "decision": "accept"}]
    })

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["image_review_present"] is False
    assert any("review-images" in item for item in report["action_items"])


def test_validation_summary_blocks_failed_image_review(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    write_json(tmp_path / "image_review.json", {
        "status": "needs_review",
        "cases": [{
            "id": "discovery",
            "status": "passed",
            "average": 4.6,
            "platform_score": 3.2,
            "review": {
                "facial_identity": {"score": 4, "evidence": "face matches"},
                "identity_consistency": {"score": 4, "evidence": "wardrobe stable"},
            },
            "platform_aesthetic_gate": {
                "status": "needs_review",
                "low": {"skin_texture": {"score": 2, "evidence": "plastic skin"}},
            },
        }],
    })
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", {
        "cases": [{"id": "discovery", "score": 4.5, "decision": "accept"}]
    })

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["image_review_passed"] is False
    assert any("image VLM review passes" in item for item in report["action_items"])


def test_validation_summary_requires_image_platform_reference_gate(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    image_review = passed_image_review("discovery")
    image_review["cases"][0]["platform_reference_gate"] = {
        "status": "needs_review",
        "low": {
            "seed_dance_gap": {"score": 2, "evidence": "large visible gap against premium reference"},
            "premium_casting": {"score": 2, "evidence": "generic AI portrait"},
        },
        "missing": [],
    }
    image_review["cases"][0]["scene"] = {"scene_number": 1}
    write_json(tmp_path / "image_review.json", image_review)
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", {
        "cases": [{"id": "discovery", "score": 4.5, "decision": "accept"}],
        "clip": passed_manual_review("discovery")["clip"],
    })

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["image_review_passed"] is True
    assert report["checks"]["image_platform_reference_gate_passed"] is False
    assert any("image platform-reference review" in item for item in report["action_items"])
    assert report["repair_queue"][0]["action"] == "refine_prompt_composition"
    assert report["repair_queue"][0]["execution"] == "auto"
    assert report["repair_queue"][0]["scene_number"] == 1


def test_validation_summary_requires_image_review_for_every_rendered_case(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery", "reaction"))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery"))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", {
        "cases": [
            {"id": "discovery", "score": 4.5, "decision": "accept"},
            {"id": "reaction", "score": 4.0, "decision": "accept"},
        ]
    })

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["image_review_passed"] is False
    assert report["checks"]["image_review_covers_rendered_cases"] is False
    assert report["checks"]["image_review_missing_case_ids"] == ["reaction"]
    assert any("review-images" in item and "reaction" in item for item in report["action_items"])


def test_validation_summary_blocks_non_production_render_profile(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases(
        "discovery",
        render_profile={
            "quality_mode": "normal",
            "optimization_mode": "balanced",
            "prompt_optimization": False,
            "parameter_optimization": False,
        },
    ))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery"))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", {
        "cases": [{"id": "discovery", "score": 4.5, "decision": "accept"}]
    })

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["render_profile_passed"] is False
    assert any("--quality-mode ultra" in item for item in report["action_items"])


def test_validation_summary_blocks_missing_actual_workflow_parameters(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    render = rendered_cases("discovery")
    render["cases"][0].pop("actual_workflow")
    write_json(tmp_path / "render.json", render)
    write_json(tmp_path / "image_review.json", passed_image_review("discovery"))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", {
        "cases": [{"id": "discovery", "score": 4.5, "decision": "accept"}]
    })

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["render_workflow_parameters_passed"] is False
    assert any("actual ComfyUI workflow steps" in item for item in report["action_items"])


def test_validation_summary_requires_manual_review_for_every_rendered_case(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery", "reaction"))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery", "reaction"))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", {
        "cases": [{"id": "discovery", "score": 4.5, "decision": "accept"}]
    })

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["manual_review_covers_rendered_cases"] is False
    assert report["checks"]["manual_review_missing_case_ids"] == ["reaction"]
    assert any("reaction" in item for item in report["action_items"])


def test_validation_summary_requires_manual_clip_review(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery", "reaction"))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery", "reaction"))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", {
        "cases": [
            {"id": "discovery", "score": 4.5, "decision": "accept"},
            {"id": "reaction", "score": 4.0, "decision": "accept"},
        ]
    })

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["manual_review_covers_rendered_cases"] is True
    assert report["checks"]["manual_clip_review_present"] is False
    assert report["checks"]["manual_clip_review_passed"] is False
    assert report["checks"]["manual_review_passed"] is False
    assert any("full generated clip" in item for item in report["action_items"])


def test_validation_summary_requires_manual_case_dimension_scores(tmp_path):
    manual_review = passed_manual_review(*PRODUCTION_CASE_IDS)
    manual_review["cases"][0]["dimension_scores"].pop("platform_aesthetic")
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "image_review.json", passed_image_review(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", manual_review)

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["manual_case_dimension_review_passed"] is False
    assert report["checks"]["manual_case_dimension_review"]["missing"] == [{
        "id": "establishing",
        "dimension": "platform_aesthetic",
    }]
    assert report["checks"]["manual_review_passed"] is False
    assert any("case dimension_scores" in item for item in report["action_items"])


def test_validation_summary_converts_low_manual_identity_dimension_to_repair_queue(tmp_path):
    manual_review = passed_manual_review(*PRODUCTION_CASE_IDS)
    manual_review["cases"][0]["dimension_scores"]["identity_match"] = 3.5
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "image_review.json", passed_image_review(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", manual_review)

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["manual_case_dimension_review_passed"] is False
    assert report["checks"]["repair_queue_empty"] is False
    assert report["repair_queue"][0]["action"] == "regenerate_keyframe_with_identity_lock"
    assert report["repair_queue"][0]["scene_number"] == 1


def test_validation_summary_blocks_low_manual_clip_dimension_score(tmp_path):
    manual_review = passed_manual_review(*PRODUCTION_CASE_IDS)
    manual_review["clip"]["dimension_scores"]["acting_performance"] = 3.5
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "image_review.json", passed_image_review(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", manual_review)

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["manual_clip_dimension_review_passed"] is False
    assert report["checks"]["manual_clip_dimension_review"]["low"] == [{
        "id": "1",
        "dimension": "acting_performance",
        "score": 3.5,
    }]
    assert report["checks"]["manual_clip_review_passed"] is False
    assert report["checks"]["repair_queue_empty"] is False
    assert report["repair_queue"][0]["action"] == "regenerate_video_with_performance_direction"
    assert report["repair_queue"][0]["stage"] == "video"
    assert any("clip dimension_scores" in item for item in report["action_items"])


def test_validation_summary_requires_manual_clip_evidence(tmp_path):
    manual_review = passed_manual_review(*PRODUCTION_CASE_IDS)
    manual_review["clip"]["candidate_video"] = ""
    manual_review["clip"]["dimension_scores"]["identity_stability"] = 4.2
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "image_review.json", passed_image_review(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", manual_review)

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["manual_clip_evidence_review_passed"] is False
    assert report["checks"]["manual_clip_evidence_review"]["missing"] == [
        {"field": "candidate_video", "reason": "full generated candidate video reference is required"},
        {
            "field": "dimension_scores.identity_stability.evidence",
            "reason": "dimension evidence must explain the human score",
        },
    ]
    assert report["checks"]["manual_clip_review_passed"] is False
    assert any("clip evidence" in item for item in report["action_items"])


def test_validation_summary_requires_existing_manual_candidate_video(tmp_path):
    manual_review = passed_manual_review(*PRODUCTION_CASE_IDS)
    manual_review["clip"]["candidate_video"] = "missing-candidate.mp4"
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "image_review.json", passed_image_review(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", manual_review)

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["manual_clip_evidence_review_passed"] is False
    assert {
        "field": "candidate_video",
        "reason": "referenced generated candidate video file is missing",
    } in report["checks"]["manual_clip_evidence_review"]["missing"]
    assert report["checks"]["manual_clip_review_passed"] is False


def test_validation_summary_converts_low_manual_commercial_aesthetic_dimension_to_video_repair(tmp_path):
    manual_review = passed_manual_review(*PRODUCTION_CASE_IDS)
    manual_review["clip"]["dimension_scores"]["commercial_aesthetic"] = 3.2
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "image_review.json", passed_image_review(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", manual_review)

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["manual_clip_dimension_review_passed"] is False
    assert report["checks"]["repair_queue_empty"] is False
    assert report["repair_queue"][0]["action"] == "refine_video_commercial_aesthetic"
    assert report["repair_queue"][0]["stage"] == "video"


def test_validation_summary_converts_low_manual_distinctiveness_dimension_to_role_repair(tmp_path):
    manual_review = passed_manual_review(*PRODUCTION_CASE_IDS)
    manual_review["cases"][0]["dimension_scores"]["character_distinctiveness"] = 3.1
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "image_review.json", passed_image_review(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", manual_review)

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["manual_case_dimension_review_passed"] is False
    assert report["checks"]["repair_queue_empty"] is False
    assert report["repair_queue"][0]["action"] == "regenerate_keyframe_with_role_separation"
    assert report["repair_queue"][0]["scene_number"] == 1


def test_validation_summary_converts_low_manual_visual_integrity_dimension_to_prop_repair(tmp_path):
    manual_review = passed_manual_review(*PRODUCTION_CASE_IDS)
    manual_review["cases"][0]["dimension_scores"]["visual_integrity"] = 3.2
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "image_review.json", passed_image_review(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", manual_review)

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["manual_case_dimension_review_passed"] is False
    assert report["checks"]["repair_queue_empty"] is False
    assert report["repair_queue"][0]["action"] == "regenerate_keyframe_with_prop_constraints"
    assert report["repair_queue"][0]["stage"] == "image"
    assert report["repair_queue"][0]["scene_number"] == 1


def test_validation_summary_blocks_low_manual_seed_dance_gap_dimension(tmp_path):
    manual_review = passed_manual_review(*PRODUCTION_CASE_IDS)
    manual_review["clip"]["dimension_scores"]["seed_dance_gap"] = 3.3
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "image_review.json", passed_image_review(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", manual_review)

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["manual_clip_dimension_review_passed"] is False
    assert report["checks"]["repair_queue_empty"] is False
    assert report["repair_queue"][0]["action"] == "refine_video_commercial_aesthetic"
    assert report["repair_queue"][0]["stage"] == "video"


def test_validation_summary_blocks_unresolved_repair_queue(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    image_review = passed_image_review("discovery")
    image_review["repair_queue"] = [{
        "action": "regenerate_character_identity",
        "execution": "setup_required",
        "reason": "face identity needs stronger anchor",
    }]
    write_json(tmp_path / "image_review.json", image_review)
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", passed_manual_review("discovery"))

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["repair_queue_empty"] is False
    assert report["repair_queue"][0]["action"] == "regenerate_character_identity"
    assert any("repair_queue" in item for item in report["action_items"])


def test_validation_summary_blocks_manual_issue_tags_even_with_passing_scores(tmp_path):
    manual_review = passed_manual_review("discovery")
    manual_review["cases"][0]["issue_tags"] = ["identity drift"]
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery"))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", manual_review)

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["manual_blocking_issues_passed"] is False
    assert report["checks"]["manual_review_passed"] is False
    assert report["checks"]["manual_blocking_issues"] == [{
        "id": "discovery",
        "blocking_issues": ["identity drift"],
    }]
    assert report["checks"]["repair_queue_empty"] is False
    assert report["repair_queue"][0]["action"] == "regenerate_keyframe_with_identity_lock"
    assert report["repair_queue"][0]["scene_number"] == 1
    assert any("manual blocking issues" in item for item in report["action_items"])


def test_validation_summary_converts_manual_clip_issues_to_video_repair_queue(tmp_path):
    manual_review = passed_manual_review("discovery")
    manual_review["clip"] = {
        "score": 4.5,
        "decision": "accept",
        "watched_full_clip": True,
        "watched_seed_dance_contact_sheet": True,
        "issue_tags": ["flat acting", "no reaction"],
    }
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery"))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", manual_review)

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["repair_queue_empty"] is False
    assert report["repair_queue"][0]["action"] == "regenerate_video_with_performance_direction"
    assert report["repair_queue"][0]["stage"] == "video"


def test_validation_summary_requires_seed_dance_baseline_comparison(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery"))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "manual_review.json", {
        "cases": [{"id": "discovery", "score": 4.5, "decision": "accept"}]
    })

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["baseline_comparison_present"] is False


def test_validation_summary_rejects_legacy_baseline_gate_schema(tmp_path):
    write_json(tmp_path / "seed_dance_baseline_comparison.json", {
        "status": "passed",
        "gates": {"motion_not_static": True},
        "contact_sheet_path": str(tmp_path / "seed_dance_contact_sheet.png"),
    })
    (tmp_path / "seed_dance_contact_sheet.png").write_bytes(b"sheet")

    report = validator.summarize_validation(tmp_path)

    assert report["checks"]["baseline_visual_structure_gate_present"] is False
    assert report["checks"]["baseline_comparison_passed"] is False
    assert any("visual-structure gate" in item for item in report["action_items"])
    assert any("compare-baseline" in item for item in report["action_items"])


def test_validation_summary_blocks_failed_seed_dance_comparison(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery"))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", {"status": "needs_review"})
    write_json(tmp_path / "manual_review.json", {
        "cases": [{"id": "discovery", "score": 4.5, "decision": "accept"}]
    })

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["baseline_comparison_passed"] is False
    assert any("Seed Dance baseline comparison passes" in item for item in report["action_items"])


def test_validation_summary_requires_seed_dance_contact_sheet(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery"))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", {
        "status": "passed",
        "contact_sheet_path": str(tmp_path / "missing_contact_sheet.png"),
    })
    write_json(tmp_path / "manual_review.json", {
        "cases": [{"id": "discovery", "score": 4.5, "decision": "accept"}]
    })

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["baseline_contact_sheet_present"] is False
    assert report["checks"]["baseline_comparison_passed"] is False
    assert any("seed_dance_contact_sheet.png" in item for item in report["action_items"])


def test_validation_summary_requires_video_aesthetic_gate(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery"))
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    video_review = passed_video_review()
    video_review["batches"][0].pop("video_aesthetic_gate")
    write_json(tmp_path / "video_review.json", video_review)
    write_json(tmp_path / "manual_review.json", {
        "cases": [{"id": "discovery", "score": 4.5, "decision": "accept"}]
    })

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["video_aesthetic_gate_passed"] is False
    assert report["checks"]["video_review_passed"] is False
    assert any("aesthetic/platform-reference/character-distinctiveness/performance gates" in item for item in report["action_items"])


def test_validation_summary_requires_video_platform_reference_gate(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery"))
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    video_review = passed_video_review()
    video_review["batches"][0]["platform_reference_gate"] = {
        "status": "needs_review",
        "average": 0,
        "missing": [],
        "low": {
            "seed_dance_gap": {"score": 2, "evidence": "large visible gap versus Seed Dance contact sheet"},
        },
    }
    write_json(tmp_path / "video_review.json", video_review)
    write_json(tmp_path / "manual_review.json", passed_manual_review("discovery"))

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["video_platform_reference_gate_passed"] is False
    assert report["checks"]["video_review_passed"] is False
    assert any("Seed Dance reference gap" in item for item in report["action_items"])


def test_validation_summary_requires_video_character_distinctiveness_gate_when_present(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery"))
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    video_review = passed_video_review()
    video_review["batches"][0]["character_distinctiveness_gate"] = {
        "status": "needs_review",
        "average": 3.2,
        "missing": [],
        "low": {
            "no_same_face_casting": {"score": 2, "evidence": "two roles share the same face"},
        },
    }
    write_json(tmp_path / "video_review.json", video_review)
    write_json(tmp_path / "manual_review.json", passed_manual_review("discovery"))

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["video_character_distinctiveness_gate_passed"] is False
    assert report["checks"]["video_review_passed"] is False
    assert any("character-distinctiveness" in item for item in report["action_items"])


def test_validation_summary_requires_video_performance_gate(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery"))
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    video_review = passed_video_review()
    video_review["batches"][0].pop("video_performance_gate")
    write_json(tmp_path / "video_review.json", video_review)
    write_json(tmp_path / "manual_review.json", passed_manual_review("discovery"))

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["video_performance_gate_passed"] is False
    assert report["checks"]["video_review_passed"] is False
    assert any("performance gates" in item for item in report["action_items"])


def test_validation_summary_blocks_failed_final_normalized_video_review(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery"))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", passed_manual_review("discovery"))
    write_json(tmp_path / "scene_1.quality.json", {
        "status": "needs_review",
        "final_video_review": {
            "status": "needs_review",
            "average": 2.8,
            "scene": {"scene_number": 1},
            "gate_scores": {
                "facial_identity": 5,
                "identity_consistency": 5,
                "temporal_consistency": 2,
            },
            "platform_score": 4.2,
            "video_aesthetic_gate": {
                "status": "needs_review",
                "low": {"motion_smoothness": {"score": 2, "evidence": "clip stutters after normalization"}},
                "missing": [],
            },
        },
        "repair_queue": [{
            "scene_number": 1,
            "action": "lower_motion_and_regenerate_video",
            "execution": "auto",
            "reason": "clip stutters after normalization",
        }],
    })

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["final_normalized_video_review_count"] == 1
    assert report["checks"]["final_normalized_video_review_passed"] is False
    assert report["checks"]["video_review_passed"] is False
    assert report["repair_queue"][0]["action"] == "lower_motion_and_regenerate_video"
    assert any("final normalized video review" in item for item in report["action_items"])


def test_validation_summary_blocks_failed_final_composition_review(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery"))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", passed_manual_review("discovery"))
    write_json(tmp_path / "final.composition_review.json", {
        "status": "needs_review",
        "average": 3.1,
        "stage": "final_composition",
        "error": "composition review batch 1 performance gate failed",
        "batches": [{
            "status": "needs_review",
            "average": 3.1,
            "video_aesthetic_gate": {"status": "passed", "low": {}, "missing": []},
            "character_distinctiveness_gate": {"status": "passed", "low": {}, "missing": []},
            "video_performance_gate": {
                "status": "needs_review",
                "low": {
                    "emotion_readability": {
                        "score": 2,
                        "evidence": "flat acting across the composed episode",
                    },
                },
            },
        }],
        "repair_queue": [{
            "action": "regenerate_video_with_performance_direction",
            "execution": "auto",
            "stage": "video",
            "reason": "flat acting across the composed episode",
        }],
    })

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["composition_review_count"] == 1
    assert report["checks"]["composition_review_passed"] is False
    assert report["checks"]["video_review_passed"] is False
    assert report["repair_queue"][0]["action"] == "regenerate_video_with_performance_direction"
    assert any("final composed episode review" in item for item in report["action_items"])


def test_validation_summary_blocks_low_final_composition_frame_scores(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery"))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", passed_manual_review("discovery"))
    write_json(tmp_path / "final.composition_review.json", {
        "status": "passed",
        "average": 4.5,
        "stage": "final_composition",
        "batches": [{
            "status": "passed",
            "average": 4.5,
            "platform_score": 4.4,
            "video_aesthetic_gate": {"status": "passed", "low": {}, "missing": []},
            "character_distinctiveness_gate": {"status": "passed", "low": {}, "missing": []},
            "video_performance_gate": {"status": "passed", "low": {}, "missing": []},
            "review": {
                "facial_identity": {"score": 3, "evidence": "lead face drifts after the scene cut"},
                "identity_consistency": {"score": 4, "evidence": "wardrobe remains stable"},
                "temporal_consistency": {"score": 4, "evidence": "motion is coherent"},
            },
        }],
    })

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["composition_review_count"] == 1
    assert report["checks"]["composition_review_passed"] is False
    assert report["checks"]["video_review_passed"] is False


def test_validation_summary_blocks_low_video_identity_gate(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery"))
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "video_review.json", {
        "status": "passed",
        "batches": [{
            "review": {
                "facial_identity": {"score": 3, "evidence": "face drift"},
                "identity_consistency": {"score": 4, "evidence": "wardrobe stable"},
                "temporal_consistency": {"score": 4, "evidence": "motion stable"},
            }
        }],
    })
    write_json(tmp_path / "manual_review.json", {
        "cases": [{"id": "discovery", "score": 4.5, "decision": "accept"}]
    })

    report = validator.summarize_validation(tmp_path)

    assert report["status"] == "partial_needs_review"
    assert report["checks"]["video_review_passed"] is False
    assert report["checks"]["video_identity_gate_passed"] is False
    assert any("identity/temporal/platform/aesthetic/platform-reference/character-distinctiveness/performance gates" in item for item in report["action_items"])


def test_validation_summary_recommends_targeted_calibration(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery"))
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "video_review.json", {
        "status": "needs_review",
        "batches": [{
            "review": {
                "identity_consistency": {"score": 2, "evidence": "face changes"},
                "temporal_consistency": {"score": 2, "evidence": "flicker"},
                "composition": {"score": 3, "evidence": "bad crop"},
            }
        }],
    })
    write_json(tmp_path / "manual_review.json", {
        "cases": [
            {"id": "discovery", "score": 2.5, "decision": "reject", "issue_tags": ["identity drift", "crop"]},
            {"id": "reaction", "score": 3.5, "decision": "accept", "note": "flicker on face"},
        ]
    })

    report = validator.summarize_validation(tmp_path)

    areas = [item["area"] for item in report["calibration_recommendations"]]
    assert report["status"] == "partial_needs_review"
    assert "identity" in areas
    assert "video_motion" in areas
    assert "composition" in areas
    assert "shot_design" in areas


def test_acceptance_package_writes_json_and_markdown(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "image_review.json", passed_image_review(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", passed_manual_review(*PRODUCTION_CASE_IDS))

    package = validator.build_acceptance_package(tmp_path)

    assert package["status"] == "ready_for_seed_dance_candidate"
    assert package["required_status"] == "ready_for_seed_dance_candidate"
    assert package["manual_review"]["missing_case_ids"] == []
    assert package["manual_review"]["clip"]["passed"] is True
    assert [case["id"] for case in package["manual_review"]["cases"]] == list(PRODUCTION_CASE_IDS)
    assert package["evidence_files"]["render"]["present"] is True
    assert package["evidence_files"]["image_review"]["present"] is True
    assert package["quality_scorecard"]["status"] == "clean"
    assert (tmp_path / "acceptance_package.json").is_file()
    markdown = (tmp_path / "acceptance_package.md").read_text(encoding="utf-8")
    assert "Local Generation Acceptance Package" in markdown
    assert "Quality Scorecard" in markdown
    assert "Full Clip Review" in markdown
    assert "discovery" in markdown
    assert "ready_for_seed_dance_candidate" in markdown


def test_acceptance_package_includes_final_normalized_video_reviews(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "image_review.json", passed_image_review(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", passed_manual_review(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "scene_1.quality.json", {
        "status": "passed",
        "final_video_review": {
            "status": "passed",
            "average": 4.4,
            "scene": {"scene_number": 1},
            "gate_scores": {
                "facial_identity": 4,
                "identity_consistency": 4,
                "temporal_consistency": 4,
            },
            "platform_score": 4.2,
            "video_aesthetic_gate": {"status": "passed", "low": {}, "missing": []},
            "character_distinctiveness_gate": {"status": "passed", "low": {}, "missing": []},
            "video_performance_gate": {"status": "passed", "low": {}, "missing": []},
        },
    })

    package = validator.build_acceptance_package(tmp_path)

    assert package["status"] == "ready_for_seed_dance_candidate"
    assert package["evidence_files"]["quality_reports"]["count"] == 1
    assert package["video_review"]["final_normalized_reviews"][0]["source_report"] == "scene_1.quality.json"
    assert package["video_review"]["final_normalized_reviews"][0]["status"] == "passed"


def test_acceptance_package_includes_final_composition_reviews(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "image_review.json", passed_image_review(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "video_review.json", passed_video_review())
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", passed_manual_review(*PRODUCTION_CASE_IDS))
    write_json(tmp_path / "final.composition_review.json", {
        "status": "passed",
        "average": 4.5,
        "stage": "final_composition",
        "batches": [{
            "status": "passed",
            "average": 4.5,
            "video_aesthetic_gate": {"status": "passed", "low": {}, "missing": []},
            "character_distinctiveness_gate": {"status": "passed", "low": {}, "missing": []},
            "video_performance_gate": {"status": "passed", "low": {}, "missing": []},
        }],
    })

    package = validator.build_acceptance_package(tmp_path)

    assert package["status"] == "ready_for_seed_dance_candidate"
    assert package["checks"]["composition_review_count"] == 1
    assert package["checks"]["composition_review_passed"] is True
    assert package["evidence_files"]["composition_reviews"]["count"] == 1
    assert package["video_review"]["composition_reviews"][0]["source_report"] == "final.composition_review.json"
    markdown = (tmp_path / "acceptance_package.md").read_text(encoding="utf-8")
    assert "composition_review_passed" in markdown


def test_acceptance_package_surfaces_missing_manual_review_and_setup_actions(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery", "reaction"))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery", "reaction"))
    write_json(tmp_path / "video_review.json", {
        **passed_video_review(),
        "repair_queue": [
            {"action": "regenerate_turnaround_album", "execution": "setup_required", "reason": "identity drift"}
        ],
    })
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", {
        "cases": [{"id": "discovery", "score": 4.5, "decision": "accept"}]
    })

    package = validator.build_acceptance_package(tmp_path)

    assert package["status"] == "partial_needs_review"
    assert package["manual_review"]["missing_case_ids"] == ["reaction"]
    assert package["repair_queue"][0]["execution"] == "setup_required"
    assert package["quality_loop_plan"]["status"] == "setup_required"
    assert package["quality_loop_plan"]["setup_required"][0]["action"] == "regenerate_turnaround_album"
    assert any("missing rendered cases" in item for item in package["blocking_action_items"])
    assert any("setup-required" in item for item in package["blocking_action_items"])


def test_acceptance_package_includes_repair_rerun_plan(tmp_path):
    write_json(tmp_path / "preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "video_workflow_preflight.json", {"status": "ready_for_live_test"})
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    write_json(tmp_path / "image_review.json", passed_image_review("discovery"))
    write_json(tmp_path / "video_review.json", {
        **passed_video_review(),
        "repair_queue": [{
            "action": "lower_motion_and_regenerate_video",
            "execution": "auto",
            "stage": "video",
            "scene_number": 1,
            "reason": "stutter and repair scar flickers",
            "recommendation": "Lower motion strength/noise and regenerate the video clip from the accepted keyframe.",
        }],
    })
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "manual_review.json", passed_manual_review("discovery"))

    package = validator.build_acceptance_package(tmp_path)

    plan = package["repair_execution_plan"]
    loop_plan = package["quality_loop_plan"]
    assert plan["auto"][0]["action"] == "lower_motion_and_regenerate_video"
    assert plan["auto"][0]["parameter_hints"]["lower_motion_bucket_id"] is True
    assert loop_plan["status"] == "can_auto_repair"
    assert loop_plan["selected"][0]["action"] == "lower_motion_and_regenerate_video"
    assert loop_plan["selected"][0]["scene_number"] == 1
    assert package["selected_repair_execution_plan"]["auto"][0]["action"] == "lower_motion_and_regenerate_video"
    assert "temporal_identity_stabilization" in plan["auto"][0]["quality_pipeline"]["stages"]
    assert any("review-video" in command for command in plan["rerun_validation_commands"])
    assert any("compare-baseline" in command for command in plan["rerun_validation_commands"])
    markdown = (tmp_path / "acceptance_package.md").read_text(encoding="utf-8")
    assert "Repair Rerun Plan" in markdown
    assert "Required Pipeline Stages" in markdown
    assert "temporal_identity_stabilization" in markdown
    assert "temporal_identity" in markdown
    assert "Next Quality Loop" in markdown
    assert "Commands for selected repairs" in markdown
    assert "lower_motion_and_regenerate_video" in markdown
    assert "review-video" in markdown


def test_acceptance_package_surfaces_low_production_score_blocker(tmp_path):
    write_json(tmp_path / "render.json", rendered_cases("discovery"))
    write_json(tmp_path / "manual_review.json", passed_manual_review("discovery"))
    write_json(tmp_path / "seed_dance_baseline_comparison.json", passed_seed_dance_baseline(tmp_path))
    write_json(tmp_path / "validation_summary.json", {
        "status": "partial_needs_review",
        "quality_scorecard": {
            "status": "clean",
            "production_score": 3.8,
            "next_focus": None,
        },
        "checks": {
            "manual_clip_review_passed": True,
            "manual_review_passed": True,
            "repair_queue_empty": True,
            "quality_scorecard_production_score_passed": False,
        },
        "action_items": [],
    })

    package = validator.build_acceptance_package(tmp_path)

    assert any(
        "quality_scorecard production_score" in item
        for item in package["blocking_action_items"]
    )
    assert package["quality_loop_plan"]["status"] == "manual_review_required"
    markdown = (tmp_path / "acceptance_package.md").read_text(encoding="utf-8")
    assert "| quality_scorecard_production_score_passed | FAIL |" in markdown


def test_quality_loop_package_writes_direct_next_repair_plan(tmp_path):
    write_json(tmp_path / "validation_summary.json", {"status": "partial_needs_review"})
    write_json(tmp_path / "video_review.json", {
        "status": "needs_review",
        "repair_queue": [
            {
                "action": "refine_face_aesthetic_detail",
                "execution": "auto",
                "stage": "image",
                "scene_number": 1,
                "priority": "high",
                "reason": "plastic skin",
            },
            {
                "action": "lower_motion_and_regenerate_video",
                "execution": "auto",
                "stage": "video",
                "scene_number": 2,
                "priority": "high",
                "reason": "stutter",
            },
        ],
    })

    package = validator.build_quality_loop_package(tmp_path, max_actions=1)

    assert package["status"] == "can_auto_repair"
    assert package["repair_queue_total"] == 2
    assert len(package["plan"]["selected"]) == 1
    assert package["plan"]["selected"][0]["action"] == "refine_face_aesthetic_detail"
    assert package["plan"]["skipped"][0]["reason"] == "max_actions_reached"
    assert package["repair_execution_plan"]["auto"][0]["action"] == "refine_face_aesthetic_detail"
    assert len(package["repair_execution_plan"]["auto"]) == 2
    assert package["selected_repair_execution_plan"]["auto"][0]["action"] == "refine_face_aesthetic_detail"
    assert len(package["selected_repair_execution_plan"]["auto"]) == 1
    assert (tmp_path / "quality_loop_plan.json").is_file()


def test_quality_loop_package_repairs_image_platform_reference_gate(tmp_path):
    write_json(tmp_path / "validation_summary.json", {"status": "partial_needs_review"})
    image_review = passed_image_review("discovery")
    image_review["cases"][0]["scene"] = {"scene_number": 3}
    image_review["cases"][0]["platform_reference_gate"] = {
        "status": "needs_review",
        "low": {
            "seed_dance_gap": {"score": 2, "evidence": "large visible gap against premium reference"},
        },
        "missing": [],
    }
    write_json(tmp_path / "image_review.json", image_review)

    package = validator.build_quality_loop_package(tmp_path, max_actions=1)

    assert package["status"] == "can_auto_repair"
    assert package["quality_scorecard"]["next_focus"]["dimension"] == "platform_aesthetic"
    assert package["quality_scorecard"]["next_focus"]["suggested_action"] == "refine_prompt_composition"
    assert package["plan"]["selected"][0]["action"] == "refine_prompt_composition"
    assert package["plan"]["selected"][0]["scene_number"] == 3
    assert package["selected_repair_execution_plan"]["auto"][0]["parameter_hints"]["repair_action"] == "refine_prompt_composition"
    assert any("--repair-action refine_prompt_composition" in command for command in package["selected_repair_execution_plan"]["rerun_validation_commands"])


def test_quality_loop_package_routes_low_clean_scorecard_to_manual_video_repair(tmp_path):
    write_json(tmp_path / "validation_summary.json", {
        "status": "partial_needs_review",
        "quality_scorecard": {
            "status": "clean",
            "production_score": 3.8,
            "next_focus": None,
        },
    })

    package = validator.build_quality_loop_package(tmp_path, max_actions=1)

    assert package["status"] == "manual_review_required"
    assert package["quality_scorecard"]["production_score"] == 3.8
    assert package["plan"]["manual_actions"][0]["action"] == "refine_video_commercial_aesthetic"
    assert package["plan"]["manual_actions"][0]["production_score"] == 3.8
    assert package["selected_repair_execution_plan"]["auto"] == []


def test_quality_loop_package_surfaces_setup_required_without_auto_actions(tmp_path):
    write_json(tmp_path / "validation_summary.json", {"status": "partial_needs_review"})
    write_json(tmp_path / "image_review.json", {
        "status": "needs_review",
        "repair_queue": [{
            "action": "regenerate_turnaround_album",
            "execution": "setup_required",
            "stage": "character",
            "scene_number": 1,
            "reason": "turnaround mismatch",
        }],
    })

    package = validator.build_quality_loop_package(tmp_path)

    assert package["status"] == "setup_required"
    assert package["plan"]["setup_required"][0]["action"] == "regenerate_turnaround_album"
    assert package["plan"]["selected"] == []


def test_standalone_review_and_production_evidence_remain_distinct(tmp_path):
    # Directly reviewed clips do not have a normalized export. A production
    # sidecar must never be ignored once written, even when truncated.
    write_sample_reports(tmp_path)
    summary = validator.summarize_validation(tmp_path)
    assert summary["checks"]["final_normalized_video_review_count"] == 0
    assert not summary["checks"]["final_normalized_video_review_required"]
    assert not validator._final_video_reviews_passed([])
    sidecar = tmp_path / "candidate.quality.json"
    digest = hashlib.sha256((tmp_path / "candidate.mp4").read_bytes()).hexdigest()
    good = {"status": "passed", "video_sha256": digest,
            "final_video_review": {**passed_final_video_review(None), "video_sha256": digest}}
    write_json(sidecar, good)
    summary = validator.summarize_validation(tmp_path)
    assert summary["checks"]["final_normalized_video_review_required"]
    assert summary["checks"]["final_normalized_video_review_passed"]
    for raw in ("{", "null", "{}", '{"status":"passed"}', json.dumps({**good, "status": "failed"}),
                json.dumps({**good, "video_sha256": "wrong"}), json.dumps({**good, "final_video_review": None})):
        sidecar.write_text(raw)
        summary = validator.summarize_validation(tmp_path)
        assert summary["status"] == "partial_needs_review", raw
        assert not summary["checks"]["final_normalized_video_review_passed"]
    write_json(sidecar, good)
    (tmp_path / "candidate.mp4").write_bytes(b"replacement")
    assert not validator.summarize_validation(tmp_path)["checks"]["final_normalized_video_review_passed"]


def test_damaged_episode_review_cannot_disappear_from_validation(tmp_path):
    (tmp_path / "final.composition_review.json").write_text("{")
    checks = validator.summarize_validation(tmp_path)["checks"]
    assert checks["composition_review_count"] == 1 and not checks["composition_review_passed"]


def test_source_selection_requires_its_own_normalized_clip(tmp_path):
    write_sample_reports(tmp_path)
    source = tmp_path / "omni-shot"
    source.mkdir()
    (source / "source.mp4").write_bytes(b"raw")
    write_json(source / "source.quality.json", {"kind": "video_candidate_selection", "status": "passed"})
    write_json(tmp_path / "unrelated.quality.json", {"final_video_review": passed_final_video_review(None)})
    assert not validator.summarize_validation(tmp_path)["checks"]["final_normalized_video_review_passed"]
    clip = source / "clip.mp4"
    clip.write_bytes(b"normalised")
    digest = hashlib.sha256(clip.read_bytes()).hexdigest()
    write_json(source / "clip.quality.json", {"status": "passed", "video_sha256": digest,
                                            "final_video_review": {**passed_final_video_review(None), "video_sha256": digest}})
    assert validator.summarize_validation(tmp_path)["checks"]["final_normalized_video_review_passed"]
    clip.unlink()
    assert not validator.summarize_validation(tmp_path)["checks"]["final_normalized_video_review_passed"]


def test_invalid_review_values_and_incomplete_batches_never_certify_a_candidate(tmp_path):
    write_sample_reports(tmp_path)
    report = passed_video_review()
    path = tmp_path / "video_review.json"
    write_json(path, {**report, "video_sha256": "wrong clip"})
    assert not validator.summarize_validation(tmp_path)["checks"]["video_review_matches_candidate"]
    write_json(path, {**report, "error": "partial failure"})
    assert not validator.summarize_validation(tmp_path)["checks"]["video_review_passed"]
    for invalid in (None, True, "5", 6, 1e100, float("nan"), float("inf")):
        for field in ("facial_identity", "identity_consistency", "temporal_consistency", "platform_score"):
            batch = passed_video_review()["batches"][0]
            if field == "platform_score":
                batch[field] = invalid
            else:
                batch["review"][field]["score"] = invalid
            write_json(path, {"status": "passed", "batches": [*report["batches"], batch]})
            assert not validator.summarize_validation(tmp_path)["checks"]["video_review_passed"], (field, invalid)
    for batch in (None, {}, {"review": []}, {"status": "needs_review"}, {"error": "decode failed"}):
        write_json(path, {"status": "passed", "batches": [*report["batches"], batch]})
        assert not validator.summarize_validation(tmp_path)["checks"]["video_review_passed"]
    for field in ("video_aesthetic_gate", "video_performance_gate", "platform_reference_gate",
                  "character_distinctiveness_gate"):
        evidence = passed_video_review()
        evidence["batches"][0][field]["low"] = {"motion": 0}
        write_json(path, evidence)
        assert not validator.summarize_validation(tmp_path)["checks"]["video_review_passed"]


def test_manual_review_needs_exactly_one_explicit_acceptance_per_case(tmp_path):
    write_sample_reports(tmp_path)
    manual = passed_manual_review(*PRODUCTION_CASE_IDS)
    for value in ("pending", None, "reject"):
        manual["cases"][0]["decision"] = value
        write_json(tmp_path / "manual_review.json", manual)
        assert not validator.summarize_validation(tmp_path)["checks"]["manual_review_passed"]
    manual["cases"][0]["decision"] = "accept"
    manual["cases"].append(manual["cases"][0])
    write_json(tmp_path / "manual_review.json", manual)
    assert not validator.summarize_validation(tmp_path)["checks"]["manual_review_passed"]
    for value in (True, "5", None, 6, float("nan"), float("inf")):
        for key in ("case", "clip", "dimension"):
            manual = passed_manual_review(*PRODUCTION_CASE_IDS)
            if key == "dimension":
                manual["clip"]["dimension_scores"]["commercial_aesthetic"]["score"] = value
            elif key == "case":
                manual["cases"][0]["score"] = value
            else:
                manual["clip"]["score"] = value
            write_json(tmp_path / "manual_review.json", manual)
            assert not validator.summarize_validation(tmp_path)["checks"]["manual_review_passed"]


def test_baseline_scores_must_be_finite_and_respect_export_floor(tmp_path):
    good = passed_seed_dance_baseline(tmp_path)
    assert validator._baseline_comparison_passed(good, tmp_path)
    for patch in ({"min_score": True}, {"score": float("inf")}, {"min_score": 0, "score": 1},
                  {"score": float("nan")}, {"score": 5.01}, {"error": "interrupted"}):
        assert not validator._baseline_comparison_passed({**good, **patch}, tmp_path)
