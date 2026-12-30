"""Audio repair must replace the delivered dialogue, including native clips."""

import array
import hashlib
import json
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.tasks.composition_tasks import _composition_audio_plan, _dialogue_fingerprint, composition_input_signature
from src.services.video_composer import VideoComposer
from src.config import settings


def _scene(tmp_path, index):
    audio = tmp_path / f"{index}.wav"
    video = tmp_path / f"{index}.mp4"
    audio.write_bytes(b"approved dialogue")
    video.write_bytes(b"native video")
    return SimpleNamespace(id=index, scene_number=index, dialogue="Wait", character_name="hero",
                           audio_path=str(audio), video_path=str(video), subtitle_path=None, image_path=None)


def _approve(scene, profile="short_drama_repair"):
    from pathlib import Path

    audio = Path(scene.audio_path)
    report = {
        "status": "passed", "audio_path": str(audio),
        "audio_sha256": hashlib.sha256(audio.read_bytes()).hexdigest(),
        "dialogue_fingerprint": _dialogue_fingerprint(scene.dialogue),
        "speaker": scene.character_name,
        "audio_profile": {"profile": profile},
        "dialogue_audio_quality_gate": {"status": "passed"},
    }
    audio.with_suffix(".quality.json").write_text(json.dumps(report), encoding="utf-8")


def test_audio_plan_replaces_repaired_track_and_retains_other_native_tracks(tmp_path):
    scenes = [_scene(tmp_path, index) for index in (1, 2)]
    _approve(scenes[0])
    composer = Mock()
    composer._get_duration.return_value = 1.0
    composer.has_audio_stream.return_value = True

    preserve, segments = _composition_audio_plan(scenes, composer, True)

    assert preserve is False
    assert segments == [(scenes[0].audio_path, 1.0), (scenes[1].video_path, 1.0)]
    composer.has_audio_stream.assert_called_once_with(scenes[1].video_path)


def test_default_tts_reference_does_not_override_native_track(tmp_path):
    scene = _scene(tmp_path, 1)
    _approve(scene, "short_drama_default")
    composer = Mock()
    composer.has_audio_stream.return_value = True
    assert _composition_audio_plan([scene], composer, True) == (True, None)


@pytest.mark.parametrize("native", [True, False])
def test_all_repaired_shots_use_approved_dialogue_without_requiring_old_audio(tmp_path, native):
    scenes = [_scene(tmp_path, index) for index in (1, 2)]
    for scene in scenes:
        _approve(scene)
    composer = Mock()
    composer._get_duration.return_value = 1.0
    composer.has_audio_stream.return_value = False

    preserve, segments = _composition_audio_plan(scenes, composer, native)

    assert preserve is False
    assert segments == [(scene.audio_path, 1.0) for scene in scenes]
    composer.has_audio_stream.assert_not_called()


def test_untouched_native_shot_still_requires_its_audio_stream(tmp_path):
    scenes = [_scene(tmp_path, index) for index in (1, 2)]
    _approve(scenes[0])
    composer = Mock()
    composer._get_duration.return_value = 1.0
    composer.has_audio_stream.return_value = False

    with pytest.raises(ValueError, match="no audio stream"):
        _composition_audio_plan(scenes, composer, True)


@pytest.mark.parametrize("fault", ["stale", "too_long", "failed_gate"])
def test_repaired_audio_cannot_fall_back_to_old_native_dialogue(tmp_path, fault):
    from pathlib import Path

    scene = _scene(tmp_path, 1)
    _approve(scene)
    composer = Mock()
    composer._get_duration.side_effect = lambda path: 2.0 if fault == "too_long" and path == scene.audio_path else 1.0
    if fault == "stale":
        Path(scene.audio_path).write_bytes(b"changed unreviewed audio")
    if fault == "failed_gate":
        report_path = Path(scene.audio_path).with_suffix(".quality.json")
        report = json.loads(report_path.read_text())
        report["dialogue_audio_quality_gate"]["status"] = "needs_review"
        report_path.write_text(json.dumps(report))

    with pytest.raises(ValueError):
        _composition_audio_plan([scene], composer, True)


def test_audio_source_evidence_change_invalidates_composition_approval(tmp_path):
    scene = _scene(tmp_path, 1)
    project = SimpleNamespace(id=1, script="{}", outline="")
    _approve(scene, "short_drama_default")
    before = composition_input_signature(project, [scene])
    _approve(scene)
    assert composition_input_signature(project, [scene]) != before


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="requires FFmpeg")
def test_delivered_video_contains_repaired_dialogue_and_untouched_native_audio(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "GENERATION_WIDTH", 160)
    monkeypatch.setattr(settings, "GENERATION_HEIGHT", 96)
    monkeypatch.setattr(settings, "GENERATION_VIDEO_OUTPUT_FPS", 12)
    scenes = [_scene(tmp_path, index) for index in (1, 2)]
    for scene, frequency in zip(scenes, (440, 660)):
        subprocess.run([
            "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=160x96:r=12:d=1",
            "-f", "lavfi", "-i", f"sine=frequency={frequency}:duration=1",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", scene.video_path,
        ], check=True)
    subprocess.run([
        "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=880:duration=1", scenes[0].audio_path,
    ], check=True)
    _approve(scenes[0])
    composer = VideoComposer()
    preserve, segments = _composition_audio_plan(scenes, composer, True)
    joined = composer.concat_videos([scene.video_path for scene in scenes], str(tmp_path / "joined.mp4"), preserve_audio=preserve)
    audio = composer.compose_scene_audio(segments, str(tmp_path / "dialogue.wav"))
    final = composer.sync_audio_video(joined, audio, str(tmp_path / "final.mp4"))

    for start, expected in ((0.2, 880), (1.2, 660)):
        result = subprocess.run([
            "ffmpeg", "-v", "error", "-i", final, "-ss", str(start), "-t", "0.5",
            "-map", "0:a:0", "-ar", "8000", "-ac", "1", "-f", "s16le", "pipe:1",
        ], capture_output=True, check=True)
        samples = array.array("h", result.stdout)
        crossings = sum(a <= 0 < b for a, b in zip(samples, samples[1:]))
        assert crossings / (len(samples) / 8000) == pytest.approx(expected, abs=10)


def test_mixed_tts_and_verified_native_no_dialogue_retains_original_audio(tmp_path, monkeypatch):
    from pathlib import Path
    from src.tasks import composition_tasks
    talk, ambient = [_scene(tmp_path, index) for index in (1, 2)]
    _approve(talk, "short_drama_default")
    ambient.dialogue="无"
    ambient.audio_path=None
    video=Path(ambient.video_path)
    video.with_suffix(".provider.json").write_text(json.dumps({
        "native_audio_requested":True,"video_sha256":hashlib.sha256(video.read_bytes()).hexdigest()
    }))
    monkeypatch.setattr(composition_tasks,"video_candidate_metrics",lambda _: {
        "status":"available","audio_present":True,"audio_duration_delta_seconds":0.0,
        "audio_video_start_delta_seconds":0.0,"audio_signal_status":"usable","audio_clipping_status":"ok"
    })
    composer=Mock()
    composer._get_duration.return_value=1.0
    composer.has_audio_stream.return_value=True
    preserve,segments=_composition_audio_plan([talk,ambient],composer,False)
    assert preserve is False
    assert segments==[(talk.audio_path,1.0),(ambient.video_path,1.0)]


def test_mapped_actor_voice_passes_formal_gate(tmp_path,monkeypatch):
    from pathlib import Path
    from src.tasks.composition_tasks import _require_passed_scene_audio
    scene=_scene(tmp_path,1)
    _approve(scene)
    report_path=Path(scene.audio_path).with_suffix(".quality.json")
    report=json.loads(report_path.read_text())
    report.update({"speaker":"Mia","voice_identity":{
        "requested_speaker":"hero","voice_id":"Mia","speaker":"Mia","binding":"configured_character_voice_map"}})
    report_path.write_text(json.dumps(report))
    monkeypatch.setenv("TTS_SPEAKER_MAP_JSON",'{"hero":"Mia"}')
    _require_passed_scene_audio([scene])


@pytest.mark.parametrize("fault",["stale_hash","unrequested","near_silent","offset","duration","nan","unknown_start","trim"])
def test_mixed_no_dialogue_native_track_requires_positive_evidence(tmp_path,monkeypatch,fault):
    from pathlib import Path
    from src.tasks import composition_tasks
    talk,ambient=[_scene(tmp_path,index) for index in (1,2)]
    _approve(talk,"short_drama_default")
    ambient.dialogue="无";ambient.audio_path=None
    video=Path(ambient.video_path)
    video.with_suffix(".provider.json").write_text(json.dumps({
        "native_audio_requested":fault!="unrequested",
        "video_sha256":"wrong" if fault=="stale_hash" else hashlib.sha256(video.read_bytes()).hexdigest()}))
    metrics={"status":"available","audio_present":True,"audio_duration_delta_seconds":0.0,
             "audio_video_start_delta_seconds":0.0,"audio_signal_status":"usable","audio_clipping_status":"ok"}
    if fault=="near_silent": metrics["audio_signal_status"]="near_silent"
    if fault=="offset": metrics["audio_video_start_delta_seconds"]=99.0
    if fault=="duration": metrics["audio_duration_delta_seconds"]=99.0
    if fault=="nan": metrics["audio_duration_delta_seconds"]=float("nan")
    if fault=="unknown_start": metrics.pop("audio_video_start_delta_seconds")
    monkeypatch.setattr(composition_tasks,"video_candidate_metrics",lambda _:metrics)
    composer=Mock();composer._get_duration.return_value=1.0;composer.has_audio_stream.return_value=True
    durations={1:1.0,2:0.5 if fault=="trim" else 1.0}
    preserve,segments=_composition_audio_plan([talk,ambient],composer,False,durations)
    assert preserve is False and segments==[(talk.audio_path,1.0),(None,durations[2])]


@pytest.mark.parametrize("field,value",[("requested_speaker","another"),("voice_id","Dean"),("binding","character_asset_pack"),("speaker","Dean")])
def test_mapped_actor_wrong_identity_is_rejected(tmp_path,monkeypatch,field,value):
    from pathlib import Path
    from src.tasks.composition_tasks import _require_passed_scene_audio
    scene=_scene(tmp_path,1);_approve(scene)
    report_path=Path(scene.audio_path).with_suffix(".quality.json")
    report=json.loads(report_path.read_text())
    identity={"requested_speaker":"hero","voice_id":"Mia","speaker":"Mia","binding":"configured_character_voice_map"}
    identity[field]=value
    report.update({"speaker":"Mia","voice_identity":identity})
    report_path.write_text(json.dumps(report))
    monkeypatch.setenv("TTS_SPEAKER_MAP_JSON",'{"hero":"Mia"}')
    with pytest.raises(ValueError,match="voice binding"):_require_passed_scene_audio([scene])


def test_frozen_voice_overrides_mapping_and_signature_tracks_current_binding(tmp_path,monkeypatch):
    from pathlib import Path
    from src.tasks.composition_tasks import _require_passed_scene_audio
    scene=_scene(tmp_path,1);_approve(scene)
    scene.project_id=7
    scene.project=SimpleNamespace(characters=[SimpleNamespace(id=3,name="hero")])
    manager=Mock()
    manager.get_character_asset_pack.return_value={"status":"frozen","voice_profile":{"voice_id":"Mia"}}
    monkeypatch.setattr("src.services.character_service.get_character_manager",lambda:manager)
    monkeypatch.setenv("TTS_SPEAKER_MAP_JSON",'{"hero":"Dean"}')
    report_path=Path(scene.audio_path).with_suffix(".quality.json")
    report=json.loads(report_path.read_text())
    report.update({"speaker":"Mia","voice_identity":{"requested_speaker":"hero","voice_id":"Mia",
                   "speaker":"Mia","binding":"character_asset_pack"}})
    report_path.write_text(json.dumps(report))
    _require_passed_scene_audio([scene])
    project=SimpleNamespace(id=7,script="{}",outline="")
    before=composition_input_signature(project,[scene])
    manager.get_character_asset_pack.return_value={"status":"frozen","voice_profile":{"voice_id":"Chloe"}}
    with pytest.raises(ValueError,match="voice binding"):_require_passed_scene_audio([scene])
    assert composition_input_signature(project,[scene])!=before


def test_mixed_export_uses_one_track_per_shot_and_retains_verified_native(tmp_path,monkeypatch):
    from pathlib import Path
    monkeypatch.setattr(settings,"GENERATION_WIDTH",160)
    monkeypatch.setattr(settings,"GENERATION_HEIGHT",96)
    monkeypatch.setattr(settings,"GENERATION_VIDEO_OUTPUT_FPS",12)
    talk,ambient=[_scene(tmp_path,index) for index in (1,2)]
    for scene,frequency in ((talk,440),(ambient,660)):
        subprocess.run(["ffmpeg","-v","error","-y","-f","lavfi","-i","color=c=blue:s=160x96:r=12:d=1",
                        "-f","lavfi","-i",f"sine=frequency={frequency}:duration=1","-c:v","libx264",
                        "-pix_fmt","yuv420p","-c:a","aac","-shortest",scene.video_path],check=True,timeout=15)
        video=Path(scene.video_path)
        video.with_suffix(".provider.json").write_text(json.dumps({"native_audio_requested":True,
            "video_sha256":hashlib.sha256(video.read_bytes()).hexdigest()}))
    subprocess.run(["ffmpeg","-v","error","-y","-f","lavfi","-i","sine=frequency=880:duration=1",talk.audio_path],check=True,timeout=10)
    _approve(talk,"short_drama_default");ambient.dialogue="无";ambient.audio_path=None
    composer=VideoComposer()
    preserve,segments=_composition_audio_plan([talk,ambient],composer,False)
    assert preserve is False and segments[0][0]==talk.audio_path and segments[1][0]==ambient.video_path
    joined=composer.concat_videos([talk.video_path,ambient.video_path],str(tmp_path/"joined.mp4"),preserve_audio=preserve)
    audio=composer.compose_scene_audio(segments,str(tmp_path/"dialogue.wav"))
    final=composer.sync_audio_video(joined,audio,str(tmp_path/"final.mp4"))
    for start,expected in ((0.2,880),(1.2,660)):
        result=subprocess.run(["ffmpeg","-v","error","-i",final,"-ss",str(start),"-t","0.5","-map","0:a:0",
            "-ar","8000","-ac","1","-f","s16le","pipe:1"],capture_output=True,check=True,timeout=10)
        samples=array.array("h",result.stdout)
        crossings=sum(a<=0<b for a,b in zip(samples,samples[1:]))
        assert crossings/(len(samples)/8000)==pytest.approx(expected,abs=10)


def test_paired_subtitle_must_match_current_audio_version(tmp_path):
    from pathlib import Path
    from src.tasks.composition_tasks import _require_scene_subtitles
    from src.utils.media_quality_paths import subtitle_quality_report_path
    scene=_scene(tmp_path,1)
    srt=tmp_path/"scene.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nWait\n",encoding="utf-8")
    scene.subtitle_path=str(srt)
    audio=Path(scene.audio_path)
    quality={"status":"passed","expected_text":scene.dialogue,"subtitle_sha256":hashlib.sha256(srt.read_bytes()).hexdigest(),
             "source_audio_sha256":hashlib.sha256(audio.read_bytes()).hexdigest(),"total_duration_seconds":1.0}
    subtitle_quality_report_path(srt).write_text(json.dumps(quality))
    _require_scene_subtitles([scene])
    audio.write_bytes(b"different audio same dialogue")
    with pytest.raises(ValueError,match="different dialogue audio"):_require_scene_subtitles([scene])


def _approved_pair(tmp_path):
    from pathlib import Path
    from src.utils.media_quality_paths import subtitle_quality_report_path

    scene = _scene(tmp_path, 1)
    scene.audio_duration = 1.0
    scene.video_path = None
    _approve(scene)
    audio_path = Path(scene.audio_path).with_suffix(".quality.json")
    audio = json.loads(audio_path.read_text())
    audio.update(repair_task_id=7, audio_signal={"audio_signal_status": "usable"})
    audio_path.write_text(json.dumps(audio))
    srt = tmp_path / "shot.srt"
    scene.subtitle_path = str(srt)
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nWait")
    subtitle_path = subtitle_quality_report_path(srt)
    subtitle = {"status": "passed", "expected_text": scene.dialogue, "repair_task_id": 7,
                "source_audio_sha256": audio["audio_sha256"], "subtitle_sha256": hashlib.sha256(srt.read_bytes()).hexdigest()}
    subtitle_path.write_text(json.dumps(subtitle))
    return scene, audio_path, subtitle_path


@pytest.mark.parametrize("fault", ["missing_audio_report", "bad_audio_json", "missing_audio", "missing_subtitle",
                                   "bad_subtitle_json", "other_task", "bool_id", "missing_binding", "wrong_profile"])
@pytest.mark.parametrize("native", [True, False])
def test_incomplete_repair_cannot_revert_to_old_soundtrack(tmp_path, fault, native):
    scene, audio_path, subtitle_path = _approved_pair(tmp_path)
    scene.video_path = str(tmp_path / "1.mp4")
    composer = Mock()
    composer.has_audio_stream.return_value = True
    composer._get_duration.return_value = 1.0
    assert _composition_audio_plan([scene], composer, native) == (False, [(scene.audio_path, 1.0)])
    if fault == "missing_audio_report":
        audio_path.unlink()
    elif fault == "bad_audio_json":
        audio_path.write_text("[]")
    elif fault == "missing_audio":
        scene.audio_path = None
    elif fault == "missing_subtitle":
        subtitle_path.unlink()
    elif fault == "bad_subtitle_json":
        subtitle_path.write_text("corrupt")
    elif fault == "wrong_profile":
        audio = json.loads(audio_path.read_text())
        audio["audio_profile"]["profile"] = "short_drama_default"
        audio_path.write_text(json.dumps(audio))
    else:
        subtitle = json.loads(subtitle_path.read_text())
        if fault == "missing_binding":
            subtitle.pop("source_audio_sha256")
        else:
            subtitle["repair_task_id"] = True if fault == "bool_id" else 99
        subtitle_path.write_text(json.dumps(subtitle))
    with pytest.raises(ValueError):
        _composition_audio_plan([scene], composer, native)


@pytest.mark.parametrize("fault", ["gate_low", "gate_missing", "near_silent", "clipped", "draft", "failed_report"])
def test_composer_and_audit_reject_self_contradictory_dialogue_evidence(tmp_path, fault):
    from src.services.dialogue_delivery_audit import DialogueDeliveryAuditService
    from src.tasks.composition_tasks import _require_passed_scene_audio

    scene, audio_path, _ = _approved_pair(tmp_path)
    audit = DialogueDeliveryAuditService()
    assert audit.audit([scene]).status == "passed"
    _require_passed_scene_audio([scene])
    report = json.loads(audio_path.read_text())
    if fault.startswith("gate_"):
        report["dialogue_audio_quality_gate"][fault[5:]] = ["voice_delivery"]
    elif fault == "draft":
        report["audio_profile"]["is_draft"] = True
    elif fault == "near_silent":
        report["audio_signal"]["audio_signal_status"] = fault
    elif fault == "failed_report":
        report["status"] = "failed"
    else:
        report["audio_signal"]["audio_clipping_status"] = "clipped"
    audio_path.write_text(json.dumps(report))
    with pytest.raises(ValueError):
        _require_passed_scene_audio([scene])
    assert audit.audit([scene]).status == "needs_review"


@pytest.mark.parametrize("direction", ["悲伤", None, "克制"])
def test_reused_audio_must_follow_current_speaker_direction_only(tmp_path, direction):
    from src.services.dialogue_delivery_audit import DialogueDeliveryAuditService
    from src.tasks.composition_tasks import _require_passed_scene_audio

    scene, audio_path, _ = _approved_pair(tmp_path)
    scene.shot_spec = {"character_states": [{"character_name": "hero", "emotion": "愤怒"},
                                            {"character_name": "other", "emotion": "悲伤"}]}
    report = json.loads(audio_path.read_text())
    profile = report["audio_profile"]
    profile.update(emotion="angry", reason="shot_character_emotion",
                   delivery_control_source={"emotion": "inferred", "speed": "inferred"})
    audio_path.write_text(json.dumps(report))
    _require_passed_scene_audio([scene])
    original = composition_input_signature(SimpleNamespace(id=1), [scene])
    scene.shot_spec["character_states"][1]["emotion"] = "开心"
    _require_passed_scene_audio([scene])
    scene.shot_spec["character_states"][0]["emotion"] = direction
    assert composition_input_signature(SimpleNamespace(id=1), [scene]) != original
    with pytest.raises(ValueError, match="direction"):
        _require_passed_scene_audio([scene])
    assert DialogueDeliveryAuditService().audit([scene]).status == "needs_review"
    profile["delivery_control_source"]["emotion"] = "explicit_request"
    audio_path.write_text(json.dumps(report))
    _require_passed_scene_audio([scene])
    assert DialogueDeliveryAuditService().audit([scene]).status == "passed"


def test_unmapped_provider_cue_is_rechecked_when_it_was_sent(tmp_path):
    from src.tasks.composition_tasks import _require_passed_scene_audio

    scene, audio_path, _ = _approved_pair(tmp_path)
    scene.shot_spec = {"character_states": [{"character_name": "hero", "emotion": "强忍悲伤"}]}
    report = json.loads(audio_path.read_text())
    report["audio_profile"].update(emotion="neutral", speed=1.0, provider_receipt={
        "director_cue": "强忍悲伤", "voice_id": "hero", "audio_sha256": report["audio_sha256"],
        "requested_emotion": "neutral", "requested_speed": 1.0,
    })
    audio_path.write_text(json.dumps(report))
    _require_passed_scene_audio([scene])
    scene.shot_spec["character_states"][0]["emotion"] = "轻声呢喃"
    with pytest.raises(ValueError, match="direction"):
        _require_passed_scene_audio([scene])


@pytest.mark.parametrize("text", ["Wrong", "Wait\n\n2\ninvalid"])
def test_delivery_audit_checks_actual_subtitles_even_if_hash_was_updated(tmp_path, text):
    from pathlib import Path
    from src.services.dialogue_delivery_audit import DialogueDeliveryAuditService

    scene, _, subtitle_report = _approved_pair(tmp_path)
    srt = Path(scene.subtitle_path)
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\n" + text)
    quality = json.loads(subtitle_report.read_text())
    quality["subtitle_sha256"] = hashlib.sha256(srt.read_bytes()).hexdigest()
    subtitle_report.write_text(json.dumps(quality))
    assert DialogueDeliveryAuditService().audit([scene]).status == "needs_review"
