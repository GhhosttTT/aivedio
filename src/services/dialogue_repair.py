"""Shared publication checks for dialogue generation and pair repair."""
import hashlib
import json
import math
from pathlib import Path

from celery.exceptions import Ignore
from src.database.models import Scene, Task, TaskStatus
from src.services.generation_review import write_report
from src.services.subtitle_generator import get_subtitle_generator
from src.services.subtitle_quality_service import assess_subtitle_timeline
from src.utils.media_quality_paths import audio_quality_report_path, subtitle_quality_report_path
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


def already_published(scene, task_id):
    if not scene.audio_path or not scene.subtitle_path:
        return False
    try:
        audio = json.loads(audio_quality_report_path(scene.audio_path).read_text(encoding="utf-8"))
        subtitle = json.loads(subtitle_quality_report_path(scene.subtitle_path).read_text(encoding="utf-8"))
        return (
            audio.get("repair_task_id") == task_id == subtitle.get("repair_task_id")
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
