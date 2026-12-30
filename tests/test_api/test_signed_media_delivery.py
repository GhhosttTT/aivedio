"""Exercise the interval between version checks and ASGI body reads."""
import hashlib
from datetime import timedelta

import pytest

from src.api.auth import create_access_token
from src.api.routes import media


@pytest.mark.parametrize("change", ["replace", "rewrite", "delete"])
@pytest.mark.parametrize("download", [True, False])
async def test_signed_media_never_serves_new_bytes_after_headers(tmp_path, monkeypatch, change, download):
    monkeypatch.setattr(media.storage_manager, "base_path", tmp_path)
    path = tmp_path / "projects" / "1" / "片段.mp4"
    path.parent.mkdir(parents=True)
    original = b"A" * 140000
    path.write_bytes(original)
    token = create_access_token({"kind": "media", "project_id": 1, "path": str(path),
                                 "sha256": hashlib.sha256(original).hexdigest()}, timedelta(minutes=5))
    response = media.read_media(token, download=download)
    bodies = []

    async def send(message):
        if message["type"] == "http.response.start":
            assert message["status"] == 200
            headers = dict(message["headers"])
            assert headers[b"content-type"] == b"video/mp4"
            assert int(headers[b"content-length"]) == len(original)
            assert (b"content-disposition" in headers) == download
            if change == "delete":
                path.unlink()
            elif change == "replace":
                newer = path.with_name("new.mp4")
                newer.write_bytes(b"B" * len(original))
                newer.replace(path)
            else:
                path.write_bytes(b"C" * len(original))
        else:
            bodies.append(message["body"])

    await response({"type": "http", "method": "GET", "headers": []}, None, send)
    assert b"".join(bodies) == original


@pytest.mark.parametrize("change", ["before_headers", "disconnect"])
async def test_signed_media_discards_private_copy_on_failure(tmp_path, monkeypatch, change):
    from pathlib import Path
    from fastapi import HTTPException

    monkeypatch.setattr(media.storage_manager, "base_path", tmp_path)
    path = tmp_path / "projects" / "1" / "clip.mp4"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"old")
    token = create_access_token({"kind": "media", "project_id": 1, "path": str(path),
                                 "sha256": hashlib.sha256(b"old").hexdigest()}, timedelta(minutes=5))
    response = media.read_media(token)
    snapshots = []
    copy = media.shutil.copyfile

    def copy_file(source, target):
        snapshots.append(Path(target))
        return copy(source, target)

    monkeypatch.setattr(media.shutil, "copyfile", copy_file)
    sent = []

    async def disconnect(message):
        sent.append(message["type"])
        raise ConnectionError("closed")

    if change == "before_headers":
        path.write_bytes(b"new")
    with pytest.raises(HTTPException if change == "before_headers" else ConnectionError) as error:
        await response({"type": "http", "method": "GET", "headers": []}, None, disconnect)
    if change == "before_headers":
        assert error.value.status_code == 409
        assert not sent
    assert len(snapshots) == 1 and not snapshots[0].parent.exists()
    assert path.is_file()
