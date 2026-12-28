from types import SimpleNamespace

import pytest

from src.services.script_generator import ScriptGenerator
from src.services.screen_direction import screen_direction, adjust_screen_reference
from src.services.video_director_service import VideoDirectorService


@pytest.mark.parametrize("count", range(16, 31))
def test_launch_outline_keeps_visit_review_and_next_day_evidence(count):
    project = SimpleNamespace(name="上线前夜", theme="产品经理",
        outline="老板要求周五上线，产品经理林岚和研发负责人陈默、设计师乔安走访用户，在评审会上争取灰度，验证次日留存。")
    generator = ScriptGenerator.__new__(ScriptGenerator)
    result = generator._build_safe_fallback_script(project, {}, count)
    shots = result["scenes"]
    assert len(shots) == len({item["single_action"] for item in shots}) == count
    from src.services.shot_state_continuity import ShotStateContinuityService
    report = ShotStateContinuityService().assess(shots)
    assert report["status"] == "documented"
    assert report["summary"]["asset_transitions"] >= 3
    decision = next(item for item in shots if item["story_beat"] == "赢得信任")
    assets = {a["asset_id"]: a for a in decision["shot_spec"]["continuity_assets"]}
    assert assets["prop:灰度发布"]["start_state"]["签字"] == "未签"
    assert assets["prop:灰度发布"]["end_state"]["签字"] == "已签"
    assert assets["prop:全量发布"]["end_state"]["签字"] == "未签"
    assert result["script_contract"]["status"] == "passed"
    assert not result["script_contract"]["split_plans"]
    assert {"老板", "林岚", "陈默", "乔安", "店主"} <= {c["name"] for c in result["characters"]}
    places = [item["environment"] for item in shots]
    dates = ("周一", "用户走访", "深夜", "发布评审会", "周五下午", "周日")
    sequence = [next(i for i, place in enumerate(places) if key in place) for key in dates]
    assert sequence == sorted(sequence)
    assert all(shot["shot_spec"]["purpose"] == shot["story_beat"] for shot in shots)
    assert all(shot["shot_spec"]["duration_seconds"] <= 97 / 25 for shot in shots)
    assert all(shot["speaker"] in shot["characters"] for shot in shots if shot["dialogue"])
    assert all(shot["shot_spec"]["character_states"] for shot in shots if shot["characters"])


def test_do_not_overwrite_explicit_direction():
    shot = dict(story_beat="证据", emotion="焦虑", characters=["林岚"], single_action="林岚看向窗外",
                shot_spec={"purpose": "缓和", "emotion": "疲惫",
                           "character_states": [{"character_name": "林岚", "action": "低头"}]})
    ScriptGenerator._complete_shot_execution_contracts([shot])
    assert shot["shot_spec"]["purpose"] == "缓和"
    assert shot["shot_spec"]["emotion"] == "疲惫"
    assert shot["shot_spec"]["character_states"][0]["action"] == "低头"


def test_screen_evidence_precedes_generic_direction_and_survives_single_frame_workflow():
    scene = SimpleNamespace(visual_description="林岚盯住二次打开率数字，中景，平视双屏",
                            image_prompt="office portrait", dialogue="无", shot_spec=None)
    plan = VideoDirectorService(planning_only=True).plan_scene(
        scene, visible_characters=[{"name": "林岚"}],
        story_contract={"single_action": "林岚盯住数字", "result_state": "发现异常"})
    assert "two computer monitors" in plan.director_prompt[:160]
    assert "发现异常" in plan.director_prompt[:350] and "发现异常" in plan.end_frame_prompt
    assert "looking at camera" in plan.negative_prompt
    assert "monitor" in plan.spatial_plan["character_eyelines"]["林岚"]
    assert plan.spatial_plan["character_positions"]["林岚"] != "center foreground"
    adapter = {"class_type": "IPAdapterFaceID", "inputs": {"weight": .75, "end_at": 1.0}}
    adjust_screen_reference(plan.director_prompt, adapter)
    assert adapter["inputs"] == {"weight": .34, "end_at": .72}
    assert not screen_direction("林岚看向镜头，双屏在身后", 1)
    assert not screen_direction("林岚和陈默核对电脑屏幕", 2)
    assert not screen_direction("屏幕插入特写", 0)


def test_prop_framing_and_paperwork_actions():
    from src.services.screen_direction import prop_direction
    assert "phone fully in frame" in prop_direction("店主在手机首页来回滑动", 1)[0]
    assert "writing" in prop_direction("林岚把对比图摊在回访表旁", 1)[1]
    assert prop_direction("老板在报告上签字", 1) == ("", "")
    assert prop_direction("两人查看手机", 2) == ("", "")


def test_launch_story_preserves_other_named_leads():
    from src.services.launch_story import launch_cast, launch_story
    outline = "老板要求周五上线，主角苏禾和工程师宋明、设计师方晴走访用户，灰度验证留存。"
    roles = launch_cast(outline)
    assert roles == ("苏禾", "宋明", "方晴")
    draft = launch_story([], 29, roles)
    assert "林岚" not in str(draft)
    assert all(name in draft["script"] for name in roles)
    assert not launch_cast("产品经理周五辞职，老板约谈她。")


@pytest.mark.parametrize("action,opening,motion,ending", [
    ("林岚把对比图摊在表旁", "held above", "lowers", "lies flat"),
    ("林岚合上文件夹", "open folder", "folds", "closed folder"),
    ("老板把签字笔推向桌对面", "near side", "slide", "opposite seat"),
    ("老板在灰度单上签字", "blank signature", "traces", "signed line"),
])
def test_director_separates_prop_phases(action, opening, motion, ending):
    from src.services.screen_direction import prop_direction
    assert opening in prop_direction(action, 1)[0]
    scene = SimpleNamespace(visual_description=action, image_prompt=None, dialogue=None, shot_spec={})
    plan = VideoDirectorService(planning_only=True).plan_scene(
        scene, visible_characters=[{"name": action[:2]}], story_contract={"single_action": action})
    assert motion in plan.director_prompt[:200]
    assert ending in plan.end_frame_prompt[:135]
    assert prop_direction("对比图已摊开，老板抬眼", 1) == ("", "")
    assert prop_direction("林岚在手机上点击展开报告", 1) == ("", "")


def test_lift_gaze_respects_eyeline_and_does_not_reverse_camera_direction():
    from src.services.screen_direction import gaze_lift
    action = "老板抬眼看向林岚"
    visual = f"老板低头看表，{action}，反打近景，朝左"
    scene = SimpleNamespace(visual_description=visual, image_prompt=None, dialogue=None, shot_spec={})
    plan = VideoDirectorService(planning_only=True).plan_scene(
        scene, visible_characters=[{"name": "老板"}], story_contract={"single_action": action})
    assert "Eyes rise first" in plan.director_prompt[:100]
    assert "frame left" in plan.end_frame_prompt[:100]
    assert "eyes lowered" in gaze_lift(action, visual, 1).opening
    assert gaze_lift(action, visual, 2) is None
    assert gaze_lift(action, visual + "，随后朝右", 1) is None
    assert gaze_lift("老板抬眼看向镜头", visual, 1) is None
    assert gaze_lift("老板没有抬眼看向同事", visual, 1) is None


def test_hand_insert_without_cast_uses_contact_and_motion_not_an_establishing_shot(monkeypatch):
    from src.services.screen_direction import detail_beat
    from src.tasks import image_tasks

    action = "老板把签字笔推向桌对面"
    visual = f"桌面特写，{action}"
    scene = SimpleNamespace(visual_description=visual, image_prompt=None, dialogue=None, shot_spec={})
    monkeypatch.setattr(image_tasks, "_visible_character_names", lambda *a: [])
    assert "pen lying flat" in image_tasks._composition_constraint(scene, 1, None)
    plan = VideoDirectorService(planning_only=True).plan_scene(
        scene, visible_characters=[], story_contract={"single_action": action})
    assert "slide the pen" in plan.director_prompt[:160]
    assert "portrait" in plan.negative_prompt
    assert detail_beat("桌面特写，林岚合上文件夹", 0).ending.startswith("one closed folder")
    assert not detail_beat("桌面特写，空镜，文件夹已合上", 0)
    assert not detail_beat("两人把笔推向对面，手部特写", 2)
    assert not detail_beat("老板把笔推回桌角", 0)
    assert not detail_beat("手部特写，在手机上签字", 0)


def test_invalid_draft_keyframe_never_starts_looping_decoder(tmp_path, monkeypatch):
    from src.services.draft_media_service import DraftMediaService
    source = tmp_path / "broken.png"
    source.write_bytes(b"not a photo")
    monkeypatch.setattr("src.services.draft_media_service.subprocess.run",
                        lambda *a, **kw: pytest.fail("invalid PNG reached ffmpeg"))
    with pytest.raises(OSError):
        DraftMediaService().generate_video_from_image(str(source), str(tmp_path / "test.mp4"))



def test_director_cut_includes_editable_opening_prompts():
    from src.services.launch_story import trial_prompt
    project = SimpleNamespace(name="上线前夜", theme="产品经理",
        outline="老板要求周五上线，产品经理林岚和研发负责人陈默、设计师乔安走访用户，在评审会上争取灰度，验证次日留存。")
    shots = ScriptGenerator.__new__(ScriptGenerator)._build_safe_fallback_script(project, {}, 16)["scenes"]
    assert [s["story_beat"] for s in shots if not trial_prompt(s)] == []
    assert "unsigned" in trial_prompt(shots[3])
    assert "glasses" in trial_prompt(shots[4])
    assert not trial_prompt({"story_beat": "发布危机"})


def test_local_dialogue_is_directed_without_inventing_speakers():
    from src.services.screen_direction import dialogue_preview_motion
    shot = "林岚抬眼看向老板，近景，朝左"
    assert dialogue_preview_motion(shot, 2) is None
    prompt, negative = dialogue_preview_motion(shot, 1)
    assert "frame left" in prompt and "tearing" in negative


def test_shoulder_beats_prioritize_the_prop_and_do_not_turn_the_actor():
    from src.services.launch_story import trial_prompt
    from src.services.screen_direction import dialogue_preview_motion
    shot = {"story_beat": "发现入口藏错位置", "character_description": "28岁女设计师"}
    assert "smartphone" in trial_prompt(shot) and "face out of frame" in trial_prompt(shot)
    prompt, _ = dialogue_preview_motion("乔安点开头像菜单，过肩近景，手机居中", 1)
    assert "behind" in prompt and "lip movement" not in prompt
