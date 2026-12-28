"""Resolve the current character voice identity for composition/audit."""
from src.services.tts_service import resolve_speaker_id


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


def voice_binding_error(scene, report):
    try:
        name, voice_id, source = expected_voice_binding(scene)
    except (ValueError, OSError, TypeError, AttributeError):
        return "current character voice binding is unavailable"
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
