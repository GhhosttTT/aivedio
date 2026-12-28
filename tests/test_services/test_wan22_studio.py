import json
import sys
from pathlib import Path

import pytest

from configs.comfyui_nodes.short_drama_wan import ShortDramaWanEndLatent
from src.config import settings
from src.services.local_video_model_profile import inspect_local_video_workflow
from src.services.production_readiness import ProductionReadinessService


ROOT = Path(__file__).resolve().parents[2]


def test_wan22_optional_ending_preserves_opening_and_motion():
    torch = pytest.importorskip("torch")
    node = ShortDramaWanEndLatent()
    opening = {"samples": torch.randn(1, 48, 5, 4, 4), "noise_mask": torch.ones(1, 1, 5, 4, 4)}
    opening["noise_mask"][:, :, 0] = 0
    assert node.condition(opening)[0] is opening
    tail = torch.randn(1, 48, 1, 4, 4)
    result, = node.condition(opening, {"samples": tail})
    assert torch.equal(result["samples"][:, :, :-1], opening["samples"][:, :, :-1])
    assert torch.equal(result["samples"][:, :, -1:], tail)
    assert result["noise_mask"][0, 0, :, 0, 0].tolist() == [0, 1, 1, 1, 0]
    assert opening["noise_mask"][0, 0, -1, 0, 0] == 1
    with pytest.raises(ValueError):
        node.condition(opening, {"samples": tail[:, :, :, :1]})


def test_real_wan_graph_routes_temporal_tail_to_sampler():
    graph = json.loads((ROOT / "configs/comfyui_workflow_wan22_ti2v_5b.json").read_text())
    assert inspect_local_video_workflow(graph)["end_frame_conditioning"]
    mixer = graph[graph["10"]["inputs"]["latent_image"][0]]
    assert mixer["class_type"] == "ShortDramaWanEndLatent"
    assert graph[mixer["inputs"]["ending"][0]]["inputs"]["index"] == -1
    mixer["inputs"].pop("ending")
    assert not inspect_local_video_workflow(graph)["end_frame_conditioning"]


def test_image_workflow_must_exist_and_bind_inputs(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "GENERATION_REQUIRE_IMAGE_POSTPROCESS", True)
    monkeypatch.setattr(settings, "GENERATION_IMAGE_POSTPROCESS_COMMAND", "")
    service = ProductionReadinessService.__new__(ProductionReadinessService)
    path = tmp_path / "repair.json"
    monkeypatch.setattr(settings, "COMFYUI_IMAGE_REPAIR_WORKFLOW_PATH", str(path))
    for data in (None, b"{}", b"invalid"):
        if data:
            path.write_bytes(data)
        issues = []
        assert not service._image_postprocess_check(issues)["configured"]
        assert issues[0].code == "image_postprocess_not_configured"
    path.write_bytes((ROOT / "configs/comfyui_workflow_image_repair.json").read_bytes())
    issues = []
    assert service._image_postprocess_check(issues)["backend"] == "comfyui"
    assert not issues
    monkeypatch.setattr(settings, "GENERATION_REQUIRE_IMAGE_POSTPROCESS", False)
    service._image_postprocess_check(issues)
    assert issues[0].code == "image_postprocess_not_required"


def test_screen_preview_keeps_gaze_but_respects_other_shot_directions():
    from src.services.screen_direction import screen_preview_motion
    visual = "林岚盯住二次打开率数字，中景，平视双屏"
    positive, negative = screen_preview_motion(visual, 1)
    assert "Locked camera" in positive and visual in positive
    assert "screen crossing the face" in negative
    assert screen_preview_motion(visual, 2) is None
    assert screen_preview_motion(visual + "，转头看向窗外", 1) is None
    assert screen_preview_motion(visual + "，抬手点击", 1) is None


def test_local_worker_uses_backend_interpreter(tmp_path):
    from start_services import build_services
    worker = next(s for s in build_services(tmp_path) if s["name"] == "Celery Worker")
    assert worker["cmd"][:3] == [sys.executable, "-m", "celery"]
