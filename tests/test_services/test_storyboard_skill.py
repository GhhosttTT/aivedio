import json
import shutil
from types import SimpleNamespace

import pytest

from src.services.storyboard_skill import audit_storyboard, binding_prompt, scene_binding


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js")
def test_production_bindings_follow_location_and_visible_cast():
    from src.tasks.image_tasks import _turnaround_view_for_scene

    scenes = [
        dict(scene_number=1, location_id="L01", environment="雨夜屋顶", characters=["甲"]),
        dict(scene_number=2, location_id="L01", environment="栏杆旁", characters=["甲"],
             description="甲回头", speaker="乙", dialogue="停", blocking="靠左", camera="右45度",
             shot_spec=dict(duration_seconds=4, character_states=[
                 dict(character_name="甲", start_state="坐下", end_state="起身")],
                 continuity_assets=[dict(kind="prop", asset_id="key")])),
    ]
    report = audit_storyboard(scenes, roster=[{"name": "甲"}, {"name": "乙"}])
    production = report["production"]
    assert production["locations"][0]["shots"] == [1, 2]
    assert production["props"] == ["key"]
    assert {c["name"] for c in production["cast"]} == {"甲", "乙"}
    first, second = production["bindings"]
    assert first["people"][0]["id"] == second["people"][0]["id"]
    assert [p["name"] for p in second["people"]] == ["甲"]
    assert second["speaker"] == "乙" and second["timing"]["dialogue"] > 0
    script = dict(scenes=scenes, storyboard_audit=report)
    scene = SimpleNamespace(project=SimpleNamespace(script=json.dumps(script)), scene_number=2,
                            visual_description="甲回头", dialogue="停")
    assert _turnaround_view_for_scene(scene) == "three_quarter_right"
    assert all(word in binding_prompt(scene) for word in ("雨夜屋顶", "靠左", "坐下"))
    assert "起身" in binding_prompt(scene, ending=True)
    assert "坐下" not in binding_prompt(scene, ending=True)
    scenes[0]["environment"] = "室内"
    scene.project.script = json.dumps(script)
    assert not scene_binding(scene)
    assert audit_storyboard(scenes, roster=["甲"])["status"] == "needs_review"


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js")
def test_local_gates_and_dialogue_alignment():
    scene = {"scene_number": 1, "dialogue": "等一下！", "speaker": "林",
             "characters": ["林"], "shot_spec": {"duration_seconds": 4}}
    report = audit_storyboard([scene])
    assert report["status"] == "passed"
    assert report["dialogue"][0]["speaker"] == "林"
    assert report["seconds"] == 4
    assert "h3-structure" in report["skipped"]
    assert len(report["gates"]) == 5
    bad = audit_storyboard([{**scene, "scene_number": 3, "characters": list("甲乙丙丁"),
                             "dialogue": "很长的句子" * 20, "shot_spec": {"duration_seconds": 16}}])
    assert bad["status"] == "needs_review"
    assert {g["id"] for g in bad["gates"] if not g["ok"]} == {
        "segment-id", "segment-cap", "cut-length", "dialogue-fit", "crowd"}


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js")
def test_unplanned_duration_is_estimated():
    result = audit_storyboard([{"scene_number": 1}])
    assert result["estimated_scenes"] == [1]
    assert result["status"] == "estimated"


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js")
def test_silent_insert_does_not_bind_a_placeholder():
    report = audit_storyboard([dict(scene_number=1, characters=[], speaker="无", dialogue="无")],
                              roster=["甲"])
    assert report["status"] == "estimated"
    assert not report["production"]["cast"]
    assert report["production"]["bindings"][0]["speaker"] is None


def test_rewrite_keeps_listener_separate_from_voice():
    from src.services.script_generator import ScriptGenerator
    data = ScriptGenerator._parse_regenerated_scene_fields(
        None, "- 出现角色：[甲，丙]\n- 说话人：乙\n- 人物站位：甲左丙右\n- 对话：停"
    )
    assert data["characters"] == ["甲", "丙"]
    assert data["speaker"] == "乙"
    assert data["blocking"] == "甲左丙右"


def test_failed_gate_overrides_model_approval(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from src.services import script_generator as generator
    reviewer = Mock()
    reviewer.review_story.return_value = {"status": "passed", "review": {"average": 5}}
    monkeypatch.setattr(generator, "audit_storyboard", lambda _, **kwargs: {
        "status": "needs_review", "gates": [{"ok": False, "detail": "E01-02 too long"}]})
    report = generator._review_storyboard(reviewer, {"scenes": [{}]}, tmp_path / "review.json")
    assert report["status"] == "needs_review"
    assert report["review"]["storyboard_issues"] == ["E01-02 too long"]


def test_missing_runtime_is_not_a_pass(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    assert audit_storyboard([{"scene_number": 1}])["status"] == "unavailable"


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js")
def test_return_from_insert_requires_continuity_or_transition():
    asset = dict(asset_id="coat", kind="wardrobe", end_state={"color": "red"})
    next_asset = dict(asset_id="coat", kind="wardrobe", start_state={"color": "blue"})
    scenes = [dict(scene_number=1, shot_spec=dict(continuity_assets=[asset])),
              dict(scene_number=2), dict(scene_number=3, shot_spec=dict(continuity_assets=[next_asset]))]
    report = audit_storyboard(scenes)
    assert report["status"] == "needs_review"
    assert report["continuity"]["conflicts"] == 1
    assert "color" in report["gates"][-1]["detail"]
    next_asset["transition_note"] = "换装后"
    assert audit_storyboard(scenes)["status"] == "estimated"


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js")
def test_offscreen_voice_cannot_have_a_blocking_position():
    scene = dict(scene_number=1, characters=["甲"], speaker="乙", dialogue="停", blocking="乙：画左")
    assert audit_storyboard([scene], roster=["甲", "乙"])["gates"][-1]["id"] == "blocking-cast"


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js")
def test_light_follows_adjacent_set_until_cut_or_reset():
    scenes = [dict(scene_number=i, location_id=location)
              for i, location in enumerate(["A", "A", "B", "B", "B", "B"], 1)]
    scenes[0]["lighting"] = "冷光"
    scenes[3]["lighting"] = "暖光"
    scenes[4]["lighting"] = "顶光"
    scenes[5]["shot_spec"] = {"continuity_assets": [
        {"kind": "environment", "asset_id": "B", "transition_note": "次日"}]}
    bound = audit_storyboard(scenes)["production"]["bindings"]
    assert [b.get("lighting") for b in bound] == ["冷光", "冷光", None, "暖光", "顶光", None]
    assert [b["number"] for b in bound if b["lighting_inherited"]] == [2]


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js")
def test_graph_and_explicit_aliases():
    from src.services.script_generator import ScriptGenerator
    cast = ScriptGenerator._parse_characters(None, "【角色】\n- 林：主角【别名：小林、老师】【关系：周=同事】\n"
                                             "- 周：配角【别名：老师】\n【分镜】")
    shot = dict(scene_number=1, characters=["小林", "周"], speaker="小林", dialogue="停",
                blocking="小林：画左；周：画右", shot_spec={"character_states":[{"character_name":"小林"}]})
    other = dict(characters=["老师"])
    ScriptGenerator._resolve_cast_aliases(cast, [shot, other])
    assert other["characters"] == ["老师"]
    assert shot["characters"] == ["林", "周"]
    assert shot["speaker"] == shot["shot_spec"]["character_states"][0]["character_name"] == "林"
    assert shot["blocking"].startswith("林：")
    board = audit_storyboard([shot], roster=cast, source="第一章 雨夜\n楼顶\n第二章 追逐\n街口")
    review = board["production"]["review"]
    assert review["source"]["chapters"] == 2
    assert review["graph"]["edges"][0]["notes"][0]["text"] == "同事"
    assert review["aliases"][0]["candidates"] == ["林", "周"]
    cast[0]["character_refs"] = {"outfits": {}}
    assert audit_storyboard([shot], roster=cast)["status"] == "needs_review"


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js")
def test_axis_overlap_anchors_and_camera_advice():
    shots = [dict(scene_number=i, characters=["甲", "乙"], location_id="A", camera="全景固定",
                  description="两人对视", shot_spec=dict(shot_role="emotion_reaction", duration_seconds=4))
             for i in range(1, 4)]
    shots[0].update(blocking="甲：画左，看向右；乙：画右", set_anchors="左窗、右门、中央桌")
    result = audit_storyboard(shots)["production"]
    assert result["bindings"][2]["anchors"] == ["左窗", "右门", "中央桌"]
    assert result["bindings"][2]["people"][0]["position"]["x"] == .22
    assert "两人对视" in result["bindings"][0]["direction"]
    assert len(result["review"]["advice"][-1]["notes"]) == 2
    shots[1]["blocking"] = "甲：画右；乙：画右"
    assert any("叠" in e for e in audit_storyboard(shots)["production"]["review"]["errors"])
    shots[1]["blocking"] = "甲：画右；乙：画左"
    assert audit_storyboard(shots)["status"] == "needs_review"
    shots[1]["camera"] = "全景换轴"
    assert audit_storyboard(shots)["status"] == "passed"


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js")
def test_prop_scale_and_optional_prompt_audit():
    shots = [dict(scene_number=i, shot_spec=dict(continuity_assets=[
        dict(kind="prop", asset_id="box", start_state={"scale": scale})]))
        for i, scale in enumerate(["桌面级", "家具级"], 1)]
    report = audit_storyboard(shots)
    assert report["status"] == "needs_review"
    assert "尺度" in report["production"]["review"]["errors"][0]
    shots[0]["h3_prompt"] = "broken"
    assert any(g["id"] == "h3-structure" and not g["ok"] for g in audit_storyboard(shots)["gates"])


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js")
def test_series_pacing_and_planning_pack():
    shots = [dict(scene_number=i, episode_number=i, story_beat="发现" if i == 1 else "",
                  characters=["甲"], description="甲抬头") for i in range(1, 7)]
    direction = audit_storyboard(shots)["production"]["review"]
    assert any(g["id"] == "beat-gap" and not g["ok"] for g in direction["checks"]["outline"])
    assert len(direction["delivery"]["manifest"]) == 6
    assert direction["delivery"]["missing"] > 0


@pytest.mark.parametrize("broken", [
    {"people": None}, {"people": [{"name": "甲"}]}, {"anchors": [None]},
    {"people": [{"name": "甲", "album_view": "front", "position": {"side": "left"}}]},
])
def test_damaged_saved_plan_falls_back_to_scene_prompt(broken):
    from src.services.storyboard_skill import _signature
    item = {"scene_number": 1, "description": "甲走进门"}
    binding = {"source": _signature(item), "number": 1, "people": [], **broken}
    script = {"scenes": [item], "storyboard_audit": {"production": {"bindings": [binding]}}}
    scene = SimpleNamespace(project=SimpleNamespace(script=json.dumps(script)),
                            scene_number=1, visual_description=item["description"], dialogue="")
    assert scene_binding(scene) == {}
    assert binding_prompt(scene) == ""


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js")
def test_blocking_uses_resolved_locations_when_ids_are_implicit():
    def shot(number, room, side):
        return dict(scene_number=number, environment=room, shot_spec={"continuity_assets": [
            dict(kind="blocking", asset_id="actor", start_state={"side": side}, end_state={"side": side})
        ]})

    shots = [shot(1, "客厅", "left"), shot(2, "厨房", "right"), shot(3, "客厅", "right")]
    assert audit_storyboard(shots[:2])["continuity"]["conflicts"] == 0
    report = audit_storyboard(shots)
    assert report["continuity"]["conflicts"] == 1
    assert "1 到 3" in report["gates"][-1]["detail"]
    assert all("location_id" not in shot for shot in shots)


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js")
def test_blank_location_ids_do_not_leak_lighting_across_sets():
    shots = [
        dict(scene_number=1, location_id="  ", environment="屋顶", lighting="冷光"),
        dict(scene_number=2, location_id="  ", environment="室内"),
        dict(scene_number=3, location_id=" A ", lighting="暖光"),
        dict(scene_number=4, location_id="A"),
    ]
    bindings = audit_storyboard(shots)["production"]["bindings"]
    assert [b.get("lighting") for b in bindings] == ["冷光", None, "暖光", "暖光"]
