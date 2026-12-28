from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.config import settings
from src.services.video_director_service import VideoDirectorService
from src.tasks.video_tasks import _normalization_duration_for_provider


def test_ltx_plan_respects_its_own_timebase_and_frame_grid(monkeypatch):
    monkeypatch.setattr(settings, "GENERATION_VIDEO_MAX_FRAMES", 40)
    monkeypatch.setattr(settings, "GENERATION_VIDEO_MODEL_FPS", 8)
    scene = SimpleNamespace(visual_description="hallway", image_prompt="", dialogue="Wait.",
                            audio_duration=5.5, shot_spec={"duration_seconds": 6})
    plan = VideoDirectorService(provider="local_omni").plan_scene(scene)
    assert (plan.target_duration_seconds, plan.num_frames, plan.fps) == (6, 145, 24)
    with pytest.raises(ValueError, match="duration capacity"):
        VideoDirectorService(provider="local_comfyui").plan_scene(scene)
    scene.audio_duration = None
    plan = VideoDirectorService(provider="local_omni", duration_override=2).plan_scene(scene)
    assert (plan.target_duration_seconds, plan.num_frames, plan.fps) == (2, 49, 24)
    assert VideoDirectorService(planning_only=True).plan_scene(scene).target_duration_seconds == 6


@pytest.mark.parametrize("spec", [
    {"duration_seconds": 31}, {"duration_seconds": 0.5},
    {"required_engine_capabilities": ["temporal_keyframes"]},
    {"motion_reference_video": "actor.mp4"}, {"performance_reference_audio": "actor.wav"},
])
def test_omni_rejects_incompatible_spec_before_render(spec, monkeypatch):
    monkeypatch.setenv("GENERATION_PROVIDER", "local_omni")
    scene = SimpleNamespace(visual_description="hallway", image_prompt="", dialogue="", shot_spec=spec)
    with pytest.raises(ValueError, match="duration capacity|first-frame"):
        VideoDirectorService().plan_scene(scene)


def test_readiness_checks_dialogue_against_selected_omni_duration():
    from src.services.production_readiness import ProductionReadinessService

    check = ProductionReadinessService(None)._episode_rhythm_check
    scene = SimpleNamespace(scene_number=1, visual_description="hallway", image_prompt="",
                            dialogue="Wait.", audio_duration=6.2)
    blockers = []
    report = check(SimpleNamespace(id=None), [scene], blockers, [], "local_omni")
    assert not blockers
    assert report["timeline"][0]["duration_seconds"] > 6.5
    report = check(SimpleNamespace(id=None), [scene], blockers, [], "local_omni", 2)
    assert report["status"] == "needs_review"
    assert "split the dialogue" in blockers[0].message


def test_measured_dialogue_controls_motion_duration(monkeypatch):
    monkeypatch.setattr(settings, "GENERATION_VIDEO_MAX_SECONDS", 6.0)
    monkeypatch.setattr(settings, "GENERATION_VIDEO_MAX_FRAMES", 48)
    monkeypatch.setattr(settings, "GENERATION_VIDEO_MODEL_FPS", 8)
    scene = SimpleNamespace(visual_description="woman looks toward the doorway", image_prompt="a close-up reaction", dialogue="Wait.", audio_duration=4.2)
    plan = VideoDirectorService().plan_scene(scene)
    assert plan.target_duration_seconds >= 4.5
    assert plan.num_frames >= 36
    assert any("measured dialogue" in note for note in plan.notes)


def test_director_plan_exposes_structured_camera_and_editing_contract():
    scene = SimpleNamespace(
        visual_description="woman cries in close-up",
        image_prompt="a close-up reaction",
        dialogue="Who is there?",
        audio_duration=2.0,
    )
    plan = VideoDirectorService().plan_scene(scene)

    assert plan.framing == "close-up"
    assert "push-in" in plan.camera_movement or "locked" in plan.camera_movement
    assert plan.performance_direction
    assert "cut" in plan.edit_intent
    assert "facial performance and lip timing" in plan.continuity_priorities
    payload = plan.as_dict()
    assert payload["camera_movement"] == plan.camera_movement
    assert payload["edit_intent"] == plan.edit_intent


def test_character_reaction_is_not_misclassified_as_empty_establishing_shot():
    scene = SimpleNamespace(visual_description="A woman slowly raises her eyes toward a window.",
                            image_prompt="A woman slowly raises her eyes toward a window.",
                            dialogue="", audio_duration=None, shot_spec=None)
    plan = VideoDirectorService(provider="local_comfyui").plan_scene(scene)
    assert plan.shot_role == "emotion_reaction"
    assert plan.framing != "wide establishing shot"
    assert "environment carries the beat" not in plan.director_prompt


def test_visible_character_does_not_override_explicit_establishing_shot():
    scene = SimpleNamespace(visual_description="Wide shot of the cafe as a woman waits.",
                            image_prompt="Wide shot of the cafe", dialogue="", audio_duration=None,
                            shot_spec={"shot_role": "establishing"})
    plan = VideoDirectorService(provider="local_comfyui").plan_scene(scene, visible_characters=[{"name": "Lin"}])
    assert plan.shot_role == "establishing"


def test_director_plan_uses_story_cause_action_result_contract():
    scene = SimpleNamespace(
        visual_description="woman waits at a cafe table",
        image_prompt="medium shot at a cafe table",
        dialogue="无",
        audio_duration=None,
    )
    plan = VideoDirectorService().plan_scene(
        scene,
        story_contract={
            "precondition": "她独自坐在窗边",
            "trigger": "手机收到匿名照片",
            "obstacle": "门外传来脚步声",
            "single_action": "她按下保存键",
            "result_state": "照片保存在手机里",
        },
    )

    assert "Starting state:" in plan.director_prompt
    assert "One action:" in plan.director_prompt
    assert "End state:" in plan.end_frame_prompt
    assert any("story cause-action-result contract" in note for note in plan.notes)


def test_overlong_dialogue_requires_a_split_instead_of_frozen_tail(monkeypatch):
    monkeypatch.setattr(settings, "GENERATION_VIDEO_MAX_SECONDS", 6.0)
    monkeypatch.setattr(settings, "GENERATION_VIDEO_MAX_FRAMES", 40)
    monkeypatch.setattr(settings, "GENERATION_VIDEO_MODEL_FPS", 8)
    scene = SimpleNamespace(visual_description="woman waits", image_prompt="close-up reaction", dialogue="Wait.", audio_duration=5.5)
    with pytest.raises(ValueError, match="split the dialogue"):
        VideoDirectorService().plan_scene(scene)


def test_normalization_cannot_conceal_a_short_generated_video(tmp_path, monkeypatch):
    source = tmp_path / "short.mp4"
    source.write_bytes(b"video")
    director = VideoDirectorService()
    monkeypatch.setattr(settings, "GENERATION_VIDEO_POSTPROCESS", True)
    monkeypatch.setattr(settings, "GENERATION_VIDEO_MAX_FREEZE_SECONDS", 0.2)
    monkeypatch.setattr("src.services.video_director_service.shutil.which", lambda _name: "ffmpeg")
    monkeypatch.setattr(director, "_probe_duration", lambda _path: 2.0)
    run = Mock()
    monkeypatch.setattr("src.services.video_director_service.subprocess.run", run)
    with pytest.raises(ValueError, match="freezing"):
        director.normalize_clip(str(source), str(tmp_path / "final.mp4"), 3.6)
    run.assert_not_called()


def test_local_frame_padding_is_trimmed_to_requested_duration(tmp_path, monkeypatch):
    import shutil
    import subprocess

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe are required")
    source = tmp_path / "source.mp4"
    output = tmp_path / "output.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
        "testsrc2=size=64x96:rate=25:duration=3.72", "-c:v", "libx264", str(source),
    ], check=True)
    monkeypatch.setattr(settings, "GENERATION_VIDEO_POSTPROCESS", True)
    monkeypatch.setattr(settings, "GENERATION_WIDTH", 64)
    monkeypatch.setattr(settings, "GENERATION_HEIGHT", 96)
    monkeypatch.setattr(settings, "GENERATION_VIDEO_OUTPUT_FPS", 25)
    director = VideoDirectorService()
    assert director.normalize_clip(str(source), str(output), 3.6, trim_guide_padding=True) == str(output)
    assert director._probe_duration(output) == pytest.approx(3.6, abs=0.04)


def test_wan_detail_sampling_is_opt_in_and_route_specific(monkeypatch):
    from src.config import settings

    wan = "configs/comfyui_workflow_wan22_ti2v_5b.json"
    monkeypatch.setattr(settings, "COMFYUI_VIDEO_WORKFLOW_PATH", wan)
    monkeypatch.setattr(settings, "WAN_DETAIL_ENABLED", False)
    original = settings.video_sampling(None)
    monkeypatch.setattr(settings, "WAN_DETAIL_ENABLED", True)
    assert settings.video_sampling(None) == (448, 800, 16)
    assert settings.video_sampling("ltx.json") == original


def test_local_preview_uses_short_contract_without_changing_production_duration(monkeypatch):
    monkeypatch.setattr(settings, "GENERATION_VIDEO_PREVIEW_SECONDS", 2.125)
    plan = SimpleNamespace(target_duration_seconds=6.0)
    assert _normalization_duration_for_provider(
        "local_comfyui", None, False, plan, {}, render_mode="preview"
    ) == 2.125
    assert _normalization_duration_for_provider(
        "local_comfyui", None, False, plan, {}, render_mode="production"
    ) == 6.0


def test_failed_normalization_removes_partial_output(tmp_path, monkeypatch):
    source = tmp_path / "source.mp4"
    output = tmp_path / "final.mp4"
    source.write_bytes(b"video")
    output.write_bytes(b"stale partial output")
    director = VideoDirectorService()
    monkeypatch.setattr(settings, "GENERATION_VIDEO_POSTPROCESS", True)
    monkeypatch.setattr("src.services.video_director_service.shutil.which", lambda _name: "ffmpeg")
    monkeypatch.setattr(director, "_probe_duration", lambda _path: 3.6)

    def failed_run(*_args, **_kwargs):
        output.write_bytes(b"new truncated output")
        raise RuntimeError("encoder failed")

    monkeypatch.setattr("src.services.video_director_service.subprocess.run", failed_run)

    assert director.normalize_clip(str(source), str(output), 3.6) == str(source)
    assert not output.exists()


def test_seedance_normalization_preserves_high_bit_depth_provider_output(tmp_path, monkeypatch):
    source = tmp_path / "seedance.mp4"
    source.write_bytes(b"video")
    director = VideoDirectorService()
    monkeypatch.setattr(settings, "GENERATION_VIDEO_POSTPROCESS", True)
    monkeypatch.setattr("src.services.video_director_service.shutil.which", lambda _name: "ffmpeg")
    monkeypatch.setattr(director, "_probe_duration", lambda _path: 5.0)
    monkeypatch.setattr(director, "_probe_pixel_format", lambda _path: "yuv420p10le")
    run = Mock()
    monkeypatch.setattr("src.services.video_director_service.subprocess.run", run)

    result = director.normalize_clip(
        str(source), str(tmp_path / "final.mp4"), 5.0,
        preserve_provider_quality=True,
    )

    command = run.call_args.args[0]
    assert result == str(tmp_path / "final.mp4")
    assert "libx265" in command
    assert "yuv420p10le" in command
    assert "hvc1" in command


def test_seedance_normalization_preserves_mov_chroma_sampling(tmp_path, monkeypatch):
    source = tmp_path / "seedance.mov"
    source.write_bytes(b"video")
    director = VideoDirectorService()
    monkeypatch.setattr(settings, "GENERATION_VIDEO_POSTPROCESS", True)
    monkeypatch.setattr("src.services.video_director_service.shutil.which", lambda _name: "ffmpeg")
    monkeypatch.setattr(director, "_probe_duration", lambda _path: 5.0)
    monkeypatch.setattr(director, "_probe_pixel_format", lambda _path: "yuv444p")
    run = Mock()
    monkeypatch.setattr("src.services.video_director_service.subprocess.run", run)

    director.normalize_clip(
        str(source), str(tmp_path / "final.mov"), 5.0,
        preserve_provider_quality=True,
    )

    command = run.call_args.args[0]
    assert "format=yuv444p" in command[command.index("-vf") + 1]
    assert command[command.index("-pix_fmt") + 1] == "yuv444p"


def test_seedance_normalization_preserves_provider_geometry_and_frame_rate(tmp_path, monkeypatch):
    source = tmp_path / "seedance_1080p.mp4"
    source.write_bytes(b"video")
    director = VideoDirectorService()
    monkeypatch.setattr(settings, "GENERATION_VIDEO_POSTPROCESS", True)
    monkeypatch.setattr("src.services.video_director_service.shutil.which", lambda _name: "ffmpeg")
    monkeypatch.setattr(director, "_probe_duration", lambda _path: 5.0)
    monkeypatch.setattr(director, "_probe_pixel_format", lambda _path: "yuv420p")
    monkeypatch.setattr(director, "_probe_geometry", lambda _path: (1920, 1080, 24.0))
    run = Mock()
    monkeypatch.setattr("src.services.video_director_service.subprocess.run", run)

    director.normalize_clip(
        str(source), str(tmp_path / "final.mp4"), 5.0,
        preserve_provider_quality=True,
    )

    command = run.call_args.args[0]
    filter_arg = command[command.index("-vf") + 1]
    assert "scale=768:1344:force_original_aspect_ratio=decrease" not in filter_arg
    assert "pad=768:1344:(ow-iw)/2:(oh-ih)/2" not in filter_arg
    assert "fps=24" not in filter_arg
    assert "setsar=1" in filter_arg


def test_local_video_normalization_muxes_external_dialogue_audio(tmp_path, monkeypatch):
    source = tmp_path / "wan.mp4"
    audio = tmp_path / "dialogue.wav"
    source.write_bytes(b"video")
    audio.write_bytes(b"audio")
    director = VideoDirectorService()
    monkeypatch.setattr(settings, "GENERATION_VIDEO_POSTPROCESS", True)
    monkeypatch.setattr("src.services.video_director_service.shutil.which", lambda _name: "ffmpeg")
    monkeypatch.setattr(director, "_probe_duration", lambda _path: 3.6)
    run = Mock()
    monkeypatch.setattr("src.services.video_director_service.subprocess.run", run)

    result = director.normalize_clip(
        str(source), str(tmp_path / "final.mp4"), 3.6,
        audio_source=str(audio),
    )

    command = run.call_args.args[0]
    assert result == str(tmp_path / "final.mp4")
    assert str(audio) in command
    assert command[command.index("-map") + 1] == "0:v:0"
    assert "1:a:0" in command
    assert "apad" in command[command.index("-af") + 1]
