"""Generate versioned dialogue subtitles against the current recording."""

from pathlib import Path
from uuid import uuid4

from src.database.database import get_db
from src.database.models import Scene
from src.services.dialogue_repair import (
    dialogue_snapshot, lock_dialogue_scene, prepare_dialogue_subtitle,
    require_current_dialogue, subtitle_repair_origin, verify_dialogue_subtitle,
)
from src.services.generation_review import file_hash
from src.services.subtitle_generator import get_subtitle_generator
from src.tasks.audio_tasks import has_spoken_dialogue
from src.tasks.celery_app import celery_app
from src.utils.media_publication import remove_temporary_file
from src.utils.media_quality_paths import subtitle_quality_report_path
from src.utils.storage import get_scene_subtitle_path


@celery_app.task(bind=True, name="generate_subtitle")
def generate_subtitle_task(self, scene_id: int, project_id: int, task_id: int, **kwargs):
    """Never overwrite a live subtitle while measuring, rendering or committing."""
    self.update_state(state="PROGRESS", meta={"current": 0, "total": 100, "step": "字幕生成"})
    db = next(get_db())
    try:
        scene = db.query(Scene).filter(Scene.id == scene_id, Scene.project_id == project_id).first()
        if not scene:
            raise ValueError(f"分镜不存在: {scene_id}")
        require_current_dialogue(db, project_id, task_id)
        expected = dialogue_snapshot(scene)
        spoken = has_spoken_dialogue(scene.dialogue)
        if not spoken or not scene.audio_path:
            if scene.subtitle_path and not spoken:
                scene = lock_dialogue_scene(db, project_id, scene_id, task_id, expected)
                scene.subtitle_path = None
                db.commit()
            return {"scene_id": scene_id, "subtitle_path": None, "status": "skipped"}

        self.update_state(state="PROGRESS", meta={"current": 50, "total": 100, "step": "生成 SRT"})
        generator = get_subtitle_generator()
        audio_hash = file_hash(Path(scene.audio_path))
        origin = subtitle_repair_origin(scene, audio_hash)
        duration = generator._get_audio_duration(scene.audio_path)
        base = Path(get_scene_subtitle_path(project_id, scene_id))
        destination = base.with_name(f"{base.stem}_{uuid4().hex}.srt")
        if destination.exists() or subtitle_quality_report_path(destination).exists():
            raise FileExistsError("Subtitle version already exists")
        try:
            path, report = prepare_dialogue_subtitle(
                scene, generator, destination, duration, audio_hash, repair_task_id=origin,
            )
            scene = lock_dialogue_scene(db, project_id, scene_id, task_id, expected)
            if subtitle_repair_origin(scene, audio_hash) != origin:
                raise ValueError("Dialogue repair changed during subtitle generation")
            verify_dialogue_subtitle(path, report, scene.audio_path)
            scene.subtitle_path = path
            db.commit()
        except Exception:
            remove_temporary_file(destination)
            remove_temporary_file(subtitle_quality_report_path(destination))
            raise
        return {
            "scene_id": scene_id,
            "subtitle_path": path,
            "status": "completed",
            "quality_status": report["status"],
        }
    finally:
        db.close()
