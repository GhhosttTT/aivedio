import json
from unittest.mock import MagicMock, Mock

import pytest

from src.tasks import audio_tasks
from src.tasks.audio_tasks import dialogue_audio_profile, dialogue_audio_quality_report
from src.utils.media_quality_paths import audio_quality_report_path


def test_dialogue_audio_profile_detects_short_drama_emotion_and_pacing():
    profile = dialogue_audio_profile("你为什么骗我？！", "refine_dialogue_audio_delivery")

    assert profile["emotion"] == "angry"
    assert profile["speed"] < 1.0
    assert profile["profile"] == "short_drama_repair"
    assert profile["source"] == "tts"


def test_dialogue_audio_profile_forces_non_neutral_emotion_on_repair():
    profile = dialogue_audio_profile("到底发生了什么", "refine_dialogue_audio_delivery")

    assert profile["emotion"] != "neutral"
    assert profile["profile"] == "short_drama_repair"


def test_dialogue_audio_profile_uses_character_personality_when_line_is_neutral():
    profile = dialogue_audio_profile("好的，我知道了。", personality="外冷内热、克制、沉稳")

    assert profile["emotion"] == "neutral"
    assert profile["personality_influence"] == "restrained_pacing"
    assert profile["speed"] == 0.92  # short lines keep the existing mobile pacing guard


def test_dialogue_audio_profile_lets_line_emotion_override_personality():
    profile = dialogue_audio_profile("你竟然骗我！", personality="温柔、乐观")

    assert profile["emotion"] == "angry"
    assert profile["reason"] == "keyword_angry"


def test_dialogue_audio_quality_report_creates_audio_repair_queue_for_bad_pacing(tmp_path):
    audio = tmp_path / "scene_006.mp3"
    audio.write_bytes(b"fake audio")
    scene = Mock(scene_number=6)
    report = dialogue_audio_quality_report(
        scene,
        "这是一句非常长非常长非常长非常长非常长非常长的对白",
        duration=1.0,
        audio_path=str(audio),
        profile={"emotion": "neutral", "speed": 1.0, "source": "tts"},
        speaker="hero",
    )

    assert report["status"] == "needs_review"
    assert report["dialogue_audio_quality_gate"]["low"]["speech_pacing"]["score"] == 2
    assert report["repair_queue"][0]["action"] == "refine_dialogue_audio_delivery"
    assert report["repair_queue"][0]["execution"] == "auto"
    assert report["speaker"] == "hero"
    assert report["voice_identity"]["binding"] == "scene_character_name"


def test_dialogue_audio_quality_report_requires_existing_audio_file():
    scene = Mock(scene_number=7)
    report = dialogue_audio_quality_report(
        scene,
        "你到底瞒了我多久",
        duration=3.0,
        audio_path="missing_scene_007.mp3",
        profile={"emotion": "angry", "speed": 1.0, "source": "tts"},
    )

    assert report["status"] == "needs_review"
    assert "dialogue_audio_file" in report["dialogue_audio_quality_gate"]["missing"]
    assert report["repair_queue"][0]["action"] == "refine_dialogue_audio_delivery"


def test_dialogue_audio_quality_report_blocks_draft_silent_fallback(tmp_path):
    audio = tmp_path / "scene_008.mp3"
    audio.write_bytes(b"silent draft audio")
    scene = Mock(scene_number=8)
    report = dialogue_audio_quality_report(
        scene,
        "你为什么骗我",
        duration=3.0,
        audio_path=str(audio),
        profile={"emotion": "angry", "speed": 1.0, "source": "draft_silent_fallback", "is_draft": True},
    )

    gate = report["dialogue_audio_quality_gate"]
    assert report["status"] == "needs_review"
    assert gate["low"]["voice_delivery"]["score"] == 0
    assert report["repair_queue"][0]["action"] == "refine_dialogue_audio_delivery"


def test_dialogue_audio_quality_report_blocks_near_silent_signal(tmp_path, monkeypatch):
    audio = tmp_path / "scene_009.mp3"
    audio.write_bytes(b"audio")
    monkeypatch.setattr(audio_tasks, "_audio_signal_metrics", lambda *_args: {
        "audio_signal_status": "near_silent",
        "audio_silence_ratio": 1.0,
    })
    report = dialogue_audio_quality_report(
        Mock(scene_number=9),
        "你为什么骗我",
        duration=1.0,
        audio_path=str(audio),
        profile={"emotion": "angry", "speed": 1.0, "source": "tts"},
    )

    assert report["status"] == "needs_review"
    assert report["dialogue_audio_quality_gate"]["low"]["audio_signal"]["score"] == 0


def test_dialogue_audio_quality_report_accepts_measurable_signal(tmp_path, monkeypatch):
    audio = tmp_path / "scene_010.mp3"
    audio.write_bytes(b"audio")
    monkeypatch.setattr(audio_tasks, "_audio_signal_metrics", lambda *_args: {
        "audio_signal_status": "usable",
        "audio_silence_ratio": 0.1,
    })
    report = dialogue_audio_quality_report(
        Mock(scene_number=10),
        "你好",
        duration=1.0,
        audio_path=str(audio),
        profile={"emotion": "neutral", "speed": 1.0, "source": "tts"},
    )

    assert report["status"] == "passed"
    assert report["audio_signal"]["audio_signal_status"] == "usable"


def test_dialogue_audio_quality_report_rejects_clipped_signal(tmp_path, monkeypatch):
    audio = tmp_path / "scene_010_clip.mp3"
    audio.write_bytes(b"audio")
    monkeypatch.setattr(audio_tasks, "_audio_signal_metrics", lambda *_args: {
        "audio_signal_status": "usable",
        "audio_peak_db": 0.0,
        "audio_clipping_status": "clipped",
    })
    report = dialogue_audio_quality_report(
        Mock(scene_number=10),
        "你好",
        duration=1.0,
        audio_path=str(audio),
        profile={"emotion": "neutral", "speed": 1.0, "source": "tts"},
    )

    assert report["status"] == "needs_review"
    assert report["dialogue_audio_quality_gate"]["low"]["audio_clipping"]["score"] == 0


@pytest.mark.parametrize("duration", [float("nan"), float("inf"), -1.0, True, "1.0"])
def test_dialogue_audio_quality_report_rejects_invalid_duration(tmp_path, monkeypatch, duration):
    audio = tmp_path / "scene_invalid_duration.mp3"
    audio.write_bytes(b"audio")
    monkeypatch.setattr(audio_tasks, "_audio_signal_metrics", lambda *_args: {
        "audio_signal_status": "usable",
    })

    report = dialogue_audio_quality_report(
        Mock(scene_number=12),
        "你好",
        duration=duration,
        audio_path=str(audio),
        profile={"emotion": "neutral", "speed": 1.0, "source": "tts"},
    )

    assert report["status"] == "needs_review"
    assert "audio_duration" in report["dialogue_audio_quality_gate"]["missing"]


def test_dialogue_audio_quality_report_keeps_reported_and_measured_duration(tmp_path, monkeypatch):
    audio = tmp_path / "scene_011.mp3"
    audio.write_bytes(b"audio")
    monkeypatch.setattr(audio_tasks, "_audio_signal_metrics", lambda *_args: {
        "audio_signal_status": "usable",
    })
    report = dialogue_audio_quality_report(
        Mock(scene_number=11),
        "你好啊",
        duration=1.0,
        audio_path=str(audio),
        profile={"emotion": "neutral", "speed": 1.0, "source": "tts"},
        measured_duration=1.5,
        reported_duration=1.0,
    )

    assert report["status"] == "passed"
    assert report["duration"] == 1.5
    assert report["duration_reported"] == 1.0
    assert report["duration_measured"] == 1.5


def test_generate_audio_task_marks_draft_fallback_audio_for_repair(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ENABLE_DRAFT_MEDIA_FALLBACK", "true")
    monkeypatch.setattr(audio_tasks, "get_tts_service", lambda: (_ for _ in ()).throw(RuntimeError("tts unavailable")))

    class FakeDraftMediaService:
        def generate_silent_audio(self, text: str, output_path: str):
            path = tmp_path / output_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"silent draft audio")
            return str(path), 3.0

        def estimate_dialogue_duration(self, text: str) -> float:
            return 3.0

    monkeypatch.setattr(audio_tasks, "get_draft_media_service", lambda: FakeDraftMediaService())
    monkeypatch.setattr(audio_tasks, "_validate_audio_artifact", lambda actual, expected: 3.0)

    scene = Mock(id=8, project_id=3, scene_number=8, dialogue="你为什么骗我", character_name="hero",
                 shot_spec=None, audio_path=None, audio_duration=None, subtitle_path="old.srt")
    db = MagicMock()
    query = db.query.return_value.filter.return_value
    query.first.return_value = scene
    query.one_or_none.return_value = None
    query.with_for_update.return_value.first.return_value = scene
    query.update.return_value = 1

    def fake_get_db():
        yield db

    monkeypatch.setattr(audio_tasks, "get_db", fake_get_db)
    monkeypatch.setattr(audio_tasks.generate_audio_task, "update_state", Mock())

    result = audio_tasks.generate_audio_task.run(8, "你为什么骗我", "hero", 3, 4)
    report = audio_quality_report_path(tmp_path / result["audio_path"])
    quality = json.loads(report.read_text(encoding="utf-8"))

    assert result["quality_status"] == "needs_review"
    assert result["audio_profile"]["source"] == "draft_silent_fallback"
    assert quality["dialogue_audio_quality_gate"]["low"]["voice_delivery"]["score"] == 0
    db.commit.assert_called_once()


def test_audio_task_report_uses_actual_requested_delivery(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    audio = tmp_path / "voice.mp3"
    audio.write_bytes(b"synthetic fixture")
    scene = Mock(id=8, project_id=3, scene_number=8, dialogue="Why?!", character_name="hero",
                 shot_spec=None, audio_path=None, audio_duration=None, subtitle_path="old.srt")
    db = MagicMock()
    query = db.query.return_value.filter.return_value
    query.first.return_value = scene
    query.one_or_none.return_value = None
    query.with_for_update.return_value.first.return_value = scene
    query.update.return_value = 1
    monkeypatch.setattr(audio_tasks, "get_db", lambda: iter([db]))
    monkeypatch.setattr(audio_tasks.generate_audio_task, "update_state", Mock())
    monkeypatch.setattr(audio_tasks, "get_scene_audio_path", lambda *_: str(audio))
    monkeypatch.setattr(audio_tasks, "get_character_manager", lambda: Mock())
    monkeypatch.setattr(audio_tasks, "resolve_speaker_id", lambda *_: ("actor-1", "fixture"))
    monkeypatch.setattr(audio_tasks, "_validate_audio_artifact", lambda actual, expected: 2.0 if actual == expected else 0.0)
    monkeypatch.setattr(audio_tasks, "_audio_signal_metrics", lambda *_: {"audio_signal_status": "usable"})
    tts = Mock()
    def fake_speech(**kwargs):
        from pathlib import Path
        destination = Path(kwargs["output_path"])
        destination.write_bytes(b"synthetic fixture")
        return str(destination)
    tts.generate_speech.side_effect = fake_speech
    monkeypatch.setattr(audio_tasks, "get_tts_service", lambda: tts)
    result = audio_tasks.generate_audio_task.run(8, "Why?!", "hero", 3, 4, emotion="sad", speed=0.85)
    sent = tts.generate_speech.call_args.kwargs
    report = json.loads(audio_quality_report_path(result["audio_path"]).read_text(encoding="utf-8"))
    assert sent["emotion"] == result["audio_profile"]["emotion"] == report["audio_profile"]["emotion"] == "sad"
    assert sent["speed"] == result["audio_profile"]["speed"] == report["audio_profile"]["speed"] == 0.85
    assert report["audio_profile"]["delivery_control_source"] == {"emotion": "explicit_request", "speed": "explicit_request"}
    assert report["voice_identity"]["voice_id"] == sent["speaker"] == "actor-1"
    assert report["status"] == "passed"
    assert audio.read_bytes() == b"synthetic fixture"
    assert result["audio_path"] != str(audio)
    second = audio_tasks.generate_audio_task.run(8, "Why?!", "hero", 3, 4, emotion="happy", speed=1.1)
    assert second["audio_path"] not in {result["audio_path"], str(audio)}
    from pathlib import Path
    assert Path(result["audio_path"]).is_file()
    assert Path(second["audio_path"]).suffix == ".mp3"
    assert scene.audio_path == second["audio_path"]
    assert json.loads(audio_quality_report_path(result["audio_path"]).read_text(encoding="utf-8"))["audio_profile"]["emotion"] == "sad"
    assert json.loads(audio_quality_report_path(second["audio_path"]).read_text(encoding="utf-8"))["audio_profile"]["emotion"] == "happy"
    assert db.commit.call_count == 2
    current = scene.audio_path
    monkeypatch.setattr(audio_tasks, "_validate_audio_artifact", Mock(side_effect=ValueError("corrupt")))
    with pytest.raises(ValueError, match="corrupt"):
        audio_tasks.generate_audio_task.run(8, "Why?!", "hero", 3, 4)
    assert scene.audio_path == current
    assert Path(current).is_file()
    assert db.commit.call_count == 2


def test_dialogue_profile_uses_same_speaker_directed_emotion_only():
    spec = {"emotion": "开心", "character_states": [
        {"character_name": "A", "emotion": "失落"},
        {"character_name": "B", "emotion": "惊讶"},
    ]}
    assert dialogue_audio_profile("Why?!", shot_spec=spec, speaker="A")["emotion"] == "sad"
    assert dialogue_audio_profile("Why?!", shot_spec=spec, speaker="B")["emotion"] == "surprised"
    assert dialogue_audio_profile("Why?!", shot_spec=spec, speaker="C")["emotion"] == "neutral"
    assert dialogue_audio_profile("Why?!", shot_spec=spec, speaker="A")["reason"] == "shot_character_emotion"


def test_dialogue_profile_does_not_guess_unrecognised_or_ambiguous_state():
    spec = {"emotion": "开心", "character_states": [{"character_name": "A", "emotion": "克制"}]}
    assert dialogue_audio_profile("Why?!", shot_spec=spec, speaker="A")["emotion"] == "neutral"
    spec["character_states"] = [{"character_name": "A", "emotion": "惊讶"}, {"character_name": "A", "emotion": "失落"}]
    assert dialogue_audio_profile("Why?!", shot_spec=spec, speaker="A")["emotion"] == "neutral"


def test_audio_artifact_rejects_wrong_container_and_corruption(tmp_path):
    import shutil
    import subprocess
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("local ffmpeg/ffprobe required")
    mp3 = tmp_path / "real.mp3"
    wav = tmp_path / "real.wav"
    for path, codec in ((mp3, "libmp3lame"), (wav, "pcm_s16le")):
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono",
                        "-t", "0.2", "-c:a", codec, str(path)], check=True, timeout=10)
        assert audio_tasks._validate_audio_artifact(str(path), str(path)) > 0
    wrong = tmp_path / "wrong.mp3"
    wrong.write_bytes(wav.read_bytes())
    with pytest.raises(ValueError, match="format"):
        audio_tasks._validate_audio_artifact(str(wrong), str(wrong))
    corrupt = tmp_path / "corrupt.mp3"
    corrupt.write_bytes(b"not an audio file")
    with pytest.raises(subprocess.CalledProcessError):
        audio_tasks._validate_audio_artifact(str(corrupt), str(corrupt))
    with pytest.raises(ValueError, match="requested audio version"):
        audio_tasks._validate_audio_artifact(str(mp3), str(wav))
