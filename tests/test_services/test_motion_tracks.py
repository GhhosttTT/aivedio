import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.config import settings
from src.models.shot_specification import ShotSpecification
from src.services import motion_tracks as tracks, video_engine_preflight as preflight
from src.services.comfyui_service import ComfyUIService, ComfyUIError
from src.services.generation_provider import VideoGenerationRequest
from src.services.local_video_engine_router import (
    evaluate_local_video_engine_fleet, load_local_video_engine_registry,
    LocalVideoEngineRoutingError, select_local_video_engine,
)
from src.services.video_director_service import VideoDirectorService
from src.services.video_workflow_binding import discover_video_workflow_bindings
from src.tasks.video_tasks import _video_request_contract, _resolve_shot_motion_reference


def spec(end=1):
    return {"shot_role": "action", "duration_seconds": 2, "motion_tracks": [{"points": [
        {"x": 0, "y": 0, "t": 0}, {"x": 0, "y": 0, "t": 0.5}, {"x": end, "y": 1, "t": 1},
    ]}]}


def workflow():
    def node(kind, **inputs):
        return {"class_type": kind, "inputs": inputs}
    return {
        "start": node("LoadImage", image="opening.png"),
        "positive": {**node("PrimitiveStringMultiline", value=""), "_meta": {"title": "Prompt (positive)"}},
        "negative": {**node("PrimitiveStringMultiline", value=""), "_meta": {"title": "Prompt (negative)"}},
        "base": node("UNETLoader", unet_name="ltx-2.5-22b-distilled-transformer-bf16.safetensors"),
        "lora": node("LTXICLoRALoaderModelOnly", model=["base", 0], strength_model=1,
                     lora_name="ltx-2.3-22b-ic-lora-motion-track-control-ref0.5.safetensors"),
        "draw": node("LTXVDrawTracks", tracks=["editor", 0], width=512, height=512),
        "latent": node("EmptyLTXVLatentVideo", width=512, height=512, length=121),
        "i2v": node("LTXVImgToVideoInplace", image=["start", 0], latent=["latent", 0]),
        "prompt": node("LTXVConditioning", positive=["positive", 0], negative=["negative", 0], frame_rate=25),
        "guide": node("LTXAddVideoICLoRAGuide", image=["draw", 0], latent=["i2v", 0], positive=["prompt", 0]),
        "audio": node("LTXVEmptyLatentAudio", frames_number=121, frame_rate=25),
        "concat": node("LTXVConcatAVLatent", video_latent=["guide", 2], audio_latent=["audio", 0]),
        "cfg": node("CFGGuider", model=["lora", 0], positive=["guide", 0]),
        "noise": node("RandomNoise", noise_seed=123),
        "sample": node("SamplerCustomAdvanced", guider=["cfg", 0], latent_image=["concat", 0], noise=["noise", 0]),
        "split": node("LTXVSeparateAVLatent", av_latent=["sample", 0]),
        "crop": node("LTXVCropGuides", latent=["split", 0]),
        "decode": node("VAEDecodeTiled", samples=["crop", 2]),
        "movie": node("CreateVideo", images=["decode", 0], fps=25),
        "preview": node("CreateVideo", images=["draw", 0], fps=25),
        "save_preview": node("SaveVideo", video=["preview", 0], filename_prefix="preview"),
        "save": node("SaveVideo", video=["movie", 0], filename_prefix="original"),
    }


@pytest.fixture
def files(tmp_path, monkeypatch):
    for key, value in dict(GENERATION_VIDEO_MODEL_FPS=24, GENERATION_VIDEO_MAX_FRAMES=121,
                           GENERATION_VIDEO_TARGET_SECONDS=2, GENERATION_WIDTH=960, GENERATION_HEIGHT=544,
                           COMFYUI_VIDEO_OUTPUT_NODE="", GENERATION_VIDEO_MID_KEYFRAME_ENABLED=True,
                           GENERATION_VIDEO_END_FRAME_ENABLED=True).items():
        monkeypatch.setattr(settings, key, value)
    graph = workflow()
    path = tmp_path / "workflow.json"
    path.write_text(json.dumps(graph))
    draft = discover_video_workflow_bindings(graph)
    assert draft["unresolved"] == []
    manifest = draft["manifest"]
    bindings = tmp_path / "workflow.bindings.json"
    bindings.write_text(json.dumps(manifest))
    registry = tmp_path / "engines.json"
    registry.write_text(json.dumps({"engines": [{
        "id": "tracks", "workflow_path": path.name, "bindings_path": bindings.name,
        "model_profile": manifest["model_profile"], "capabilities": manifest["capabilities"],
    }]}))
    return path, bindings, registry


@pytest.mark.parametrize("change", [
    {"t": 0}, {"t": 1}, {"t": float("nan")}, {"x": 1.1}, {"y": -0.01}, {"x": "0"}, {"t": True},
])
def test_invalid_point(change):
    value = spec()
    value["motion_tracks"][0]["points"][1].update(change)
    with pytest.raises(ValueError):
        ShotSpecification.model_validate(value)


@pytest.mark.parametrize("change", [
    {"performance_reference_audio": "a.wav"}, {"motion_reference_video": "a.mp4"},
    {"required_engine_capabilities": ["temporal_keyframes"]}, {"motion_tracks": spec()["motion_tracks"] * 9},
])
def test_conflicting_controls(change):
    with pytest.raises(ValueError):
        ShotSpecification.model_validate({**spec(), **change})


def test_grid_holds_and_edges():
    assert tracks.track_frame_count(2, 24, 49) == 49
    path = tracks.sample_tracks(spec()["motion_tracks"], 49, 960, 544)[0]
    assert path[0] == path[24] == {"x": 0, "y": 0}
    assert path[36] == {"x": 479.5, "y": 271.5}
    assert path[48] == {"x": 959, "y": 543}
    with pytest.raises(ValueError, match="budget"):
        tracks.track_frame_count(2, 24, 48)
    with pytest.raises(ValueError, match="24"):
        tracks.track_frame_count(2, 8, 49)


@pytest.mark.parametrize("name,field,value", [
    ("lora", "strength_model", 0), ("base", "unet_name", "unrelated.safetensors"),
    ("lora", "lora_name", "style.safetensors"), ("guide", "strength", 0),
    ("guide", "image", ["start", 0]), ("save", "video", ["preview", 0]),
    ("cfg", "model", ["base", 0]), ("cfg", "positive", ["prompt", 0]),
    ("concat", "video_latent", ["i2v", 0]), ("i2v", "bypass", True),
])
def test_refuses_disconnected_or_inactive_graph(name, field, value):
    graph = workflow()
    graph[name]["inputs"][field] = value
    with pytest.raises(ValueError):
        tracks.tracked_output(graph)
    assert "output_prefix" in discover_video_workflow_bindings(graph)["unresolved"]


def test_preflight_selects_sample_not_preview(files, monkeypatch):
    path, bindings, _ = files
    service = MagicMock()
    service._replace_workflow_placeholders.side_effect = object.__new__(ComfyUIService)._replace_workflow_placeholders
    service.client.get.return_value.json.return_value = {"devices": []}
    monkeypatch.setattr(preflight, "ComfyUIService", lambda **kw: service)
    model = preflight.inspect_local_video_model(str(path), configured_profile_override=tracks.PROFILE)
    assert model["status"] == "ready", model
    assert model["required_target_frames"] == 49
    report = preflight.preflight_video_workflow(workflow_path=str(path), bindings_path=str(bindings))
    assert report["status"] == "ready_for_live_test", report
    assert report["motion_track_output"] == "save"
    assert service.preflight.call_args.args[0]["audio"]["inputs"] == {"frame_rate": 24, "frames_number": 49}
    monkeypatch.setattr(settings, "COMFYUI_VIDEO_OUTPUT_NODE", "save_preview")
    assert preflight.preflight_video_workflow(workflow_path=str(path), bindings_path=str(bindings))["status"] == "blocked"


def test_exclusive_route_and_timing(files):
    engines = load_local_video_engine_registry(files[2])
    assert "character_motion" in evaluate_local_video_engine_fleet(
        engines, temporal_keyframes_required=False)["missing_profiles"]
    scene = SimpleNamespace(shot_spec=spec(), visual_description="a ball rolls", image_prompt="", dialogue="",
                            scene_number=1, id=1)
    plan = VideoDirectorService(provider="local_comfyui").plan_scene(scene)
    assert plan.fps == 24 and plan.num_frames == 49 and not plan.temporal_keyframes
    assert _resolve_shot_motion_reference(plan, "missing.json") is plan
    route = select_local_video_engine(engines, shot_plan=plan.as_dict(), has_temporal_keyframes=False)
    assert route.engine_id == "tracks" and "motion_tracks" in route.requested_capabilities
    for update in [{"shot_spec": {}}, {"visible_character_count": 2}, {"shot_role": "dialogue_reaction"}]:
        with pytest.raises(LocalVideoEngineRoutingError):
            select_local_video_engine(engines, shot_plan={**plan.as_dict(), **update}, has_temporal_keyframes=False)
    for provider in ["local_omni", "http_video_api"]:
        with pytest.raises(ValueError, match="local_comfyui"):
            VideoDirectorService(provider=provider).plan_scene(scene)


def generate(files, service, end=1):
    path, bindings, registry = files
    route = load_local_video_engine_registry(registry)[0]
    return service.generate_video(
        "rolling", "image.png", str(path.with_name("shot.mp4")), workflow_path=str(path),
        bindings_path=str(bindings), duration_seconds=2, fps=24, width=960, height=544,
        seed=7, shot_plan={"shot_spec": spec(end)}, local_engine_route=route,
    )


def test_submit_and_request_signature(files):
    service = object.__new__(ComfyUIService)
    service._upload_reference_image = lambda p: "uploaded.png"
    service.preflight = MagicMock()
    service._run_submitted_job = lambda graph, path, kind, output, callback: (graph, output)
    hashes = set()
    for end in [1, 0.2]:
        graph, output = generate(files, service, end)
        assert output == "save" and graph["save"]["inputs"]["filename_prefix"] == "shot"
        assert graph["save_preview"]["inputs"]["filename_prefix"] == "preview"
        assert graph["latent"]["inputs"] == {"width": 960, "height": 544, "length": 49}
        assert graph["start"]["inputs"]["image"] == "uploaded.png"
        assert graph["noise"]["inputs"]["noise_seed"] == 7
        assert graph["draw"]["inputs"]["tracks"] == tracks.track_payload(spec(end)["motion_tracks"], 49, 960, 544)
        request = VideoGenerationRequest(prompt="rolling", output_path="shot.mp4", duration_seconds=2, fps=24,
                                         width=960, height=544, shot_plan={"shot_spec": spec(end)})
        contract = _video_request_contract(request, request_mode="first_frame", sequence_level=False)
        assert contract["motion_tracks"] == tracks.track_signature(spec(end)["motion_tracks"], 49, 960, 544)
        hashes.add(contract["contract_hash"])
    assert len(hashes) == 2


@pytest.mark.parametrize("bad", ["derived", "wrong_node", "wrong_fps"])
def test_bad_bindings_never_submit(files, bad):
    path, bindings, _ = files
    manifest = json.loads(bindings.read_text())
    if bad == "wrong_fps":
        manifest["bindings"]["fps"] = [{"node_id": "movie", "input": "fps"}]
    else:
        del manifest["bindings"][tracks.CONTROL]
        manifest["derived_controls"].append(tracks.CONTROL)
        if bad == "wrong_node":
            manifest["bindings"][tracks.CONTROL] = {"node_id": "positive", "input": "value"}
    bindings.write_text(json.dumps(manifest))
    service = object.__new__(ComfyUIService)
    service._upload_reference_image = MagicMock(return_value="uploaded.png")
    service._run_submitted_job = MagicMock()
    with pytest.raises(ComfyUIError):
        generate(files, service)
    service._run_submitted_job.assert_not_called()
    if bad != "wrong_fps":
        service._upload_reference_image.assert_not_called()
