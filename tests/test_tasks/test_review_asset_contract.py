import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.database.models import Project
from src.tasks import review_tasks


@pytest.fixture
def assets(tmp_path):
    paths = {}
    for kind in ("image", "video", "audio", "subtitle"):
        path = tmp_path / kind
        path.write_bytes(kind.encode())
        paths[kind] = str(path)
    project = SimpleNamespace(id=1, script=None, outline="A confrontation", theme="drama", characters=[])
    scene = SimpleNamespace(
        id=2, scene_number=1, visual_description="Two actors confront each other", dialogue="Wait.",
        character_name="Alice", image_prompt="two actors at the doorway", audio_duration=2.0,
        **{f"{kind}_path": path for kind, path in paths.items()},
    )
    return project, scene


@pytest.mark.parametrize("kind", ["audio", "subtitle", "image", "video"])
def test_modified_media_invalidates_the_previous_review(assets, kind):
    project, scene = assets
    previous = review_tasks.generation_signature(project, [scene])
    Path(getattr(scene, f"{kind}_path")).write_bytes(b"changed media")
    assert review_tasks.generation_signature(project, [scene]) != previous


def test_retimed_audio_invalidates_the_previous_review(assets):
    project, scene = assets
    previous = review_tasks.generation_signature(project, [scene])
    scene.audio_duration = 2.4
    assert review_tasks.generation_signature(project, [scene]) != previous


def test_provider_contract_changes_invalidate_the_previous_review(assets):
    project, scene = assets
    provider_metadata = Path(scene.video_path).with_suffix(".provider.json")
    provider_metadata.write_text(
        '{"provider_name":"seedance_api","provider_model":"doubao-seedance-2-5-260628",'
        '"request_contract_hash":"contract-v1","request_contract":{"model":"doubao-seedance-2-5-260628",'
        '"resolution":"1080p","generate_audio":true}}',
        encoding="utf-8",
    )
    previous = review_tasks.generation_signature(project, [scene])
    provider_metadata.write_text(
        '{"provider_name":"seedance_api","provider_model":"doubao-seedance-2-0-260128",'
        '"request_contract_hash":"contract-v2","request_contract":{"model":"doubao-seedance-2-0-260128",'
        '"resolution":"720p","generate_audio":false}}',
        encoding="utf-8",
    )

    assert review_tasks.generation_signature(project, [scene]) != previous


def test_image_generation_contract_changes_invalidate_the_previous_review(assets):
    project, scene = assets
    image_quality = Path(scene.image_path).with_suffix(".quality.json")
    image_quality.write_text(
        json.dumps({
            "best_index": 1,
            "candidates": [{
                "index": 1,
                "provider": "local_comfyui",
                "provider_metadata": {"workflow": {"workflow_sha256": "workflow-v1"}},
                "request": {
                    "seed": 11, "steps": 30, "cfg_scale": 6.5, "width": 768, "height": 1344,
                    "use_ipadapter": True, "quality_pipeline": {"stages": ["face_detail"]},
                },
            }],
        }),
        encoding="utf-8",
    )
    previous = review_tasks.generation_signature(project, [scene])
    image_quality.write_text(
        json.dumps({
            "best_index": 1,
            "candidates": [{
                "index": 1,
                "provider": "local_comfyui",
                "provider_metadata": {"workflow": {"workflow_sha256": "workflow-v2"}},
                "request": {
                    "seed": 11, "steps": 40, "cfg_scale": 6.5, "width": 768, "height": 1344,
                    "use_ipadapter": True, "quality_pipeline": {"stages": ["face_detail", "upscale"]},
                },
            }],
        }),
        encoding="utf-8",
    )

    assert review_tasks.generation_signature(project, [scene]) != previous


def test_character_asset_changes_invalidate_the_previous_review(assets, monkeypatch, tmp_path):
    project, scene = assets
    reference = tmp_path / "alice.png"
    reference.write_bytes(b"identity-v1")
    project.characters = [SimpleNamespace(id=7, name="Alice", description="black hair", appearance="black hair")]

    class FakeCharacterManager:
        def get_character_asset_pack(self, character_id, project_id):
            return {
                "status": "frozen",
                "identity_spec_hash": "identity-spec-v1",
                "reference_paths": [str(reference)],
                "reference_hashes": {str(reference): review_tasks.file_hash(reference)},
            }

        def get_character_references(self, character_id, project_id):
            return [str(reference)]

    monkeypatch.setattr(
        "src.services.character_service.get_character_manager",
        lambda: FakeCharacterManager(),
    )
    previous = review_tasks.generation_signature(project, [scene])
    reference.write_bytes(b"identity-v2")

    assert review_tasks.generation_signature(project, [scene]) != previous


def test_draft_smoke_review_is_not_production_evidence(assets):
    project, scene = assets
    evidence = review_tasks.validate_generation_review_evidence(
        {"mode": "single_shot_smoke_test", "status": "passed"},
        [scene],
    )

    assert evidence["passed"] is False
    assert "not production review evidence" in evidence["reason"]


@pytest.mark.parametrize("change", [None, "file", "actor"])
def test_project_reviewer_receives_the_complete_scene_cast(assets, monkeypatch, tmp_path, change):
    project, scene = assets
    db = Mock()
    db.query.side_effect = lambda model: (
        Mock(filter=Mock(return_value=Mock(first=Mock(return_value=project))))
        if model is Project else Mock(filter=Mock(return_value=Mock(
            order_by=Mock(return_value=Mock(all=Mock(return_value=[scene]))),
        )))
    )

    def get_db():
        yield db

    reviewer = Mock(review_video=Mock(return_value={"status": "passed", "average": 5.0}))
    payload = {
        "visible_characters": [{"name": "Alice"}, {"name": "Bob"}],
        "character_sheet_references": [{"name": "Alice", "path": "alice.png"}, {"name": "Bob", "path": "bob.png"}],
        "identity_contrast_matrix": {"pairs": [{"names": ["Alice", "Bob"]}]},
    }
    monkeypatch.setenv("ENABLE_DRAFT_MEDIA_FALLBACK", "false")
    monkeypatch.setattr(review_tasks, "get_db", get_db)
    monkeypatch.setattr(review_tasks, "require_story_review", lambda *_args: None)
    monkeypatch.setattr(review_tasks, "GenerationReviewService", lambda: reviewer)
    monkeypatch.setattr(review_tasks.storage_manager, "get_project_path", lambda _id: tmp_path)
    monkeypatch.setattr("src.tasks.image_tasks._visual_character", lambda *_args: None)
    builder = Mock(return_value=payload)
    monkeypatch.setattr("src.tasks.video_tasks._scene_review_payload", builder)
    if change:
        def change_inputs():
            if change == "file":
                Path(scene.video_path).write_bytes(b"late replacement")
            else:
                scene.character_name = "Bob"

        db.expire_all.side_effect = change_inputs
        with pytest.raises(review_tasks.ReviewError, match="changed during review"):
            review_tasks.review_generation_task.run(project.id, 3)
        saved = json.loads((tmp_path / "reviews" / "generation.json").read_text())
        assert saved["status"] == "error"
        return
    result = review_tasks.review_generation_task.run(project.id, 3)
    assert result["status"] == "passed"
    builder.assert_called_once_with(scene, project.id, db)
    received = reviewer.review_video.call_args.args[1]
    assert [item["name"] for item in received["visible_characters"]] == ["Alice", "Bob"]
    assert received["character_sheet_references"] == payload["character_sheet_references"]
    assert received["identity_contrast_matrix"] == payload["identity_contrast_matrix"]
    db.close.assert_called_once()


@pytest.fixture
def frozen_cast(assets, tmp_path, monkeypatch):
    from src.database.models import Character
    from src.services.character_identity_service import CharacterIdentityService
    from src.services.character_turnaround_album import CharacterTurnaroundAlbumService
    from src.utils.storage import storage_manager
    from tests.turnaround_fixture import reviewed_views

    monkeypatch.setattr(storage_manager, "base_path", tmp_path / "storage")
    monkeypatch.setattr("src.services.character_service._character_manager", None)
    project, scene = assets
    spec = CharacterIdentityService().build_identity_spec("Alice", "lead", project_id=project.id)
    actor = Character(id=7, project_id=project.id, name="Alice", description="lead", personality="calm",
                      appearance=spec["identity_anchor"], visual_description=json.dumps(spec))
    project.characters = [actor]
    scene.project, scene.project_id = project, project.id
    views = reviewed_views(actor)
    service = CharacterTurnaroundAlbumService()
    service.freeze_album(actor, views)
    assert service.validate_album(actor)["status"] == "valid"
    return project, scene, Path(views["side"]), service


def _review_signatures(project, scene):
    from src.tasks.composition_tasks import composition_input_signature

    return (review_tasks.generation_signature(project, [scene]), composition_input_signature(project, [scene]))


@pytest.mark.parametrize("file", ["selected.png", "candidate_01.png", "quality.json"])
def test_live_turnaround_files_invalidate_both_reviews_until_restored(frozen_cast, file):
    project, scene, side, service = frozen_cast
    before = _review_signatures(project, scene)
    path = side.with_name("turnaround_side_" + file)
    original = path.read_bytes()
    path.write_bytes(b"replaced on disk")
    assert service.validate_album(project.characters[0])["regenerate_views"] == ["side"]
    assert all(a != b for a, b in zip(before, _review_signatures(project, scene)))
    path.unlink()
    assert all(a != b for a, b in zip(before, _review_signatures(project, scene)))
    path.write_bytes(original)
    assert _review_signatures(project, scene) == before


@pytest.mark.parametrize("field", ["project_id", "character_id", "character_name", "control_prompt",
                                    "expected_features", "master_owner"])
def test_turnaround_contract_must_match_current_character(frozen_cast, field):
    project, scene, side, service = frozen_cast
    actor = project.characters[0]
    before = _review_signatures(project, scene)
    root = side.parents[2]
    path = root / ("asset_pack.json" if field == "master_owner" else "turnaround_album.json")
    manifest = json.loads(path.read_text())
    if field in {"control_prompt", "expected_features"}:
        manifest["views"]["side"][field] = "wrong"
    else:
        manifest["character_id" if field == "master_owner" else field] = 999
    path.write_text(json.dumps(manifest))
    result = service.validate_album(actor)
    assert result["status"] == "stale"
    if field in {"control_prompt", "expected_features"}:
        assert result["regenerate_views"] == ["side"]
    else:
        assert not result["verified_views"]
    assert all(a != b for a, b in zip(before, _review_signatures(project, scene)))


@pytest.mark.parametrize("field", ["visual_description", "personality"])
def test_live_cast_changes_invalidate_both_reviews_even_without_album(frozen_cast, field):
    project, scene, side, _ = frozen_cast
    actor = project.characters[0]
    (side.parents[2] / "turnaround_album.json").unlink()
    before = _review_signatures(project, scene)
    spec = json.loads(actor.visual_description)
    actor.visual_description = json.dumps(spec, sort_keys=True, indent=2)
    assert _review_signatures(project, scene) == before
    setattr(actor, field, json.dumps(dict(spec, hair="blue")) if field == "visual_description" else "furious")
    assert all(a != b for a, b in zip(before, _review_signatures(project, scene)))


@pytest.mark.parametrize("kind", ["deleted_candidate", "invalid_master", "current_identity", "no_identity"])
def test_stale_cast_cannot_be_reapproved(frozen_cast, kind):
    project, scene, side, _ = frozen_cast
    actor = project.characters[0]
    signature = review_tasks.generation_signature
    assert signature(project, [scene], require_current_assets=True) == signature(project, [scene])
    if kind == "deleted_candidate":
        side.with_name("turnaround_side_candidate_01.png").unlink()
    else:
        (side.parents[2] / "turnaround_album.json").unlink()
        if kind == "invalid_master":
            (side.parents[2] / "reference_1.png").write_bytes(b"changed")
        elif kind == "current_identity":
            actor.visual_description = json.dumps(dict(json.loads(actor.visual_description), eyes="green"))
        else:
            actor.visual_description = None
    with pytest.raises(review_tasks.ReviewError, match="Alice"):
        signature(project, [scene], require_current_assets=True)
