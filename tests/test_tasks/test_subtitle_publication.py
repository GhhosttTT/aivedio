"""Normal subtitle generation must protect the same assets as dialogue repair."""

import hashlib
import json
import shutil
import wave
from pathlib import Path
from unittest.mock import Mock

import pytest
from celery.exceptions import Ignore
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.database.models import Base, Project, Scene, Task, TaskStatus, User
from src.services.subtitle_generator import SubtitleGenerator
from src.tasks import subtitle_tasks
from src.tasks.composition_tasks import _require_scene_subtitles
from src.utils.media_quality_paths import subtitle_quality_report_path
from src.utils.storage import storage_manager


def write_audio(path, frames=32000):
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", ""))
        stream.writeframes(bytes(frames * 2))


@pytest.fixture
def take(tmp_path, monkeypatch):
    if not shutil.which("ffprobe"):
        pytest.skip("ffprobe required")
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    engine = create_engine("sqlite:///" + str(tmp_path / "scene.db"))
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    audio = tmp_path / "voice.wav"
    write_audio(audio)
    with Session() as db:
        user = User(username="local", email="local@example.invalid", hashed_password="fixture")
        db.add(user)
        db.flush()
        project = Project(name="example", user_id=user.id)
        db.add(project)
        db.flush()
        scene = Scene(project_id=project.id, scene_number=1, visual_description="late train",
                      dialogue="明天再见。", character_name="甲", audio_path=str(audio), audio_duration=2.0)
        task = Task(project_id=project.id, celery_task_id="subtitle", total_steps=3, status=TaskStatus.RUNNING)
        db.add_all([scene, task])
        db.flush()
        previous = storage_manager.get_subtitle_path(project.id, scene.id)
        previous.write_text("previous subtitle", encoding="utf-8")
        subtitle_quality_report_path(previous).write_text("previous report", encoding="utf-8")
        scene.subtitle_path = str(previous)
        db.commit()
        ids = scene.id, project.id, task.id
    monkeypatch.setattr(subtitle_tasks, "get_db", lambda: iter([Session()]))
    monkeypatch.setattr(subtitle_tasks.generate_subtitle_task, "update_state", Mock())
    yield Session, ids, previous, audio
    engine.dispose()


def unchanged(take):
    Session, (scene_id, _, _), previous, _ = take
    with Session() as db:
        assert db.get(Scene, scene_id).subtitle_path == str(previous)
    assert previous.read_text() == "previous subtitle"
    assert subtitle_quality_report_path(previous).read_text() == "previous report"


def test_normal_subtitles_use_private_version_and_bind_measured_audio(take):
    Session, ids, previous, audio = take
    result = subtitle_tasks.generate_subtitle_task.run(*ids)
    path = Path(result["subtitle_path"])
    assert path != previous
    assert previous.read_text() == "previous subtitle"
    assert subtitle_quality_report_path(previous).read_text() == "previous report"
    report = json.loads(subtitle_quality_report_path(path).read_text())
    assert report["source_duration_seconds"] == 2.0
    assert report["source_audio_sha256"] == hashlib.sha256(audio.read_bytes()).hexdigest()
    assert report["subtitle_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    with Session() as db:
        scene = db.get(Scene, ids[0])
        assert scene.subtitle_path == str(path)
        _require_scene_subtitles([scene])
        audio.write_bytes(audio.read_bytes()[:-2] + b"xy")
        with pytest.raises(ValueError, match="different dialogue audio"):
            _require_scene_subtitles([scene])


@pytest.mark.parametrize("change", ["cancel", "new_task", "line", "audio_path", "audio_bytes", "subtitle_bytes"])
def test_late_subtitles_never_replace_current_take(take, monkeypatch, change):
    Session, ids, _, audio = take
    scene_id, project_id, task_id = ids
    original = SubtitleGenerator.generate_srt

    def delayed(*args, **kwargs):
        path = original(*args, **kwargs)
        with Session() as db:
            if change == "cancel":
                db.get(Task, task_id).status = TaskStatus.CANCELLED
            elif change == "new_task":
                db.add(Task(project_id=project_id, celery_task_id="new", total_steps=3))
            elif change == "line":
                db.get(Scene, scene_id).dialogue = "算了。"
            elif change == "audio_path":
                db.get(Scene, scene_id).audio_path = str(audio.with_name("new.wav"))
            elif change == "audio_bytes":
                audio.write_bytes(audio.read_bytes()[:-2] + b"xy")
            else:
                Path(path).write_text("corrupt", encoding="utf-8")
            db.commit()
        return path

    monkeypatch.setattr(SubtitleGenerator, "generate_srt", delayed)
    with pytest.raises(Ignore if change in ("cancel", "new_task") else ValueError):
        subtitle_tasks.generate_subtitle_task.run(*ids)
    unchanged(take)


def test_failed_subtitle_commit_does_not_overwrite_previous_files(take, monkeypatch):
    Session, ids, *_ = take
    db = Session()
    monkeypatch.setattr(db, "commit", Mock(side_effect=RuntimeError("commit failed")))
    monkeypatch.setattr(subtitle_tasks, "get_db", lambda: iter([db]))
    with pytest.raises(RuntimeError, match="commit failed"):
        subtitle_tasks.generate_subtitle_task.run(*ids)
    unchanged(take)


@pytest.mark.parametrize("duration", [0, -1, float("inf"), float("nan"), True, None])
def test_unreadable_audio_has_no_invented_subtitle_duration(take, monkeypatch, duration):
    monkeypatch.setattr(SubtitleGenerator, "_get_audio_duration", lambda *_: duration)
    with pytest.raises(ValueError, match="duration"):
        subtitle_tasks.generate_subtitle_task.run(*take[1])
    unchanged(take)


def test_cancelled_subtitle_does_not_start_writing(take, monkeypatch):
    Session, ids, *_ = take
    with Session() as db:
        db.get(Task, ids[2]).status = TaskStatus.CANCELLED
        db.commit()
    render = Mock(side_effect=AssertionError("cancelled task started"))
    monkeypatch.setattr(SubtitleGenerator, "generate_srt", render)
    with pytest.raises(Ignore):
        subtitle_tasks.generate_subtitle_task.run(*ids)
    render.assert_not_called()
    unchanged(take)


def test_silent_scene_detaches_the_old_line_without_deleting_media(take):
    Session, ids, previous, _ = take
    with Session() as db:
        db.get(Scene, ids[0]).dialogue = "无对白"
        db.commit()
    assert subtitle_tasks.generate_subtitle_task.run(*ids)["status"] == "skipped"
    with Session() as db:
        assert db.get(Scene, ids[0]).subtitle_path is None
    assert previous.read_text() == "previous subtitle"
    assert subtitle_quality_report_path(previous).read_text() == "previous report"


@pytest.mark.parametrize("changed", ["report", "cue", "subtitle_path"])
def test_subtitle_final_publication_checks_both_files_and_current_scene(take, monkeypatch, changed):
    Session, ids, previous, _ = take
    prepare = subtitle_tasks.prepare_dialogue_subtitle
    other = previous.with_name("newer.srt")
    other.write_text("newer subtitle")

    def late_edit(*args, **kwargs):
        path, report = prepare(*args, **kwargs)
        if changed == "report":
            subtitle_quality_report_path(path).write_text("{}")
        elif changed == "cue":
            Path(path).write_text("edited cue")
        else:
            with Session() as db:
                db.get(Scene, ids[0]).subtitle_path = str(other)
                db.commit()
        return path, report

    monkeypatch.setattr(subtitle_tasks, "prepare_dialogue_subtitle", late_edit)
    with pytest.raises(ValueError, match="changed"):
        subtitle_tasks.generate_subtitle_task.run(*ids)
    with Session() as db:
        expected = other if changed == "subtitle_path" else previous
        assert db.get(Scene, ids[0]).subtitle_path == str(expected)
    assert set(previous.parent.iterdir()) == {previous, subtitle_quality_report_path(previous), other}
    assert other.read_text() == "newer subtitle"


@pytest.mark.parametrize("action", ["success", "audio_changed", "task_changed", "stale_voice"])
def test_regenerating_captions_keeps_the_dialogue_repair_binding(take, monkeypatch, action):
    from src.services.dialogue_repair import repaired_dialogue_selected
    from src.utils.media_quality_paths import audio_quality_report_path

    Session, ids, previous, audio = take
    report_path = audio_quality_report_path(audio)
    audio_report = {
        "repair_task_id": 42, "status": "passed", "speaker": "甲",
        "dialogue_fingerprint": hashlib.sha256("明天再见。".encode()).hexdigest(),
        "audio_sha256": hashlib.sha256(audio.read_bytes()).hexdigest(),
        "audio_profile": {"profile": "short_drama_repair"}, "dialogue_audio_quality_gate": {"status": "passed"},
    }
    if action == "audio_changed":
        audio_report["audio_sha256"] = "0" * 64
    elif action == "stale_voice":
        audio_report["speaker"] = "乙"
    report_path.write_text(json.dumps(audio_report))
    if action == "task_changed":
        prepare = subtitle_tasks.prepare_dialogue_subtitle

        def swapped(*args, **kwargs):
            result = prepare(*args, **kwargs)
            report_path.write_text(json.dumps({**audio_report, "repair_task_id": 43}))
            return result

        monkeypatch.setattr(subtitle_tasks, "prepare_dialogue_subtitle", swapped)
    if action != "success":
        with pytest.raises(ValueError, match="repair"):
            subtitle_tasks.generate_subtitle_task.run(*ids)
        unchanged(take)
        return
    result = subtitle_tasks.generate_subtitle_task.run(*ids)
    current = Path(result["subtitle_path"])
    assert current != previous
    assert json.loads(subtitle_quality_report_path(current).read_text())["repair_task_id"] == 42
    with Session() as db:
        assert repaired_dialogue_selected(db.get(Scene, ids[0]))
