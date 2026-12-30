"""Audio generation Celery tasks."""

import json
import hashlib
import math
import subprocess
from pathlib import Path
from uuid import uuid4

from sqlalchemy.exc import MultipleResultsFound

from src.database.database import get_db
from src.database.models import Character, Scene
from src.services.draft_media_service import draft_fallback_enabled, get_draft_media_service
from src.services.dialogue_repair import (
    already_published, dialogue_snapshot, lock_dialogue_scene, prepare_repair_subtitle,
    require_current_dialogue, verify_dialogue_subtitle,
)
from src.services.generation_review import file_hash, write_report
from celery.exceptions import Ignore
from src.services.character_service import get_character_manager
from src.services.repair_queue import attach_repair_queue
from src.services.shot_complexity_service import NO_DIALOGUE_MARKERS
from src.services.tts_service import get_tts_service, resolve_speaker_id
from src.services import mimo_tts
from src.services.video_quality_metrics import _audio_signal_metrics
from src.tasks.celery_app import celery_app
from src.utils.logger import get_logger
from src.utils.storage import get_scene_audio_path
from src.utils.media_publication import remove_temporary_file
from src.utils.media_quality_paths import audio_quality_report_path, subtitle_quality_report_path

logger = get_logger(__name__)


EMOTION_KEYWORDS = (
    ("angry", ("怒", "气", "恨", "滚", "骗", "背叛", "凭什么", "混蛋", "闭嘴")),
    ("sad", ("哭", "泪", "痛", "伤心", "失望", "离开", "不要走", "对不起")),
    ("fearful", ("怕", "别过来", "救命", "危险", "完了", "怎么办")),
    ("surprised", ("什么", "怎么会", "不可能", "竟然", "真的")),
    ("happy", ("开心", "太好了", "终于", "谢谢", "喜欢")),
)

PERSONALITY_CUES = (
    ("angry", ("暴躁", "强势", "攻击性", "易怒", "冷酷")),
    ("sad", ("忧郁", "敏感", "脆弱", "悲观", "孤独")),
    ("fearful", ("胆小", "谨慎", "怯懦", "不安", "紧张")),
    ("happy", ("开朗", "乐观", "活泼", "热情", "爽朗")),
)


def has_spoken_dialogue(text: str | None) -> bool:
    if not text:
        return False
    return text.strip().lower() not in NO_DIALOGUE_MARKERS


def _speaker_shot_cue(shot_spec: object, speaker: str | None) -> str | None:
    """Read only the named speaker's unique state; never another actor or global mood."""
    if not isinstance(shot_spec, dict) or not isinstance(speaker, str) or not speaker.strip():
        return None
    states = shot_spec.get("character_states")
    if not isinstance(states, list):
        return None
    matched = [state for state in states if isinstance(state, dict)
               and state.get("character_name") == speaker.strip()]
    if len(matched) != 1:
        return None
    value = matched[0].get("emotion")
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        return None
    return value.strip()


def _speaker_shot_emotion(shot_spec: object, speaker: str | None) -> str | None:
    value = _speaker_shot_cue(shot_spec, speaker)
    if value is None:
        return None
    # Reuse only emotion values the existing adapter already requests.
    mapping = {
        "angry": "angry", "愤怒": "angry", "生气": "angry",
        "sad": "sad", "悲伤": "sad", "失落": "sad",
        "fearful": "fearful", "恐惧": "fearful", "害怕": "fearful",
        "surprised": "surprised", "惊讶": "surprised", "震惊": "surprised",
        "happy": "happy", "开心": "happy", "喜悦": "happy",
        "neutral": "neutral", "平静": "neutral",
    }
    return mapping.get(value.strip().lower())


def dialogue_audio_profile(
    text: str | None,
    repair_action: str | None = None,
    personality: str | None = None,
    shot_spec: object = None,
    speaker: str | None = None,
) -> dict[str, object]:
    """Return TTS controls from both the character bible and the current line."""
    normalized = (text or "").strip()
    personality_text = (personality or "").strip().lower()
    emotion = "neutral"
    reason = "default_dialogue"
    personality_influence = "none"
    for candidate, keywords in EMOTION_KEYWORDS:
        if any(keyword in normalized for keyword in keywords):
            emotion = candidate
            reason = f"keyword_{candidate}"
            break
    directed_emotion = _speaker_shot_emotion(shot_spec, speaker)
    if directed_emotion is not None:
        emotion = directed_emotion
        reason = "shot_character_emotion"
    if emotion == "neutral" and directed_emotion is None:
        for candidate, keywords in PERSONALITY_CUES:
            if any(keyword.lower() in personality_text for keyword in keywords):
                emotion = candidate
                reason = f"personality_{candidate}"
                personality_influence = candidate
                break

    punctuation_count = sum(normalized.count(mark) for mark in "！？!?")
    short_line = 0 < len(normalized) <= 12
    long_line = len(normalized) >= 42
    speed = 1.0
    if any(term in personality_text for term in ("冷静", "克制", "沉稳", "内敛", "calm", "restrained")):
        speed = 0.96
        if personality_influence == "none":
            personality_influence = "restrained_pacing"
    elif any(term in personality_text for term in ("急躁", "冲动", "直接", "energetic", "impulsive")):
        speed = 1.04
        if personality_influence == "none":
            personality_influence = "energetic_pacing"
    if punctuation_count >= 2 or short_line:
        speed = 0.92
    if long_line:
        speed = 1.08

    if repair_action == "refine_dialogue_audio_delivery":
        if emotion == "neutral" and directed_emotion is None:
            emotion = "angry" if any(term in normalized for term in ("为什么", "到底", "骗", "不许")) else "surprised"
            reason = "repair_forced_emotion"
        speed = min(1.12, max(0.88, speed))
        return {
            "emotion": emotion,
            "speed": speed,
            "profile": "short_drama_repair",
            "source": "tts",
            "reason": reason,
            "personality_influence": personality_influence,
        }

    return {
        "emotion": emotion,
        "speed": speed,
        "profile": "short_drama_default",
        "source": "tts",
        "reason": reason,
        "personality_influence": personality_influence,
    }


def dialogue_audio_quality_report(
    scene: Scene,
    text: str | None,
    duration: float | None,
    audio_path: str | None,
    profile: dict[str, object],
    speaker: str | None = None,
    measured_duration: float | None = None,
    reported_duration: float | None = None,
) -> dict[str, object]:
    reported_duration_value = duration if reported_duration is None else reported_duration
    if measured_duration is not None:
        duration = measured_duration
    low: dict[str, dict[str, object]] = {}
    missing: list[str] = []
    audio_signal: dict[str, object] = {}
    if has_spoken_dialogue(text):
        if not audio_path:
            missing.append("dialogue_audio_present")
        elif not Path(str(audio_path)).is_file():
            missing.append("dialogue_audio_file")
        if not _valid_positive_duration(duration):
            missing.append("audio_duration")
        else:
            if audio_path and Path(str(audio_path)).is_file():
                audio_signal = _audio_signal_metrics(Path(str(audio_path)), float(duration))
                signal_status = audio_signal.get("audio_signal_status")
                if signal_status == "near_silent":
                    low["audio_signal"] = {
                        "score": 0,
                        "evidence": "dialogue audio signal is near-silent",
                        "scene_number": scene.scene_number,
                    }
                elif signal_status != "usable":
                    missing.append("audio_signal")
                if audio_signal.get("audio_clipping_status") == "clipped":
                    low["audio_clipping"] = {
                        "score": 0,
                        "evidence": "dialogue audio peak reaches digital full scale and may be audibly clipped",
                        "scene_number": scene.scene_number,
                    }
            char_count = max(1, len("".join((text or "").split())))
            chars_per_second = char_count / duration
            if chars_per_second < 1.2 or chars_per_second > 8.5:
                low["speech_pacing"] = {
                    "score": 2,
                    "evidence": f"dialogue audio speech_pacing out of range: {chars_per_second:.2f} chars/sec",
                    "scene_number": scene.scene_number,
                }
        if profile.get("emotion") == "neutral" and any(mark in (text or "") for mark in "！？!?"):
            low["tts_emotion_match"] = {
                "score": 2,
                "evidence": "dialogue audio tts_emotion_match is neutral on an emotional short-drama line",
                "scene_number": scene.scene_number,
            }
        if profile.get("source") == "draft_silent_fallback" or profile.get("is_draft") is True:
            low["voice_delivery"] = {
                "score": 0,
                "evidence": "dialogue audio is a silent draft fallback and cannot satisfy production voice delivery",
                "scene_number": scene.scene_number,
            }
    gate = {
        "status": "needs_review" if low or missing else "passed",
        "low": low,
        "missing": missing,
    }
    report = {
        "status": gate["status"],
        "stage": "audio",
        "scene": {"scene_number": scene.scene_number},
        "audio_path": audio_path,
        "audio_sha256": (
            hashlib.sha256(Path(str(audio_path)).read_bytes()).hexdigest()
            if audio_path and Path(str(audio_path)).is_file()
            else None
        ),
        "dialogue_fingerprint": hashlib.sha256(
            " ".join((text or "").split()).encode("utf-8")
        ).hexdigest(),
        "duration": duration or 0.0,
        "duration_reported": reported_duration_value or 0.0,
        "duration_measured": measured_duration if measured_duration is not None else duration or 0.0,
        "audio_signal": audio_signal,
        "speaker": str(speaker or "default").strip() or "default",
        "voice_identity": {
            "speaker": str(speaker or "default").strip() or "default",
            "voice_id": str(profile.get("voice_id") or speaker or "default").strip() or "default",
            "binding": str(profile.get("voice_source") or "scene_character_name"),
            "requested_speaker": str(profile.get("requested_speaker") or speaker or "default").strip() or "default",
        },
        "audio_profile": profile,
        "dialogue_audio_quality_gate": gate,
    }
    return attach_repair_queue(report, "audio")


def _valid_positive_duration(value) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and float(value) > 0
    )


def _validate_audio_artifact(result_path: str, expected_path: str) -> float:
    """Require the owned version, actual format, one audio stream and full decode."""
    path = Path(result_path)
    if path.resolve() != Path(expected_path).resolve() or not path.is_file():
        raise ValueError("TTS did not return the requested audio version")
    expected = {".mp3": ("mp3", "mp3"), ".wav": ("wav", "pcm_s16le")}
    format_name, codec = expected[path.suffix.lower()]
    raw = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_type,codec_name:format=format_name,duration", "-of", "json", str(path)],
        capture_output=True, text=True, check=True, timeout=15,
    )
    metadata = json.loads(raw.stdout)
    streams = metadata.get("streams") or []
    fmt = metadata.get("format") or {}
    if (len(streams) != 1 or streams[0].get("codec_type") != "audio"
            or streams[0].get("codec_name") != codec or fmt.get("format_name") != format_name):
        raise ValueError("Generated audio format does not match the requested version")
    duration = float(fmt.get("duration") or 0)
    if not _valid_positive_duration(duration):
        raise ValueError("Generated audio duration is invalid")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-xerror", "-i", str(path), "-map", "0:a:0", "-f", "null", "-"],
        capture_output=True, check=True, timeout=90,
    )
    return duration


def _character_voice_inputs(db, project_id, speaker):
    try:
        character = db.query(Character).filter(
            Character.project_id == project_id,
            Character.name == (str(speaker or "default").strip() or "default"),
        ).one_or_none()
    except MultipleResultsFound as exc:
        raise ValueError("Ambiguous current character voice identity") from exc
    voice_profile = {}
    if character:
        asset_pack = get_character_manager().get_character_asset_pack(character.id, project_id)
        if isinstance(asset_pack, dict) and asset_pack.get("status") == "frozen":
            voice_profile = asset_pack.get("voice_profile") or {}
    personality = getattr(character, "personality", None) if character else None
    return voice_profile, personality if isinstance(personality, str) else None


@celery_app.task(bind=True, name="generate_audio")
def generate_audio_task(
    self,
    scene_id: int,
    text: str,
    speaker: str,
    project_id: int,
    task_id: int,
    **kwargs,
):
    """Generate narration/dialogue audio for one scene."""
    logger.info("Start audio generation: scene_id={}, text_len={}", scene_id, len(text or ""))
    self.update_state(state="PROGRESS", meta={"current": 0, "total": 100, "step": "audio_generation"})

    db = next(get_db())
    candidates = []
    try:
        scene = db.query(Scene).filter(Scene.id == scene_id).first()
        if not scene or scene.project_id != project_id:
            raise ValueError(f"Scene not found: {scene_id}")

        repair = kwargs.get("repair_action") == "refine_dialogue_audio_delivery"
        if repair and kwargs.get("joint_dialogue_repair") is not True:
            raise ValueError("Legacy dialogue repair must be requeued by the updated scheduler")
        require_current_dialogue(db, project_id, task_id)
        if ((scene.dialogue or "") != (text or "")
                or (scene.character_name or "default").strip() != (speaker or "default").strip()):
            raise ValueError("Dialogue inputs changed; please requeue")
        if repair and already_published(scene, task_id):
            raise Ignore("Dialogue repair pair already published")
        expected = dialogue_snapshot(scene)
        if not has_spoken_dialogue(text):
            if repair:
                raise ValueError("Dialogue repair has no spoken dialogue")
            scene = lock_dialogue_scene(db, project_id, scene_id, task_id, expected)
            scene.subtitle_path = None
            scene.audio_path = None
            scene.audio_duration = 0.0
            db.commit()
            return {"scene_id": scene_id, "audio_path": None, "duration": 0.0, "status": "skipped"}

        # A repaired scene must get a fresh media URL and must not overwrite
        # the previously reviewed bytes. The TTS adapter requests MP3; draft
        # silence is separately written as PCM WAV.
        base_audio_path = Path(get_scene_audio_path(project_id, scene_id))
        versioned_audio = base_audio_path.with_name(f"{base_audio_path.stem}_{uuid4().hex}")
        mp3 = versioned_audio.with_suffix(".mp3")
        # Only remove versions reserved by this attempt. An adapter can return
        # an unexpected path, which may be an existing project asset.
        owned = [mp3, versioned_audio.with_suffix(".wav"), mimo_tts.receipt_path(mp3),
                 audio_quality_report_path(mp3)]
        if any(path.exists() or path.is_symlink() for path in owned):
            raise FileExistsError("Dialogue recording version already exists")
        candidates.extend(owned)
        audio_path = str(mp3)
        self.update_state(state="PROGRESS", meta={"current": 50, "total": 100, "step": "tts_generation"})
        voice_profile, character_personality = _character_voice_inputs(db, project_id, speaker)
        profile = dialogue_audio_profile(
            text,
            kwargs.get("repair_action"),
            character_personality,
            shot_spec=getattr(scene, "shot_spec", None),
            speaker=speaker,
        )
        resolved_speaker, voice_source = resolve_speaker_id(speaker, voice_profile)
        profile = {
            **profile,
            # Report exactly the controls sent to TTS, not only the inferred
            # defaults. Requested controls do not prove acoustic delivery.
            "emotion": kwargs.get("emotion", profile["emotion"]),
            "speed": kwargs.get("speed", profile["speed"]),
            "delivery_control_source": {
                "emotion": "explicit_request" if "emotion" in kwargs else "inferred",
                "speed": "explicit_request" if "speed" in kwargs else "inferred",
            },
            "voice_id": resolved_speaker,
            "voice_source": voice_source,
            "requested_speaker": str(speaker or "default").strip() or "default",
        }

        official_requested = False
        director_cue = None
        try:
            service = get_tts_service()
            official_requested = getattr(service, "protocol", None) == mimo_tts.PROTOCOL
            # Do not send a conflicting old shot direction when the caller
            # explicitly supplies an emotion or speed override.
            if official_requested and "emotion" not in kwargs and "speed" not in kwargs:
                director_cue = _speaker_shot_cue(getattr(scene, "shot_spec", None), speaker)
            generated = service.generate_speech(
                text=text,
                output_path=audio_path,
                speaker=resolved_speaker,
                emotion=profile["emotion"],
                speed=profile["speed"],
                **({"director_cue": director_cue} if official_requested else {}),
            )
            if isinstance(generated, tuple):
                result_path, duration = generated
            else:
                result_path = generated
                duration = None
        except Exception as exc:
            if not draft_fallback_enabled():
                raise
            logger.warning("Real TTS failed; using draft silent audio: scene_id={}, error={}", scene_id, exc)
            result_path, duration = get_draft_media_service().generate_silent_audio(
                text=text,
                output_path=str(versioned_audio.with_suffix(".wav")),
            )
            profile = {
                **profile,
                "source": "draft_silent_fallback",
                "is_draft": True,
                "fallback_error": str(exc),
            }

        expected_path = str(versioned_audio.with_suffix(".wav")) if profile.get("is_draft") else audio_path
        if Path(result_path).resolve() != Path(expected_path).resolve() or Path(expected_path).is_symlink():
            raise ValueError("TTS did not return the requested audio version")
        digest = file_hash(Path(expected_path))
        measured_duration = _validate_audio_artifact(result_path, expected_path)
        reported_duration = duration if duration is not None else measured_duration
        duration = measured_duration
        if official_requested and not profile.get("is_draft"):
            profile["provider_receipt"] = mimo_tts.verify_receipt(
                result_path, text, resolved_speaker, profile["emotion"], profile["speed"], director_cue,
            )

        report = dialogue_audio_quality_report(
            scene,
            text,
            duration,
            result_path,
            profile,
            speaker=resolved_speaker,
            measured_duration=measured_duration,
            reported_duration=reported_duration,
        )
        if report["audio_sha256"] != digest:
            raise ValueError("Dialogue recording changed during inspection")
        paired_subtitle = None
        if repair:
            report["repair_task_id"] = task_id
            paired_subtitle, subtitle_report = prepare_repair_subtitle(scene, task_id, result_path, report)
            candidates.extend([Path(paired_subtitle), subtitle_quality_report_path(paired_subtitle)])
        elif scene.audio_path and report["status"] != "passed":
            raise ValueError("Dialogue audio did not pass review; previous recording retained")

        report_path = audio_quality_report_path(result_path)
        write_report(report_path, report)
        scene = lock_dialogue_scene(db, project_id, scene_id, task_id, expected)
        current_voice, current_personality = _character_voice_inputs(db, project_id, speaker)
        if (resolve_speaker_id(speaker, current_voice) != (resolved_speaker, voice_source)
                or current_personality != character_personality):
            raise ValueError("Dialogue voice binding changed")
        if (file_hash(Path(result_path)) != digest
                or json.loads(report_path.read_text(encoding="utf-8")) != report):
            raise ValueError("Dialogue recording or review changed before publication")
        if repair:
            verify_dialogue_subtitle(paired_subtitle, subtitle_report, result_path)
        scene.audio_path = result_path
        scene.audio_duration = duration
        scene.subtitle_path = paired_subtitle
        db.commit()
        candidates.clear()

        logger.info("Audio generation completed: scene_id={}, path={}, duration={}", scene_id, result_path, duration)
        return {
            "scene_id": scene_id,
            "audio_path": result_path,
            "duration": duration,
            "status": "completed",
            "audio_profile": profile,
            "quality_status": report["status"],
        }
    except Exception as exc:
        logger.error("Audio generation failed: scene_id={}, error={}", scene_id, exc)
        raise
    finally:
        db.close()
        for candidate in candidates:
            remove_temporary_file(candidate)
