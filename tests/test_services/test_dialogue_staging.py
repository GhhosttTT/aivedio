"""An offscreen line still determines timing, never the listener's mouth movement."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.config import settings
from src.database.models import Project, Scene
from src.services.generation_provider import _seedance_prompt
from src.services.generation_review import (
    FrameReview, GenerationReviewService, LlamaCppReviewer, VIDEO_DIALOGUE_PERFORMANCE_FEATURES,
    VIDEO_PERFORMANCE_FEATURES, video_performance_gate,
)
from src.services.local_video_engine_router import _engine_missing_conditioning_inputs
from src.services.video_director_service import VideoDirectorService
from src.tasks.video_tasks import _ComfyVideoGenerator, _bind_local_engine_conditioning


def shot(visible, speaker="林", line="我们再等五分钟。"):
    description = "周坐在窗前" if visible else "雨落屋顶"
    item = {"scene_number": 1, "description": description, "characters": visible, "speaker": speaker,
            "dialogue": line, "shot_spec": {"shot_role": "dialogue_reaction", "duration_seconds": 6}}
    project = Project(script=json.dumps({"scenes": [item]}))
    scene = Scene(id=7, project=project, scene_number=1, character_name=speaker, visual_description=description,
                  dialogue=line, audio_duration=4.8)
    plan = VideoDirectorService(planning_only=True).plan_scene(
        scene, visible_characters=[{"name": name} for name in visible], story_contract={"speaker": speaker},
    )
    return scene, plan


@pytest.mark.parametrize("visible", [["周"], []])
def test_offscreen_dialogue_never_drives_faces_or_temporal_anchors(visible, monkeypatch):
    monkeypatch.setattr(settings, "GENERATION_VIDEO_MAX_MID_KEYFRAMES", 2)
    monkeypatch.setattr(settings, "GENERATION_VIDEO_MID_KEYFRAME_MIN_SECONDS", 3)
    scene, plan = shot(visible)
    assert plan.target_duration_seconds >= scene.audio_duration
    assert len(plan.temporal_keyframes) == 2
    for prompt in (plan.director_prompt, plan.end_frame_prompt, plan.mid_frame_prompt,
                   *(step["prompt"] for step in plan.temporal_keyframes)):
        assert scene.dialogue not in prompt
        assert "Offscreen dialogue" in prompt
        assert "natural mouth shape" not in prompt and "exact lip timing" not in prompt
        assert ("lips closed" if visible else "Empty insert") in prompt
    assert plan.as_dict()["offscreen_dialogue"] is True
    assert plan.as_dict()["dialogue_speaker"] == "林"
    assert "moving lips" in plan.negative_prompt


@pytest.mark.parametrize(("line", "speaker", "speaking"), [
    ("马上走。", "林", False), ("马上走。", "周", True),
    ("无对白", "周", False), ("NONE", "周", False), ("-", "周", False),
])
def test_wan_preview_keeps_single_actor_silent_when_line_is_offscreen_or_absent(
        tmp_path, monkeypatch, line, speaker, speaking):
    monkeypatch.setattr(settings, "COMFYUI_VIDEO_WORKFLOW_PATH", "comfyui_workflow_wan22_ti2v_5b.json")
    scene, plan = shot(["周"], speaker, line)
    provider = Mock()
    provider.name.value = "local_comfyui"
    provider.generate_video.return_value = SimpleNamespace(metadata={}, output_path="preview.mp4")
    audio = tmp_path / "dialogue.wav"
    audio.write_bytes(b"dialogue")
    generator = _ComfyVideoGenerator(scene, provider, plan, reference_audios=[str(audio)])
    generator.local_preview = True
    generator.generate_video("frame.jpg", str(tmp_path / "preview.mp4"), plan.num_frames,
                             plan.fps, plan.motion_bucket_id, plan.noise_aug_strength)
    request = provider.generate_video.call_args.args[0]
    assert ("speaker talks" in request.prompt) == speaking
    if speaker == "林":
        assert "lips closed" in request.prompt and "moving lips" in request.negative_prompt
        assert request.audio_path is None and not request.reference_audios
        request.reference_audios = [str(audio)]
        prompt = _seedance_prompt(request, native_ark=True)
        assert "visible mouth/action timing aligned" not in prompt
        assert "@audio1" in prompt and "offscreen" in prompt.lower()
    if speaking:
        assert request.audio_path == str(audio)


def test_audio_driven_avatar_cannot_animate_a_silent_listener():
    _, plan = shot(["周"])
    engine = {"model_profile": "hunyuanvideo_avatar", "requested_capabilities": ["performance_control"]}
    assert _engine_missing_conditioning_inputs(engine, ["performance_control"],
                                               {**plan.as_dict(), "has_performance_audio": True})
    with pytest.raises(ValueError, match="offscreen|画外"):
        _bind_local_engine_conditioning({"audios": ["offscreen.wav"]}, plan, engine)


@pytest.mark.parametrize("visible", [["林", "周"], ["周"], []])
def test_performance_gate_distinguishes_who_can_speak(visible):
    scene, plan = shot(visible)
    payload = {"dialogue": scene.dialogue, "shot_plan": plan.as_dict(), "story_contract": {"speaker": "林"}}
    performance = {key: {"score": 5, "evidence": "Restrained attention to the line."}
                   for key in VIDEO_PERFORMANCE_FEATURES}
    gate = video_performance_gate({"video_performance_scores": performance}, payload)
    if "林" in visible:
        assert set(gate["missing"]) == set(VIDEO_DIALOGUE_PERFORMANCE_FEATURES)
        assert "Only 林 speaks" in plan.director_prompt
    else:
        assert gate["status"] == "passed"
        assert not set(gate["scores"]).intersection(VIDEO_DIALOGUE_PERFORMANCE_FEATURES)
        if visible:
            performance["gaze_intent"]["score"] = 1
            assert video_performance_gate({"video_performance_scores": performance}, payload)["status"] == "needs_review"
        else:
            assert set(gate["scores"]) == {"action_intent"}


def test_local_reviewer_retains_speaker_and_silent_reaction_without_requiring_articulation(tmp_path, monkeypatch):
    scene, plan = shot(["周"])
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"clip")
    frames = [{"index": i, "timestamp": i, "path": str(tmp_path / f"{i}.jpg")} for i in range(3)]
    monkeypatch.setattr(GenerationReviewService, "sample_frames", lambda *args: frames)
    scores = {key: {"score": 4, "evidence": "The listener looks towards the door."} for key in (
        "story_match", "composition", "aesthetic_quality", "visual_integrity", "facial_identity",
        "identity_consistency", "temporal_consistency")}
    scores["video_performance_scores"] = {key: scores["story_match"] for key in VIDEO_PERFORMANCE_FEATURES}
    reviewer = LlamaCppReviewer()
    reviewer.evaluate = Mock(side_effect=lambda _, payload, *_args: FrameReview(
        **scores, reviewed_frames=payload["temporal_window"]["sample_indices"], issues=[]))
    report = GenerationReviewService(reviewer).review_video(
        str(video), {"scene_number": 1, "dialogue": scene.dialogue, "visible_characters": [{"name": "周"}],
                     "story_contract": {"speaker": "林"}, "shot_plan": plan.as_dict()}, tmp_path / "review.json")
    assert report["status"] == "passed"
    for call in reviewer.evaluate.call_args_list:
        compact = call.args[1]["scene"]
        assert compact["story_contract"]["speaker"] == "林"
        assert compact["shot_plan"]["offscreen_dialogue"] is True
        assert compact["dialogue"] == scene.dialogue
    assert all(batch["video_performance_gate"]["status"] == "passed" for batch in report["batches"])


@pytest.mark.parametrize("visible", [["林", "周"], ["周"], []])
def test_llama_schema_and_scoring_gate_request_the_same_performance_evidence(monkeypatch, visible):
    scene, plan = shot(visible)
    client = Mock()
    client.__enter__ = Mock(return_value=client)
    client.__exit__ = Mock(return_value=False)
    data = {key: {"score": 4, "evidence": "Specific visual evidence."} for key in (
        "story_match", "composition", "aesthetic_quality", "visual_integrity", "facial_identity",
        "identity_consistency", "temporal_consistency",
    )}
    client.post.return_value.json.return_value = {"choices": [{"finish_reason": "stop", "message": {
        "content": FrameReview(**data, reviewed_frames=[1, 2], issues=[]).model_dump_json(),
    }}]}
    monkeypatch.setattr("src.services.generation_review.httpx.Client", Mock(return_value=client))
    payload = {"dialogue": scene.dialogue, "shot_plan": plan.as_dict()}
    LlamaCppReviewer().evaluate("review", {"scene": payload, "temporal_window": {"sample_indices": [1, 2]}},
                                FrameReview)
    body = client.post.call_args_list[0].kwargs["json"]
    features = body["response_format"]["schema"]["properties"]["video_performance_scores"]["required"]
    assert set(features) == set(video_performance_gate({}, payload)["missing"])
    prompt = body["messages"][0]["content"]
    assert ("speech_timing" in prompt) == ("林" in visible)
    if visible == ["周"]:
        assert "silent reaction" in prompt
    if not visible:
        assert "Empty insert" in prompt


def test_unknown_cast_is_not_an_empty_insert():
    scene = Scene(scene_number=1, visual_description="她望向窗外", dialogue="我们再等五分钟。", character_name="林")
    plan = VideoDirectorService(planning_only=True).plan_scene(scene)
    assert not plan.offscreen_dialogue and not plan.empty_insert
    assert scene.dialogue in plan.director_prompt


def test_explicit_performance_audio_conflict_is_reported_before_rendering():
    scene, _ = shot(["周"])
    script = json.loads(scene.project.script)
    script["scenes"][0]["shot_spec"]["performance_reference_audio"] = "speaker.wav"
    scene.project.script = json.dumps(script)
    with pytest.raises(ValueError, match="画外音"):
        VideoDirectorService(planning_only=True).plan_scene(scene, visible_characters=[{"name": "周"}])
