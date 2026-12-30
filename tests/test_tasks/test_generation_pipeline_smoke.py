from pathlib import Path
import hashlib
import json
import pytest
from types import SimpleNamespace
from unittest.mock import Mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.database.models import Base, Project, ProjectStatus, Scene, Task, TaskStatus, User
import src.tasks.audio_tasks as audio_tasks
import src.tasks.composition_tasks as composition_tasks
import src.tasks.image_tasks as image_tasks
import src.tasks.subtitle_tasks as subtitle_tasks
import src.tasks.video_tasks as video_tasks


class FailingImageProvider:
    def generate_image(self, _request):
        raise RuntimeError("image provider unavailable")


class FakeDraftMediaService:
    def generate_video_from_image(self, image_path: str, output_path: str, duration: float = 4.0, fps: int = 24) -> str:
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).write_bytes(b"draft video")
        return output_path

    def generate_silent_audio(self, output_path: str, duration: float = 1.0, **_kwargs):
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        import wave
        with wave.open(str(output_path), "wb") as stream:
            stream.setparams((1, 2, 16000, 0, "NONE", ""))
            stream.writeframes(bytes(int(duration * 16000) * 2))
        return output_path, duration

    def estimate_dialogue_duration(self, text: str) -> float:
        return 1.0


def test_composition_requires_passed_video_quality_report(tmp_path):
    video = tmp_path / "scene_001.mp4"
    video.write_bytes(b"fake video")
    video.with_suffix(".quality.json").write_text(json.dumps({
        "status": "needs_review",
        "repair_queue": [{"action": "lower_motion_and_regenerate_video"}],
    }), encoding="utf-8")
    scene = Mock(scene_number=1, video_path=str(video))

    with pytest.raises(ValueError, match="video quality status=needs_review"):
        composition_tasks._require_passed_scene_videos([scene])


def test_composition_rejects_provider_draft_even_with_passed_quality(tmp_path):
    video = tmp_path / "scene_001.mp4"
    video.write_bytes(b"draft video")
    video.with_suffix(".provider.json").write_text(json.dumps({
        "requested_draft": True,
        "video_sha256": composition_tasks.file_hash(video),
    }), encoding="utf-8")
    video.with_suffix(".quality.json").write_text(json.dumps({"status": "passed"}), encoding="utf-8")
    scene = Mock(scene_number=1, video_path=str(video))

    with pytest.raises(ValueError, match="must be promoted"):
        composition_tasks._require_passed_scene_videos([scene])


def test_composition_candidate_publishes_video_and_review_together(tmp_path):
    candidate = tmp_path / ".final.candidate-7.mp4"
    final = tmp_path / "final.mp4"
    candidate.write_bytes(b"new-final")
    final.write_bytes(b"old-final")
    candidate.with_suffix(".composition_review.json").write_text(json.dumps({
        "path": str(candidate.with_suffix(".composition_review.json")),
        "video_path": str(candidate),
        "status": "passed",
    }), encoding="utf-8")
    final.with_suffix(".composition_review.json").write_text(json.dumps({
        "status": "old",
    }), encoding="utf-8")

    review = composition_tasks._publish_composition_candidate(
        candidate,
        final,
        {"path": str(candidate.with_suffix(".composition_review.json")), "status": "passed"},
    )

    assert final.read_bytes() == b"new-final"
    assert not candidate.exists()
    report = json.loads(final.with_suffix(".composition_review.json").read_text(encoding="utf-8"))
    assert report["path"] == str(final.with_suffix(".composition_review.json"))
    assert report["video_path"] == str(final)
    assert report["video_sha256"] == composition_tasks.file_hash(final)
    assert report["video_signature"] == composition_tasks._video_version_signature(final)
    assert review["path"] == str(final.with_suffix(".composition_review.json"))
    assert review["video_path"] == str(final)
    assert review["video_sha256"] == composition_tasks.file_hash(final)
    assert review["video_signature"] == composition_tasks._video_version_signature(final)


def test_failed_composition_review_is_persisted_for_repair_queue(monkeypatch, tmp_path):
    from src.utils.storage import storage_manager

    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    report = {
        "status": "needs_review",
        "stage": "final_composition",
        "error": "final composition subtitle integration failed",
        "repair_queue": [{"action": "refine_final_composition_finish", "execution": "auto"}],
    }

    path = composition_tasks._persist_failed_composition_review(42, report)

    assert path == tmp_path / "projects" / "42" / "reviews" / "final_composition.json"
    persisted = json.loads(path.read_text(encoding="utf-8"))
    assert persisted["kind"] == "final_composition"
    assert persisted["repair_queue"][0]["action"] == "refine_final_composition_finish"


def test_composition_accepts_passed_video_quality_report(tmp_path):
    video = tmp_path / "scene_001.mp4"
    video.write_bytes(b"fake video")
    video.with_suffix(".quality.json").write_text(json.dumps({
        "status": "passed",
        "video_sha256": composition_tasks.file_hash(video),
        "final_video_review": {
            "status": "passed",
            "average": 4.4,
            "gate_scores": {
                "facial_identity": 4.2,
                "identity_consistency": 4.2,
                "temporal_consistency": 4.1,
            },
            "platform_score": 4.2,
            "video_aesthetic_gate": {"status": "passed"},
            "platform_reference_gate": {"status": "passed"},
            "character_distinctiveness_gate": {"status": "passed"},
            "video_performance_gate": {"status": "passed"},
        },
    }), encoding="utf-8")
    scene = Mock(scene_number=1, video_path=str(video))

    composition_tasks._require_passed_scene_videos([scene])


def test_composition_rejects_stale_video_quality_hash(tmp_path):
    video = tmp_path / "scene_001.mp4"
    video.write_bytes(b"current video")
    video.with_suffix(".quality.json").write_text(json.dumps({
        "status": "passed",
        "video_sha256": "0" * 64,
        "final_video_review": {
            "status": "passed",
            "average": 4.4,
            "video_aesthetic_gate": {"status": "passed"},
            "platform_reference_gate": {"status": "passed"},
            "video_performance_gate": {"status": "passed"},
        },
    }), encoding="utf-8")
    scene = Mock(scene_number=1, video_path=str(video))

    with pytest.raises(ValueError, match="stale for current file"):
        composition_tasks._require_passed_scene_videos([scene])


def test_composition_publish_rejects_stale_reviewed_candidate(tmp_path):
    candidate = tmp_path / "candidate.mp4"
    final = tmp_path / "final.mp4"
    candidate.write_bytes(b"current candidate")

    with pytest.raises(ValueError, match="review is stale"):
        composition_tasks._publish_composition_candidate(
            candidate,
            final,
            {"status": "passed", "video_sha256": "0" * 64},
        )


def test_composition_requires_passed_audio_quality_report_for_dialogue(tmp_path):
    audio = tmp_path / "scene_001.mp3"
    audio.write_bytes(b"fake audio")
    audio.with_suffix(".quality.json").write_text(json.dumps({
        "status": "needs_review",
        "dialogue_audio_quality_gate": {
            "status": "needs_review",
            "low": {
                "speech_pacing": {"score": 2, "evidence": "too rushed"},
            },
        },
        "repair_queue": [{"action": "refine_dialogue_audio_delivery"}],
    }), encoding="utf-8")
    scene = Mock(scene_number=1, dialogue="你为什么骗我", audio_path=str(audio))

    with pytest.raises(ValueError, match="audio quality status=needs_review"):
        composition_tasks._require_passed_scene_audio([scene])


def test_composition_accepts_passed_audio_quality_report_for_dialogue(tmp_path):
    audio = tmp_path / "scene_001.mp3"
    audio.write_bytes(b"fake audio")
    audio.with_suffix(".quality.json").write_text(json.dumps({
        "status": "passed",
        "audio_path": str(audio),
        "audio_sha256": hashlib.sha256(audio.read_bytes()).hexdigest(),
        "dialogue_fingerprint": composition_tasks._dialogue_fingerprint("你为什么骗我"),
        "dialogue_audio_quality_gate": {"status": "passed", "low": {}, "missing": []},
    }), encoding="utf-8")
    scene = Mock(scene_number=1, dialogue="你为什么骗我", audio_path=str(audio))

    composition_tasks._require_passed_scene_audio([scene])


def test_composition_rejects_audio_report_without_quality_gate(tmp_path):
    audio = tmp_path / "scene_001.mp3"
    audio.write_bytes(b"fake audio")
    audio.with_suffix(".quality.json").write_text(json.dumps({
        "status": "passed",
        "audio_path": str(audio),
        "audio_sha256": hashlib.sha256(audio.read_bytes()).hexdigest(),
        "dialogue_fingerprint": composition_tasks._dialogue_fingerprint("你为什么骗我"),
    }), encoding="utf-8")
    scene = Mock(scene_number=1, dialogue="你为什么骗我", audio_path=str(audio))

    with pytest.raises(ValueError, match="missing dialogue audio quality gate"):
        composition_tasks._require_passed_scene_audio([scene])


def test_composition_rejects_stale_audio_quality_hash(tmp_path):
    audio = tmp_path / "scene_001.mp3"
    audio.write_bytes(b"current audio")
    audio.with_suffix(".quality.json").write_text(json.dumps({
        "status": "passed",
        "audio_path": str(audio),
        "audio_sha256": "0" * 64,
        "dialogue_fingerprint": composition_tasks._dialogue_fingerprint("你为什么骗我"),
        "dialogue_audio_quality_gate": {"status": "passed", "low": {}, "missing": []},
    }), encoding="utf-8")
    scene = Mock(scene_number=1, dialogue="你为什么骗我", audio_path=str(audio))

    with pytest.raises(ValueError, match="audio quality report is stale for current file"):
        composition_tasks._require_passed_scene_audio([scene])


def test_composition_input_signature_changes_when_bgm_mix_changes(tmp_path):
    project = Mock(id=1, script='{}', outline='outline')
    video = tmp_path / "scene.mp4"
    audio = tmp_path / "scene.mp3"
    subtitle = tmp_path / "scene.srt"
    bgm = tmp_path / "bgm.mp3"
    for path in (video, audio, subtitle, bgm):
        path.write_bytes(b"asset")
    scene = Mock(scene_number=1, dialogue="hello", image_path=None, video_path=str(video), audio_path=str(audio), subtitle_path=str(subtitle))

    without_bgm = composition_tasks.composition_input_signature(project, [scene])
    with_bgm = composition_tasks.composition_input_signature(project, [scene], add_bgm=True, bgm_path=str(bgm), bgm_volume=0.25)

    assert without_bgm != with_bgm


def test_composition_input_signature_changes_when_character_asset_changes(tmp_path, monkeypatch):
    project = Mock(
        id=1,
        script='{}',
        outline='outline',
        characters=[SimpleNamespace(id=7, name="Alice", description="black hair", appearance="black hair")],
    )
    video = tmp_path / "scene.mp4"
    video.write_bytes(b"asset")
    scene = Mock(scene_number=1, dialogue="hello", image_path=None, video_path=str(video), audio_path=None, subtitle_path=None)
    identity = {"value": "v1"}
    voice = {"value": "voice-v1"}
    monkeypatch.setattr(
        "src.services.character_service.get_character_manager",
        lambda: SimpleNamespace(
            get_character_asset_pack=lambda *_args: {
                "status": "frozen",
                "identity_spec_hash": identity["value"],
                "voice_profile": {"voice_id": voice["value"], "style": "restrained", "language": "zh-CN"},
                "reference_paths": [],
                "reference_hashes": {},
            },
            get_character_references=lambda *_args: [],
        ),
    )

    first = composition_tasks.composition_input_signature(project, [scene])
    identity["value"] = "v2"
    second = composition_tasks.composition_input_signature(project, [scene])

    assert first != second
    voice["value"] = "voice-v2"
    third = composition_tasks.composition_input_signature(project, [scene])
    assert second != third


def test_composition_input_signature_changes_when_production_controls_change(tmp_path, monkeypatch):
    project = Mock(id=1, script='{}', outline='outline', characters=[])
    video = tmp_path / "scene.mp4"
    video.write_bytes(b"asset")
    scene = Mock(scene_number=1, dialogue="hello", image_path=None, video_path=str(video), audio_path=None, subtitle_path=None)
    controls = {"style": "style-v1", "spatial": "spatial-v1"}

    monkeypatch.setattr(
        "src.services.visual_style_assets.VisualStyleAssetService.get_project_pack",
        lambda _service, _project_id: {
            "status": "frozen",
            "version": 1,
            "source_hash": controls["style"],
            "scene_style_hash": "scene-style",
            "style_prompt": "premium drama",
            "negative_prompt": "style drift",
        },
    )
    monkeypatch.setattr(
        "src.services.spatial_control_assets.SpatialControlAssetService.get_project_pack",
        lambda _service, _project_id: {
            "status": "frozen",
            "version": 2,
            "planner_contract_version": "spatial-director-v2",
            "required_control_types": ["pose", "depth", "camera", "character_turnaround"],
            "project_signature": controls["spatial"],
            "scenes": [{"scene_number": 1, "source_hash": "source", "spatial_plan_hash": "plan"}],
        },
    )

    first = composition_tasks.composition_input_signature(project, [scene])
    controls["spatial"] = "spatial-v2"
    second = composition_tasks.composition_input_signature(project, [scene])

    assert first != second


def test_composition_input_signature_changes_when_turnaround_album_changes(tmp_path, monkeypatch):
    project = Mock(
        id=1,
        script='{}',
        outline='outline',
        characters=[SimpleNamespace(id=7, name="Alice", description="black hair", appearance="black hair")],
    )
    video = tmp_path / "scene.mp4"
    video.write_bytes(b"asset")
    scene = Mock(scene_number=1, dialogue="hello", image_path=None, video_path=str(video), audio_path=None, subtitle_path=None)
    album = {"sha256": "front-v1"}
    monkeypatch.setattr(
        "src.services.character_service.get_character_manager",
        lambda: SimpleNamespace(
            get_character_asset_pack=lambda *_args: {"status": "frozen", "identity_spec_hash": "identity", "reference_paths": [], "reference_hashes": {}},
            get_character_references=lambda *_args: [],
        ),
    )
    monkeypatch.setattr(
        "src.services.character_turnaround_album.CharacterTurnaroundAlbumService.get_album",
        lambda _service, _project_id, _character_id: {
            "status": "frozen",
            "version": 2,
            "identity_spec_hash": "identity",
            "views": {"front": {"sha256": album["sha256"], "control_prompt": "front view"}},
        },
    )

    first = composition_tasks.composition_input_signature(project, [scene])
    album["sha256"] = "front-v2"
    second = composition_tasks.composition_input_signature(project, [scene])

    assert first != second


def test_composition_input_signature_changes_when_image_contract_changes(tmp_path):
    project = Mock(id=1, script='{}', outline='outline', characters=[])
    video = tmp_path / "scene.mp4"
    image = tmp_path / "scene.png"
    video.write_bytes(b"video")
    image.write_bytes(b"image")
    scene = Mock(scene_number=1, dialogue="hello", image_path=str(image), video_path=str(video), audio_path=None, subtitle_path=None)
    quality_report = image.with_suffix(".quality.json")
    quality_report.write_text(
        json.dumps({"best_index": 1, "candidates": [{
            "index": 1, "provider": "local_comfyui",
            "provider_metadata": {"workflow": {"workflow_sha256": "workflow-v1"}},
            "request": {"seed": 1, "steps": 30, "quality_pipeline": {"stages": ["face_detail"]}},
        }]}),
        encoding="utf-8",
    )
    first = composition_tasks.composition_input_signature(project, [scene])
    quality_report.write_text(
        json.dumps({"best_index": 1, "candidates": [{
            "index": 1, "provider": "local_comfyui",
            "provider_metadata": {"workflow": {"workflow_sha256": "workflow-v2"}},
            "request": {"seed": 1, "steps": 40, "quality_pipeline": {"stages": ["face_detail", "upscale"]}},
        }]}),
        encoding="utf-8",
    )

    second = composition_tasks.composition_input_signature(project, [scene])

    assert first != second


def test_composition_rejects_audio_bound_to_the_wrong_character(tmp_path):
    audio = tmp_path / "scene_001.mp3"
    audio.write_bytes(b"fake audio")
    audio.with_suffix(".quality.json").write_text(json.dumps({
        "status": "passed",
        "audio_path": str(audio),
        "dialogue_fingerprint": composition_tasks._dialogue_fingerprint("你为什么骗我"),
        "speaker": "villain",
        "dialogue_audio_quality_gate": {"status": "passed", "low": {}, "missing": []},
    }), encoding="utf-8")
    scene = Mock(scene_number=1, dialogue="你为什么骗我", character_name="hero", audio_path=str(audio))

    with pytest.raises(ValueError, match="voice binding"):
        composition_tasks._require_passed_scene_audio([scene])


def test_composition_skips_audio_quality_for_no_dialogue_scene():
    scene = Mock(scene_number=1, dialogue="无对白", audio_path=None)

    composition_tasks._require_passed_scene_audio([scene])


def test_composition_requires_subtitle_for_dialogue_scene():
    scene = Mock(scene_number=1, dialogue="你为什么骗我", subtitle_path=None)

    with pytest.raises(ValueError, match="Missing subtitle"):
        composition_tasks._require_scene_subtitles([scene])


def test_composition_blocks_subtitle_that_does_not_match_dialogue(tmp_path):
    subtitle = tmp_path / "scene_001.srt"
    subtitle.write_text(
        "1\n00:00:00,000 --> 00:00:01,500\n今晚天气很好\n",
        encoding="utf-8",
    )
    scene = Mock(scene_number=1, dialogue="你为什么骗我", subtitle_path=str(subtitle))

    with pytest.raises(ValueError, match="subtitle text does not cover spoken dialogue"):
        composition_tasks._require_scene_subtitles([scene])


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_composition_accepts_matching_dialogue_subtitle(tmp_path, newline):
    subtitle = tmp_path / "scene_001.srt"
    subtitle.write_text(
        "1\n00:00:00,000 --> 00:00:01,500\n你为什么\n骗我\n",
        encoding="utf-8", newline=newline,
    )
    subtitle.with_suffix(".quality.json").write_text(
        json.dumps({
            "status": "passed",
            "expected_text": "你为什么骗我？！",
            "subtitle_sha256": hashlib.sha256(subtitle.read_bytes()).hexdigest(),
        }),
        encoding="utf-8",
    )
    scene = Mock(scene_number=1, dialogue="你为什么骗我？！", subtitle_path=str(subtitle))

    composition_tasks._require_scene_subtitles([scene])


def test_composition_rejects_stale_subtitle_quality_hash(tmp_path):
    subtitle = tmp_path / "scene_001.srt"
    subtitle.write_text(
        "1\n00:00:00,000 --> 00:00:00,800\n你为什么\n骗我\n",
        encoding="utf-8",
    )
    subtitle.with_suffix(".quality.json").write_text(json.dumps({
        "status": "passed",
        "expected_text": "你为什么骗我？！",
        "subtitle_sha256": "0" * 64,
    }), encoding="utf-8")
    scene = Mock(scene_number=1, dialogue="你为什么骗我？！", subtitle_path=str(subtitle))

    with pytest.raises(ValueError, match="subtitle quality report is stale for current file"):
        composition_tasks._require_scene_subtitles([scene])


def test_composition_reports_invalid_subtitle_encoding(tmp_path):
    subtitle = tmp_path / "invalid.srt"
    subtitle.write_bytes(b"\xff\xfeinvalid")
    scene = Mock(scene_number=1, dialogue="Hello", subtitle_path=str(subtitle))
    with pytest.raises(ValueError, match="cannot read subtitle"):
        composition_tasks._require_scene_subtitles([scene])


def test_composition_rejects_subtitle_timeline_past_scene_video(tmp_path):
    subtitle = tmp_path / "scene_001.srt"
    subtitle.write_text(
        "1\n00:00:00,000 --> 00:00:02,500\n你为什么骗我\n",
        encoding="utf-8",
    )
    subtitle.with_suffix(".quality.json").write_text(json.dumps({
        "status": "passed",
        "expected_text": "你为什么骗我",
        "total_duration_seconds": 2.5,
        "subtitle_sha256": hashlib.sha256(subtitle.read_bytes()).hexdigest(),
    }), encoding="utf-8")
    scene = Mock(
        scene_number=1,
        dialogue="你为什么骗我",
        subtitle_path=str(subtitle),
        video_path="scene_001.mp4",
    )
    composer = Mock()
    composer._get_duration.return_value = 2.0

    with pytest.raises(ValueError, match="subtitle timeline exceeds video duration"):
        composition_tasks._require_scene_subtitles([scene], composer)


def test_composition_requires_subtitle_quality_evidence(tmp_path):
    subtitle = tmp_path / "scene_001.srt"
    subtitle.write_text(
        "1\n00:00:00,000 --> 00:00:01,500\n你为什么\n骗我\n",
        encoding="utf-8",
    )
    scene = Mock(scene_number=1, dialogue="你为什么骗我？！", subtitle_path=str(subtitle))

    with pytest.raises(ValueError, match="missing subtitle quality report"):
        composition_tasks._require_scene_subtitles([scene])


def test_composition_blocks_failed_subtitle_quality_report(tmp_path):
    subtitle = tmp_path / "scene_001.srt"
    subtitle.write_text(
        "1\n00:00:00,000 --> 00:00:01,500\n你为什么\n骗我\n",
        encoding="utf-8",
    )
    subtitle.with_suffix(".quality.json").write_text(
        '{"status": "needs_review", "issues": [{"code": "reading_speed"}]}',
        encoding="utf-8",
    )
    scene = Mock(scene_number=1, dialogue="你为什么骗我？！", subtitle_path=str(subtitle))

    with pytest.raises(ValueError, match="subtitle quality report status=needs_review"):
        composition_tasks._require_scene_subtitles([scene])


def test_composition_skips_subtitle_quality_for_no_dialogue_scene():
    scene = Mock(scene_number=1, dialogue="无对白", subtitle_path=None)

    composition_tasks._require_scene_subtitles([scene])


def test_merge_subtitles_preserves_no_dialogue_scene_timeline(tmp_path):
    first_subtitle = tmp_path / "scene_001.srt"
    first_subtitle.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\n你为什么骗我\n",
        encoding="utf-8",
    )
    third_subtitle = tmp_path / "scene_003.srt"
    third_subtitle.write_text(
        "1\n00:00:00,000 --> 00:00:01,200\n我没有选择\n",
        encoding="utf-8",
    )
    scenes = [
        Mock(scene_number=1, subtitle_path=str(first_subtitle), video_path="scene_001.mp4", audio_duration=1.0),
        Mock(scene_number=2, subtitle_path=None, video_path="scene_002.mp4", audio_duration=None),
        Mock(scene_number=3, subtitle_path=str(third_subtitle), video_path="scene_003.mp4", audio_duration=1.2),
    ]
    service = Mock()
    durations = {
        "scene_001.mp4": 2.0,
        "scene_002.mp4": 3.0,
        "scene_003.mp4": 2.0,
    }
    service._get_duration.side_effect = lambda path: durations[path]

    output = tmp_path / "merged.srt"
    composition_tasks._merge_subtitles(
        [str(first_subtitle), str(third_subtitle)],
        str(output),
        scenes,
        service,
    )

    content = output.read_text(encoding="utf-8")
    assert "00:00:00,000 --> 00:00:01,000" in content
    assert "00:00:05,000 --> 00:00:06,200" in content
    assert "我没有选择" in content


def test_merge_subtitles_falls_back_to_audio_duration_when_video_probe_fails(tmp_path):
    subtitle = tmp_path / "scene_001.srt"
    subtitle.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\n合同在哪里\n",
        encoding="utf-8",
    )
    next_subtitle = tmp_path / "scene_002.srt"
    next_subtitle.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\n在保险柜里\n",
        encoding="utf-8",
    )
    scenes = [
        Mock(scene_number=1, subtitle_path=str(subtitle), video_path="broken.mp4", audio_duration=2.5),
        Mock(scene_number=2, subtitle_path=str(next_subtitle), video_path="scene_002.mp4", audio_duration=1.0),
    ]
    service = Mock()
    service._get_duration.side_effect = RuntimeError("ffprobe unavailable")

    output = tmp_path / "merged.srt"
    composition_tasks._merge_subtitles(
        [str(subtitle), str(next_subtitle)],
        str(output),
        scenes,
        service,
    )

    content = output.read_text(encoding="utf-8")
    assert "00:00:02,500 --> 00:00:03,500" in content


def test_merge_subtitles_accounts_for_crossfade_overlap(tmp_path):
    first_subtitle = tmp_path / "scene_001.srt"
    first_subtitle.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\n先等等\n",
        encoding="utf-8",
    )
    second_subtitle = tmp_path / "scene_002.srt"
    second_subtitle.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\n现在走\n",
        encoding="utf-8",
    )
    scenes = [
        Mock(scene_number=1, subtitle_path=str(first_subtitle), video_path="scene_001.mp4", audio_duration=1.0),
        Mock(scene_number=2, subtitle_path=str(second_subtitle), video_path="scene_002.mp4", audio_duration=1.0),
    ]
    service = Mock()
    service._get_duration.side_effect = lambda _path: 2.0

    output = tmp_path / "merged.srt"
    composition_tasks._merge_subtitles(
        [str(first_subtitle), str(second_subtitle)],
        str(output),
        scenes,
        service,
        editing_plan=[
            {"scene_number": 1, "transition": {"video": "none", "duration_seconds": 0.0}},
            {"scene_number": 2, "transition": {"video": "crossfade", "duration_seconds": 0.12}},
        ],
    )

    content = output.read_text(encoding="utf-8")
    assert "00:00:01,880 --> 00:00:02,880" in content


def test_merge_subtitles_keeps_previous_output_when_publish_fails(tmp_path, monkeypatch):
    output = tmp_path / "merged.srt"
    output.write_text("previous-good-subtitles", encoding="utf-8")

    original_replace = Path.replace

    def fail_replace(self, target):
        if self.name.startswith(".merged.srt"):
            raise OSError("simulated subtitle publish failure")
        return original_replace(self, target)

    monkeypatch.setattr(Path, "replace", fail_replace)

    with pytest.raises(OSError, match="simulated subtitle publish failure"):
        composition_tasks._merge_subtitles([], str(output), [])

    assert output.read_text(encoding="utf-8") == "previous-good-subtitles"
    assert not list(tmp_path.glob(".merged.srt.*.part"))


def test_composition_blocks_audio_video_duration_mismatch():
    service = Mock()
    service._get_duration.side_effect = [4.0, 1.0]
    scene = Mock(
        scene_number=1,
        dialogue="你为什么骗我",
        video_path="scene_001.mp4",
        audio_path="scene_001.mp3",
        audio_duration=1.0,
    )

    with pytest.raises(ValueError, match="duration mismatch"):
        composition_tasks._require_audio_video_duration_alignment([scene], service)


def test_composition_accepts_audio_video_duration_within_tolerance():
    service = Mock()
    service._get_duration.side_effect = [4.0, 3.5]
    scene = Mock(
        scene_number=1,
        dialogue="你为什么骗我",
        video_path="scene_001.mp4",
        audio_path="scene_001.mp3",
        audio_duration=3.5,
    )

    composition_tasks._require_audio_video_duration_alignment([scene], service)


def test_composition_requires_final_normalized_video_review(tmp_path):
    video = tmp_path / "scene_001.mp4"
    video.write_bytes(b"fake video")
    video.with_suffix(".quality.json").write_text(json.dumps({"status": "passed"}), encoding="utf-8")
    scene = Mock(scene_number=1, video_path=str(video))

    with pytest.raises(ValueError, match="missing final normalized video review"):
        composition_tasks._require_passed_scene_videos([scene])


def test_composition_blocks_failed_final_normalized_video_gate(tmp_path):
    video = tmp_path / "scene_001.mp4"
    video.write_bytes(b"fake video")
    video.with_suffix(".quality.json").write_text(json.dumps({
        "status": "passed",
        "final_video_review": {
            "status": "passed",
            "average": 4.4,
            "platform_score": 4.2,
            "video_aesthetic_gate": {"status": "passed"},
            "platform_reference_gate": {"status": "passed"},
            "video_performance_gate": {"status": "needs_review"},
        },
    }), encoding="utf-8")
    scene = Mock(scene_number=1, video_path=str(video))

    with pytest.raises(ValueError, match="final normalized video performance gate failed"):
        composition_tasks._require_passed_scene_videos([scene])


def test_composition_blocks_failed_final_normalized_platform_reference_gate(tmp_path):
    video = tmp_path / "scene_001.mp4"
    video.write_bytes(b"fake video")
    video.with_suffix(".quality.json").write_text(json.dumps({
        "status": "passed",
        "final_video_review": {
            "status": "passed",
            "average": 4.4,
            "platform_score": 4.2,
            "video_aesthetic_gate": {"status": "passed"},
            "platform_reference_gate": {
                "status": "needs_review",
                "low": {
                    "seed_dance_gap": {"score": 2, "evidence": "large visible gap against reference"},
                },
            },
            "video_performance_gate": {"status": "passed"},
        },
    }), encoding="utf-8")
    scene = Mock(scene_number=1, video_path=str(video))

    with pytest.raises(ValueError, match="final normalized video platform reference gate failed"):
        composition_tasks._require_passed_scene_videos([scene])


def test_composition_blocks_inconsistent_passed_video_gate_low_score(tmp_path):
    video = tmp_path / "scene_001.mp4"
    video.write_bytes(b"fake video")
    video.with_suffix(".quality.json").write_text(json.dumps({
        "status": "passed",
        "final_video_review": {
            "status": "passed",
            "average": 4.4,
            "platform_score": 4.2,
            "video_aesthetic_gate": {
                "status": "passed",
                "min_score": 4.0,
                "scores": {
                    "motion_smoothness": {"score": 2.0, "evidence": "motion jitters after interpolation"},
                },
                "missing": [],
                "low": {},
            },
            "platform_reference_gate": {"status": "passed"},
            "video_performance_gate": {"status": "passed"},
        },
    }), encoding="utf-8")
    scene = Mock(scene_number=1, video_path=str(video))

    with pytest.raises(ValueError, match="final normalized video aesthetic gate failed"):
        composition_tasks._require_passed_scene_videos([scene])


def passed_composition_review():
    return {
        "status": "passed",
        "average": 4.4,
        "batches": [{
            "status": "passed",
            "average": 4.4,
            "platform_score": 4.2,
            "video_aesthetic_gate": {"status": "passed"},
            "platform_reference_gate": {"status": "passed"},
            "character_distinctiveness_gate": {"status": "passed"},
            "video_performance_gate": {"status": "passed"},
            "episode_continuity_gate": {"status": "passed"},
            "final_composition_finishing_gate": {"status": "passed"},
            "review": {
                "facial_identity": {"score": 4.2, "evidence": "faces match"},
                "identity_consistency": {"score": 4.2, "evidence": "identity stable"},
                "temporal_consistency": {"score": 4.1, "evidence": "cuts are coherent"},
            },
        }],
    }


def test_final_composed_video_review_payload_tracks_episode_context(tmp_path, monkeypatch):
    captured = {}
    final_video = tmp_path / "final.mp4"
    final_video.write_bytes(b"final video")
    project = Mock(id=7, name="premium-drama")
    scenes = [
        Mock(
            scene_number=1,
            character_name="Alice",
            visual_description="Alice confronts Bob in an office doorway",
            image_prompt="Alice close-up",
            dialogue="你为什么骗我",
            audio_path=str(tmp_path / "scene1.mp3"),
            subtitle_path=str(tmp_path / "scene1.srt"),
        ),
        Mock(
            scene_number=2,
            character_name="Bob",
            visual_description="Bob hides the contract",
            image_prompt="Bob reaction",
            dialogue="我没有选择",
            audio_path=str(tmp_path / "scene2.mp3"),
            subtitle_path=str(tmp_path / "scene2.srt"),
        ),
    ]

    class FakeReviewService:
        def review_video(self, video, payload, report_path, reference=None):
            captured["video"] = video
            captured["payload"] = payload
            captured["report_path"] = report_path
            captured["reference"] = reference
            return passed_composition_review()

    monkeypatch.setattr(composition_tasks, "GenerationReviewService", FakeReviewService)
    monkeypatch.setattr(composition_tasks, "video_candidate_metrics", lambda _path: {
        "status": "available", "width": 1080, "height": 1920,
        "audio_present": True, "audio_duration_delta_seconds": 0.0,
        "audio_signal_status": "usable",
    })

    report = composition_tasks._review_final_composed_video(
        project, scenes, str(final_video), add_bgm=True, bgm_path=tmp_path / "bgm.mp3",
        native_audio_expected=True,
    )

    assert report["path"].endswith(".composition_review.json")
    assert len(report["composition_input_signature"]) == 64
    assert captured["video"] == str(final_video)
    assert captured["report_path"] == final_video.with_suffix(".composition_review.json")
    assert captured["payload"]["scene_number"] == "final_composition"
    assert captured["payload"]["shot_plan"]["shot_role"] == "final_composed_short_drama"
    assert captured["payload"]["technical_boundary_report"]["status"] == "not_applicable"
    assert captured["payload"]["final_technical_metrics"]["status"] == "available"
    assert report["final_audio_expected"] is True
    assert report["final_technical_metrics"]["audio_quality_status"] == "passed"
    assert report["audio_mix"] == {
        "add_bgm": True,
        "bgm_path": str(tmp_path / "bgm.mp3"),
        "bgm_volume": 0.3,
        "source_audio_expected": True,
        "dialogue_ducking": True,
        "strategy": "sidechain_ducking",
    }
    assert captured["payload"]["platform_aesthetic_contract"]["video_features"]
    assert "final_composition_finishing_scores" not in captured["payload"]
    assert captured["payload"]["composition_contract"]["finishing_features"]
    assert captured["payload"]["scenes"][0]["has_audio"] is True
    assert captured["payload"]["scenes"][0]["has_subtitle"] is True
    assert {item["name"] for item in captured["payload"]["visible_characters"]} == {"Alice", "Bob"}


def test_composition_review_blocks_missing_expected_audio_stream():
    report = {
        "status": "passed",
        "average": 4.5,
        "final_audio_expected": True,
        "final_technical_metrics": {
            "status": "available",
            "width": 1080,
            "height": 1920,
            "audio_present": False,
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video is missing the expected audio stream"
    )


def test_composition_review_blocks_unavailable_rendered_subtitle_visual_evidence():
    report = {
        "status": "passed",
        "average": 4.5,
        "rendered_subtitle_visual": {
            "status": "unavailable",
            "error": "rendered video cannot be opened",
        },
    }

    assert composition_tasks._composition_review_error(report) == (
        "final composed video rendered subtitle visibility evidence is unavailable: "
        "rendered video cannot be opened"
    )


def test_composition_review_blocks_invisible_rendered_subtitles():
    report = {
        "status": "passed",
        "average": 4.5,
        "rendered_subtitle_visual": {"status": "available", "score": 0.1},
    }

    assert composition_tasks._composition_review_error(report) == (
        "final composed video rendered subtitles are not visibly integrated"
    )


def test_composition_review_blocks_unavailable_technical_metrics():
    report = {
        "status": "passed",
        "average": 4.5,
        "final_technical_metrics": {
            "status": "unavailable",
            "error": "invalid media",
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video technical metrics are unavailable: invalid media"
    )


def test_composition_review_blocks_near_silent_expected_audio():
    report = {
        "status": "passed",
        "average": 4.5,
        "final_audio_expected": True,
        "final_technical_metrics": {
            "status": "available",
            "width": 1080,
            "height": 1920,
            "audio_present": True,
            "audio_signal_status": "near_silent",
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video audio signal is near-silent despite the expected audio track"
    )


def test_composition_review_blocks_unmeasurable_expected_audio_signal():
    report = {
        "status": "passed",
        "average": 4.5,
        "final_audio_expected": True,
        "final_technical_metrics": {
            "status": "available",
            "width": 1080,
            "height": 1920,
            "audio_present": True,
            "audio_signal_status": "unavailable",
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video audio signal is not measurable for the expected audio track"
    )


def test_composition_review_blocks_unmeasurable_expected_audio():
    report = {
        "status": "passed",
        "average": 4.5,
        "final_audio_expected": True,
        "final_technical_metrics": {
            "status": "available",
            "width": 1080,
            "height": 1920,
            "audio_present": True,
            "audio_duration_delta_seconds": None,
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video audio duration is not measurable"
    )


def test_composition_review_blocks_audio_duration_drift():
    report = {
        "status": "passed",
        "average": 4.5,
        "final_audio_expected": True,
        "final_technical_metrics": {
            "status": "available",
            "width": 1080,
            "height": 1920,
            "audio_present": True,
            "audio_duration_delta_seconds": 0.8,
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video audio duration is out of sync by 0.800s"
    )


def test_composition_review_blocks_low_audio_visual_alignment():
    report = {
        "status": "passed",
        "average": 4.5,
        "final_audio_expected": True,
        "final_technical_metrics": {
            "status": "available",
            "width": 1080,
            "height": 1920,
            "audio_present": True,
            "audio_duration_delta_seconds": 0.0,
            "audio_visual_alignment": {"status": "available", "score": 1.8},
        },
    }

    error = composition_tasks._composition_review_error(report)

    assert error is not None
    assert "audio/visual alignment score" in error


def test_composition_review_blocks_expected_audio_start_drift():
    report = {
        "status": "passed",
        "average": 4.5,
        "final_audio_expected": True,
        "final_technical_metrics": {
            "status": "available",
            "width": 1080,
            "height": 1920,
            "audio_present": True,
            "audio_signal_status": "usable",
            "audio_video_start_delta_seconds": -0.6,
            "audio_duration_delta_seconds": 0.0,
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video audio/video start offset is out of sync by 0.600s"
    )


@pytest.mark.parametrize("audio_signal_status", ["near_silent", "unavailable"])
def test_composition_review_blocks_unusable_optional_audio(audio_signal_status):
    report = {
        "status": "passed",
        "average": 4.5,
        "final_technical_metrics": {
            "status": "available",
            "width": 1080,
            "height": 1920,
            "audio_present": True,
            "audio_signal_status": audio_signal_status,
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        f"final composed video audio signal is not usable: {audio_signal_status}"
    )


def test_composition_review_blocks_clipped_optional_audio():
    report = {
        "status": "passed",
        "average": 4.5,
        "final_technical_metrics": {
            "status": "available",
            "width": 1080,
            "height": 1920,
            "audio_present": True,
            "audio_signal_status": "usable",
            "audio_clipping_status": "clipped",
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video audio signal is clipped at digital full scale"
    )


@pytest.mark.parametrize(
    ("audio_rms_db", "expected"),
    [(-40.0, "too quiet"), (-6.0, "too loud")],
)
def test_composition_review_blocks_extreme_final_audio_mix_levels(audio_rms_db, expected):
    report = {
        "status": "passed",
        "average": 4.5,
        "final_audio_expected": True,
        "final_technical_metrics": {
            "status": "available",
            "width": 1080,
            "height": 1920,
            "audio_present": True,
            "audio_signal_status": "usable",
            "audio_rms_db": audio_rms_db,
            "audio_duration_delta_seconds": 0.0,
        },
    }
    error = composition_tasks._composition_review_error(report)
    assert error is not None
    assert expected in error


@pytest.mark.parametrize(
    ("integrated_lufs", "expected"),
    [(-25.0, "integrated loudness is too quiet"), (-11.0, "integrated loudness is too loud")],
)
def test_composition_review_blocks_extreme_integrated_loudness(integrated_lufs, expected):
    report = {
        "status": "passed",
        "average": 4.5,
        "final_audio_expected": True,
        "final_technical_metrics": {
            "status": "available",
            "width": 1080,
            "height": 1920,
            "audio_present": True,
            "audio_signal_status": "usable",
            "audio_integrated_lufs": integrated_lufs,
        },
    }
    error = composition_tasks._composition_review_error(report)
    assert error is not None
    assert expected in error


def test_composition_review_blocks_hot_true_peak():
    report = {
        "status": "passed",
        "average": 4.5,
        "final_audio_expected": True,
        "final_technical_metrics": {
            "status": "available",
            "width": 1080,
            "height": 1920,
            "audio_present": True,
            "audio_signal_status": "usable",
            "audio_true_peak_db": -0.8,
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video true peak is too hot: audio_true_peak_db=-0.80, maximum=-1.00"
    )


def test_composition_review_blocks_optional_audio_start_drift():
    report = {
        "status": "passed",
        "average": 4.5,
        "final_technical_metrics": {
            "status": "available",
            "width": 1080,
            "height": 1920,
            "audio_present": True,
            "audio_signal_status": "usable",
            "audio_video_start_delta_seconds": -0.6,
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video audio/video start offset is out of sync by 0.600s"
    )


def test_composition_review_blocks_mismatched_shot_geometry():
    report = {
        "status": "passed",
        "average": 4.5,
        "technical_boundary_report": {
            "status": "available",
            "geometry_mismatch_count": 1,
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video has mismatched geometry across 1 shot boundary(s)"
    )


def test_composition_review_blocks_severe_boundary_transition():
    report = {
        "status": "passed",
        "average": 4.5,
        "technical_boundary_report": {
            "status": "available",
            "severe_transition_count": 1,
            "geometry_mismatch_count": 0,
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video has severe exposure/black transitions across 1 shot boundary(s)"
    )


def test_composition_review_blocks_severe_style_boundary_transition():
    report = {
        "status": "passed",
        "average": 4.5,
        "technical_boundary_report": {
            "status": "available",
            "severe_transition_count": 0,
            "severe_style_transition_count": 1,
            "geometry_mismatch_count": 0,
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video has severe color-grade/contrast transitions across 1 shot boundary(s)"
    )


def test_composition_review_blocks_fps_boundary_mismatch():
    report = {
        "status": "passed",
        "average": 4.5,
        "technical_boundary_report": {
            "status": "available",
            "severe_transition_count": 0,
            "severe_style_transition_count": 0,
            "geometry_mismatch_count": 0,
            "fps_mismatch_count": 1,
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video has mismatched frame rates across 1 shot boundary(s)"
    )


def test_composition_review_blocks_pixel_format_boundary_mismatch():
    report = {
        "status": "passed",
        "average": 4.5,
        "technical_boundary_report": {
            "status": "available",
            "severe_transition_count": 0,
            "severe_style_transition_count": 0,
            "geometry_mismatch_count": 0,
            "fps_mismatch_count": 0,
            "pixel_format_mismatch_count": 1,
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video has mismatched pixel formats across 1 shot boundary(s)"
    )


def test_composition_review_blocks_audio_format_boundary_mismatch():
    report = {
        "status": "passed",
        "average": 4.5,
        "technical_boundary_report": {
            "status": "available",
            "severe_transition_count": 0,
            "severe_style_transition_count": 0,
            "geometry_mismatch_count": 0,
            "fps_mismatch_count": 0,
            "pixel_format_mismatch_count": 0,
            "audio_format_mismatch_count": 1,
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video has mismatched audio formats across 1 shot boundary(s)"
    )


def test_composition_review_blocks_unavailable_boundary_metrics():
    report = {
        "status": "passed",
        "average": 4.5,
        "technical_boundary_report": {
            "status": "unavailable",
            "error": "cannot read adjacent clip",
        },
        "final_technical_metrics": {
            "status": "available",
            "width": 1080,
            "height": 1920,
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video shot-boundary metrics are unavailable: cannot read adjacent clip"
    )


def test_composition_review_requires_identity_and_temporal_evidence():
    report = passed_composition_review()
    del report["batches"][0]["review"]["temporal_consistency"]

    assert composition_tasks._composition_review_error(report) == (
        "composition review batch 1 temporal_consistency evidence is missing"
    )


def test_composition_review_blocks_black_frame_run():
    report = {
        "status": "passed",
        "average": 4.5,
        "final_technical_metrics": {
            "status": "available",
            "width": 1080,
            "height": 1920,
            "max_black_run_seconds": 0.4,
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video contains a black-frame run of 0.400s, above 0.2s"
    )


def test_composition_review_blocks_scattered_black_frames():
    report = {
        "status": "passed",
        "average": 4.5,
        "final_technical_metrics": {
            "status": "available",
            "width": 1080,
            "height": 1920,
            "black_frame_ratio": 0.2,
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video contains too many black frames: "
        "black_frame_ratio=0.200, limit=0.050"
    )


def test_composition_review_blocks_final_frozen_run():
    report = {
        "status": "passed",
        "average": 4.5,
        "final_technical_metrics": {
            "status": "available",
            "width": 1080,
            "height": 1920,
            "max_static_run_seconds": 2.2,
            "motion_energy": 0.1,
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video contains a frozen/static run of 2.200s with motion_energy=0.100"
    )


def test_composition_review_blocks_final_motion_cadence_instability():
    report = {
        "status": "passed",
        "average": 4.5,
        "final_technical_metrics": {
            "status": "available",
            "width": 1080,
            "height": 1920,
            "motion_jitter_ratio": 2.0,
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video has unstable motion cadence: motion_jitter_ratio=2.000, limit=1.500"
    )


def test_composition_review_blocks_final_temporal_visual_resets():
    report = {
        "status": "passed",
        "average": 4.5,
        "final_technical_metrics": {
            "status": "available",
            "width": 1080,
            "height": 1920,
            "temporal_jump_ratio": 0.5,
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video has repeated temporal visual resets: temporal_jump_ratio=0.500, limit=0.350"
    )


def test_composition_review_blocks_extreme_temporal_visual_reset():
    report = {
        "status": "passed",
        "average": 4.5,
        "final_technical_metrics": {
            "status": "available",
            "width": 1080,
            "height": 1920,
            "temporal_jump_p95": 0.9,
        },
    }
    assert composition_tasks._composition_review_error(report) == (
        "final composed video has an extreme temporal visual reset: "
        "temporal_jump_p95=0.900, limit=0.750"
    )


def test_scene_audio_expected_reads_native_provider_intent(tmp_path):
    video_path = tmp_path / "scene.mp4"
    video_path.write_bytes(b"video")
    video_path.with_suffix(".provider.json").write_text(
        json.dumps({
            "native_audio_requested": True,
            "video_sha256": composition_tasks.file_hash(video_path),
        }), encoding="utf-8",
    )
    scene = Mock(audio_path=None, video_path=str(video_path))
    assert composition_tasks._scene_audio_expected(scene) is True


def test_native_audio_composition_requires_measurable_sync(tmp_path, monkeypatch):
    video = tmp_path / "scene.mp4"
    video.write_bytes(b"video")
    video.with_suffix(".provider.json").write_text(
        json.dumps({
            "native_audio_requested": True,
            "video_sha256": composition_tasks.file_hash(video),
        }), encoding="utf-8",
    )
    composer = Mock()
    composer.has_audio_stream.return_value = True
    monkeypatch.setattr(composition_tasks, "video_candidate_metrics", lambda _path: {
        "status": "available",
        "audio_present": True,
        "audio_duration_delta_seconds": 0.5,
        "audio_video_start_delta_seconds": 0.0,
        "audio_signal_status": "usable",
        "audio_clipping_status": "ok",
    })

    assert composition_tasks._native_audio_is_ready_for_video_paths([str(video)], composer) is False


@pytest.mark.parametrize(
    "metrics",
    [
        {
            "audio_duration_delta_seconds": 0.0,
            "audio_video_start_delta_seconds": -0.6,
            "audio_signal_status": "usable",
            "audio_clipping_status": "ok",
        },
        {
            "audio_duration_delta_seconds": 0.0,
            "audio_video_start_delta_seconds": 0.0,
            "audio_signal_status": "near_silent",
            "audio_clipping_status": "ok",
        },
        {
            "audio_duration_delta_seconds": 0.0,
            "audio_video_start_delta_seconds": 0.0,
            "audio_signal_status": "usable",
            "audio_clipping_status": "clipped",
        },
    ],
)
def test_native_audio_composition_rejects_unusable_audio_metrics(tmp_path, monkeypatch, metrics):
    video = tmp_path / "scene.mp4"
    video.write_bytes(b"video")
    video.with_suffix(".provider.json").write_text(
        json.dumps({
            "native_audio_requested": True,
            "video_sha256": composition_tasks.file_hash(video),
        }), encoding="utf-8",
    )
    composer = Mock()
    composer.has_audio_stream.return_value = True
    monkeypatch.setattr(composition_tasks, "video_candidate_metrics", lambda _path: {
        "status": "available",
        "audio_present": True,
        **metrics,
    })

    assert composition_tasks._native_audio_is_ready_for_video_paths([str(video)], composer) is False


def test_final_composed_video_review_blocks_failed_episode_gate(tmp_path, monkeypatch):
    final_video = tmp_path / "final.mp4"
    final_video.write_bytes(b"final video")
    project = Mock(id=7, name="premium-drama")
    scenes = [Mock(
        scene_number=1,
        character_name="Alice",
        visual_description="Alice reacts flatly",
        image_prompt="Alice close-up",
        dialogue="你为什么骗我",
        audio_path=None,
        subtitle_path=None,
    )]
    failed = passed_composition_review()
    failed["batches"][0]["video_performance_gate"] = {"status": "needs_review"}

    class FakeReviewService:
        def review_video(self, *_args, **_kwargs):
            return failed

    monkeypatch.setattr(composition_tasks, "GenerationReviewService", FakeReviewService)
    monkeypatch.setattr(composition_tasks, "video_candidate_metrics", lambda _path: {
        "status": "available", "width": 1080, "height": 1920,
    })

    with pytest.raises(ValueError, match="composition review batch 1 performance gate failed"):
        composition_tasks._review_final_composed_video(project, scenes, str(final_video))
    written = json.loads(final_video.with_suffix(".composition_review.json").read_text(encoding="utf-8"))
    assert written["stage"] == "final_composition"
    assert written["error"] == "composition review batch 1 performance gate failed"
    assert written["repair_queue"][0]["action"] == "regenerate_video_with_performance_direction"
    assert written["repair_queue"][0]["execution"] == "auto"


def test_final_composed_video_review_blocks_episode_style_drift(tmp_path, monkeypatch):
    final_video = tmp_path / "final.mp4"
    final_video.write_bytes(b"final video")
    image = tmp_path / "scene_001.png"
    image.write_bytes(b"image")
    image.with_suffix(".quality.json").write_text(json.dumps({
        "status": "passed",
        "postprocess_review": {
            "status": "passed",
            "platform_aesthetic_gate": {
                "status": "needs_review",
                "scores": {
                    "style_consistency": {"score": 2.0, "evidence": "random color grade versus earlier shots"},
                    "color_grade": {"score": 2.5, "evidence": "cold grade breaks the episode look"},
                    "lighting_quality": {"score": 4.2, "evidence": "usable key light"},
                    "production_polish": {"score": 4.1, "evidence": "clean set"},
                },
                "low": {
                    "style_consistency": {"score": 2.0, "evidence": "random color grade versus earlier shots"},
                },
                "missing": [],
            },
        },
    }), encoding="utf-8")
    project = Mock(id=7, name="premium-drama")
    scenes = [Mock(
        scene_number=3,
        character_name="Alice",
        visual_description="Alice confronts Bob",
        image_prompt="Alice close-up",
        image_path=str(image),
        dialogue="你为什么骗我",
        audio_path=None,
        subtitle_path=None,
    )]

    class FakeReviewService:
        def review_video(self, *_args, **_kwargs):
            return passed_composition_review()

    monkeypatch.setattr(composition_tasks, "GenerationReviewService", FakeReviewService)
    monkeypatch.setattr(composition_tasks, "video_candidate_metrics", lambda _path: {
        "status": "available", "width": 1080, "height": 1920,
    })

    with pytest.raises(ValueError, match="style consistency gate failed"):
        composition_tasks._review_final_composed_video(project, scenes, str(final_video))
    written = json.loads(final_video.with_suffix(".composition_review.json").read_text(encoding="utf-8"))
    assert written["episode_style_consistency_gate"]["status"] == "needs_review"
    assert written["repair_queue"][0]["action"] == "refine_project_style_consistency"
    assert written["repair_queue"][0]["scene_number"] == 3
    assert written["repair_queue"][0]["execution"] == "auto"


def test_scene_image_quality_report_must_match_current_image(tmp_path):
    image = tmp_path / "scene_001.png"
    image.write_bytes(b"current image")
    image.with_suffix(".quality.json").write_text(json.dumps({
        "status": "passed",
        "image_sha256": "0" * 64,
    }), encoding="utf-8")
    scene = Mock(scene_number=1, image_path=str(image))

    assert composition_tasks._read_scene_image_quality_report(scene) is None


def test_episode_style_gate_blocks_non_passed_image_quality_report(tmp_path):
    image = tmp_path / "scene_001.png"
    image.write_bytes(b"current image")
    image.with_suffix(".quality.json").write_text(json.dumps({
        "status": "needs_review",
        "image_sha256": composition_tasks.file_hash(image),
    }), encoding="utf-8")
    scene = Mock(scene_number=1, image_path=str(image))

    report = composition_tasks._episode_style_consistency_gate([scene])

    assert report["status"] == "needs_review"
    assert report["missing_reports"] == [1]
    assert report["low"]["scene_1_missing_style_report"]["score"] == 0.0


def test_episode_style_gate_requires_all_style_features(tmp_path):
    image = tmp_path / "scene_001.png"
    image.write_bytes(b"current image")
    image.with_suffix(".quality.json").write_text(json.dumps({
        "status": "passed",
        "image_sha256": composition_tasks.file_hash(image),
        "best_candidate": {
            "status": "passed",
            "platform_aesthetic_gate": {
                "status": "passed",
                "scores": {
                    "style_consistency": {"score": 4.5, "evidence": "style stable"},
                },
            },
        },
    }), encoding="utf-8")
    scene = Mock(scene_number=1, image_path=str(image))

    report = composition_tasks._episode_style_consistency_gate([scene])

    assert report["status"] == "needs_review"
    assert report["low"]["scene_1_missing_color_grade"]["dimension"] == "color_grade"


def test_final_composed_video_review_blocks_platform_reference_gap(tmp_path, monkeypatch):
    final_video = tmp_path / "final.mp4"
    final_video.write_bytes(b"final video")
    project = Mock(id=7, name="premium-drama")
    scenes = [Mock(
        scene_number=1,
        character_name="Alice",
        visual_description="Alice confronts Bob in a luxury office",
        image_prompt="Alice close-up",
        dialogue="你为什么骗我",
        audio_path=None,
        subtitle_path=None,
    )]
    failed = passed_composition_review()
    failed["batches"][0]["platform_reference_gate"] = {
        "status": "needs_review",
        "low": {
            "seed_dance_gap": {"score": 2, "evidence": "final episode looks cheap beside the reference"},
            "viewer_scroll_stop_appeal": {"score": 2, "evidence": "opening impression is weak"},
        },
        "missing": [],
    }

    class FakeReviewService:
        def review_video(self, *_args, **_kwargs):
            return failed

    monkeypatch.setattr(composition_tasks, "GenerationReviewService", FakeReviewService)
    monkeypatch.setattr(composition_tasks, "video_candidate_metrics", lambda _path: {
        "status": "available", "width": 1080, "height": 1920,
    })

    with pytest.raises(ValueError, match="platform reference gate failed"):
        composition_tasks._review_final_composed_video(project, scenes, str(final_video))
    written = json.loads(final_video.with_suffix(".composition_review.json").read_text(encoding="utf-8"))
    assert written["error"] == "composition review batch 1 platform reference gate failed"
    assert written["repair_queue"][0]["action"] == "refine_video_commercial_aesthetic"
    assert written["repair_queue"][0]["execution"] == "auto"


def test_final_composed_video_review_blocks_episode_continuity_drift(tmp_path, monkeypatch):
    final_video = tmp_path / "final.mp4"
    final_video.write_bytes(b"final video")
    project = Mock(id=7, name="premium-drama")
    scenes = [Mock(
        scene_number=2,
        character_name="Alice",
        visual_description="Alice crosses the office after taking the contract",
        image_prompt="Alice medium shot",
        dialogue="合同在哪里",
        audio_path=None,
        subtitle_path=None,
    )]
    failed = passed_composition_review()
    failed["batches"][0]["episode_continuity_gate"] = {
        "status": "needs_review",
        "low": {
            "screen_direction_continuity": {"score": 2, "evidence": "screen direction flips across the cut"},
            "prop_continuity": {"score": 2, "evidence": "contract disappears after the cut"},
        },
        "missing": [],
    }

    class FakeReviewService:
        def review_video(self, *_args, **_kwargs):
            return failed

    monkeypatch.setattr(composition_tasks, "GenerationReviewService", FakeReviewService)
    monkeypatch.setattr(composition_tasks, "video_candidate_metrics", lambda _path: {
        "status": "available", "width": 1080, "height": 1920,
    })

    with pytest.raises(ValueError, match="episode continuity gate failed"):
        composition_tasks._review_final_composed_video(project, scenes, str(final_video))
    written = json.loads(final_video.with_suffix(".composition_review.json").read_text(encoding="utf-8"))
    assert written["error"] == "composition review batch 1 episode continuity gate failed"
    assert written["repair_queue"][0]["action"] == "refreeze_spatial_plan"
    assert written["repair_queue"][0]["execution"] == "setup_required"


def test_final_composed_video_review_blocks_mixed_finishing_polish(tmp_path, monkeypatch):
    final_video = tmp_path / "final.mp4"
    final_video.write_bytes(b"final video")
    project = Mock(id=7, name="premium-drama")
    scenes = [Mock(
        scene_number=2,
        character_name="Alice",
        visual_description="Alice confronts Bob in a luxury office",
        image_prompt="Alice medium shot",
        dialogue="你到底瞒了我多久",
        audio_path=None,
        subtitle_path=str(tmp_path / "scene2.srt"),
    )]
    failed = passed_composition_review()
    failed["batches"][0]["final_composition_finishing_gate"] = {
        "status": "needs_review",
        "low": {
            "exposure_uniformity": {"score": 2, "evidence": "exposure jumps between cuts"},
            "skin_tone_uniformity": {"score": 2, "evidence": "skin tone jumps after concat"},
            "color_grade_uniformity": {"score": 2, "evidence": "mixed generated clips with inconsistent color grade"},
        },
        "missing": [],
    }

    class FakeReviewService:
        def review_video(self, *_args, **_kwargs):
            return failed

    monkeypatch.setattr(composition_tasks, "GenerationReviewService", FakeReviewService)
    monkeypatch.setattr(composition_tasks, "video_candidate_metrics", lambda _path: {
        "status": "available", "width": 1080, "height": 1920,
    })

    with pytest.raises(ValueError, match="final composition finishing gate failed"):
        composition_tasks._review_final_composed_video(project, scenes, str(final_video))
    written = json.loads(final_video.with_suffix(".composition_review.json").read_text(encoding="utf-8"))
    assert written["error"] == "composition review batch 1 final composition finishing gate failed"
    assert written["repair_queue"][0]["action"] == "refine_final_composition_finish"
    assert written["repair_queue"][0]["execution"] == "auto"


def test_final_composed_video_review_blocks_inconsistent_passed_finishing_score(tmp_path, monkeypatch):
    final_video = tmp_path / "final.mp4"
    final_video.write_bytes(b"final video")
    project = Mock(id=7, name="premium-drama")
    scenes = [Mock(
        scene_number=2,
        character_name="Alice",
        visual_description="Alice confronts Bob in a luxury office",
        image_prompt="Alice medium shot",
        dialogue="你到底瞒了我多久",
        audio_path=None,
        subtitle_path=str(tmp_path / "scene2.srt"),
    )]
    failed = passed_composition_review()
    failed["batches"][0]["final_composition_finishing_gate"] = {
        "status": "passed",
        "min_score": 4.0,
        "scores": {
            "skin_tone_uniformity": {"score": 2.0, "evidence": "skin tone shifts between cuts"},
        },
        "missing": [],
        "low": {},
    }

    class FakeReviewService:
        def review_video(self, *_args, **_kwargs):
            return failed

    monkeypatch.setattr(composition_tasks, "GenerationReviewService", FakeReviewService)
    monkeypatch.setattr(composition_tasks, "video_candidate_metrics", lambda _path: {
        "status": "available", "width": 1080, "height": 1920,
    })

    with pytest.raises(ValueError, match="final composition finishing gate failed"):
        composition_tasks._review_final_composed_video(project, scenes, str(final_video))
    written = json.loads(final_video.with_suffix(".composition_review.json").read_text(encoding="utf-8"))
    assert written["error"] == "composition review batch 1 final composition finishing gate failed"
    assert written["repair_queue"][0]["action"] == "refine_final_composition_finish"


def test_draft_tasks_cannot_publish_an_unreviewed_final_video(tmp_path, monkeypatch):
    from src.utils.storage import storage_manager

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(storage_manager, "base_path", tmp_path / "storage")
    monkeypatch.setenv("ENABLE_DRAFT_MEDIA_FALLBACK", "true")
    monkeypatch.setattr(image_tasks, "get_generation_provider", lambda _provider=None: FailingImageProvider())
    monkeypatch.setattr(video_tasks, "get_svd_service", lambda: (_ for _ in ()).throw(RuntimeError("svd unavailable")))
    monkeypatch.setattr(audio_tasks, "get_tts_service", lambda: (_ for _ in ()).throw(RuntimeError("tts unavailable")))
    fake_draft = FakeDraftMediaService()
    monkeypatch.setattr(video_tasks, "get_draft_media_service", lambda: fake_draft)
    monkeypatch.setattr(audio_tasks, "get_draft_media_service", lambda: fake_draft)

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSession = sessionmaker(bind=engine)
    Base.metadata.create_all(engine)

    def get_test_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    for module in [image_tasks, video_tasks, audio_tasks, subtitle_tasks, composition_tasks]:
        monkeypatch.setattr(module, "get_db", get_test_db)
    for task in [image_tasks.generate_image_task, video_tasks.generate_video_task, audio_tasks.generate_audio_task, subtitle_tasks.generate_subtitle_task, composition_tasks.compose_final_video_task]:
        monkeypatch.setattr(task, "update_state", Mock())

    session = TestingSession()
    user = User(username="smoke", email="smoke@example.com", hashed_password="x")
    session.add(user)
    session.commit()
    project = Project(name="draft-smoke", user_id=user.id, status=ProjectStatus.SCRIPT_GENERATED)
    session.add(project)
    session.commit()
    scene = Scene(
        project_id=project.id,
        scene_number=1,
        visual_description="hero in upper realm",
        image_prompt="hero in upper realm",
        dialogue="上界来人了，他是仙尊。",
        character_name="hero",
    )
    session.add(scene)
    session.commit()
    task = Task(project_id=project.id, celery_task_id="smoke", status=TaskStatus.RUNNING, total_steps=5)
    session.add(task)
    session.commit()
    scene_id, project_id, task_id = scene.id, project.id, task.id
    session.close()

    image_tasks.generate_image_task.run(scene_id, "hero in upper realm", project_id, task_id)
    video_tasks.generate_video_task.run(scene_id, project_id, task_id)
    audio_tasks.generate_audio_task.run(scene_id, "上界来人了，他是仙尊。", "hero", project_id, task_id)
    subtitle_tasks.generate_subtitle_task.run(scene_id, project_id, task_id)
    with pytest.raises(Exception, match="Missing production story review"):
        composition_tasks.compose_final_video_task.run(project_id, task_id)
    with TestingSession() as session:
        project = session.get(Project, project_id)
        assert project.status == ProjectStatus.FAILED
        assert project.final_video_path is None
        assert session.get(Task, task_id).status == TaskStatus.FAILED
    engine.dispose()


def test_sequence_task_forwards_explicit_output_path_before_provider_generation(tmp_path, monkeypatch):
    """A sequence request must resolve its output path before invoking the provider task."""
    image_paths = []
    scenes = []
    for scene_id in (1, 2):
        image_path = tmp_path / f"scene-{scene_id}.png"
        image_path.write_bytes(b"image")
        image_paths.append(image_path)
        scenes.append(SimpleNamespace(
            id=scene_id,
            project_id=7,
            scene_number=scene_id,
            image_path=str(image_path),
            video_path=None,
            audio_duration=2.0,
            visual_description=f"shot {scene_id}",
            image_prompt=f"shot {scene_id}",
            dialogue="",
        ))

    class FakeQuery:
        def filter(self, *_args, **_kwargs):
            return self

        def order_by(self, *_args, **_kwargs):
            return self

        def all(self):
            return scenes

    class FakeDb:
        def query(self, *_args, **_kwargs):
            return FakeQuery()

        def commit(self):
            return None

        def rollback(self):
            return None

        def close(self):
            return None

    db = FakeDb()
    monkeypatch.setattr(video_tasks, "get_db", lambda: iter((db,)))
    monkeypatch.setattr(
        video_tasks,
        "build_sequence_timeline",
        lambda *_args, **_kwargs: [
            SimpleNamespace(as_dict=lambda: {"scene_number": 1, "start_seconds": 0.0, "end_seconds": 2.0, "duration_seconds": 2.0}),
            SimpleNamespace(as_dict=lambda: {"scene_number": 2, "start_seconds": 2.0, "end_seconds": 4.0, "duration_seconds": 2.0}),
        ],
    )
    output_path = tmp_path / "explicit-sequence.mp4"
    provider_source = tmp_path / "provider-sequence.mp4"
    provider_source.write_bytes(b"provider-video")
    captured = {}

    def fake_generate(*args, **kwargs):
        captured.update(kwargs)
        return {"video_path": str(provider_source)}

    monkeypatch.setattr(video_tasks.generate_video_task, "run", fake_generate)
    sequence_update_state = Mock()
    monkeypatch.setattr(video_tasks.generate_sequence_video_task, "update_state", sequence_update_state)
    monkeypatch.setattr(
        video_tasks,
        "get_scene_video_path",
        lambda _project_id, scene_id: str(tmp_path / f"scene-{scene_id}.mp4"),
    )

    def fake_split(_source, _segments, staging_paths):
        for path in staging_paths:
            Path(path).write_bytes(b"scene-video")

    monkeypatch.setattr(video_tasks, "split_sequence_video", fake_split)
    monkeypatch.setattr(
        video_tasks,
        "video_candidate_metrics",
        lambda *_args, **_kwargs: {
            "status": "available",
            "duration_seconds": 2.0,
            "temporal_sample_evidence": "sufficient",
            "sampled_frames": 8,
        },
    )
    monkeypatch.setattr(
        video_tasks,
        "video_boundary_continuity",
        lambda _paths: {"status": "available", "severe_transition_count": 0, "geometry_mismatch_count": 0},
    )
    monkeypatch.setattr(
        video_tasks,
        "_sequence_segment_quality_report",
        lambda *_args, **_kwargs: {"status": "passed"},
    )
    monkeypatch.setattr(video_tasks, "_provider_metadata_path", lambda _path: tmp_path / "missing.json")
    monkeypatch.setattr(video_tasks, "_promote_sequence_sidecar", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(video_tasks, "_write_scene_continuity_metadata", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(video_tasks, "_write_provider_metadata", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(video_tasks, "_extract_video_last_frame", lambda _path: None)

    video_tasks.generate_sequence_video_task.run(
        [scene.id for scene in scenes],
        7,
        42,
        sequence_output_path=str(output_path),
    )

    assert captured["sequence_output_path"] == str(output_path)
    manifest = output_path.with_suffix(".sequence.json")
    assert manifest.is_file()
    assert json.loads(manifest.read_text(encoding="utf-8"))["sequence_output_path"] == str(output_path)
    assert captured["sequence_level_multi_shot"] is True
    assert captured["multi_shot"] is True
    captured["PROVIDER_PROGRESS_CALLBACK"](
        42,
        "processing",
        {"provider_task_id": "sequence-remote-42", "provider_status": "running"},
    )
    assert sequence_update_state.call_args.kwargs["meta"]["provider_task_id"] == "sequence-remote-42"
    assert sequence_update_state.call_args.kwargs["meta"]["provider_status"] == "running"


def test_sequence_boundary_gate_rejects_unavailable_evidence(tmp_path):
    with pytest.raises(Exception, match="unavailable"):
        video_tasks._validate_sequence_boundary_report(
            {"status": "unavailable"}, tmp_path / "sequence.boundary.json"
        )


def test_sequence_boundary_gate_rejects_transition_failures(tmp_path):
    with pytest.raises(Exception, match="severe_transitions=1"):
        video_tasks._validate_sequence_boundary_report(
            {"status": "available", "severe_transition_count": 1, "geometry_mismatch_count": 0},
            tmp_path / "sequence.boundary.json",
        )


def test_sequence_boundary_gate_rejects_fps_mismatch(tmp_path):
    with pytest.raises(Exception, match="fps_mismatches=1"):
        video_tasks._validate_sequence_boundary_report(
            {
                "status": "available",
                "severe_transition_count": 0,
                "geometry_mismatch_count": 0,
                "fps_mismatch_count": 1,
            },
            tmp_path / "sequence.boundary.json",
        )


def test_sequence_boundary_gate_rejects_pixel_format_mismatch(tmp_path):
    with pytest.raises(Exception, match="pixel_format_mismatches=1"):
        video_tasks._validate_sequence_boundary_report(
            {
                "status": "available",
                "severe_transition_count": 0,
                "geometry_mismatch_count": 0,
                "fps_mismatch_count": 0,
                "pixel_format_mismatch_count": 1,
            },
            tmp_path / "sequence.boundary.json",
        )


def test_sequence_duration_uses_one_exact_provider_contract(monkeypatch):
    from src.tasks.video_tasks import _sequence_duration_seconds

    monkeypatch.setenv("SEEDANCE_MULTI_SHOT_DURATION_SECONDS", "24")
    assert _sequence_duration_seconds("seedance_api", {}) == 24.0
    assert _sequence_duration_seconds("seedance_api", {"DURATION_SECONDS": 18}) == 18.0


def test_sequence_duration_rejects_invalid_provider_contract():
    from src.tasks.video_tasks import _sequence_duration_seconds

    with pytest.raises(ValueError, match="between 1 and 30"):
        _sequence_duration_seconds("seedance_api", {"DURATION_SECONDS": 31})
