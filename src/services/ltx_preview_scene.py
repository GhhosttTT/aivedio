"""Read one reviewed scene for a draft without running production generation tasks."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from src.config import settings


def read_image(path: Path) -> bytes:
    with path.open("rb") as stream:
        source = stream.read(32 * 1024**2 + 1)
    if len(source) > 32 * 1024**2:
        raise ValueError("Keyframe exceeds 32 MiB")
    return source


def scene_inputs(scene):
    from src.services.video_director_service import VideoDirectorService

    if not scene.image_path:
        raise ValueError("Generate and review the scene image first")
    image = Path(scene.image_path)
    project_dir = Path(settings.STORAGE_PATH).resolve() / "projects" / str(scene.project_id)
    review = image.with_suffix(".quality.json")
    if any(not p.resolve().is_relative_to(project_dir) for p in (image, review)):
        raise ValueError("Scene image and review must belong to this project")
    spec = scene.shot_spec or {}
    if any(
        spec.get(field)
        for field in (
            "motion_reference_video",
            "performance_reference_audio",
            "motion_tracks",
            "union_control",
            "required_engine_capabilities",
        )
    ):
        raise ValueError("Preview does not support this scene's required controls")
    source = read_image(image)
    raw = review.read_bytes()
    evidence = json.loads(raw)
    if not isinstance(evidence, dict) or evidence.get("status") != "passed":
        raise ValueError("Image quality review has not passed")
    if evidence.get("image_sha256") != hashlib.sha256(source).hexdigest():
        raise ValueError("Image changed since its quality review")
    plan = VideoDirectorService(planning_only=True).plan_scene(scene)
    description = (scene.image_prompt or scene.visual_description or "").strip()
    if not description:
        raise ValueError("Missing visual description for scene")
    if plan.empty_insert:
        description = "Empty insert. No people enter the frame. " + description
    elif plan.offscreen_dialogue:
        description = "Offscreen dialogue. The visible listener stays silent, lips closed. " + description
    prompt = " ".join(
        [
            description,
            f"{plan.framing} shot.",
            plan.camera_movement + ".",
            plan.performance_direction,
            "Single continuous shot with stable composition.",
        ]
    )
    return (
        source,
        prompt,
        {
            "project_id": scene.project_id,
            "scene_id": scene.id,
            "scene_number": scene.scene_number,
            "shot_role": plan.shot_role,
            "camera_movement": plan.camera_movement,
            "image_review_sha256": hashlib.sha256(raw).hexdigest(),
        },
    )


def project_inputs(project_id: int, scene_id: int):
    from sqlalchemy import create_engine, select
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.orm import Session, joinedload
    from src.database.models import Scene

    if project_id < 1 or scene_id < 1:
        raise ValueError("Project and scene IDs must be positive")
    url = make_url(settings.DATABASE_URL)
    if url.get_backend_name() == "sqlite":
        # A normal SQLite connection can create a blank database for a typo.
        path = Path(url.database or "").resolve()
        if not path.is_file():
            raise ValueError("Project database not found")
        url = url.set(database=path.as_uri(), query={"mode": "ro", "uri": "true"})
    engine = create_engine(url)
    try:
        with Session(engine, autoflush=False) as db:
            row = db.scalar(
                select(Scene)
                .options(joinedload(Scene.project))
                .where(
                    Scene.project_id == project_id,
                    Scene.id == scene_id,
                )
            )
            if row is None or row.project is None:
                raise ValueError("No matching scene in this project")
            return scene_inputs(row)
    except SQLAlchemyError as exc:
        raise RuntimeError("Could not read the project database") from exc
    finally:
        engine.dispose()
