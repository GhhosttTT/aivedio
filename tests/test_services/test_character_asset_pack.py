from pathlib import Path

import pytest
from PIL import Image

from src.services.character_identity_service import CharacterIdentityService
from src.services.character_service import CharacterManager


def test_character_asset_pack_freezes_identity_and_reference_hashes(tmp_path):
    source = tmp_path / "source.png"
    Image.new("RGB", (32, 32), "blue").save(source)
    manager = CharacterManager(base_dir=str(tmp_path / "characters"))
    spec = CharacterIdentityService().build_identity_spec("林安", "女主", project_id=1)

    saved = manager.save_character_reference(10, 1, str(source))
    manifest = manager.freeze_character_asset_pack(
        character_id=10,
        project_id=1,
        identity_spec=spec,
        distinctiveness={"status": "passed"},
        notes="approved closeup",
        voice_profile={"voice_id": "voice-lin-an", "style": "calm", "ignored": "drop"},
        personality="restrained",
    )

    assert manifest["status"] == "frozen"
    assert manifest["reference_paths"] == [saved]
    assert manifest["voice_profile"] == {"voice_id": "voice-lin-an", "style": "calm"}
    assert Path(tmp_path / "characters" / "1" / "10" / "asset_pack.json").is_file()
    assert manager.validate_character_asset_pack(10, 1, spec, personality="restrained")["status"] == "valid"
    assert manager.validate_character_asset_pack(10, 1, spec, personality="changed")["status"] == "stale"

    Image.new("RGB", (32, 32), "red").save(saved)
    stale = manager.validate_character_asset_pack(10, 1, spec)
    assert stale["status"] == "stale"
    assert saved in stale["stale"]


def test_character_asset_pack_detects_changed_identity_spec(tmp_path):
    source = tmp_path / "source.png"
    Image.new("RGB", (32, 32), "blue").save(source)
    manager = CharacterManager(base_dir=str(tmp_path / "characters"))
    service = CharacterIdentityService()
    spec = service.build_identity_spec("林安", "女主", project_id=1)
    changed = dict(spec)
    changed["eyes"] = "different eye shape"

    manager.save_character_reference(10, 1, str(source))
    manager.freeze_character_asset_pack(10, 1, spec, {"status": "passed"})

    stale = manager.validate_character_asset_pack(10, 1, changed)
    assert stale["status"] == "stale"
    assert "identity_spec" in stale["stale"]


def test_character_asset_pack_requires_distinctiveness_pass(tmp_path):
    source = tmp_path / "source.png"
    Image.new("RGB", (32, 32), "blue").save(source)
    manager = CharacterManager(base_dir=str(tmp_path / "characters"))
    spec = CharacterIdentityService().build_identity_spec("林安", "女主", project_id=1)

    manager.save_character_reference(10, 1, str(source))

    with pytest.raises(ValueError, match="distinctiveness"):
        manager.freeze_character_asset_pack(10, 1, spec, {"status": "needs_revision"})


@pytest.mark.parametrize("damage", ["wrong_project", "wrong_character", "blank", "outside", "mixed",
                                     "array", "symlink", "missing_hash", "extra_hash"])
def test_pack_validation_rejects_broken_or_unowned_references(tmp_path, monkeypatch, damage):
    import json

    manager = CharacterManager(base_dir=str(tmp_path / "characters"))
    spec = CharacterIdentityService().build_identity_spec("Alice", "lead", project_id=1)
    outside = tmp_path / "outside.png"
    Image.new("RGB", (32, 32), "blue").save(outside)
    ref = Path(manager.save_character_reference(10, 1, str(outside)))
    pack = manager.freeze_character_asset_pack(10, 1, spec, {"status": "passed"})
    if damage == "wrong_project":
        pack["project_id"] = 2
    elif damage == "wrong_character":
        pack["character_id"] = 12
    elif damage == "blank":
        ref.unlink()
        pack.update(reference_paths=[], reference_hashes={})
    elif damage == "outside":
        pack["reference_paths"].append(str(outside))
    elif damage == "mixed":
        pack["reference_paths"].append(None)
    elif damage == "array":
        pack = ["malformed"]
    elif damage == "symlink":
        ref.unlink()
        ref.symlink_to(outside)
        assert not manager.get_character_references(10, 1)
    elif damage == "missing_hash":
        pack["reference_hashes"] = {}
    else:
        pack["reference_hashes"]["unexpected"] = "stale"
    (ref.parent / "asset_pack.json").write_text(json.dumps(pack), encoding="utf-8")
    original_hash = manager._file_hash

    def owned_hash(path):
        assert path.resolve() != outside
        return original_hash(path)

    monkeypatch.setattr(manager, "_file_hash", owned_hash)
    assert manager.validate_character_asset_pack(10, 1, spec)["status"] in {"invalid", "stale"}
