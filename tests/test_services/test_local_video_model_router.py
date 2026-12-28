from src.services.local_video_model_router import choose_local_video_model, local_video_model_candidates


def test_auto_routes_identity_critical_single_subject_to_svd(monkeypatch):
    monkeypatch.setenv("COMFYUI_VIDEO_WORKFLOW_PATH", "svd.json")
    monkeypatch.setenv("LOCAL_VIDEO_MODEL", "auto")
    decision = choose_local_video_model({
        "shot_role": "close_up",
        "action_intensity": "low",
        "camera_movement": "locked camera",
        "visible_characters": [{"name": "Lin Wei"}],
    })
    assert decision.model == "svd"
    assert decision.identity_priority == "high"
    assert "svd" in decision.workflow_path.lower()


def test_auto_routes_multi_character_action_to_wan(monkeypatch):
    monkeypatch.setenv("COMFYUI_WAN_VIDEO_WORKFLOW_PATH", "wan.json")
    monkeypatch.setenv("LOCAL_VIDEO_MODEL", "auto")
    decision = choose_local_video_model({
        "shot_role": "action",
        "action_intensity": "high",
        "camera_movement": "handheld tracking",
        "visible_characters": [{"name": "Lin Wei"}, {"name": "Chen Mo"}],
    })
    assert decision.model == "wan"
    assert decision.motion_priority == "high"
    assert "wan" in decision.workflow_path.lower()


def test_explicit_model_override_wins(monkeypatch):
    monkeypatch.setenv("LOCAL_VIDEO_MODEL", "ltx")
    decision = choose_local_video_model({"shot_role": "close_up"})
    assert decision.model == "ltx"
    assert decision.reason == "explicit_local_video_model_override"


def test_auto_routes_two_bound_characters_to_wan_even_without_action_text(monkeypatch):
    monkeypatch.setenv("LOCAL_VIDEO_MODEL", "auto")
    decision = choose_local_video_model({
        "shot_role": "dialogue",
        "action_intensity": "low",
        "visible_characters": ["Lin Wei", "Chen Mo"],
    })
    assert decision.model == "wan"


def test_production_auto_compares_complementary_model(monkeypatch):
    monkeypatch.setenv("LOCAL_VIDEO_MODEL", "auto")
    plan = {"shot_role": "close_up", "action_intensity": "low", "visible_characters": ["Lin Wei"]}
    assert local_video_model_candidates(plan, "production") == ["svd", "wan"]
    assert local_video_model_candidates(plan, "preview") == ["svd"]


def test_preview_uses_fast_model_for_multi_character_action(monkeypatch):
    monkeypatch.setenv("LOCAL_VIDEO_MODEL", "auto")
    monkeypatch.setenv("GENERATION_VIDEO_PREVIEW_MODEL", "svd")
    plan = {
        "shot_role": "action",
        "action_intensity": "high",
        "visible_characters": ["Lin Wei", "Chen Mo"],
    }
    assert local_video_model_candidates(plan, "preview") == ["svd"]
