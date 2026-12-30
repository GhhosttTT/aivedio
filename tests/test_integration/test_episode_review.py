"""Real FFmpeg inputs with a deterministic stand-in for the vision model."""
import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from src.services import generation_review as review
from src.services.episode_review import episode_shots
from src.services.review_frame_sampling import _frame_selector


def episode(count=17, length=100):
    scenes = []
    for i in range(count):
        name = f"人物{i}"
        visible = [] if i == 0 else [name]
        if i == 3:
            visible.append("同伴")
        scenes.append({
            "scene_number": 10 + i, "visible_names": visible, "character": ", ".join(visible),
            "empty_insert": not visible, "offscreen_dialogue": i == 1,
            "dialogue_speaker": "画外" if i == 1 else name if i == 2 else "",
            "visual_description": f"镜头动作{i}", "dialogue": f"对白{i}" if i in (1, 2) else "",
        })
    return {
        "scene_number": "final_composition", "shot_plan": {"shot_role": "final_composed_short_drama"},
        "scenes": scenes, "dialogue": "不应扩散到每组画面" * 512,
        "visible_characters": [{"name": name, "appearance": name} for s in scenes for name in s["visible_names"]],
        "rendered_edit": {
            "fps": 25, "video_frames": count * length,
            "shots": [{"start_frame": i * length, "end_frame_exclusive": (i + 1) * length}
                      for i in range(count)],
        },
    }


def make_video(tmp_path, size):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and ffprobe are required")
    path = tmp_path / "episode.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=128x72:rate=25",
                    "-frames:v", str(size), "-c:v", "libx264", str(path)], check=True, timeout=60)
    return path


def score_window(instruction, payload, schema, images):
    assert len(images) == 2
    assert all(Path(image).is_file() for image in images)
    scene = payload["scene"]
    evidence = {"score": 5, "evidence": "Synthetic test evidence for each dimension."}
    data = dict.fromkeys(("story_match", "composition", "aesthetic_quality", "visual_integrity",
                          "facial_identity", "identity_consistency", "temporal_consistency"), evidence)
    for key, features in [
        ("episode_continuity_scores", review.EPISODE_CONTINUITY_FEATURES),
        ("final_composition_finishing_scores", review.FINAL_COMPOSITION_FINISHING_FEATURES),
        ("video_aesthetic_scores", review.VIDEO_AESTHETIC_FEATURES),
        ("platform_reference_scores", review.PLATFORM_REFERENCE_FEATURES),
        ("video_performance_scores", review.performance_features(scene)),
    ]:
        data[key] = dict.fromkeys(features, evidence)
    if any(len(s["visible_names"]) >= 2 for s in scene["sequence_shots"]):
        data["character_distinctiveness_scores"] = dict.fromkeys(review.CHARACTER_DISTINCTIVENESS_FEATURES, evidence)
    return schema(**data, reviewed_frames=payload["temporal_window"]["sample_indices"], issues=[])


def test_long_episode_covers_every_cut_without_weakening_clip_limits(tmp_path):
    scene = episode()
    video = make_video(tmp_path, 1700)
    with pytest.raises(review.ReviewError, match="59 seconds"):
        review.GenerationReviewService.sample_frames(video, tmp_path / "clips")
    reviewer = review.LlamaCppReviewer()
    reviewer.evaluate = Mock(side_effect=score_window)
    path = tmp_path / "review.json"
    report = review.GenerationReviewService(reviewer).review_video(str(video), scene, path)
    assert report["status"] == "passed", report.get("error")
    assert report["sampling_contract"]["strategy"] == "rendered_shot_boundaries"
    assert report["sampling_contract"]["duration_seconds"] == 68
    assert report["sampling_contract"]["complete_clip_evidence"] is True
    assert report["sampling_contract"]["boundary_count"] == 16
    assert len(report["frames"]) == 85 and len(report["batches"]) == 84
    assert all(len(f["sha256"]) == 64 for f in report["frames"])
    assert json.loads(path.read_text())["scene"]["dialogue"] == scene["dialogue"]
    cuts = []
    for call, batch in zip(reviewer.evaluate.call_args_list, report["batches"]):
        payload = call.args[1]
        window = payload["scene"]
        first, last = payload["frames"]
        numbers = batch["scene_numbers"]
        assert [s["scene_number"] for s in window["sequence_shots"]] == numbers
        assert window["shot_plan"]["shot_role"] == "final_composed_short_drama"
        assert "不应扩散" not in json.dumps(window, ensure_ascii=False) and len(window["visible_characters"]) <= 3
        assert batch["video_performance_gate"]["status"] == "passed"
        assert batch["episode_continuity_gate"]["status"] == "passed"
        assert batch["final_composition_finishing_gate"]["status"] == "passed"
        assert ("character_distinctiveness_gate" in batch) == (13 in numbers)
        features = batch["video_performance_gate"]["scores"]
        assert ("speech_timing" in features) == (numbers == [12])
        if numbers == [10]:
            assert list(features) == ["action_intent"]
        if numbers == [11]:
            assert window["shot_plan"]["offscreen_dialogue"] and window["dialogue"] == "对白1"
        if len(numbers) == 2:
            assert not window["dialogue"] and window["shot_plan"]["cut_boundary"]
            cuts.append((first["source_frame_index"], last["source_frame_index"]))
    assert cuts == [(n - 1, n) for n in range(100, 1700, 100)]


def test_review_skips_blended_frames_and_compares_actual_neighbours(tmp_path):
    video = make_video(tmp_path, 75)
    scene = episode(3, 25)
    scene["rendered_edit"]["shots"][1]["start_frame"] = 22
    scene["rendered_edit"]["shots"][2]["start_frame"] = 48
    reviewer = Mock()
    reviewer.evaluate.side_effect = score_window
    report = review.GenerationReviewService(reviewer).review_video(str(video), scene, tmp_path / "r.json")
    assert report["status"] == "passed", report.get("error")
    assert report["sampling_contract"]["excluded_blend_frames"] == 5
    assert [f["source_frame_index"] for f in report["frames"]] == [0, 10, 21, 25, 36, 47, 50, 62, 74]
    assert [b["scene_numbers"] for b in report["batches"] if len(b["scene_numbers"]) == 2] == [[10, 11], [11, 12]]


@pytest.mark.parametrize("fault", ["gap", "covered", "count", "duplicate", "missing", "uncovered", "booleans"])
def test_bad_edit_is_rejected_before_decoding(tmp_path, fault):
    scene = episode(3, 25)
    edit = scene["rendered_edit"]
    if fault == "gap":
        edit["shots"][1]["start_frame"] += 1
    elif fault == "covered":
        edit["shots"][2]["start_frame"] = 24
    elif fault == "count":
        edit["shots"].pop()
    elif fault == "duplicate":
        scene["scenes"][2]["scene_number"] = 10
    elif fault == "missing":
        edit.pop("shots")
    elif fault == "booleans":
        edit["fps"] = True
    else:
        edit["video_frames"] += 1
    with pytest.raises(ValueError):
        episode_shots(edit, scene["scenes"])


@pytest.mark.parametrize("fault", ["duration", "rate"])
def test_wrong_render_is_never_scored(tmp_path, fault):
    video = make_video(tmp_path, 75)
    scene = episode(3, 25 if fault == "rate" else 24)
    if fault == "rate":
        scene["rendered_edit"]["fps"] = 24
    reviewer = Mock()
    report = review.GenerationReviewService(reviewer).review_video(str(video), scene, tmp_path / "r.json")
    assert report["status"] == "error" and "timestamps" in report["error"]
    reviewer.evaluate.assert_not_called()


def test_balanced_selector_scales_to_episode_sample_budget():
    selector = _frame_selector(list(range(0, 24000, 10)))
    assert len(selector) < 64000 and selector.count("eq(n,") == 2400


def test_changed_sample_during_review_cannot_pass(tmp_path):
    video = make_video(tmp_path, 75)
    reviewer = Mock()

    def replace(instruction, payload, schema, images):
        result = score_window(instruction, payload, schema, images)
        Path(images[0]).write_bytes(b"other frame")
        return result

    reviewer.evaluate.side_effect = replace
    report = review.GenerationReviewService(reviewer).review_video(str(video), episode(3, 25), tmp_path / "r.json")
    assert report["status"] == "error" and "Sample image changed" in report["error"]


def test_local_reviewer_sends_frame_positions_without_storage_details(monkeypatch):
    client = Mock()
    client.__enter__ = Mock(return_value=client)
    client.__exit__ = Mock(return_value=False)
    data = {key: {"score": 4, "evidence": "Specific visible evidence."} for key in (
        "story_match", "composition", "aesthetic_quality", "visual_integrity", "facial_identity",
        "identity_consistency", "temporal_consistency",
    )}
    client.post.return_value.json.return_value = {"choices": [{"finish_reason": "stop", "message": {
        "content": review.FrameReview(**data, reviewed_frames=[3, 4], issues=[]).model_dump_json(),
    }}]}
    monkeypatch.setattr(review.httpx, "Client", Mock(return_value=client))
    frames = [{"index": i, "timestamp": i / 10, "image_position": i - 3, "scene_number": 17,
               "sha256": "evidence-only", "path": "/frames/local.jpg"} for i in (3, 4)]
    review.LlamaCppReviewer().evaluate("review", {"frames": frames, "temporal_window": {"sample_indices": [3, 4]}},
                                      review.FrameReview)
    sent = json.loads(client.post.call_args.kwargs["json"]["messages"][1]["content"])
    assert [f["image_position"] for f in sent["frames"]] == [0, 1]
    assert all(f["scene_number"] == 17 and "path" not in f and "sha256" not in f for f in sent["frames"])
    assert all(f["sha256"] == "evidence-only" for f in frames)
