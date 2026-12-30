"""Apply the composition clock to subtitle cues without a queue or database."""

import re
from pathlib import Path
from uuid import uuid4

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

    merged_subtitles = []
    subtitle_index = 1

    fallback_subtitle_paths = iter(subtitle_paths or [])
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
        current_time_offset = timeline[scene_index].audio_start
        subtitle_path = _scene_subtitle_path(scene)
        if not subtitle_path and not use_scene_subtitle_paths:
            subtitle_path = next(fallback_subtitle_paths, None)

        if subtitle_path:
            # 读取字幕文件
            with open(subtitle_path, "r", encoding="utf-8") as f:
                content = f.read()

            # 解析字幕条目
            entries = re.split(r"\n\n+", content.strip())

            for entry in entries:
                lines = entry.strip().split("\n")
                if len(lines) < 3:
                    continue

                # 解析时间轴
                time_line = lines[1]
                match = re.match(r"(\d{2}:\d{2}:\d{2},\d{3}) --> (\d{2}:\d{2}:\d{2},\d{3})", time_line)
                if not match:
                    continue

                start_time = _parse_srt_time(match.group(1))
                end_time = _parse_srt_time(match.group(2))

                # 调整时间偏移
                new_start_time = start_time + current_time_offset
                new_end_time = end_time + current_time_offset

                # 重新格式化
                new_entry = f"{subtitle_index}\n"
                new_entry += f"{_format_srt_time(new_start_time)} --> {_format_srt_time(new_end_time)}\n"
                new_entry += "\n".join(lines[2:])

                merged_subtitles.append(new_entry)
                subtitle_index += 1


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


def _parse_srt_time(time_str: str) -> float:
    """
    解析 SRT 时间格式为秒数

    Args:
        time_str: SRT 时间字符串（HH:MM:SS,mmm）

    Returns:
        float: 秒数
    """
    match = re.match(r"(\d{2}):(\d{2}):(\d{2}),(\d{3})", time_str)
    if not match:
        return 0.0

    hours = int(match.group(1))
    minutes = int(match.group(2))
    seconds = int(match.group(3))
    milliseconds = int(match.group(4))

    return hours * 3600 + minutes * 60 + seconds + milliseconds / 1000.0


def _format_srt_time(seconds: float) -> str:
    """
    格式化秒数为 SRT 时间格式

    Args:
        seconds: 秒数

    Returns:
        str: SRT 时间字符串（HH:MM:SS,mmm）
    """
    total_milliseconds = max(0, int(round(float(seconds) * 1000)))
    hours, remainder = divmod(total_milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, milliseconds = divmod(remainder, 1_000)

    return f"{hours:02d}:{minutes:02d}:{secs:02d},{milliseconds:03d}"
