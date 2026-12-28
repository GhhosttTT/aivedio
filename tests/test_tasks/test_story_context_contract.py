from types import SimpleNamespace

from src.tasks.review_tasks import current_story
from src.tasks.video_tasks import _current_scene_story_contract


def test_current_story_preserves_causal_shot_contract_from_project_script():
    project = SimpleNamespace(
        script='{"script":"故事摘要","script_contract":{"status":"passed"},"scenes":[{"scene_number":1,"story_beat":"建立目标","precondition":"资料在桌上","trigger":"期限临近","obstacle":"对手拒绝说明来意","single_action":"主角按住资料袋","result_state":"资料仍在控制下","characters":["主角"]}]}',
        outline="大纲",
        theme="主题",
        characters=[SimpleNamespace(name="主角", description="角色")],
    )
    scene = SimpleNamespace(
        scene_number=1,
        visual_description="咖啡店桌边，主角按住资料袋",
        dialogue="无",
        character_name="主角",
    )

    story = current_story(project, [scene])

    assert story["source_outline"] == project.outline
    assert story["script_contract"]["status"] == "passed"
    assert story["scenes"][0]["precondition"] == "资料在桌上"
    assert story["scenes"][0]["result_state"] == "资料仍在控制下"
    assert story["scenes"][0]["obstacle"] == "对手拒绝说明来意"


def test_video_story_contract_uses_matching_scene_and_rejects_stale_edits():
    import json
    from unittest.mock import Mock

    project = SimpleNamespace(script=json.dumps({"scenes": [{
        "scene_number": 1, "description": "she opens the letter", "dialogue": "",
        "trigger": "the letter arrives", "single_action": "she opens it",
        "result_state": "the letter is open",
    }]}))
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = project
    scene = SimpleNamespace(scene_number=1, visual_description="she opens the letter", dialogue=None)
    assert _current_scene_story_contract(scene, 7, db)["single_action"] == "she opens it"
    scene.visual_description = "she closes the letter"
    assert _current_scene_story_contract(scene, 7, db) == {}
