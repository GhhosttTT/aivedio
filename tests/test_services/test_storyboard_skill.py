import shutil

import pytest

from src.services.storyboard_skill import audit_storyboard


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


def test_failed_gate_overrides_model_approval(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from src.services import script_generator as generator
    reviewer = Mock()
    reviewer.review_story.return_value = {"status": "passed", "review": {"average": 5}}
    monkeypatch.setattr(generator, "audit_storyboard", lambda _: {
        "status": "needs_review", "gates": [{"ok": False, "detail": "E01-02 too long"}]})
    report = generator._review_storyboard(reviewer, {"scenes": [{}]}, tmp_path / "review.json")
    assert report["status"] == "needs_review"
    assert report["review"]["storyboard_issues"] == ["E01-02 too long"]


def test_missing_runtime_is_not_a_pass(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    assert audit_storyboard([{"scene_number": 1}])["status"] == "unavailable"
