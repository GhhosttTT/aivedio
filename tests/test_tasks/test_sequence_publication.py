"""Exercise the sequence task using local files without calling a provider."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.tasks import video_tasks as tasks


@pytest.fixture
def sequence(tmp_path, monkeypatch):
    scenes = []
    for number, name in enumerate(("Alice", "Bob"), start=1):
        image = tmp_path / f"{name}.png"
        image.write_bytes(name.encode())
        video = tmp_path / f"shot-{number}.mp4"
        video.write_bytes(f"original-{name}".encode())
        scenes.append(SimpleNamespace(
            id=number, scene_number=number, project_id=7, character_name=name,
            video_path=str(video), image_path=str(image), audio_duration=None, audio_path=None,
            visual_description=f"close-up of {name}", image_prompt=f"close-up of {name}",
            dialogue="你好", shot_spec={"shot_role": "dialogue_reaction", "framing": "close-up"},
        ))

    db = Mock()
    query = db.query.return_value.filter.return_value
    query.order_by.return_value.all.return_value = scenes
    query.first.side_effect = lambda: next(
        (s for s in scenes if s.id == db.query.return_value.filter.call_args.args[0].right.value), None,
    )
    monkeypatch.setattr(tasks, "get_db", lambda: iter([db]))
    monkeypatch.setattr("src.utils.storage.storage_manager.get_project_path", lambda *_: tmp_path)
    monkeypatch.setattr(tasks, "get_scene_video_path", lambda _project, scene: str(tmp_path / f"shot-{scene}.mp4"))
    monkeypatch.setattr(tasks.generate_sequence_video_task, "update_state", Mock())
    monkeypatch.setattr(tasks, "_scene_end_frame_path", lambda *_: str(tmp_path / "end.png"))
    monkeypatch.setattr(tasks, "video_candidate_metrics", lambda *_: {
        "status": "available", "duration_seconds": 2.0, "technical_score": 5,
        "sampled_frames": 8, "temporal_sample_evidence": "sufficient",
    })
    monkeypatch.setattr(tasks, "video_start_frame_reference_metrics", lambda *_: {"status": "available", "score": 5})
    monkeypatch.setattr(tasks, "video_boundary_continuity", lambda *_: {
        "status": "available", "severe_transition_count": 0, "geometry_mismatch_count": 0,
    })
    monkeypatch.setattr(tasks, "_extract_video_last_frame", lambda *_: None)
    monkeypatch.setattr(tasks.settings, "GENERATION_REQUIRE_VIDEO_REVIEW", False)
    monkeypatch.setattr(tasks.settings, "FACE_IDENTITY_AUDIT_ENABLED", False)

    def generate(*args, output_path, **kwargs):
        Path(output_path).write_bytes(b"new combined sequence")
        return {"video_path": output_path}

    def split(source, segments, paths):
        for segment, path in zip(segments, paths):
            path.write_bytes(f"new-{segment.scene_number}".encode())

    generate = Mock(side_effect=generate)
    monkeypatch.setattr(tasks.generate_video_task, "run", generate)
    monkeypatch.setattr(tasks, "split_sequence_video", split)

    def run(**kwargs):
        return tasks.generate_sequence_video_task.run([1, 2], 7, 42, sequence_duration_seconds=4, **kwargs)

    return SimpleNamespace(scenes=scenes, db=db, run=run, generate=generate, root=tmp_path)


def test_cleanup_cannot_delete_neighbouring_shots_or_pending_evidence(sequence):
    root = sequence.root
    neighbours = [
        root / "sequence_420.mp4", root / "sequence_42-edited.mp4", root / "sequence_42.notes.txt",
        root / "sequence_42.candidate_03.provider.pending.json",
        root / ".shot-2.sequence-42.part.manual.mp4",
    ]
    for neighbour in neighbours:
        neighbour.write_bytes(b"unrelated data")
    assert sequence.run()["status"] == "completed"
    assert all(path.is_file() and path.read_bytes() == b"unrelated data" for path in neighbours)
    assert not (root / "sequence_42.mp4").exists()
    assert (root / "shot-2.mp4").read_bytes() == b"new-2"


def test_failed_generation_preserves_previous_sequence_source(sequence):
    previous = sequence.root / "sequence_42.mp4"
    previous.write_bytes(b"previous source")
    sequence.generate.side_effect = RuntimeError("offline")
    with pytest.raises(RuntimeError, match="offline"):
        sequence.run()
    assert previous.read_bytes() == b"previous source"


def test_keep_explicit_sequence_output_and_manifest(sequence):
    destination = sequence.root / "directors-cut.mp4"
    sequence.run(sequence_output_path=str(destination))
    assert destination.read_bytes() == b"new combined sequence"
    manifest = json.loads(destination.with_suffix(".sequence.json").read_text())
    assert manifest["status"] == "completed"


def test_prevent_sequence_source_colliding_with_published_shots(sequence):
    previous = Path(sequence.scenes[1].video_path)
    with pytest.raises(ValueError, match="sequence source"):
        sequence.run(sequence_output_path=str(previous))
    sequence.generate.assert_not_called()
    assert previous.read_bytes() == b"original-Bob"
