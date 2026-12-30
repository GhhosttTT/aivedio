"""Shared publication checks for dialogue generation and pair repair."""
import hashlib
import json
import math
import re
from pathlib import Path

from celery.exceptions import Ignore
from src.database.models import Scene, Task, TaskStatus
from src.services.generation_review import file_hash, write_report
from src.services.dialogue_voice_binding import delivery_evidence_error, direction_error, voice_binding_error
from src.services.subtitle_generator import get_subtitle_generator
from src.services.subtitle_quality_service import assess_subtitle_timeline
from src.utils.media_quality_paths import (
    audio_quality_report_path, existing_audio_quality_report_path,
    existing_subtitle_quality_report_path, subtitle_quality_report_path,
)
from src.utils.storage import get_scene_subtitle_path


def _hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def dialogue_snapshot(scene):
    return (scene.scene_number, scene.dialogue, scene.character_name, scene.shot_spec,
            scene.audio_path, scene.audio_duration, scene.subtitle_path)


def _active_task(db, project_id, task_id):
    newer = db.query(Task.id).filter(Task.project_id == project_id, Task.id > task_id).exists()
    return db.query(Task).filter(Task.id == task_id, Task.project_id == project_id,
                                 Task.status.in_([TaskStatus.PENDING, TaskStatus.RUNNING]), ~newer)


def require_current_dialogue(db, project_id, task_id):
    if _active_task(db, project_id, task_id).first() is None:
        raise Ignore("Dialogue task is no longer current")


def _optional_report(media_path, report_path):
    if not isinstance(media_path, (str, Path)) or not media_path:
        return {}
    try:
        value = json.loads(report_path(media_path).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def repair_pair_error(audio, subtitle):
    """Either marker proves repair intent. A partial repair must never select native audio."""
    audio, subtitle = audio or {}, subtitle or {}
    if "repair_task_id" not in audio and "repair_task_id" not in subtitle:
        return None
    task_id = audio.get("repair_task_id")
    profile = audio.get("audio_profile")
    if (type(task_id) is not int or task_id <= 0 or type(subtitle.get("repair_task_id")) is not int
            or task_id != subtitle["repair_task_id"] or not isinstance(profile, dict)
            or profile.get("profile") != "short_drama_repair"
            or audio.get("status") != "passed" or subtitle.get("status") != "passed"
            or not audio.get("audio_sha256") or audio["audio_sha256"] != subtitle.get("source_audio_sha256")):
        return "dialogue repair audio and subtitle evidence is missing or inconsistent"
    return None


def _requires_repair_evidence(scene):
    if not isinstance(scene.audio_path, (str, Path)):
        return False
    stem = Path(scene.audio_path).stem
    # Before the explicit marker, joint repairs used the same unique version
    # for both files. Normal subtitle attempts always have their own version.
    return bool(re.search(r"_repair_[0-9a-f]{32}$", stem) or (
        re.search(r"_[0-9a-f]{32}$", stem) and isinstance(getattr(scene, "subtitle_path", None), (str, Path))
        and Path(scene.subtitle_path).stem == stem
    ))


def repaired_dialogue_selected(scene):
    audio = _optional_report(scene.audio_path, existing_audio_quality_report_path)
    subtitle = _optional_report(getattr(scene, "subtitle_path", None), existing_subtitle_quality_report_path)
    error = repair_pair_error(audio, subtitle)
    if _requires_repair_evidence(scene) and "repair_task_id" not in audio:
        error = "dialogue repair evidence is missing"
    if error:
        raise ValueError(f"Scene {scene.scene_number}: {error}")
    if "repair_task_id" in audio:
        path = Path(scene.subtitle_path)
        if not path.is_file() or file_hash(path) != subtitle.get("subtitle_sha256"):
            raise ValueError(f"Scene {scene.scene_number}: dialogue repair subtitle changed")
    profile = audio.get("audio_profile")
    # Older projects selected repaired audio by profile before paired task IDs existed.
    return isinstance(profile, dict) and profile.get("profile") == "short_drama_repair"


def subtitle_repair_origin(scene, audio_hash):
    """Carry the approved repair through a subtitle-only regeneration."""
    audio = _optional_report(scene.audio_path, existing_audio_quality_report_path)
    subtitle = _optional_report(scene.subtitle_path, existing_subtitle_quality_report_path)
    if ("repair_task_id" not in audio and "repair_task_id" not in subtitle
            and not _requires_repair_evidence(scene)):
        return None
    task_id = audio.get("repair_task_id")
    profile = audio.get("audio_profile")
    if (type(task_id) is not int or task_id <= 0 or not isinstance(profile, dict)
            or profile.get("profile") != "short_drama_repair" or audio.get("audio_sha256") != audio_hash
            or audio.get("status") != "passed" or delivery_evidence_error(audio) or voice_binding_error(scene, audio)
            or audio.get("dialogue_fingerprint") != hashlib.sha256(
                " ".join((scene.dialogue or "").split()).encode("utf-8")).hexdigest()):
        raise ValueError("Cannot retime subtitles against a stale dialogue repair")
    return task_id


def already_published(scene, task_id):
    if not scene.audio_path or not scene.subtitle_path:
        return False
    try:
        audio = json.loads(audio_quality_report_path(scene.audio_path).read_text(encoding="utf-8"))
        subtitle = json.loads(subtitle_quality_report_path(scene.subtitle_path).read_text(encoding="utf-8"))
        return (
            isinstance(audio, dict) and isinstance(subtitle, dict)
            and not repair_pair_error(audio, subtitle)
            and not delivery_evidence_error(audio) and not direction_error(scene, audio)
            and audio.get("repair_task_id") == task_id == subtitle.get("repair_task_id")
            and audio.get("status") == subtitle.get("status") == "passed"
            and audio.get("audio_sha256") == _hash(scene.audio_path) == subtitle.get("source_audio_sha256")
            and subtitle.get("subtitle_sha256") == _hash(scene.subtitle_path)
            and audio.get("dialogue_fingerprint") == hashlib.sha256(
                " ".join((scene.dialogue or "").split()).encode("utf-8")).hexdigest()
            and audio.get("voice_identity", {}).get("requested_speaker") == (scene.character_name or "default").strip()
        )
    except (OSError, ValueError, AttributeError):
        return False


def prepare_repair_subtitle(scene, task_id, audio_path, audio_report):
    if audio_report.get("status") != "passed" or audio_report.get("audio_profile", {}).get("is_draft"):
        raise ValueError("Dialogue repair audio did not pass review; previous pair retained")
    audio_hash = _hash(audio_path)
    if audio_hash != audio_report.get("audio_sha256"):
        raise ValueError("Dialogue repair audio bytes changed")
    # Reuse the exact audio attempt ID, not the shared original subtitle path.
    destination = Path(get_scene_subtitle_path(scene.project_id, scene.id)).parent / (Path(audio_path).stem + ".srt")
    return prepare_dialogue_subtitle(
        scene, get_subtitle_generator(), destination, audio_report["duration"], audio_hash,
        repair_task_id=task_id,
    )


def prepare_dialogue_subtitle(scene, generator, destination, duration, audio_hash, *, repair_task_id=None):
    """Generate an unpublished SRT with evidence tied to the measured recording."""
    if (not isinstance(duration, (int, float)) or isinstance(duration, bool)
            or not math.isfinite(duration) or duration <= 0):
        raise ValueError("Dialogue audio duration is invalid; cannot time subtitles")
    if destination.exists() or subtitle_quality_report_path(destination).exists():
        raise FileExistsError("Dialogue subtitle version already exists")
    segments = generator.split_dialogue_timeline(scene.dialogue, start_time=0.0, duration=duration)
    path = Path(generator.generate_srt(dialogues=segments, output_path=str(destination)))
    if path.resolve() != destination.resolve() or not path.is_file():
        raise ValueError("Unexpected dialogue subtitle version")
    content = path.read_bytes()
    report = assess_subtitle_timeline(content.decode("utf-8"), scene.dialogue)
    if (report.get("status") != "passed" or not report.get("entries")
            or report["entry_count"] != len(segments)
            or abs(report["total_duration_seconds"] - duration) > 0.25):
        raise ValueError("Dialogue subtitle did not pass review; previous pair retained")
    report.update({"stage": "subtitle", "scene": {"scene_number": scene.scene_number},
                   "subtitle_path": str(path), "expected_text": scene.dialogue,
                   "cue_strategy": "punctuation_timed", "source_duration_seconds": duration,
                   "generated_cue_count": len(segments), "subtitle_sha256": hashlib.sha256(content).hexdigest(),
                   "source_audio_sha256": audio_hash})
    if repair_task_id is not None:
        report["repair_task_id"] = repair_task_id
    write_report(subtitle_quality_report_path(path), report)
    return str(path), report


def verify_dialogue_subtitle(path, report, audio_path):
    if (_hash(audio_path) != report["source_audio_sha256"]
            or _hash(path) != report["subtitle_sha256"]
            or json.loads(subtitle_quality_report_path(path).read_text(encoding="utf-8")) != report):
        raise ValueError("Dialogue candidate changed before publication")


def lock_dialogue_scene(db, project_id, scene_id, task_id, expected):
    # Release the long inference read transaction. A conditional write of the
    # active task serializes with cancellation on SQLite and locks the row on PG.
    db.rollback()
    if _active_task(db, project_id, task_id).update({Task.progress: Task.progress}, synchronize_session=False) != 1:
        raise Ignore("Dialogue task is no longer current")
    current = db.query(Scene).filter(Scene.id == scene_id, Scene.project_id == project_id).with_for_update().first()
    if current is None or dialogue_snapshot(current) != expected:
        raise ValueError("Dialogue inputs changed; previous pair retained")
    return current
