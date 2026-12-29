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
