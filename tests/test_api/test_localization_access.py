from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from src.api.dependencies import require_localization_job_access


def _request(job_id: str) -> Request:
    return Request({
        "type": "http",
        "method": "GET",
        "path": f"/api/localization/jobs/{job_id}",
        "path_params": {"job_id": job_id},
        "headers": [],
        "query_string": b"",
        "server": ("test", 80),
        "scheme": "http",
        "client": ("test", 1),
    })


def test_localization_job_access_accepts_owned_job():
    query = SimpleNamespace(
        join=lambda *args: query,
        filter=lambda *args: query,
        first=lambda: SimpleNamespace(id=7),
    )
    db = SimpleNamespace(query=lambda *_args: query)

    result = require_localization_job_access(_request("7"), SimpleNamespace(id=3), db)

    assert result is None


def test_localization_job_access_hides_unowned_job():
    query = SimpleNamespace(
        join=lambda *args: query,
        filter=lambda *args: query,
        first=lambda: None,
    )
    db = SimpleNamespace(query=lambda *_args: query)

    with pytest.raises(HTTPException) as exc:
        require_localization_job_access(_request("7"), SimpleNamespace(id=3), db)

    assert exc.value.status_code == 404


def test_localization_media_only_resolves_within_its_project(tmp_path, monkeypatch):
    from src.api.routes import media

    monkeypatch.setattr(media.settings, "STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(media.storage_manager, "base_path", tmp_path)
    other_project = tmp_path / "project_8" / "localization"
    other_project.mkdir(parents=True)
    other_file = other_project / "video.mp4"
    other_file.touch()
    owned_dir = tmp_path / "project_7" / "localization" / "job_1"
    owned_dir.mkdir(parents=True)
    for name in ("video.mp4", "subtitle.srt", "moderation_report.json"):
        owned_file = owned_dir / name
        owned_file.touch()
        assert media.project_file(7, str(owned_file)) == owned_file.resolve()

    with pytest.raises(HTTPException) as exc:
        media.project_file(7, str(other_file))
    assert exc.value.status_code == 404


def test_localization_media_rejects_symlink_to_another_project(tmp_path, monkeypatch):
    from src.api.routes import media

    monkeypatch.setattr(media.settings, "STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(media.storage_manager, "base_path", tmp_path)
    other_file = tmp_path / "project_8" / "localization" / "video.mp4"
    other_file.parent.mkdir(parents=True)
    other_file.touch()
    escaped = tmp_path / "project_7" / "localization" / "job_1" / "escape.mp4"
    escaped.parent.mkdir(parents=True)
    try:
        escaped.symlink_to(other_file)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows account lacks permission to create symbolic links")
        raise
    with pytest.raises(HTTPException) as exc:
        media.project_file(7, str(escaped))
    assert exc.value.status_code == 404


@pytest.mark.parametrize("source", [None, SimpleNamespace(project_id=9)])
def test_create_localization_hides_missing_and_unowned_sources(source):
    from src.api.routes.localization import CreateLocalizationJobRequest, create_localization_job

    def query(model):
        value = source if model.__name__ == "SourceVideo" else None
        return SimpleNamespace(filter=lambda *args: SimpleNamespace(first=lambda: value))

    with pytest.raises(HTTPException) as exc:
        create_localization_job(
            CreateLocalizationJobRequest(source_video_id=7),
            current_user=SimpleNamespace(id=3),
            db_session=SimpleNamespace(query=query),
        )
    assert exc.value.status_code == 404
