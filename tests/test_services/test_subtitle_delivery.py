"""The same SRT cues must survive generation, review and final rendering."""
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.config import settings
from src.services.subtitle_generator import SubtitleGenerator
from src.services.subtitle_quality_service import assess_subtitle_timeline
from src.services.subtitle_timeline import merge_subtitles
from src.tasks import composition_tasks


def scene_with_srt(tmp_path, content, text, **overrides):
    path = tmp_path / "shot.srt"
    path.write_bytes(content.encode("utf-8"))
    report = {"status": "passed", "expected_text": text,
              "subtitle_sha256": hashlib.sha256(path.read_bytes()).hexdigest(), **overrides}
    path.with_suffix(".quality.json").write_text(json.dumps(report))
    return SimpleNamespace(id=1, scene_number=1, audio_duration=2.0, dialogue=text,
                           subtitle_path=path, video_path="video.mp4")


@pytest.mark.parametrize("index,separator", [("1\r\n", ","), ("", "."), ("17\r\n", ".")])
def test_review_and_merge_share_a_lossless_srt_parser(tmp_path, index, separator):
    content = ("\ufeff" + index + "00:00:00,000\t-->\t00:00:00,800\r\n拨打\r\n110\r\n \t\r\n"
               "2\r\n00:00:00,800  -->  00:00:02,000\r\n2026\r\n").replace(",", separator)
    scene = scene_with_srt(tmp_path, content, "拨打110，2026")
    composition_tasks._require_scene_subtitles([scene])
    output = tmp_path / "final.srt"
    merge_subtitles([], str(output), [scene])
    assert output.read_text() == ("1\n00:00:00,000 --> 00:00:00,800\n拨打\n110\n\n"
                                  "2\n00:00:00,800 --> 00:00:02,000\n2026")
    assert assess_subtitle_timeline(output.read_text(), scene.dialogue)["status"] == "passed"


@pytest.mark.parametrize("broken", [
    "2\n00:00:01,000 --> 00:00:01,500",
    "2\n00:00:75,000 --> 00:00:80,000\n错",
    "2\n00:00:01,000 --> 00:00:00,900\n错",
    "2\n00:00:00,999 --> 00:00:01,900\n错",
    "junk\n00:00:01,000 --> 00:00:01,500\n错",
    "2\n00:00:01,000 --> 00:00:01,500\n错\n3\n00:00:01,500 --> 00:00:01,900\n漏",
])
def test_invalid_srt_never_overwrites_good_merged_output(tmp_path, broken):
    content = "1\n00:00:00,000 --> 00:00:01,000\n等\n\n" + broken
    scene = scene_with_srt(tmp_path, content, "等")
    output = tmp_path / "final.srt"
    output.write_text("previous")
    with pytest.raises(ValueError, match="subtitle"):
        merge_subtitles([], str(output), [scene])
    assert output.read_text() == "previous"
    assert assess_subtitle_timeline(content)["status"] == "needs_review"


@pytest.mark.parametrize("reported", [{}, {"total_duration_seconds": 1}, {"total_duration_seconds": True},
                                      {"total_duration_seconds": float("nan")}, {"total_duration_seconds": "3"}])
def test_actual_cue_end_cannot_hide_behind_reported_duration(tmp_path, reported):
    scene = scene_with_srt(tmp_path, "1\n00:00:00,000 --> 00:00:03,000\n停", "停", **reported)
    composer = Mock()
    composer._get_duration.return_value = 2.0
    with pytest.raises(ValueError, match="subtitle"):
        composition_tasks._require_scene_subtitles([scene], composer)


@pytest.mark.parametrize("value", [[], None, {"issues": [{"code": "overlap"}]}, {"entry_count": 2},
                                    {"total_duration_seconds": 1.8}])
def test_corrupt_or_contradictory_reports_fail_closed(tmp_path, value):
    scene = scene_with_srt(tmp_path, "1\n00:00:00,000 --> 00:00:01,000\n停", "停")
    path = scene.subtitle_path.with_suffix(".quality.json")
    if isinstance(value, dict):
        value = {**json.loads(path.read_text()), **value}
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="subtitle quality report"):
        composition_tasks._require_scene_subtitles([scene])


@pytest.mark.parametrize("transition,expected", [
    ({"audio_strategy": "dialogue_pre_lap", "transition": {"video": "hard_cut"}}, .92),
    ({"transition": {"video": "crossfade", "duration_seconds": .12}}, .88),
])
def test_incoming_dialogue_takes_over_the_subtitle_lane(tmp_path, monkeypatch, transition, expected):
    monkeypatch.setattr(settings, "GENERATION_VIDEO_DIALOGUE_PRELAP_SECONDS", .08)
    scenes = []
    for number, line in enumerate(["停下！", "没时间了。"], 1):
        path = tmp_path / f"{number}.srt"
        path.write_text("1\n00:00:00,000 --> 00:00:01,000\n" + line)
        scenes.append(SimpleNamespace(scene_number=number, subtitle_path=path, dialogue=line, audio_duration=1.0))
    output = tmp_path / "final.srt"
    merge_subtitles([], str(output), scenes, editing_plan=[{}, transition])
    audit = assess_subtitle_timeline(output.read_text())
    assert audit["status"] == "passed"
    first, second = audit["entries"]
    assert first["end"] == second["start"] == expected
    assert second["end"] == round(expected + 1, 3)
    assert [first["text"], second["text"]] == ["停下！", "没时间了。"]


def test_render_audit_rejects_an_incomplete_timeline_before_sampling(tmp_path, monkeypatch):
    target = tmp_path / "final.mp4"
    target.with_suffix(".srt").write_text("1\n00:00:00,000 --> 00:00:01,000\n可见\n\n2\n坏时间")
    inspect = Mock(return_value={"status": "available", "score": 1.0})
    monkeypatch.setattr(composition_tasks.LocalizationQualityService, "inspect_rendered_subtitles", inspect)
    audit = composition_tasks._final_rendered_subtitle_visual_audit(str(target))
    assert audit["status"] == "unavailable" and audit["issues"]
    inspect.assert_not_called()


def test_generated_subtitle_boundaries_are_contiguous_and_round_once(tmp_path):
    generator = SubtitleGenerator()
    assert generator._format_time(1.001) == "00:00:01,001"
    assert generator._format_time(59.9998) == "00:01:00,000"
    cues = generator.split_dialogue_timeline("停。走。看。听。说。", 1.001, 3.333)
    path = tmp_path / "generated.srt"
    generator.generate_srt(cues, str(path))
    entries = assess_subtitle_timeline(path.read_text())["entries"]
    assert len(entries) == 5
    assert entries[0]["start"] == 1.001 and entries[-1]["end"] == 4.334
    assert all(a["end"] == b["start"] for a, b in zip(entries, entries[1:]))


def test_coverage_excludes_extra_spoken_text():
    result = assess_subtitle_timeline("1\n00:00:00,000 --> 00:00:02,000\n停下，我不同意。", "停下")
    assert any(issue["code"] == "text_coverage" for issue in result["issues"])


def test_decimal_time_and_punctuation_runs_stay_with_their_line():
    text = "8:30到，带上3.5万？！"
    cues = SubtitleGenerator().split_dialogue_timeline(text, 0.0, 4.0)
    assert [c["text"] for c in cues] == ["8:30到，", "带上3.5万？！"]
    assert not composition_tasks._subtitle_matches_dialogue("1\n00:00:00,000 --> 00:00:02,000\n35万", "3.5万")


@pytest.mark.parametrize("start", ["000", "950"])
def test_transition_cannot_erase_or_make_a_cue_unreadable(tmp_path, start):
    first, second = tmp_path / "one.srt", tmp_path / "two.srt"
    first.write_text(f"1\n00:00:00,{start} --> 00:00:01,000\n" + "读" * 11)
    second.write_text("1\n00:00:00,000 --> 00:00:01,000\n下一句")
    scenes = [SimpleNamespace(audio_duration=1.0, subtitle_path=p) for p in (first, second)]
    with pytest.raises(ValueError, match="subtitle"):
        merge_subtitles([], str(tmp_path / "final.srt"), scenes,
                        editing_plan=[{}, {"transition": {"video": "crossfade", "duration_seconds": .12}}])
    assert not (tmp_path / "final.srt").exists()
