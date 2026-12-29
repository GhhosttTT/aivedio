import hashlib
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from scripts import render_ltx_preview as cli
from src.config import settings
from src.database.models import Base, Project, Scene
from src.services.ltx_preview_scene import project_inputs, scene_inputs


@pytest.fixture
def first_frame(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STORAGE_PATH", str(tmp_path))
    path = tmp_path / "projects/12/images/01.png"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"locked")
    path.with_suffix(".quality.json").write_text(
        json.dumps(
            {
                "status": "passed",
                "image_sha256": hashlib.sha256(b"locked").hexdigest(),
            }
        )
    )
    return path


def test_project_read_only_uses_reviewed_image_and_camera(tmp_path, first_frame, monkeypatch):
    path = tmp_path / "preview db.sqlite"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{path}")
    engine = create_engine(settings.DATABASE_URL)
    Base.metadata.create_all(engine)
    script = {"scenes": [{"scene_number": 3, "shot_spec": {"camera_movement": "slow dolly left"}}]}
    with Session(engine) as db:
        project = Project(id=12, user_id=8, name="draft", script=json.dumps(script))
        project.scenes = [
            Scene(
                id=9,
                scene_number=3,
                visual_description="A sailboat in the bay.",
                image_path=str(first_frame),
                video_path="accepted.mp4",
            )
        ]
        db.add(project)
        db.commit()
    engine.dispose()
    original = path.read_bytes()
    with pytest.raises(ValueError, match="No matching"):
        project_inputs(22, 9)
    data, prompt, info = project_inputs(12, 9)
    assert data == b"locked"
    assert "slow dolly left" in prompt and "sailboat" in prompt
    assert info["scene_number"] == 3 and info["scene_id"] == 9
    assert path.read_bytes() == original
    assert not list(first_frame.parent.glob("*.mp4"))
    first_frame.write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed"):
        project_inputs(12, 9)


def test_unreviewed_or_cross_project_image_is_rejected(first_frame):
    scene = SimpleNamespace(image_path=str(first_frame), project_id=2, shot_spec=None)
    with pytest.raises(ValueError, match="belong to this project"):
        scene_inputs(scene)
    scene.project_id = 12
    first_frame.with_suffix(".quality.json").write_text('{"status":"needs_review"}')
    with pytest.raises(ValueError, match="not passed"):
        scene_inputs(scene)


@pytest.mark.parametrize(
    "control",
    [
        {"union_control": "pose"},
        {"motion_tracks": [{}]},
        {"motion_reference_video": "motion.mp4"},
        {"performance_reference_audio": "voice.wav"},
        {"required_engine_capabilities": ["multi_character"]},
    ],
)
def test_unsupported_controls_are_not_silently_discarded(first_frame, control):
    scene = SimpleNamespace(image_path=str(first_frame), project_id=12, shot_spec=control)
    with pytest.raises(ValueError, match="controls"):
        scene_inputs(scene)


def test_database_path_typo_never_creates_a_file(tmp_path, monkeypatch):
    path = tmp_path / "no.sqlite"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{path}")
    with pytest.raises(ValueError, match="database not found"):
        project_inputs(1, 9)
    assert not path.exists()


@pytest.mark.parametrize(
    "args",
    [
        ["--first-frame", "file.png"],
        ["--project-id", "1"],
        ["--first-frame", "file.png", "--scene-id", "2", "--prompt", "override"],
    ],
)
def test_input_modes_are_unambiguous(args, tmp_path):
    with pytest.raises(SystemExit) as exc:
        cli.main(args + ["--output-dir", str(tmp_path)])
    assert exc.value.code == 2


def test_preview_preserves_offscreen_listener_without_a_loaded_character_asset(first_frame):
    project = Project(script=json.dumps({"scenes": [{
        "scene_number": 3, "speaker": "林", "characters": ["周"], "description": "周看向窗外", "dialogue": "下雨了",
    }]}))
    scene = Scene(project=project, project_id=12, id=9, scene_number=3, visual_description="周看向窗外",
                  dialogue="下雨了", character_name="林", image_path=str(first_frame))
    _, prompt, _ = scene_inputs(scene)
    assert "Offscreen dialogue" in prompt and "lips closed" in prompt
    assert "exact lip timing" not in prompt and scene.dialogue not in prompt
