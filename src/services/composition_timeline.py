"""One media clock for video cuts, local audio pre-laps, and subtitle cues."""

from dataclasses import dataclass
from fractions import Fraction
import math

from src.config import settings


@dataclass(frozen=True)
class SceneTiming:
    video_start: float
    audio_start: float
    end: float
    video_overlap: float
    audio_overlap: float

    @property
    def duration(self) -> float:
        return self.end - self.video_start


def output_frame_count(duration: float | Fraction, fps: int) -> int:
    """FFmpeg fps=round=near rounds positive half-frame ties upward."""
    if not math.isfinite(duration) or duration <= 0 or fps <= 0:
        raise ValueError("Scene timeline duration and fps must be finite and positive")
    return max(1, math.floor(duration * fps + Fraction(1, 2)))


def transition_audio_overlap(plan: dict) -> float:
    transition = plan.get("transition", {})
    if plan.get("audio_strategy") == "dialogue_pre_lap":
        requested = float(settings.GENERATION_VIDEO_DIALOGUE_PRELAP_SECONDS)
    elif transition.get("video") == "crossfade":
        requested = float(transition.get("duration_seconds", 0.0) or 0.0)
    else:
        requested = 0.0
    if not math.isfinite(requested):
        raise ValueError("Audio transition duration must be finite")
    return max(0.0, min(0.12, requested))


def build_composition_timeline(
    durations: list[float | Fraction], editing_plan: list[dict] | None = None,
    *, fps: int | None = None,
) -> list[SceneTiming]:
    if any(not math.isfinite(duration) or duration <= 0 for duration in durations):
        raise ValueError("Scene timeline duration must be finite and positive")
    if editing_plan and len(editing_plan) != len(durations):
        raise ValueError("Editing plan must contain one entry per scene")
    # Integer output frames are the clock for an actual video edit. Standalone
    # audio and subtitle callers can also supply a seconds-only timeline.
    frames = [output_frame_count(duration, fps) for duration in durations] if fps is not None else []
    if frames:
        durations = [count / fps for count in frames]
    result = []
    end_frame = previous_overlap = 0
    for index, duration in enumerate(durations):
        video_overlap = audio_overlap = 0.0
        if editing_plan and index:
            plan = editing_plan[index]
            transition = plan.get("transition", {})
            requested = float(transition.get("duration_seconds", 0.0) or 0.0)
            if not math.isfinite(requested):
                raise ValueError("Video transition duration must be finite")
            if transition.get("video") == "crossfade":
                video_overlap = min(max(0.0, requested), 0.12, durations[index - 1], duration)
            if fps is not None:
                # Round fades down to respect the approved maximum, retaining
                # at least one unblended frame even between two dissolves.
                previous_overlap = min(
                    math.floor(video_overlap * fps + 1e-9),
                    frames[index - 1] - previous_overlap - 1, frames[index] - 1,
                )
                video_overlap = previous_overlap / fps
            audio_overlap = video_overlap
            if plan.get("audio_strategy") == "dialogue_pre_lap":
                audio_overlap = max(video_overlap, min(
                    transition_audio_overlap(plan), durations[index - 1], duration,
                ))
        previous_end = result[-1].end if result else 0.0
        video_start = previous_end - video_overlap
        end = video_start + duration
        if fps is not None:
            end_frame += frames[index] - previous_overlap
            video_start = (end_frame - frames[index]) / fps
            end = end_frame / fps
        result.append(
            SceneTiming(
                video_start=video_start,
                audio_start=previous_end - audio_overlap,
                end=end,
                video_overlap=video_overlap,
                audio_overlap=audio_overlap,
            )
        )
    return result
