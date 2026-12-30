"""Resolve the current character voice identity for composition/audit."""
import math

from src.services.tts_service import resolve_speaker_id


def speaker_shot_cue(shot_spec: object, speaker: str | None) -> str | None:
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


def speaker_shot_emotion(shot_spec: object, speaker: str | None) -> str | None:
    value = speaker_shot_cue(shot_spec, speaker)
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


def expected_voice_binding(scene):
    name = getattr(scene, "character_name", None)
    name = name.strip() if isinstance(name, str) and name.strip() else "default"
    profile = None
    characters = getattr(getattr(scene, "project", None), "characters", None)
    if isinstance(characters, (list, tuple)):
        matches = [character for character in characters if character.name == name]
        if len(matches) > 1:
            raise ValueError("Ambiguous current character voice identity")
        if matches:
            from src.services.character_service import get_character_manager
            pack = get_character_manager().get_character_asset_pack(matches[0].id, scene.project_id)
            if isinstance(pack, dict) and pack.get("status") == "frozen":
                profile = pack.get("voice_profile")
    voice_id, source = resolve_speaker_id(name, profile)
    return name, voice_id, source


def delivery_evidence_error(report):
    """Contradictory recorded evidence always outweighs an aggregate pass."""
    if report.get("status", "passed") != "passed":
        return "audio quality status is not passed"
    gate = report.get("dialogue_audio_quality_gate")
    if not isinstance(gate, dict):
        return "missing dialogue audio quality gate"
    if gate.get("status") != "passed" or gate.get("low", {}) != {} or gate.get("missing", []) != []:
        return "dialogue audio quality gate failed"
    profile = report.get("audio_profile", {})
    if not isinstance(profile, dict) or profile.get("is_draft") or profile.get("source") == "draft_silent_fallback":
        return "draft or invalid dialogue audio profile"
    if "audio_signal" in report or report.get("stage") == "audio":
        signal = report.get("audio_signal")
        if (not isinstance(signal, dict) or signal.get("audio_signal_status") != "usable"
                or signal.get("audio_clipping_status") == "clipped"):
            return "unusable or clipped dialogue audio signal"
    for key in ("duration", "duration_measured"):
        if key in report:
            value = report[key]
            if type(value) not in (float, int) or not 0 < value < math.inf:
                return "invalid dialogue audio duration"
    return None


def direction_error(scene, report):
    profile = report.get("audio_profile", {})
    if not isinstance(profile, dict):
        return "invalid audio delivery profile"
    controls = profile.get("delivery_control_source", {})
    if not isinstance(controls, dict):
        return "invalid audio direction source"
    speaker = getattr(scene, "character_name", None)
    spec = getattr(scene, "shot_spec", None)
    # An explicit emotion supersedes the inferred state. A speed-only
    # override still uses the inferred emotion but omits the provider cue.
    if controls.get("emotion") != "explicit_request":
        expected = speaker_shot_emotion(spec, speaker)
        directed = profile.get("reason") == "shot_character_emotion"
        if (directed and expected is None) or (expected and profile.get("emotion") != expected):
            return "audio direction no longer matches the speaking character"
    if "provider_receipt" in profile:
        receipt = profile["provider_receipt"]
        cue = None if "explicit_request" in controls.values() else speaker_shot_cue(spec, speaker)
        if (not isinstance(receipt, dict) or receipt.get("director_cue") != cue
                or receipt.get("audio_sha256") != report.get("audio_sha256")
                or receipt.get("requested_emotion") != profile.get("emotion")
                or receipt.get("requested_speed") != profile.get("speed")
                or receipt.get("voice_id") != report.get("speaker")):
            return "audio direction or provider receipt no longer matches this take"
    return None


def voice_binding_error(scene, report):
    try:
        name, voice_id, source = expected_voice_binding(scene)
    except (ValueError, OSError, TypeError, AttributeError):
        return "current character voice binding is unavailable"
    error = direction_error(scene, report)
    if error:
        return error
    identity = report.get("voice_identity")
    if isinstance(identity, dict):
        if (identity.get("requested_speaker") == name and identity.get("voice_id") == voice_id
                and identity.get("speaker") == voice_id and identity.get("binding") == source
                and report.get("speaker") == voice_id):
            return None
    elif identity is None and source == "scene_character_name" and voice_id == name:
        # Legacy unmapped reports may attest the character name directly.
        # Do not use such reports to prove an explicit mapped/frozen voice.
        if report.get("speaker") == name or (name == "default" and report.get("speaker") is None):
            return None
    return f"audio voice binding does not match current character {name!r} and configured voice"
