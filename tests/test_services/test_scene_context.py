import json
from unittest.mock import Mock

import pytest

from src.database.models import Project, Scene
from src.services.continuity_audit import ContinuityAuditService
from src.services.production_readiness import ProductionReadinessService
from src.services.spatial_control_assets import SpatialControlAssetService
from src.tasks.image_tasks import _visible_character_names
from src.tasks.review_tasks import current_story
from src.tasks.video_tasks import _current_scene_story_contract


def setup_scene(raw):
    project = Project(script=raw)
    scene = Scene(project=project, scene_number=1, character_name="林", dialogue="下雨了",
                  visual_description="周望向窗外")
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = project
    return db, scene, project


def all_casts(db, scene, project):
    yield _visible_character_names(scene, 1, db)
    for service, method in (
        (ContinuityAuditService, "_visible_characters"),
        (SpatialControlAssetService, "_visible_character_names"),
        (ProductionReadinessService, "_visible_character_names"),
    ):
        item = service._script_scene_map(None, project).get(1, {})
        yield getattr(service, method)(None, scene, item)


def script_item(**kwargs):
    return {"scene_number": 1, "description": "周望向窗外", "speaker": "林", "dialogue": "下雨了",
            "characters": [" 周 ", "周"], "single_action": "周转头", "shot_spec": {"camera_movement": "slow pan"},
            **kwargs}


@pytest.mark.parametrize("items", [
    [script_item(scene_number=True)], [script_item(scene_number=1.0)],
    [script_item(), script_item(scene_number="1", characters=["林"])],
    [script_item(description="另一个房间")], [script_item(dialogue="这是旧台词")], [script_item(speaker="周")],
])
def test_stale_or_ambiguous_story_cannot_assign_a_cast_or_shot_spec(items):
    db, scene, project = setup_scene(json.dumps({"scenes": items}))
    assert list(all_casts(db, scene, project)) == [[], [], [], []]
    assert _current_scene_story_contract(scene, 1, db) == {}
    assert scene.shot_spec is None
    assert "single_action" not in current_story(project, [scene])["scenes"][0]


@pytest.mark.parametrize("raw", ["{", "null", "[]", '{"scenes":null}', '{"scenes":[null,1]}'])
def test_damaged_script_preserves_only_the_current_visual_fallback(raw):
    db, scene, project = setup_scene(raw)
    scene.visual_description = "林走到窗前"
    assert list(all_casts(db, scene, project)) == [["林"]] * 4
    assert scene.shot_spec is None
    assert _current_scene_story_contract(scene, 1, db) == {}
    assert current_story(project, [scene])["scenes"][0]["description"] == scene.visual_description


@pytest.mark.parametrize(("characters", "expected"), [
    ([" 周 ", "周", None, 3, "沈"], ["周", "沈"]), (" 周 ", ["周"]), ([], []),
])
def test_current_cast_preserves_order_and_explicit_empty_shot(characters, expected):
    item = script_item(scene_number="1", characters=characters)
    db, scene, project = setup_scene(json.dumps({"scenes": [item]}))
    assert list(all_casts(db, scene, project)) == [expected] * 4
    assert scene.shot_spec["camera_movement"] == "slow pan"
    assert _current_scene_story_contract(scene, 1, db)["speaker"] == "林"


def test_legacy_cast_can_name_an_actor_without_a_description_but_cannot_restore_stale_actions():
    item = {"scene_number": 1, "characters": ["周"], "single_action": "不能确认"}
    db, scene, project = setup_scene(json.dumps({"scenes": [item]}))
    assert list(all_casts(db, scene, project)) == [["周"]] * 4
    assert _current_scene_story_contract(scene, 1, db) == {}


def test_imported_scene_number_still_checks_motion_track_against_opening_frame(tmp_path):
    from src.services.motion_tracks import require_scene_opening

    item = script_item(scene_number="1", motion_track_opening_sha256="a" * 64,
                       shot_spec={"duration_seconds": 2, "motion_tracks": [{"points": [
                           {"x": 0, "y": 0, "t": 0}, {"x": 1, "y": 1, "t": 1},
                       ]}]})
    _, scene, _ = setup_scene(json.dumps({"scenes": [item]}))
    frame = tmp_path / "opening.png"
    frame.write_bytes(b"changed")
    scene.image_path = str(frame)
    with pytest.raises(ValueError, match="首帧已改变"):
        require_scene_opening(scene)
