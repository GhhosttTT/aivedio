from tests.turnaround_fixture import reviewed_views
import json
import pytest

from PIL import Image

from src.database.models import Character
from src.services.character_identity_service import CharacterIdentityService
from src.services.character_turnaround_album import CharacterTurnaroundAlbumService, PRODUCTION_TURNAROUND_VIEWS
from src.utils.storage import storage_manager


def _image(path, color):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (32, 32), color).save(path)
    return str(path)


def test_turnaround_album_freezes_front_side_back_views(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_manager, "base_path", tmp_path / "storage")
    spec = CharacterIdentityService().build_identity_spec("Alice", "lead", project_id=1)
    character = Character(
        id=7,
        project_id=1,
        name="Alice",
        appearance=spec["identity_anchor"],
        visual_description=json.dumps(spec),
    )
    views = reviewed_views(character)
    service = CharacterTurnaroundAlbumService()

    album = service.freeze_album(character, views, notes="approved production character sheet")

    assert album["status"] == "frozen"
    assert album["required_views"] == ["front", "side", "back"]
    assert album["production_required_views"] == list(PRODUCTION_TURNAROUND_VIEWS)
    assert "strict side profile" in album["views"]["side"]["control_prompt"]
    assert "intense short-drama expression" in album["views"]["expression_intense"]["control_prompt"]
    assert album["views"]["front"]["expected_features"]["face_shape"] == spec["face_shape"]
    assert album["views"]["side"]["expected_features"]["nose_silhouette"] == spec["nose"]
    assert album["views"]["back"]["expected_features"]["outfit_back_silhouette"] == spec["wardrobe"]
    assert album["views"]["full_body"]["expected_features"]["wardrobe_full"] == spec["wardrobe"]
    assert service.validate_album(character)["status"] == "valid"

    Image.new("RGB", (32, 32), "black").save(views["side"])
    stale = service.validate_album(character)
    assert stale["status"] == "stale"
    assert stale["stale"] == ["side"]
    assert stale["regenerate_views"] == ["side"]
    assert stale["revision"] == album["revision"]
    character.appearance = "new appearance"
    assert service.validate_album(character)["regenerate_views"] == list(PRODUCTION_TURNAROUND_VIEWS)


def test_turnaround_album_detects_changed_identity_spec(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_manager, "base_path", tmp_path / "storage")
    spec = CharacterIdentityService().build_identity_spec("Alice", "lead", project_id=1)
    character = Character(id=7, project_id=1, name="Alice", visual_description=json.dumps(spec))
    views = reviewed_views(character)
    service = CharacterTurnaroundAlbumService()
    service.freeze_album(character, views)

    changed = dict(spec)
    changed["hair"] = "different hair silhouette"
    character.visual_description = json.dumps(changed)

    stale = service.validate_album(character)
    assert stale["status"] == "stale"
    assert "identity_spec" in stale["stale"]
    assert stale["regenerate_views"] == list(PRODUCTION_TURNAROUND_VIEWS)
    with pytest.raises(ValueError, match="evidence"):
        service.freeze_album(character, reviewed_views(character))
    # Simulate a fresh master approval before issuing new view receipts.
    pack = storage_manager.base_path / "characters" / "1" / "7" / "asset_pack.json"
    pack.rename(pack.with_suffix(".previous"))
    updated = service.freeze_album(character, reviewed_views(character))
    assert updated["revision"] != stale["revision"]
    assert updated["history"][-1]["revision"] == stale["revision"]


def test_turnaround_album_rejects_legacy_three_view_only_pack(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_manager, "base_path", tmp_path / "storage")
    spec = CharacterIdentityService().build_identity_spec("Alice", "lead", project_id=1)
    character = Character(id=7, project_id=1, name="Alice", visual_description=json.dumps(spec))
    views = {
        "front": _image(tmp_path / "front.png", "red"),
        "side": _image(tmp_path / "side.png", "green"),
        "back": _image(tmp_path / "back.png", "blue"),
    }

    try:
        CharacterTurnaroundAlbumService().freeze_album(character, views)
    except ValueError as exc:
        message = str(exc)
    else:
        raise AssertionError("legacy three-view pack should not freeze for production")

    assert "three_quarter_left" in message
    assert "expression_intense" in message


def test_unreviewed_or_duplicate_views_keep_existing_album(tmp_path, monkeypatch):
    import pytest
    monkeypatch.setattr(storage_manager, "base_path", tmp_path / "storage")
    spec = CharacterIdentityService().build_identity_spec("Alice", "lead", project_id=1)
    character = Character(id=7, project_id=1, name="Alice", visual_description=json.dumps(spec))
    service = CharacterTurnaroundAlbumService()
    views = reviewed_views(character)
    good = service.freeze_album(character, views)
    album_path = service._album_path(1,7)
    original = album_path.read_bytes()
    from pathlib import Path
    report_path = Path(views['side']).with_name('turnaround_side_quality.json')
    report = json.loads(report_path.read_text(encoding='utf-8'))
    report['status'] = 'needs_review'
    report_path.write_text(json.dumps(report), encoding='utf-8')
    with pytest.raises(ValueError, match='side'):
        service.freeze_album(character, views)
    assert album_path.read_bytes() == original
    assert service.validate_album(character)['status'] == 'stale'
    duplicates = reviewed_views(character, duplicate=True)
    with pytest.raises(ValueError, match='distinct'):
        service.freeze_album(character, duplicates)
    assert album_path.read_bytes() == original
    good['version'] = 2
    good['production_required_views'] = ['front','side','back']
    for item in good['views'].values(): item.pop('review_evidence')
    album_path.write_text(json.dumps(good),encoding='utf-8')
    status=service.validate_album(character)
    assert status['status']=='stale'
    assert not status['verified_views']
    assert service.get_album(1,7)['version']==2
