import pytest

from src.services.production_workflow_profile import ProductionWorkflowProfileService


def write_production_workflows(tmp_path):
    image = tmp_path / "image_workflow.json"
    reference = tmp_path / "reference_workflow.json"
    video = tmp_path / "video_workflow.json"
    image.write_text(
        """
        {
          "1": {"class_type": "KSampler"},
          "2": {"class_type": "ControlNetApply"},
          "3": {"class_type": "OpenPosePreprocessor"},
          "4": {"class_type": "ZoeDepthPreprocessor"},
          "5": {"class_type": "FaceDetailer"},
          "6": {"class_type": "ImageUpscaleWithModel"},
          "7": {"class_type": "SaveImage", "inputs": {
            "spatial_plan": "{spatial_plan_json}",
            "spatial_references": "{spatial_control_references_json}",
            "spatial_contract": "{spatial_asset_pack_json}"
          }}
        }
        """,
        encoding="utf-8",
    )
    reference.write_text(
        """
        {
          "1": {"class_type": "IPAdapterFaceID"},
          "2": {"class_type": "SaveImage"}
        }
        """,
        encoding="utf-8",
    )
    video.write_text(
        """
        {
          "1": {"class_type": "LoadImage", "inputs": {"image": "{reference_image}"}},
          "2": {"class_type": "LoadImage", "inputs": {"image": "{last_frame}"}},
          "3": {"class_type": "CLIPTextEncode", "inputs": {"text": "{prompt}"}},
          "3b": {"class_type": "CLIPTextEncode", "inputs": {"text": "{negative_prompt}"}},
          "4": {
            "class_type": "VideoQualitySwitch",
            "inputs": {
              "quality_mode": "{quality_mode}",
              "repair_action": "{repair_action}",
              "quality_pipeline": "{quality_pipeline_json}",
              "spatial_plan": "{spatial_plan_json}",
              "continuity": "{continuity_reference_image}",
              "references": "{reference_images_json}",
              "spatial_references": "{spatial_control_references_json}",
              "spatial_contract": "{spatial_asset_pack_json}"
            }
          },
          "4b": {"class_type": "EmptyHunyuanLatentVideo", "inputs": {
            "width": "{width}", "height": "{height}", "length": "{num_frames}"
          }},
          "4c": {"class_type": "KSamplerAdvanced", "inputs": {"noise_seed": "{seed}"}},
          "5": {"class_type": "SVD_img2vid_Conditioning"},
          "6": {"class_type": "VHS_VideoCombine", "inputs": {
            "filename_prefix": "{output_prefix}", "fps": "{fps}"
          }}
        }
        """,
        encoding="utf-8",
    )
    return image, reference, video


def test_omni_profile_keeps_image_evidence_and_binds_worker_separately(tmp_path, monkeypatch):
    from src.config import settings

    image, reference, video = write_production_workflows(tmp_path)
    profile = tmp_path / "profile.json"
    monkeypatch.setattr(settings, "COMFYUI_PRODUCTION_PROFILE_PATH", str(profile))
    monkeypatch.setattr(settings, "COMFYUI_WORKFLOW_PATH", str(image))
    monkeypatch.setattr(settings, "COMFYUI_REFERENCE_WORKFLOW_PATH", str(reference))
    monkeypatch.setattr(settings, "COMFYUI_MULTI_REFERENCE_WORKFLOW_PATH", "")
    monkeypatch.setattr(settings, "COMFYUI_VIDEO_WORKFLOW_PATH", str(video))
    comfy = ProductionWorkflowProfileService("local_comfyui")
    comfy.freeze_profile()
    original = profile.read_bytes()
    omni = ProductionWorkflowProfileService("local_omni")
    assert omni.validate_profile()["status"] == "missing"
    video.unlink()
    monkeypatch.setattr(settings, "GENERATION_VIDEO_END_FRAME_ENABLED", False)
    monkeypatch.setenv("LOCAL_OMNI_ENDPOINT", "")
    with pytest.raises(ValueError, match="LOCAL_OMNI_ENDPOINT"):
        omni.freeze_profile()
    monkeypatch.setenv("LOCAL_OMNI_ENDPOINT", "https://worker.invalid/v1/videos")
    manifest = omni.freeze_profile()
    assert profile.read_bytes() == original
    assert set(manifest["workflow_hashes"]) == {"image", "reference"}
    assert "worker.invalid" not in str(manifest)
    assert manifest["quality_gates"]["video_model_fps"] == 24
    assert omni.validate_profile()["status"] == "valid"
    assert comfy.validate_profile()["status"] == "blocked"
    assert omni.validate_profile(str(profile))["status"] == "blocked"
    monkeypatch.setenv("LOCAL_OMNI_ENDPOINT", "https://other.invalid/v1/videos")
    assert "video_workflow_contract" in omni.validate_profile()["stale"]
    image.write_text("{}", encoding="utf-8")
    assert "image_workflow_hash" in omni.validate_profile()["stale"]


def test_workflow_profile_freezes_required_workflow_hashes(tmp_path, monkeypatch):
    image, reference, video = write_production_workflows(tmp_path)
    profile = tmp_path / "profile.json"
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_WORKFLOW_PATH", str(image))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_VIDEO_WORKFLOW_PATH", str(video))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_REFERENCE_WORKFLOW_PATH", str(reference))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_MULTI_REFERENCE_WORKFLOW_PATH", "")

    service = ProductionWorkflowProfileService()
    manifest = service.freeze_profile(profile_path=str(profile), notes="approved local profile")

    assert manifest["status"] == "approved"
    assert set(manifest["required_workflows"]) == {"image", "reference", "video"}
    assert "face_detail" in manifest["required_image_pipeline_stages"]
    assert "upscale" in manifest["required_image_pipeline_stages"]
    assert "final_vlm_review" in manifest["required_image_pipeline_stages"]
    assert manifest["video_workflow_contract"]["missing_groups"] == []
    assert manifest["video_workflow_contract"]["groups"]["quality_pipeline"] is True
    assert manifest["capabilities"]["character_identity"] is True
    assert manifest["capabilities"]["pose_control"] is True
    assert manifest["capabilities"]["depth_control"] is True
    assert manifest["capability_evidence"]["face_repair"]["matched_nodes"] == ["FaceDetailer"]
    assert service.validate_profile(profile_path=str(profile))["status"] == "valid"

    video.write_text('{"1":{"class_type":"DifferentVideoNode"}}', encoding="utf-8")
    stale = service.validate_profile(profile_path=str(profile))
    assert stale["status"] == "blocked"
    assert "video_workflow_hash" in stale["stale"]


def test_workflow_profile_requires_temporal_keyframe_control_when_enabled(tmp_path, monkeypatch):
    image, reference, video = write_production_workflows(tmp_path)
    profile = tmp_path / "profile.json"
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_WORKFLOW_PATH", str(image))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_VIDEO_WORKFLOW_PATH", str(video))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_REFERENCE_WORKFLOW_PATH", str(reference))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_VIDEO_MID_KEYFRAME_ENABLED", True)

    service = ProductionWorkflowProfileService()

    with pytest.raises(ValueError, match="temporal_keyframes"):
        service.freeze_profile(profile_path=str(profile))


def test_workflow_profile_tracks_temporal_keyframe_feature_gate(tmp_path, monkeypatch):
    image, reference, video = write_production_workflows(tmp_path)
    profile = tmp_path / "profile.json"
    payload = video.read_text(encoding="utf-8").replace(
        '"references": "{reference_images_json}",',
        '"references": "{reference_images_json}", "keyframes": "{keyframe_images_json}",',
    )
    video.write_text(payload, encoding="utf-8")
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_WORKFLOW_PATH", str(image))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_VIDEO_WORKFLOW_PATH", str(video))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_REFERENCE_WORKFLOW_PATH", str(reference))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_VIDEO_MID_KEYFRAME_ENABLED", True)

    service = ProductionWorkflowProfileService()
    manifest = service.freeze_profile(profile_path=str(profile))

    assert manifest["video_workflow_contract"]["groups"]["temporal_keyframes"] is True
    assert manifest["quality_gates"]["video_mid_keyframe_enabled"] is True
    assert manifest["quality_gates"]["video_max_mid_keyframes"] == 2
    assert service.validate_profile(profile_path=str(profile))["status"] == "valid"


def test_workflow_profile_rejects_video_workflow_without_quality_placeholders(tmp_path, monkeypatch):
    image, reference, video = write_production_workflows(tmp_path)
    profile = tmp_path / "profile.json"
    video.write_text(
        """
        {
          "1": {"class_type": "LoadImage"},
          "2": {"class_type": "LoadImage"},
          "3": {"class_type": "SVD_img2vid_Conditioning"},
          "4": {"class_type": "VHS_VideoCombine", "inputs": {"continuity": "{continuity_reference_image}", "references": "{reference_images_json}"}}
        }
        """,
        encoding="utf-8",
    )
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_WORKFLOW_PATH", str(image))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_VIDEO_WORKFLOW_PATH", str(video))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_REFERENCE_WORKFLOW_PATH", str(reference))

    service = ProductionWorkflowProfileService()

    with pytest.raises(ValueError, match="video workflow quality placeholders"):
        service.freeze_profile(profile_path=str(profile))


def test_workflow_profile_blocks_stale_video_quality_contract(tmp_path, monkeypatch):
    image, reference, video = write_production_workflows(tmp_path)
    profile = tmp_path / "profile.json"
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_WORKFLOW_PATH", str(image))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_VIDEO_WORKFLOW_PATH", str(video))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_REFERENCE_WORKFLOW_PATH", str(reference))

    service = ProductionWorkflowProfileService()
    service.freeze_profile(profile_path=str(profile), notes="approved local profile")

    video.write_text(
        """
        {
          "1": {"class_type": "LoadImage", "inputs": {"image": "{reference_image}"}},
          "2": {"class_type": "LoadImage", "inputs": {"image": "{last_frame}"}},
          "3": {"class_type": "CLIPTextEncode", "inputs": {"text": "{prompt}"}},
          "4": {"class_type": "SVD_img2vid_Conditioning"},
          "5": {"class_type": "VHS_VideoCombine", "inputs": {"filename_prefix": "{output_prefix}", "continuity": "{continuity_reference_image}", "references": "{reference_images_json}"}}
        }
        """,
        encoding="utf-8",
    )

    report = service.validate_profile(profile_path=str(profile))

    assert report["status"] == "blocked"
    assert "video_workflow_quality_placeholders" in report["missing"]
    assert "video_workflow_contract" in report["stale"]


def test_workflow_profile_requires_quality_capabilities(tmp_path, monkeypatch):
    image, reference, video = write_production_workflows(tmp_path)
    profile = tmp_path / "profile.json"
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_WORKFLOW_PATH", str(image))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_VIDEO_WORKFLOW_PATH", str(video))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_REFERENCE_WORKFLOW_PATH", str(reference))

    service = ProductionWorkflowProfileService()
    with pytest.raises(ValueError, match="face_repair"):
        service.freeze_profile(profile_path=str(profile), capabilities={"face_repair": False})


def test_workflow_profile_rejects_workflows_without_capability_evidence(tmp_path, monkeypatch):
    image = tmp_path / "image_workflow.json"
    reference = tmp_path / "reference_workflow.json"
    video = tmp_path / "video_workflow.json"
    profile = tmp_path / "profile.json"
    image.write_text('{"1":{"class_type":"KSampler"}}', encoding="utf-8")
    reference.write_text('{"1":{"class_type":"IPAdapterFaceID"}}', encoding="utf-8")
    video.write_text('{"1":{"class_type":"VHS_VideoCombine"}}', encoding="utf-8")
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_WORKFLOW_PATH", str(image))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_VIDEO_WORKFLOW_PATH", str(video))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_REFERENCE_WORKFLOW_PATH", str(reference))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_MULTI_REFERENCE_WORKFLOW_PATH", "")

    service = ProductionWorkflowProfileService()

    with pytest.raises(ValueError, match="workflow capabilities are missing") as exc:
        service.freeze_profile(profile_path=str(profile))

    message = str(exc.value)
    assert "face_repair" in message
    assert "upscale" in message
    assert "pose_control" in message
    assert "depth_control" in message


def test_workflow_profile_requires_reference_workflow_for_turnaround_assets(tmp_path, monkeypatch):
    image = tmp_path / "image_workflow.json"
    video = tmp_path / "video_workflow.json"
    profile = tmp_path / "profile.json"
    image.write_text("{}", encoding="utf-8")
    video.write_text("{}", encoding="utf-8")
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_WORKFLOW_PATH", str(image))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_VIDEO_WORKFLOW_PATH", str(video))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_REFERENCE_WORKFLOW_PATH", "")

    service = ProductionWorkflowProfileService()

    with pytest.raises(ValueError, match="reference"):
        service.freeze_profile(profile_path=str(profile))

    report = service.validate_profile(profile_path=str(profile))
    assert report["status"] == "missing"


def test_workflow_profile_tracks_postprocess_command(tmp_path, monkeypatch):
    image, reference, video = write_production_workflows(tmp_path)
    profile = tmp_path / "profile.json"
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_WORKFLOW_PATH", str(image))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_VIDEO_WORKFLOW_PATH", str(video))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_REFERENCE_WORKFLOW_PATH", str(reference))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_IMAGE_POSTPROCESS_COMMAND", "facefix --input {input} --output {output}")
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_REQUIRE_IMAGE_POSTPROCESS", True)

    service = ProductionWorkflowProfileService()
    manifest = service.freeze_profile(profile_path=str(profile))

    assert manifest["quality_gates"]["image_postprocess_required"] is True
    assert manifest["quality_gates"]["image_postprocess_command_hash"]
    assert service.validate_profile(profile_path=str(profile))["status"] == "valid"

    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_IMAGE_POSTPROCESS_COMMAND", "upscale --input {input} --output {output}")

    report = service.validate_profile(profile_path=str(profile))

    assert report["status"] == "blocked"
    assert "quality_gate_image_postprocess_command_hash" in report["stale"]


def test_workflow_profile_tracks_turnaround_feature_gate(tmp_path, monkeypatch):
    image, reference, video = write_production_workflows(tmp_path)
    profile = tmp_path / "profile.json"
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_WORKFLOW_PATH", str(image))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_VIDEO_WORKFLOW_PATH", str(video))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_REFERENCE_WORKFLOW_PATH", str(reference))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_TURNAROUND_FEATURE_MIN_SCORE", 4.0)

    service = ProductionWorkflowProfileService()
    manifest = service.freeze_profile(profile_path=str(profile))
    assert manifest["quality_gates"]["turnaround_feature_min_score"] == 4.0

    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_TURNAROUND_FEATURE_MIN_SCORE", 4.5)
    report = service.validate_profile(profile_path=str(profile))

    assert report["status"] == "blocked"
    assert "quality_gate_turnaround_feature_min_score" in report["stale"]


def test_workflow_profile_tracks_image_aesthetic_feature_gate(tmp_path, monkeypatch):
    image, reference, video = write_production_workflows(tmp_path)
    profile = tmp_path / "profile.json"
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_WORKFLOW_PATH", str(image))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_VIDEO_WORKFLOW_PATH", str(video))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_REFERENCE_WORKFLOW_PATH", str(reference))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_IMAGE_AESTHETIC_FEATURE_MIN_SCORE", 4.0)

    service = ProductionWorkflowProfileService()
    manifest = service.freeze_profile(profile_path=str(profile))
    assert manifest["quality_gates"]["image_aesthetic_feature_min_score"] == 4.0

    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_IMAGE_AESTHETIC_FEATURE_MIN_SCORE", 4.6)
    report = service.validate_profile(profile_path=str(profile))

    assert report["status"] == "blocked"
    assert "quality_gate_image_aesthetic_feature_min_score" in report["stale"]


def test_workflow_profile_tracks_video_aesthetic_feature_gate(tmp_path, monkeypatch):
    image, reference, video = write_production_workflows(tmp_path)
    profile = tmp_path / "profile.json"
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_WORKFLOW_PATH", str(image))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_VIDEO_WORKFLOW_PATH", str(video))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_REFERENCE_WORKFLOW_PATH", str(reference))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_VIDEO_AESTHETIC_FEATURE_MIN_SCORE", 4.0)

    service = ProductionWorkflowProfileService()
    manifest = service.freeze_profile(profile_path=str(profile))
    assert manifest["quality_gates"]["video_aesthetic_feature_min_score"] == 4.0

    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_VIDEO_AESTHETIC_FEATURE_MIN_SCORE", 4.5)
    report = service.validate_profile(profile_path=str(profile))

    assert report["status"] == "blocked"
    assert "quality_gate_video_aesthetic_feature_min_score" in report["stale"]


def test_workflow_profile_tracks_video_character_distinctiveness_gate(tmp_path, monkeypatch):
    image, reference, video = write_production_workflows(tmp_path)
    profile = tmp_path / "profile.json"
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_WORKFLOW_PATH", str(image))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_VIDEO_WORKFLOW_PATH", str(video))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_REFERENCE_WORKFLOW_PATH", str(reference))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_VIDEO_CHARACTER_DISTINCTIVENESS_MIN_SCORE", 4.0)

    service = ProductionWorkflowProfileService()
    manifest = service.freeze_profile(profile_path=str(profile))
    assert manifest["quality_gates"]["video_character_distinctiveness_min_score"] == 4.0

    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_VIDEO_CHARACTER_DISTINCTIVENESS_MIN_SCORE", 4.5)
    report = service.validate_profile(profile_path=str(profile))

    assert report["status"] == "blocked"
    assert "quality_gate_video_character_distinctiveness_min_score" in report["stale"]


def test_workflow_profile_tracks_video_performance_gate(tmp_path, monkeypatch):
    image, reference, video = write_production_workflows(tmp_path)
    profile = tmp_path / "profile.json"
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_WORKFLOW_PATH", str(image))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_VIDEO_WORKFLOW_PATH", str(video))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_REFERENCE_WORKFLOW_PATH", str(reference))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_VIDEO_PERFORMANCE_MIN_SCORE", 4.0)

    service = ProductionWorkflowProfileService()
    manifest = service.freeze_profile(profile_path=str(profile))
    assert manifest["quality_gates"]["video_performance_min_score"] == 4.0

    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_VIDEO_PERFORMANCE_MIN_SCORE", 4.5)
    report = service.validate_profile(profile_path=str(profile))

    assert report["status"] == "blocked"
    assert "quality_gate_video_performance_min_score" in report["stale"]


def test_workflow_profile_tracks_generation_quality_budget(tmp_path, monkeypatch):
    image, reference, video = write_production_workflows(tmp_path)
    profile = tmp_path / "profile.json"
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_WORKFLOW_PATH", str(image))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_VIDEO_WORKFLOW_PATH", str(video))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_REFERENCE_WORKFLOW_PATH", str(reference))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_QUALITY_PROFILE", "hongguo_reference")
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_IMAGE_CANDIDATES", 5)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_IMAGE_REFINEMENT_PASSES", 2)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_MAX_IMAGE_CANDIDATES", 12)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_REPAIR_IMAGE_CANDIDATE_MULTIPLIER", 1.5)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_REPAIR_EXTRA_REFINEMENT_PASSES", 1)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_VIDEO_CANDIDATES", 4)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_VIDEO_REFINEMENT_PASSES", 2)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_MAX_VIDEO_CANDIDATES", 8)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_REPAIR_VIDEO_CANDIDATE_MULTIPLIER", 1.5)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_VIDEO_END_FRAME_ENABLED", True)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_STEPS", 40)

    service = ProductionWorkflowProfileService()
    manifest = service.freeze_profile(profile_path=str(profile))

    assert manifest["quality_gates"]["quality_profile"] == "hongguo_reference"
    assert manifest["quality_gates"]["image_candidates"] == 5
    assert manifest["quality_gates"]["image_refinement_passes"] == 2
    assert manifest["quality_gates"]["max_image_candidates"] == 12
    assert manifest["quality_gates"]["repair_image_candidate_multiplier"] == 1.5
    assert manifest["quality_gates"]["repair_extra_refinement_passes"] == 1
    assert manifest["quality_gates"]["video_candidates"] == 4
    assert manifest["quality_gates"]["video_refinement_passes"] == 2
    assert manifest["quality_gates"]["max_video_candidates"] == 8
    assert manifest["quality_gates"]["repair_video_candidate_multiplier"] == 1.5
    assert manifest["quality_gates"]["effective_image_candidates"] == 5
    assert manifest["quality_gates"]["effective_image_refinement_passes"] == 2
    assert manifest["quality_gates"]["effective_video_candidates"] == 4
    assert manifest["quality_gates"]["effective_video_refinement_passes"] == 2
    assert manifest["quality_gates"]["video_end_frame_enabled"] is True

    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_IMAGE_CANDIDATES", 1)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_VIDEO_REFINEMENT_PASSES", 0)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_REPAIR_EXTRA_REFINEMENT_PASSES", 0)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_QUALITY_PROFILE", "draft")

    report = service.validate_profile(profile_path=str(profile))

    assert report["status"] == "blocked"
    assert "quality_gate_image_candidates" in report["stale"]
    assert "quality_gate_video_refinement_passes" in report["stale"]
    assert "quality_gate_repair_extra_refinement_passes" in report["stale"]
    assert "quality_gate_quality_profile" in report["stale"]


def test_workflow_profile_rejects_low_generation_quality_budget(tmp_path, monkeypatch):
    image, reference, video = write_production_workflows(tmp_path)
    profile = tmp_path / "profile.json"
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_WORKFLOW_PATH", str(image))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_VIDEO_WORKFLOW_PATH", str(video))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_REFERENCE_WORKFLOW_PATH", str(reference))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_QUALITY_PROFILE", "draft")
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_IMAGE_CANDIDATES", 1)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_IMAGE_REFINEMENT_PASSES", 0)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_VIDEO_CANDIDATES", 1)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_VIDEO_REFINEMENT_PASSES", 0)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_VIDEO_END_FRAME_ENABLED", False)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_STEPS", 24)

    service = ProductionWorkflowProfileService()

    with pytest.raises(ValueError, match="generation quality budget"):
        service.freeze_profile(profile_path=str(profile))


def test_workflow_profile_blocks_existing_low_quality_budget(tmp_path, monkeypatch):
    image, reference, video = write_production_workflows(tmp_path)
    profile = tmp_path / "profile.json"
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_WORKFLOW_PATH", str(image))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_VIDEO_WORKFLOW_PATH", str(video))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.COMFYUI_REFERENCE_WORKFLOW_PATH", str(reference))
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_QUALITY_PROFILE", "hongguo_reference")
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_IMAGE_CANDIDATES", 5)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_IMAGE_REFINEMENT_PASSES", 2)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_VIDEO_CANDIDATES", 4)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_VIDEO_REFINEMENT_PASSES", 2)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_VIDEO_END_FRAME_ENABLED", True)
    monkeypatch.setattr("src.services.production_workflow_profile.settings.GENERATION_STEPS", 40)

    service = ProductionWorkflowProfileService()
    service.freeze_profile(profile_path=str(profile))

    data = profile.read_text(encoding="utf-8")
    data = data.replace('"image_candidates": 5', '"image_candidates": 1')
    data = data.replace('"quality_profile": "hongguo_reference"', '"quality_profile": "draft"')
    data = data.replace('"video_end_frame_enabled": true', '"video_end_frame_enabled": false')
    profile.write_text(data, encoding="utf-8")

    report = service.validate_profile(profile_path=str(profile))

    assert report["status"] == "blocked"
    assert "production_quality_budget" in report["missing"]
    assert "image_candidates_below_5" in report["quality_budget_issues"]
    assert "quality_profile_not_production_approved" in report["quality_budget_issues"]
    assert "video_end_frame_disabled" in report["quality_budget_issues"]


def test_workflow_profile_snapshots_style_and_rhythm_thresholds(monkeypatch):
    monkeypatch.setattr(
        "src.services.production_workflow_profile.settings.GENERATION_EPISODE_STYLE_BRIGHTNESS_BLOCKER",
        50.0,
    )
    monkeypatch.setattr(
        "src.services.production_workflow_profile.settings.GENERATION_RHYTHM_MAX_HOOK_LATENCY_SECONDS",
        6.0,
    )

    gates = ProductionWorkflowProfileService()._current_quality_gates()

    assert gates["episode_style_brightness_blocker"] == 50.0
    assert gates["rhythm_max_hook_latency_seconds"] == 6.0


def test_workflow_profile_snapshots_temporal_quality_thresholds(monkeypatch):
    monkeypatch.setattr(
        "src.services.production_workflow_profile.settings.GENERATION_VIDEO_MAX_STATIC_RUN_SECONDS",
        1.25,
    )
    monkeypatch.setattr(
        "src.services.production_workflow_profile.settings.GENERATION_VIDEO_MAX_TEMPORAL_JUMP_RATIO",
        0.22,
    )

    gates = ProductionWorkflowProfileService()._current_quality_gates()

    assert gates["video_max_static_run_seconds"] == 1.25
    assert gates["video_max_temporal_jump_ratio"] == 0.22


def test_workflow_profile_snapshots_audio_visual_alignment_floor(monkeypatch):
    monkeypatch.setattr(
        "src.services.production_workflow_profile.settings.GENERATION_VIDEO_AUDIO_VISUAL_ALIGNMENT_MIN_SCORE",
        2.25,
    )

    gates = ProductionWorkflowProfileService()._current_quality_gates()

    assert gates["video_audio_visual_alignment_min_score"] == 2.25


def test_workflow_profile_snapshots_baseline_regression_tolerance(monkeypatch):
    monkeypatch.setattr(
        "src.services.production_workflow_profile.settings.GENERATION_SEED_DANCE_BASELINE_REGRESSION_TOLERANCE",
        0.08,
    )

    gates = ProductionWorkflowProfileService()._current_quality_gates()

    assert gates["seed_dance_baseline_regression_tolerance"] == 0.08
