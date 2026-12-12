"""LTX-2.5 Union Control uses the active image branch, including two-stage exports."""

import json
from unittest.mock import MagicMock

import pytest

from src.config import settings
from src.services import ltx_union as union, video_engine_preflight as preflight
from src.services.comfyui_service import ComfyUIService
from src.services.local_video_engine_router import (
    LocalVideoEngineRoutingError, evaluate_local_video_engine_fleet,
    load_local_video_engine_registry, select_local_video_engine,
)
from src.services.video_workflow_binding import discover_video_workflow_bindings
from tests.test_services.test_motion_tracks import workflow


def graph_for(mode, *, refine=True):
    def node(kind, **inputs):
        return {"class_type": kind, "inputs": inputs}

    graph = workflow()
    del graph["draw"]
    graph["lora"]["inputs"]["lora_name"] = "ltx-2.3-22b-ic-lora-union-control-ref0.5.safetensors"
    graph.update({
        "driver": node("LoadVideo", file="example.mp4"),
        "frames": node("GetVideoComponents", video=["driver", 0]),
        "resize": node("ResizeImageMaskNode", input=["frames", 0]),
        "pose": node("DWPreprocessor", image=["resize", 0]),
        "canny": node("CannyEdgePreprocessor", image=["resize", 0]),
        "depths": node("VideoDepthAnythingProcess", images=["resize", 0]),
        "depth": node("VideoDepthAnythingOutput", depths=["depths", 0]),
        "guide_size": node("ResizeImageMaskNode", input=[mode, 0]),
    })
    graph["preview"]["inputs"]["images"] = ["resize", 0]
    graph["guide"]["inputs"]["image"] = ["guide_size", 0]
    if refine:
        graph.update({
            "up": node("LTXVLatentUpsampler", samples=["crop", 2]),
            "still": node("LTXVImgToVideoInplace", latent=["up", 0], image=["start", 0]),
            "refine_input": node("LTXVConcatAVLatent", video_latent=["still", 0], audio_latent=["split", 1]),
            "second_cfg": node("CFGGuider", model=["lora", 0], positive=["crop", 0], negative=["crop", 1]),
            "second_noise": node("RandomNoise", noise_seed=4),
            "refine": node("SamplerCustomAdvanced", latent_image=["refine_input", 0],
                           guider=["second_cfg", 0], noise=["second_noise", 0]),
            "final": node("LTXVSeparateAVLatent", av_latent=["refine", 0]),
        })
        graph["decode"]["inputs"]["samples"] = ["final", 0]
    return graph


@pytest.fixture
def registry(monkeypatch, tmp_path):
    for key, value in dict(GENERATION_VIDEO_MODEL_FPS=24, GENERATION_VIDEO_MAX_FRAMES=121,
                           GENERATION_VIDEO_TARGET_SECONDS=2, GENERATION_WIDTH=320, GENERATION_HEIGHT=192,
                           COMFYUI_VIDEO_OUTPUT_NODE="", GENERATION_VIDEO_MID_KEYFRAME_ENABLED=True,
                           GENERATION_VIDEO_END_FRAME_ENABLED=True).items():
        monkeypatch.setattr(settings, key, value)
    engines = []
    for mode, profile in union.PROFILES.items():
        graph = graph_for(mode)
        draft = discover_video_workflow_bindings(graph)
        assert not draft["unresolved"], draft["unresolved"]
        manifest = draft["manifest"]
        assert manifest["model_profile"] == profile
        assert manifest["bindings"]["driving_video"] == {"node_id": "driver", "input": "file"}
        assert manifest["bindings"]["output_prefix"]["node_id"] == "save"
        path = tmp_path / f"{mode}.json"
        path.write_text(json.dumps(graph))
        path.with_suffix(".bindings.json").write_text(json.dumps(manifest))
        engines.append({"id": mode, "model_profile": profile, "workflow_path": path.name,
                        "capabilities": manifest["capabilities"]})
    registry = tmp_path / "engines.json"
    registry.write_text(json.dumps({"engines": engines}))
    monkeypatch.setattr(settings, "COMFYUI_VIDEO_ENGINE_REGISTRY_PATH", str(registry))
    return registry


@pytest.mark.parametrize("mode", union.PROFILES)
def test_active_branch_preflight(registry, mode, monkeypatch):
    monkeypatch.setattr(preflight.pose_review, "session", MagicMock())
    path = str(registry.with_name(mode + ".json"))
    service = MagicMock()
    service._replace_workflow_placeholders.side_effect = object.__new__(ComfyUIService)._replace_workflow_placeholders
    service.client.get.return_value.json.return_value = {"devices": []}
    monkeypatch.setattr(preflight, "ComfyUIService", lambda **kw: service)
    profile = preflight.inspect_local_video_model(path, configured_profile_override="auto")
    assert profile["status"] == "ready" and profile["required_target_frames"] == 49
    assert profile["profile"] == union.PROFILES[mode]
    wrong = "depth" if mode != "depth" else "pose"
    assert preflight.inspect_local_video_model(path, configured_profile_override=union.PROFILES[wrong])["status"] == "blocked"
    report = preflight.preflight_video_workflow(workflow_path=path)
    assert report["status"] == "ready_for_live_test", report
    assert report["union_control"] == {"mode": mode, "output": "save", "loader": "driver"}
    if mode == "pose":
        preflight.pose_review.session.assert_called_once()
        preflight.pose_review.session.side_effect = ValueError("missing pose model")
        blocked = preflight.preflight_video_workflow(workflow_path=path)
        assert blocked["status"] == "blocked" and "pose model" in blocked["error"]
    else:
        preflight.pose_review.session.assert_not_called()
    assert union.inspect_graph(graph_for(mode, refine=False)) == report["union_control"]
    with pytest.raises(ValueError):
        union.inspect_graph(graph_for(mode), expected_mode=wrong)
    with pytest.raises(ValueError):
        union.inspect_graph(graph_for(mode), "save_preview")


@pytest.mark.parametrize("node,key,value", [
    ("decode", "samples", ["final", 1]), ("crop", "latent", ["split", 1]),
    ("cfg", "positive", ["guide", 1]), ("cfg", "negative", ["guide", 0]),
    ("up", "samples", ["split", 0]), ("crop", "positive", ["prompt", 0]),
    ("second_cfg", "positive", ["guide", 0]), ("second_cfg", "model", ["base", 0]),
    ("concat", "video_latent", ["guide", 1]), ("decode", "samples", ["split", 0]),
    ("pose", "detect_body", "disable"), ("guide", "image", ["resize", 0]), ("guide", "strength", 0),
    ("frames", "video", ["start", 0]), ("resize", "input", ["frames", 1]), ("guide", "frame_idx", 8),
    ("refine_input", "video_latent", ["i2v", 0]), ("up", "samples", ["latent", 0]),
    ("cfg", "model", ["base", 0]), ("i2v", "bypass", True), ("still", "bypass", True),
    ("guide_size", "input", ["guide_size", 0]), ("guide", "latent_downscale_factor", 1),
])
def test_unconnected_reference_never_validates(node, key, value):
    graph = graph_for("pose")
    graph[node]["inputs"][key] = value
    with pytest.raises(ValueError):
        union.inspect_graph(graph)
    assert "output_prefix" in discover_video_workflow_bindings(graph)["unresolved"]


def test_specialist_does_not_steal_ordinary_shots_or_fall_back(registry):
    engines = load_local_video_engine_registry(registry)
    assert "character_motion" in evaluate_local_video_engine_fleet(
        engines, temporal_keyframes_required=False)["missing_profiles"]
    standard = {"id": "other", "model_profile": "ltx_2_keyframes", "priority": 999,
                "workflow_path": "standard.json", "capabilities": {"motion_control": True, "identity_reference": True}}
    plan = {"shot_spec": {"union_control": "depth"}, "motion_reference_video": "action.mp4"}
    for mode in union.PROFILES:
        shot = {**plan, "shot_spec": {"union_control": mode}}
        result = select_local_video_engine([standard, *engines], shot_plan=shot, has_temporal_keyframes=False)
        assert result.engine_id == mode and "motion_control" in result.requested_capabilities
    for change in [{"shot_spec": {}}, {"visible_character_count": 2}, {"motion_reference_video": ""},
                   {"shot_role": "dialogue_reaction"}, {"shot_spec": {"union_control": "unknown"}}]:
        with pytest.raises(LocalVideoEngineRoutingError):
            select_local_video_engine(engines, shot_plan={**plan, **change}, has_temporal_keyframes=False)
    with pytest.raises(LocalVideoEngineRoutingError):
        select_local_video_engine([standard], shot_plan=plan, has_temporal_keyframes=False)


@pytest.mark.parametrize("name", ["positive_prompt", "negative_prompt", "seed", "output_prefix", "driving_video"])
def test_metadata_cannot_replace_model_facing_bindings(registry, name, monkeypatch):
    path = registry.with_name("depth.json")
    sidecar = path.with_suffix(".bindings.json")
    manifest = json.loads(sidecar.read_text())
    manifest["bindings"].pop(name)
    manifest["derived_controls"].append(name)
    if name == "output_prefix":
        manifest["bindings"][name] = {"node_id": "save_preview", "input": "filename_prefix"}
    sidecar.write_text(json.dumps(manifest))
    service = MagicMock()
    service._replace_workflow_placeholders.side_effect = object.__new__(ComfyUIService)._replace_workflow_placeholders
    monkeypatch.setattr(preflight, "ComfyUIService", lambda **kw: service)
    report = preflight.preflight_video_workflow(workflow_path=str(path))
    assert report["status"] == "blocked", report
    service.preflight.assert_not_called()


def test_official_prompt_sources_and_indirect_weights(registry, monkeypatch):
    graph = graph_for("depth")
    graph["weight"] = {"class_type": "PrimitiveString", "inputs": {"value": graph["lora"]["inputs"]["lora_name"]}}
    graph["lora"]["inputs"]["lora_name"] = ["weight", 0]
    for index, label in enumerate(("positive", "negative")):
        graph[label + "_encoder"] = {"class_type": "CLIPTextEncode", "_meta": {"title": label + " prompt"},
                                     "inputs": {"text": [label, 0]}}
        graph["prompt"]["inputs"][label] = [label + "_encoder", 0]
        graph[label + "_switch"] = {"class_type": "ComfySwitchNode", "inputs": {
            "switch": ["api", 0], "on_false": ["prompt", index], "on_true": ["unrelated", 0],
        }}
        graph["guide"]["inputs"][label] = [label + "_switch", 0]
    graph["api"] = {"class_type": "StringContains", "inputs": {"string": "", "substring": "ltxv_"}}
    draft = discover_video_workflow_bindings(graph)
    assert draft["unresolved"] == []
    assert draft["manifest"]["bindings"]["positive_prompt"]["node_id"] == "positive"
    path = registry.with_name("depth.json")
    path.write_text(json.dumps(graph))
    assert preflight.inspect_local_video_model(str(path))["profile"] == union.PROFILES["depth"]
    service = MagicMock()
    service._replace_workflow_placeholders.side_effect = object.__new__(ComfyUIService)._replace_workflow_placeholders
    service.client.get.return_value.json.return_value = {"devices": []}
    monkeypatch.setattr(preflight, "ComfyUIService", lambda **kw: service)
    assert preflight.preflight_video_workflow(workflow_path=str(path))["status"] == "ready_for_live_test"
    graph["api"]["inputs"]["string"] = "ltxv_fake"
    path.write_text(json.dumps(graph))
    assert preflight.preflight_video_workflow(workflow_path=str(path))["status"] == "blocked"
    del graph["weight"]
    path.write_text(json.dumps(graph))
    assert preflight.inspect_local_video_model(str(path))["status"] == "blocked"


@pytest.mark.parametrize("change", [
    {"union_control": "wrong"}, {"motion_reference_video": "   "}, {"performance_reference_audio": "song.wav"},
    {"required_engine_capabilities": ["temporal_keyframes"]}, {"required_engine_capabilities": ["multi_character"]},
    {"shot_role": "emotion_reaction"}, {"motion_tracks": [{"points": [
        {"t": 0, "x": 0, "y": 0}, {"t": 1, "x": 1, "y": 0},
    ]}]},
])
def test_incompatible_conditions(change):
    from src.models.shot_specification import ShotSpecification

    with pytest.raises(ValueError):
        ShotSpecification.model_validate({"union_control": "depth", "motion_reference_video": "a.mp4", **change})


def test_union_timing_and_bound_reference(registry, tmp_path):
    from types import SimpleNamespace
    from src.services.video_director_service import VideoDirectorService
    from src.tasks.video_tasks import _bind_local_engine_conditioning
    path = tmp_path / "source.mp4"
    path.write_bytes(b"stub")
    scene = SimpleNamespace(shot_spec={"union_control": "pose", "motion_reference_video": str(path),
                                       "duration_seconds": 2, "shot_role": "action"},
                            visual_description="she walks", image_prompt="", dialogue="", scene_number=1, id=1)
    with pytest.raises(ValueError, match="local_comfyui"):
        VideoDirectorService(provider="local_omni").plan_scene(scene)
    plan = VideoDirectorService(provider="local_comfyui").plan_scene(scene)
    assert plan.num_frames == 49 and plan.fps == 24 and plan.temporal_keyframes == []
    route = select_local_video_engine(load_local_video_engine_registry(registry),
                                      shot_plan=plan.as_dict(), has_temporal_keyframes=False)
    assert route.engine_id == "pose"
    refs = {"videos": ["previous.mp4"], "audios": ["dialogue.wav"], "continuity_image": "last.png"}
    assert _bind_local_engine_conditioning(refs, plan, route.as_dict()) == {
        "images": [], "videos": [str(path)], "audios": [], "continuity_image": None,
    }
    path.unlink()
    with pytest.raises(ValueError):
        _bind_local_engine_conditioning(refs, plan, route.as_dict())


def test_prepare_real_guide_strips_audio_and_checks_motion(tmp_path):
    import shutil
    import subprocess
    from pathlib import Path
    from src.services import union_reference
    from src.services.generation_review import file_hash
    from src.services.video_quality_metrics import video_candidate_metrics

    pytest.importorskip("cv2")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg required")
    driver, reversed_clip = tmp_path / "driver.mp4", tmp_path / "reverse.mp4"
    subprocess.run([
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
        "color=c=gray:size=480x288:rate=30:duration=3,noise=alls=65:all_seed=35,crop=320:192:160-50*t:48",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=5", "-c:v", "libx264", "-c:a", "aac", str(driver),
    ], check=True)
    with pytest.raises(ValueError, match="短于镜头"):
        union_reference.prepare(driver, tmp_path, 320, 192, 97, 24, 4)
    guide = union_reference.prepare(driver, tmp_path, 320, 192, 49, 24, 2)
    record = {**guide, "mode": "depth"}
    normalized = Path(guide["path"])
    union_reference.verify_clip(normalized, 320, 192, 49, 24)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(normalized), "-vf", "reverse",
                    "-c:v", "libx264", str(reversed_clip)], check=True)
    contract = {"union_control": record, "duration_seconds": 2, "fps": 24, "local_engine_route": {
        "model_profile": union.PROFILES["depth"], "requested_capabilities": ["motion_control"]}}

    def review(path):
        metrics = video_candidate_metrics(path)
        metrics["driving_motion_reference"] = union_reference.motion_review(path, metrics, contract)
        return metrics

    original = review(normalized)
    assert union_reference.matches(original, contract, file_hash(normalized))
    assert not union_reference.matches(original, contract, file_hash(normalized), final=True)
    assert not union_reference.current({k: v for k, v in record.items() if k != "visible_frames"})
    wrong = review(reversed_clip)
    assert wrong["driving_motion_reference"]["direction_similarity"] < 0
    assert not union_reference.matches(wrong, contract, file_hash(reversed_clip))
    assert not union_reference.matches(original, contract, file_hash(reversed_clip))
    driver.write_bytes(b"changed")
    assert not union_reference.matches(original, contract, file_hash(normalized))


@pytest.mark.parametrize("output_fps,expected", [(24, 50), (30, 63)])
def test_union_delivery_excludes_model_padding_from_clip_and_motion(tmp_path, monkeypatch, output_fps, expected):
    import shutil
    import subprocess
    from pathlib import Path
    from src.services import motion_tracks, union_reference
    from src.services.video_director_service import VideoDirectorService
    from src.services.video_quality_metrics import video_candidate_metrics

    pytest.importorskip("cv2")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg required")
    for key, value in dict(GENERATION_WIDTH=320, GENERATION_HEIGHT=192, GENERATION_VIDEO_POSTPROCESS=True,
                           GENERATION_VIDEO_OUTPUT_FPS=output_fps).items():
        monkeypatch.setattr(settings, key, value)
    driver = tmp_path / "driver.mp4"
    subprocess.run([
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=s=320x192:r=30:d=3",
        "-c:v", "libx264", str(driver),
    ], check=True)
    frames = motion_tracks.track_frame_count(2.1, 24, 145)
    assert frames == 57
    guide = union_reference.prepare(driver, tmp_path, 320, 192, frames, 24, 2.1)
    contract = {"union_control": {**guide, "mode": "canny"}, "duration_seconds": 2.1, "fps": 24}
    raw = video_candidate_metrics(guide["path"])
    native = union_reference.motion_review(guide["path"], raw, contract)
    assert native["visible_guide_frames"] == 50 and native["duration_score"] == 5
    assert union_reference.motion_review(guide["path"], raw, contract, final=True)["status"] == "unavailable"

    dest = tmp_path / "clip.mp4"
    clip = VideoDirectorService().normalize_clip(guide["path"], str(dest), 2.1, trim_guide_padding=True)
    assert Path(clip) == dest
    delivered = video_candidate_metrics(clip)
    assert delivered["video_frame_count"] == expected and delivered["fps"] == output_fps
    assert abs(delivered["video_duration_seconds"] - 2.1) <= 0.5 / output_fps
    final = union_reference.motion_review(clip, delivered, contract, final=True)
    assert final["status"] == "available" and final["visible_guide_frames"] == 50
    assert final["duration_score"] > 4.95
    assert union_reference.motion_review(clip, delivered, contract)["status"] == "unavailable"
