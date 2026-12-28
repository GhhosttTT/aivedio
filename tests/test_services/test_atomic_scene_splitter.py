import pytest

from src.services.atomic_scene_splitter import (
    AtomicSceneSplitError,
    apply_atomic_split_to_script,
    build_atomic_scene_split,
)


def overloaded_scene(number=2):
    return {
        "scene_number": number,
        "description": "她站起，然后走到门口，打开门，转身看向来人",
        "characters": ["林薇"],
        "dialogue": "你终于来了。",
        "speaker": "林薇",
        "story_beat": "等待的人终于出现",
        "precondition": "林薇独自在客厅等待",
        "trigger": "门外传来脚步声",
        "obstacle": "她不确定门外是不是敌人",
        "result_state": "门被打开，来人站在门外",
    }


def test_build_atomic_scene_split_preserves_dialogue_once():
    result = build_atomic_scene_split(overloaded_scene())

    assert len(result) >= 2
    assert [item["split_order"] for item in result] == list(range(1, len(result) + 1))
    assert sum(bool(item.get("dialogue")) for item in result) == 1
    assert result[0]["precondition"] == "林薇独自在客厅等待"
    assert result[-1]["result_state"] == "门被打开，来人站在门外"
    assert all(item["split_from_scene"] == 2 for item in result)


def test_apply_atomic_split_renumbers_following_scenes():
    script = {
        "script": "episode",
        "characters": [],
        "scenes": [
            {"scene_number": 1, "description": "建立客厅"},
            overloaded_scene(),
            {"scene_number": 3, "description": "下一场"},
        ],
    }

    updated, report = apply_atomic_split_to_script(script, 2)

    assert report["status"] == "applied"
    assert [scene["scene_number"] for scene in updated["scenes"]] == list(range(1, len(updated["scenes"]) + 1))
    assert updated["scenes"][0]["description"] == "建立客厅"
    assert updated["scenes"][-1]["description"] == "下一场"
    assert updated["script_contract"]["auto_split_applied"] is True


def test_split_rejects_atomic_scene():
    with pytest.raises(AtomicSceneSplitError):
        build_atomic_scene_split({"scene_number": 1, "description": "她静静坐着"})
