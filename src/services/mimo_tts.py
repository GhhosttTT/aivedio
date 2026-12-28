"""Opt-in adapter for Xiaomi's documented MiMo V2.5 speech API."""
import base64
import hashlib
import json
from pathlib import Path
from uuid import uuid4

PROTOCOL = "mimo_v25"
ENDPOINT = "https://api.xiaomimimo.com/v1/chat/completions"
MODEL = "mimo-v2.5-tts"
VOICES = ("mimo_default", "冰糖", "茉莉", "苏打", "白桦", "Mia", "Chloe", "Milo", "Dean")


class OfficialTtsError(Exception):
    pass


class OfficialTtsQuotaError(OfficialTtsError):
    pass


def receipt_path(audio_path):
    path = Path(audio_path)
    return path.with_name(f"{path.stem}.tts.json")


def synthesize(client, text, speaker, emotion, speed, output_path, director_cue=None):
    voice = "mimo_default" if speaker == "default" else speaker
    if voice not in VOICES:
        raise ValueError("MiMo requires a configured built-in voice ID for this character")
    styles = {
        "neutral": "Natural restrained delivery",
        "sad": "Quiet sadness and a soft, restrained tone",
        "angry": "Controlled anger, firm emphasis without shouting unless the text calls for it",
        "fearful": "Tense, cautious, breathy delivery",
        "surprised": "Natural surprise, a brief initial hesitation and expressive emphasis",
        "happy": "Warm relief or joy, lively but natural delivery",
    }
    if emotion not in styles:
        raise ValueError("Unsupported requested MiMo emotion")
    pace = "slightly slower" if speed < 0.98 else "slightly faster" if speed > 1.02 else "natural"
    direction = (
        f"{styles[emotion]}. Use {pace} speaking pace (requested relative pace {speed:g}). "
        "Respect punctuation and pauses; use natural breath and emphasis. "
        "Speak the assistant text exactly; do not speak these instructions, add words, songs, or background sounds."
    )
    if director_cue is not None:
        if not isinstance(director_cue, str) or len(director_cue) > 200:
            raise ValueError("Invalid actor direction")
        direction += f" Director's delivery cue, taking precedence where more specific: {director_cue}"
    destination = Path(output_path or (Path("storage/temp") / f"speech_{uuid4().hex}.mp3"))
    evidence_path = receipt_path(destination)
    if destination.suffix.lower() != ".mp3" or destination.exists() or evidence_path.exists():
        raise ValueError("Official MiMo requires a new MP3 output version")
    body = {"model": MODEL, "messages": [
        {"role": "user", "content": direction}, {"role": "assistant", "content": text}],
        "audio": {"format": "mp3", "voice": voice}, "stream": False}
    # An ambiguous/failed POST may be billable. No automatic repeat or proxy fallback.
    try:
        response = client.post(ENDPOINT, json=body)
        if response.status_code == 429:
            raise OfficialTtsQuotaError("TTS API 配额不足，请稍后重试")
        if response.status_code != 200:
            raise OfficialTtsError(f"Official MiMo HTTP {response.status_code}; no automatic retry")
        payload = response.json()
        choice = payload["choices"][0]
        audio = choice["message"]["audio"]
        if (payload.get("model") != MODEL or choice.get("finish_reason") != "stop"
                or not isinstance(payload.get("id"), str) or not payload["id"]
                or not isinstance(audio.get("id"), str) or not audio["id"]):
            raise ValueError("Incomplete response")
        encoded = audio.get("data")
        if not isinstance(encoded, str) or not encoded or len(encoded) > 24_000_000:
            raise ValueError("Missing or oversized audio")
        data = base64.b64decode(encoded, validate=True)
        if not data:
            raise ValueError("Empty audio")
    except OfficialTtsError:
        raise
    except Exception:
        # Never propagate raw provider body, credential, or encoded audio.
        raise OfficialTtsError("Official MiMo response/connection failed; no automatic retry") from None
    receipt = {"status": "response_received", "protocol": PROTOCOL, "model": MODEL,
               "request_id": payload["id"], "provider_audio_id": audio["id"],
               "voice_id": voice, "requested_emotion": emotion, "requested_speed": speed,
               "style_instruction": direction, "director_cue": director_cue,
               "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
               "audio_sha256": hashlib.sha256(data).hexdigest()}
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{uuid4().hex}.part")
    staged_receipt = evidence_path.with_name(f".{evidence_path.name}.{uuid4().hex}.part")
    try:
        temporary.write_bytes(data)
        staged_receipt.write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
        temporary.replace(destination)
        staged_receipt.replace(evidence_path)
    finally:
        temporary.unlink(missing_ok=True)
        staged_receipt.unlink(missing_ok=True)
    return str(destination)


def verify_receipt(audio_path, text, voice, emotion, speed, director_cue=None):
    receipt = json.loads(receipt_path(audio_path).read_text(encoding="utf-8"))
    if (not isinstance(receipt, dict) or receipt.get("status") != "response_received"
            or receipt.get("protocol") != PROTOCOL or receipt.get("model") != MODEL
            or not isinstance(receipt.get("request_id"), str) or not receipt["request_id"]
            or not isinstance(receipt.get("provider_audio_id"), str) or not receipt["provider_audio_id"]
            or receipt.get("voice_id") != voice or receipt.get("requested_emotion") != emotion
            or receipt.get("requested_speed") != speed or receipt.get("director_cue") != director_cue
            or receipt.get("text_sha256") != hashlib.sha256(text.encode("utf-8")).hexdigest()
            or receipt.get("audio_sha256") != hashlib.sha256(Path(audio_path).read_bytes()).hexdigest()):
        raise ValueError("Official MiMo receipt does not match current audio and requested delivery")
    return receipt
