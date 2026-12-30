"""Apply the composition clock to subtitle cues without a queue or database."""

from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from src.config import settings
from src.services.subtitle_quality_service import (
    SubtitleCue, cue_readable, format_srt_ms, matches_dialogue, parse_srt,
)
from src.services.composition_timeline import SceneTiming, build_composition_timeline
from src.services.shot_complexity_service import NO_DIALOGUE_MARKERS
from src.utils.logger import get_logger

logger = get_logger(__name__)


def merge_subtitles(
    subtitle_paths: list,
    output_path: str,
    scenes: list,
    video_composer=None,
    editing_plan: list[dict] | None = None,
    timeline: list[SceneTiming] | None = None,
) -> None:
    """
    合并多个字幕文件

    Args:
        subtitle_paths: 字幕文件路径列表
        output_path: 输出路径
        scenes: 分镜列表
    """

    merged: list[SubtitleCue] = []

    fallback_subtitle_paths = iter(subtitle_paths or [])
    aligned_paths = len(subtitle_paths or []) == len(scenes)
    use_scene_subtitle_paths = any(_scene_subtitle_path(scene) for scene in scenes)
    if timeline is None:
        timeline = build_composition_timeline(
            [_scene_composition_duration(scene, video_composer) for scene in scenes], editing_plan,
        )
    if len(timeline) != len(scenes):
        raise ValueError("Timeline must contain one entry per subtitle scene")

    for scene_index, scene in enumerate(scenes):
        # Standalone timelines can omit dialogue entirely. A production
        # scene explicitly marked silent must never borrow an old caption.
        line = getattr(scene, "dialogue", ...)
        if line is None or (isinstance(line, str) and line.strip().lower() in NO_DIALOGUE_MARKERS):
            continue
        timing = timeline[scene_index]
        offset = round(timing.audio_start * 1000)
        subtitle_path = _scene_subtitle_path(scene)
        if not subtitle_path and not use_scene_subtitle_paths:
            subtitle_path = subtitle_paths[scene_index] if aligned_paths else next(fallback_subtitle_paths, None)
        if not subtitle_path:
            if isinstance(line, str):
                raise ValueError(f"Scene {scene_index + 1}: missing subtitle for dialogue")
            continue
        cues, issues = parse_srt(Path(subtitle_path).read_text(encoding="utf-8"))
        if issues:
            raise ValueError(f"Scene {scene_index + 1}: invalid subtitle timeline ({issues[0]['code']})")
        if isinstance(line, str) and not matches_dialogue(cues, line):
            raise ValueError(f"Scene {scene_index + 1}: subtitle text changed before merge")

        # A pre-lap or dissolve can start the next line before the outgoing
        # caption ends. The incoming dialogue keeps its actual audio onset.
        incoming = offset + cues[0].start_ms
        if merged and incoming < merged[-1].end_ms:
            outgoing = replace(merged[-1], end_ms=incoming)
            if outgoing.end_ms <= outgoing.start_ms:
                raise ValueError(f"Scene {scene_index + 1}: transition would erase a subtitle")
            if not cue_readable(outgoing, settings.SUBTITLE_MAX_READING_UNITS_PER_SECOND):
                raise ValueError(f"Scene {scene_index + 1}: transition makes subtitle reading speed too fast")
            merged[-1] = outgoing
        end = round(timing.end * 1000)
        for cue in cues:
            shifted = SubtitleCue(len(merged) + 1, offset + cue.start_ms, offset + cue.end_ms, cue.text)
            if shifted.end_ms > end:
                if (shifted.end_ms - end > round(1000 / max(1, settings.GENERATION_VIDEO_OUTPUT_FPS))
                        or shifted.start_ms >= end):
                    raise ValueError(f"Scene {scene_index + 1}: subtitle timeline exceeds video duration")
                shifted = replace(shifted, end_ms=end)
                if not cue_readable(shifted, settings.SUBTITLE_MAX_READING_UNITS_PER_SECOND):
                    raise ValueError(f"Scene {scene_index + 1}: trimmed subtitle reading speed too fast")
            merged.append(shifted)

    merged_subtitles = [
        f"{cue.index}\n{format_srt_ms(cue.start_ms)} --> {format_srt_ms(cue.end_ms)}\n{cue.text}"
        for cue in merged
    ]

    # Publish the merged timeline atomically so a failed composition never
    # exposes a truncated or partially shifted subtitle file.
    destination = Path(output_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{uuid4().hex}.part")
    try:
        temporary.write_text("\n\n".join(merged_subtitles), encoding="utf-8")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def _scene_subtitle_path(scene) -> str | Path | None:
    subtitle_path = getattr(scene, "subtitle_path", None)
    return subtitle_path if isinstance(subtitle_path, (str, Path)) and subtitle_path else None


def _scene_composition_duration(scene, video_composer=None) -> float:
    """Return the time this scene occupies in the final concat timeline."""

    if video_composer and getattr(scene, "video_path", None):
        try:
            duration = float(video_composer._get_duration(scene.video_path))
            if duration > 0:
                return duration
        except Exception as exc:
            logger.warning(
                "Cannot probe scene video duration for subtitle merge: scene={}, error={}",
                getattr(scene, "scene_number", None),
                exc,
            )
    audio_duration = getattr(scene, "audio_duration", None)
    if isinstance(audio_duration, (int, float)) and audio_duration > 0:
        return float(audio_duration)
    if video_composer and getattr(scene, "audio_path", None):
        try:
            duration = float(video_composer._get_duration(scene.audio_path))
            if duration > 0:
                return duration
        except Exception as exc:
            logger.warning(
                "Cannot probe scene audio duration for subtitle merge: scene={}, error={}",
                getattr(scene, "scene_number", None),
                exc,
            )
    return 0.0
