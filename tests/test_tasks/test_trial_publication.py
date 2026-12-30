from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from src.services import local_previews, preview_jobs
from src.tasks import video_tasks as tasks
from src.utils.storage import storage_manager


@pytest.mark.parametrize("outcome", ["pass", "bad", "encoder", "storage", "outdated", "replaced"])
def test_local_trial_becomes_visible_only_with_the_matching_inspection(tmp_path, monkeypatch, outcome):
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    opening = storage_manager.get_project_path(1) / "opening.png"
    opening.write_bytes(b"opening")
    scene = SimpleNamespace(id=4, scene_number=2, project_id=1, image_path=str(opening), character_name=None,
                            visual_description="rain on the roof", image_prompt=None, dialogue=None,
                            project=None, audio_path=None, audio_duration=None, shot_spec=None)
    signature = tasks._preview_scene_signature(scene)
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = scene
    monkeypatch.setattr(tasks, "get_db", lambda: iter([db]))
    monkeypatch.setattr(tasks, "_visible_characters_for_scene", lambda *_: [])
    monkeypatch.setattr(tasks, "_current_scene_story_contract", lambda *_: {})
    job = Mock()
    job.request.id = str(uuid4())
    target = preview_jobs.trial_path(1, 4, job.request.id)
    generator = Mock()

    def render(**kwargs):
        path = Path(kwargs["output_path"])
        path.write_bytes(b"initial video")
        assert not target.exists()
        assert not local_previews.preview_catalog(storage_manager.get_project_path(1), {4: 2})
        if outcome == "encoder":
            raise RuntimeError("encoder interrupted")
        return str(path)

    def inspect(path):
        assert not target.exists()
        if outcome == "bad":
            raise local_previews.TrialVideoRejected("横向撕裂")
        if outcome == "outdated":
            opening.write_bytes(b"new opening")
        if outcome == "replaced":
            path.write_bytes(b"replacement video")

    generator.generate_video.side_effect = render
    monkeypatch.setattr(tasks, "_ComfyVideoGenerator", lambda *args, **kwargs: generator)
    monkeypatch.setattr(local_previews, "validate_trial_video", inspect)
    if outcome == "storage":
        monkeypatch.setattr(local_previews, "record_preview", Mock(side_effect=OSError("disk full")))
    if outcome == "pass":
        result = tasks._render_local_preview(job, 1, 4, signature)
        assert result == {"video_path": str(target), "scene_id": 4, "reviewed": False}
        assert preview_jobs.completed_take(1, 4, job.request.id, signature)["status"] == "completed"
    elif outcome == "bad":
        with pytest.raises(local_previews.TrialVideoRejected):
            tasks._render_local_preview(job, 1, 4, signature)
        assert preview_jobs.completed_take(1, 4, job.request.id, signature)["take_rejected"]
    else:
        with pytest.raises((OSError, ValueError, RuntimeError)):
            tasks._render_local_preview(job, 1, 4, signature)
        assert not target.exists() and not target.with_suffix(".source.json").exists()
        assert preview_jobs.reserve(1, 4, signature, True)[1]
    generator.release_generation_resources.assert_called_once()
    assert not [path for path in target.parent.iterdir() if path.is_dir()]
