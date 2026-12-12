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
        "guide": node("LTXAddVideoICLoRAGuide", latent_downscale_factor=["lora", 1], image=["draw", 0], latent=["i2v", 0], positive=["prompt", 0], negative=["prompt", 1]),
        "audio": node("LTXVEmptyLatentAudio", frames_number=121, frame_rate=25),
        "concat": node("LTXVConcatAVLatent", video_latent=["guide", 2], audio_latent=["audio", 0]),
        "cfg": node("CFGGuider", model=["lora", 0], positive=["guide", 0], negative=["guide", 1]),
        "noise": node("RandomNoise", noise_seed=123),
        "sample": node("SamplerCustomAdvanced", guider=["cfg", 0], latent_image=["concat", 0], noise=["noise", 0]),
        "split": node("LTXVSeparateAVLatent", av_latent=["sample", 0]),
        "crop": node("LTXVCropGuides", latent=["split", 0], positive=["guide", 0], negative=["guide", 1]),
        "decode": node("VAEDecodeTiled", samples=["crop", 2]),
        "movie": node("CreateVideo", images=["decode", 0], fps=25),
        "preview": node("CreateVideo", images=["draw", 0], fps=25),
        "save_preview": node("SaveVideo", video=["preview", 0], filename_prefix="preview"),
        "save": node("SaveVideo", video=["movie", 0], filename_prefix="original"),
    }


@pytest.fixture
def files(tmp_path, monkeypatch):
    for key, value in dict(GENERATION_VIDEO_MODEL_FPS=24, GENERATION_VIDEO_MAX_FRAMES=121,
                           GENERATION_VIDEO_TARGET_SECONDS=2, GENERATION_WIDTH=960, GENERATION_HEIGHT=576,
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
    path = tracks.sample_tracks(spec()["motion_tracks"], 49, 960, 576)[0]
    assert path[0] == path[24] == {"x": 0, "y": 0}
    assert path[36] == {"x": 479.5, "y": 287.5}
    assert path[48] == {"x": 959, "y": 575}
    with pytest.raises(ValueError, match="budget"):
        tracks.track_frame_count(2, 24, 48)
    with pytest.raises(ValueError, match="24"):
        tracks.track_frame_count(2, 8, 49)


@pytest.mark.parametrize("name,field,value", [
    ("lora", "strength_model", 0), ("base", "unet_name", "unrelated.safetensors"),
    ("lora", "lora_name", "style.safetensors"), ("guide", "strength", 0),
    ("guide", "latent_downscale_factor", 1), ("guide", "image", ["start", 0]), ("save", "video", ["preview", 0]),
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
        bindings_path=str(bindings), duration_seconds=2, fps=24, width=960, height=576,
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
        assert graph["latent"]["inputs"] == {"width": 960, "height": 576, "length": 49}
        assert graph["start"]["inputs"]["image"] == "uploaded.png"
        assert graph["noise"]["inputs"]["noise_seed"] == 7
        assert graph["draw"]["inputs"]["tracks"] == tracks.track_payload(spec(end)["motion_tracks"], 49, 960, 576)
        request = VideoGenerationRequest(prompt="rolling", output_path="shot.mp4", duration_seconds=2, fps=24,
                                         width=960, height=576, shot_plan={"shot_spec": spec(end)})
        contract = _video_request_contract(request, request_mode="first_frame", sequence_level=False)
        assert contract["motion_tracks"] == tracks.track_signature(spec(end)["motion_tracks"], 49, 960, 576)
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


def test_invalid_canvas_fails_before_gpu(files, monkeypatch):
    monkeypatch.setattr(settings, "GENERATION_HEIGHT", 544)
    model = preflight.inspect_local_video_model(str(files[0]), configured_profile_override=tracks.PROFILE)
    assert model["status"] == "blocked" and "64" in str(model["action_items"])


def test_linked_bypass_requires_active_image_conditioning():
    graph = workflow()
    graph["i2v"]["inputs"]["bypass"] = ["negate", 0]
    graph["negate"] = {"class_type": "ComfyNotNode", "inputs": {"value": ["enabled", 0]}}
    graph["enabled"] = {"class_type": "PrimitiveBoolean", "inputs": {"value": True}}
    assert tracks.tracked_output(graph) == "save"
    graph["enabled"]["inputs"]["value"] = False
    with pytest.raises(ValueError):
        tracks.tracked_output(graph)


def test_decoy_opening_image_fails_both_checks(files, monkeypatch):
    path, bindings, _ = files
    graph = workflow()
    graph["decoy"] = {"class_type": "LoadImage", "_meta": {"title": "Input image"}, "inputs": {"image": "other.png"}}
    path.write_text(json.dumps(graph))
    manifest = json.loads(bindings.read_text())
    manifest["bindings"]["reference_image"] = {"node_id": "decoy", "input": "image"}
    bindings.write_text(json.dumps(manifest))
    service = object.__new__(ComfyUIService)
    service._upload_reference_image = lambda p: "uploaded.png"
    service.client = MagicMock()
    service.preflight = MagicMock()
    service._run_submitted_job = MagicMock()
    monkeypatch.setattr(preflight, "ComfyUIService", lambda **kw: service)
    result = preflight.preflight_video_workflow(workflow_path=str(path), bindings_path=str(bindings))
    assert result["status"] == "blocked" and "opening frame" in result["error"]
    with pytest.raises(ComfyUIError, match="opening frame"):
        generate(files, service)
    service.preflight.assert_not_called()
    service._run_submitted_job.assert_not_called()


def test_later_track_blocks_sequence_and_early_failure_never_falls_back(files, monkeypatch):
    from src.tasks import video_tasks

    db = MagicMock()
    scene = SimpleNamespace(id=2, project_id=1, shot_spec=spec(), image_path=str(files[0]), dialogue="")
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = [
        SimpleNamespace(id=1, shot_spec=None), scene,
    ]
    db.query.return_value.filter.return_value.first.return_value = scene
    monkeypatch.setattr(video_tasks, "get_db", lambda: iter([db]))
    monkeypatch.setattr(video_tasks.generate_sequence_video_task, "update_state", MagicMock())
    monkeypatch.setattr(video_tasks.generate_video_task, "update_state", MagicMock())
    monkeypatch.setattr(video_tasks, "draft_fallback_enabled", lambda: True)
    draft = MagicMock()
    monkeypatch.setattr(video_tasks, "get_draft_media_service", draft)
    monkeypatch.setattr(video_tasks, "_visible_characters_for_scene", MagicMock(side_effect=ValueError("early error")))
    monkeypatch.setattr("src.services.comfyui_service.get_comfyui_service", MagicMock())
    with pytest.raises(ValueError, match="不支持合并"):
        video_tasks.generate_sequence_video_task.run([1, 2], 1, 7)
    with pytest.raises(ValueError, match="early error"):
        video_tasks.generate_video_task.run(2, 1, 7, draft=False, output_path="unused.mp4")
    draft.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.parametrize("engine", ["tracks", "pose", "depth", "canny"])
def test_motion_sample_runs_real_media_pipeline_with_fake_worker(files, tmp_path, monkeypatch, engine):
    import shutil
    from pathlib import Path
    from src.services import generation_review
    from scripts import validate_local_generation as validator

    cv2 = pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required for sample normalization")
    for key, value in dict(GENERATION_WIDTH=320, GENERATION_HEIGHT=192, GENERATION_MIN_QUALITY_PASSES=1,
                           GENERATION_VIDEO_CANDIDATES=1, GENERATION_MAX_VIDEO_CANDIDATES=1,
                           GENERATION_VIDEO_REFINEMENT_PASSES=0, GENERATION_REQUIRE_VIDEO_REVIEW=True,
                           GENERATION_VIDEO_POSTPROCESS=True, COMFYUI_VIDEO_ENGINE_REGISTRY_PATH=str(files[2])).items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setenv("HTTP_VIDEO_SEQUENCE_LEVEL_MULTI_SHOT", "true")
    first = tmp_path / "first.png"
    media = tmp_path / "worker.mp4"
    source = np.random.default_rng(0).integers(30, 225, (192, 420, 3), dtype=np.uint8)
    source = cv2.GaussianBlur(source, (3, 3), 0)
    writer = cv2.VideoWriter(str(media), cv2.VideoWriter_fourcc(*"mp4v"), 24, (320, 192))
    for i in range(49):
        left = 96 - i * 2
        frame = source[:, left:left + 320]
        if i == 0:
            cv2.imwrite(str(first), frame)
        writer.write(frame)
    writer.release()
    spec_data = {"shot_role": "action", "duration_seconds": 2, "motion_tracks": [
        {"points": [{"x": 0.3, "y": 0.5, "t": 0}, {"x": 0.6, "y": 0.5, "t": 1}]},
    ]}
    if engine != "tracks":
        from tests.test_services.test_ltx_union import graph_for

        path, sidecar, registry = files
        graph = graph_for(engine)
        path.write_text(json.dumps(graph))
        manifest = discover_video_workflow_bindings(graph)["manifest"]
        sidecar.write_text(json.dumps(manifest))
        registry.write_text(json.dumps({"engines": [{
            "id": engine, "workflow_path": path.name, "model_profile": manifest["model_profile"],
            "capabilities": manifest["capabilities"],
        }]}))
        spec_data = {"shot_role": "action", "duration_seconds": 2, "union_control": engine,
                     "motion_reference_video": str(media)}
    service = object.__new__(ComfyUIService)
    service._upload_reference_image = lambda p: "first.png"
    service._upload_input_media = MagicMock(return_value="normalized.mp4")
    service.client = MagicMock()
    service.preflight = MagicMock()
    service.free_memory = MagicMock()

    generated_paths = []
    if engine == "pose":
        # The first camera move looks almost identical, but the actor does the wrong action.
        # Technical dHash dedup must not discard the next take before pose review.
        monkeypatch.setattr(settings, "GENERATION_VIDEO_CANDIDATES", 2)
        monkeypatch.setattr(settings, "GENERATION_MAX_VIDEO_CANDIDATES", 2)
        monkeypatch.setattr(settings, "GENERATION_VIDEO_DEDUP_ENABLED", True)
        monkeypatch.setattr("src.tasks.video_tasks.video_metrics_are_near_duplicate",
                            MagicMock(side_effect=AssertionError("must assess each distinct performance")))

    def generate_clip(graph, output_path, kind, output, callback):
        assert output == "save" and kind == "video"
        if engine == "tracks":
            assert len(json.loads(graph["draw"]["inputs"]["tracks"])[0]) == 49
        else:
            assert graph["driver"]["inputs"]["file"] == "normalized.mp4"
            assert graph["latent"]["inputs"]["length"] == 49
            assert graph["guide_size"]["inputs"]["input"] == [engine, 0]
            assert graph["noise"]["inputs"]["noise_seed"] == graph["second_noise"]["inputs"]["noise_seed"]
        generated_paths.append(str(output_path))
        copied = shutil.copyfile(media, output_path)
        if engine == "pose" and len(generated_paths) == 1:
            # Change only container metadata, keeping the decoded motion identical.
            with Path(copied).open("ab") as handle:
                handle.write(b"\0\0\0\x08free")
        return copied

    service._run_submitted_job = generate_clip
    monkeypatch.setattr(validator, "ComfyUIService", lambda **kw: service)
    monkeypatch.setattr(validator, "preflight_video_workflow", lambda *a: {
        "status": "ready_for_live_test", "motion_track_output": "save" if engine == "tracks" else None,
        "union_control": {"mode": engine} if engine != "tracks" else None,
    })

    def mock_review(self, path, scene, report_path, reference):
        def scores(features):
            return {name: {"score": 5, "evidence": "visible throughout the sample"} for name in features}

        gates = scores(["facial_identity", "identity_consistency", "temporal_consistency",
                        "story_match", "composition", "aesthetic_quality", "visual_integrity"])
        gates.update(video_aesthetic_scores=scores(generation_review.VIDEO_AESTHETIC_FEATURES),
                     platform_reference_scores=scores(generation_review.PLATFORM_REFERENCE_FEATURES),
                     video_performance_scores=scores(generation_review.VIDEO_PERFORMANCE_FEATURES))
        report = {"status": "passed", "average": 5, "video_sha256": generation_review.file_hash(Path(path)),
                  "batches": [{"platform_score": 5, "review": gates}]}
        generation_review.write_report(report_path, report)
        return report

    monkeypatch.setattr(generation_review.GenerationReviewService, "review_video", mock_review)
    if engine == "pose":
        from tests.test_services.test_pose_review import dance
        def sample(path, *args):
            return dance()[::-1] if generated_paths and path == generated_paths[0] else dance()
        monkeypatch.setattr("src.services.pose_review._sample", sample)
    root = tmp_path / "validation"
    result = validator.render_motion_sample(root, first, "她向右移动", spec_data)
    assert result["status"] == "passed" and result["engine_id"] == engine
    from src.services.video_quality_metrics import video_candidate_metrics

    delivered = video_candidate_metrics(result["video"])
    assert delivered["video_frame_count"] == (49 if engine == "tracks" else 48)
    reports = validator._quality_reports(root)
    coverage = validator._local_engine_sample_coverage(preflight.local_video_configuration_fingerprint(), reports)
    assert coverage["passed"], coverage
    from src.services import controlled_video_review as checks
    from src.tasks import composition_tasks, review_tasks
    from types import SimpleNamespace

    validation_engine = preflight.local_video_configuration_fingerprint()["engines"][0]
    entry = coverage["motion_track_samples" if engine == "tracks" else "union_samples"][engine]
    assert checks.sample_current(entry, validation_engine, root)
    scene = SimpleNamespace(scene_number=1, shot_spec=spec_data, video_path=result["video"],
                            image_path=str(first), dialogue="", character_name="", visual_description="walk")
    project = SimpleNamespace(script=None, id=7, outline="", theme="", characters=[])
    composition_tasks._require_passed_scene_videos([scene])
    assert not checks.scene_error(scene)
    if engine == "tracks":
        assert coverage["motion_track_samples"]["tracks"]["sha256"] == result["video_sha256"]
    else:
        evidence = coverage["union_samples"][engine]
        assert evidence["sha256"] == result["video_sha256"]
        assert evidence["union_control"]["source"] == str(media.resolve())
        assert Path(evidence["union_control"]["path"]).name == Path(service._upload_input_media.call_args.args[0]).name
        if engine == "pose":
            report = next(item for item in reports.values() if item.get("final_video_review"))
            assert len(generated_paths) == 2
            assert report["selected_path"] == generated_paths[1]
            metrics = report["final_video_review"]["technical_metrics"]
            pose = metrics["driving_motion_reference"].pop("pose")
            assert pose["similarity"] == 1.0
            assert not validator._local_engine_sample_coverage(
                preflight.local_video_configuration_fingerprint(), reports)["passed"]
            metrics["driving_motion_reference"]["pose"] = pose
        with monkeypatch.context() as local:
            local.setattr(settings, "GENERATION_VIDEO_DRIVING_MOTION_MIN_SCORE", 5.1)
            assert not checks.sample_current(entry, validation_engine, root)
            with pytest.raises(ValueError, match="运动控制审核"):
                composition_tasks._require_passed_scene_videos([scene])
        initial = review_tasks.generation_signature(project, [scene])
        fingerprint = composition_tasks.composition_input_signature(project, [scene])
        scene.shot_spec = {**spec_data, "union_control": "pose" if engine != "pose" else "canny"}
        assert checks.scene_error(scene)
        scene.shot_spec = spec_data
        Path(evidence["union_control"]["path"]).write_bytes(b"replaced")
        assert initial != review_tasks.generation_signature(project, [scene])
        assert fingerprint != composition_tasks.composition_input_signature(project, [scene])
        with monkeypatch.context() as local:
            local.setattr(settings, "GENERATION_REQUIRE_VIDEO_REVIEW", False)
            with pytest.raises(ValueError, match="运动控制审核"):
                composition_tasks._require_passed_scene_videos([scene])
        assert not validator._local_engine_sample_coverage(preflight.local_video_configuration_fingerprint(), reports)["passed"]
    with pytest.raises(FileExistsError):
        validator.render_motion_sample(root, first, "她向右移动", spec_data)
