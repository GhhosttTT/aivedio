"""Deterministic cross-shot continuity contracts for video generation."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from typing import Iterable

from src.services.scene_context import cast_names, current_item, dialogue_staging, script_scene_map
from src.services.shot_complexity_service import NO_DIALOGUE_MARKERS


@dataclass(frozen=True)
class SequenceShot:
    scene_number: int
    role: str
    character_name: str
    visual_summary: str
    dialogue: str
    duration_seconds: float | None
    has_keyframe: bool
    has_video: bool
    visible_names: tuple[str, ...] = ()
    dialogue_speaker: str = ""
    offscreen_dialogue: bool = False
    empty_insert: bool = False

    def staging(self) -> dict:
        return {
            "character": self.character_name,
            "visible_names": list(self.visible_names),
            "dialogue": self.dialogue,
            "dialogue_speaker": self.dialogue_speaker,
            "offscreen_dialogue": self.offscreen_dialogue,
            "empty_insert": self.empty_insert,
        }


@dataclass(frozen=True)
class SequenceContext:
    sequence_id: str
    current: SequenceShot
    previous: SequenceShot | None
    next: SequenceShot | None
    continuity_contract: tuple[str, ...]
    sequence_shots: tuple[SequenceShot, ...] = ()

    def as_dict(self) -> dict:
        return {
            "sequence_id": self.sequence_id,
            "current": asdict(self.current),
            "previous": asdict(self.previous) if self.previous else None,
            "next": asdict(self.next) if self.next else None,
            "continuity_contract": list(self.continuity_contract),
            "sequence_shots": [asdict(shot) for shot in self.sequence_shots],
        }


@dataclass(frozen=True)
class SequenceSegment:
    """One scene's time range inside a sequence-level generated video."""

    scene_number: int
    start_seconds: float
    end_seconds: float

    @property
    def duration_seconds(self) -> float:
        return round(max(0.0, self.end_seconds - self.start_seconds), 3)

    def as_dict(self) -> dict:
        return {
            "scene_number": self.scene_number,
            "start_seconds": round(self.start_seconds, 3),
            "end_seconds": round(self.end_seconds, 3),
            "duration_seconds": self.duration_seconds,
        }


def build_sequence_context(
    scenes: Iterable[object],
    current_scene_number: int,
    sequence_id: str | None = None,
) -> SequenceContext:
    """Build bounded previous/current/next context around one scene."""
    ordered = sequence_shots(scenes)
    if type(current_scene_number) is not int or current_scene_number <= 0:
        raise ValueError("Scene number must be a positive integer")
    current_index = next(
        (index for index, shot in enumerate(ordered) if shot.scene_number == current_scene_number),
        None,
    )
    if current_index is None:
        raise ValueError(f"Scene {current_scene_number} is not present in sequence")
    return _context(ordered, current_index, sequence_id, include_sequence=True)


def sequence_shots(scenes: Iterable[object], *, project=None) -> tuple[SequenceShot, ...]:
    """Normalize the current script once per project, including explicit empty casts."""
    scripts = {}
    shots = []
    for scene in scenes:
        owner = project if project is not None else getattr(scene, "project", None)
        if id(owner) not in scripts:
            scripts[id(owner)] = script_scene_map(owner)
        item = scripts[id(owner)].get(getattr(scene, "scene_number", None))
        shots.append(_to_sequence_shot(scene, current_item(scene, item)))
    if len({shot.scene_number for shot in shots}) != len(shots):
        raise ValueError("Sequence contains duplicate scene numbers")
    return tuple(sorted(shots, key=lambda shot: shot.scene_number))


def build_sequence_contexts(scenes: Iterable[object], sequence_id: str, *, project=None) -> dict[int, SequenceContext]:
    """For episode reports keep only immediate neighbours, never N copies of N shots."""
    ordered = sequence_shots(scenes, project=project)
    return {shot.scene_number: _context(ordered, index, sequence_id, include_sequence=False)
            for index, shot in enumerate(ordered)}


def _context(ordered: tuple[SequenceShot, ...], current_index: int, sequence_id: str | None,
             *, include_sequence: bool) -> SequenceContext:
    current = ordered[current_index]
    previous = ordered[current_index - 1] if current_index > 0 else None
    following = ordered[current_index + 1] if current_index + 1 < len(ordered) else None

    contract = [
        "preserve character identity, wardrobe, and visual style across adjacent shots",
        "keep the current shot as one continuous action beat",
    ]
    if previous:
        contract.append(f"continue naturally from scene {previous.scene_number} without an unexplained reset")
    if following:
        contract.append(f"end with readable composition that can cut into scene {following.scene_number}")
    if previous and set(current.visible_names).intersection(previous.visible_names):
        contract.append("match recurring characters' screen direction and eyeline")
    if previous and previous.has_video:
        contract.append("use the previous shot as motion and pacing guidance, not as a new character source")

    return SequenceContext(
        sequence_id=sequence_id or "sequence",
        current=current,
        previous=previous,
        next=following,
        continuity_contract=tuple(contract),
        sequence_shots=ordered if include_sequence else (),
    )


def _milliseconds(value, label: str, rounding=ROUND_CEILING, *, allow_zero=False) -> int:
    try:
        seconds = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{label} must be finite and positive") from None
    if (not seconds.is_finite() or seconds < 0 or (not allow_zero and not seconds)
            or seconds > 10**12):
        raise ValueError(f"{label} must be finite and positive")
    return int((seconds * 1000).to_integral_value(rounding=rounding))


def allocate_durations(weights: list[int], budget: int, floors: list[int], ceilings: list[int]) -> list[int]:
    """Allocate integer milliseconds subject to per-shot limits and a fixed sum."""
    if not weights or not len(weights) == len(floors) == len(ceilings):
        raise ValueError("Each shot must have a duration and bounds")
    if (any(w <= 0 or lo <= 0 or hi < lo for w, lo, hi in zip(weights, floors, ceilings))
            or not sum(floors) <= budget <= sum(ceilings)):
        raise ValueError("Sequence duration cannot fit the minimum shot lengths and dialogue timing")
    # Start from the desired lengths. Distribute excess time or remove only
    # available slack, so clamping a short shot never breaks its lower bound.
    result = [max(lo, min(hi, weight)) for weight, lo, hi in zip(weights, floors, ceilings)]
    delta = budget - sum(result)
    if not delta:
        return result
    direction = 1 if delta > 0 else -1
    remaining = abs(delta)
    active = list(range(len(weights)))
    while remaining:
        total = sum(weights[i] for i in active)
        capped = []
        shares = []
        for i in active:
            room = ceilings[i] - result[i] if direction > 0 else result[i] - floors[i]
            whole, remainder = divmod(remaining * weights[i], total)
            if room <= whole:
                capped.append((i, room))
            else:
                shares.append((i, whole, remainder))
        if capped:
            for i, room in capped:
                result[i] += direction * room
                remaining -= room
            active = [i for i, _, _ in shares]
            continue
        for i, whole, _ in shares:
            result[i] += direction * whole
            remaining -= whole
        # Largest remainders get the spare milliseconds, breaking ties in scene order.
        for i, _, _ in sorted(shares, key=lambda row: -row[2])[:remaining]:
            result[i] += direction
        break
    return result


def fallback_sequence_ranges(shots: list[dict], duration_seconds: float) -> list[tuple[int, int]]:
    """Build a provider timeline in integer milliseconds when no cuts were authored."""
    budget = _milliseconds(duration_seconds, "sequence duration", ROUND_FLOOR)
    weights = []
    for shot in shots:
        if not isinstance(shot, dict):
            raise ValueError("Sequence shots must be objects")
        value = shot.get("duration_seconds")
        weights.append(_milliseconds(1 if value is None else value, "shot duration"))
    durations = allocate_durations(weights, budget, [1000] * len(weights), [budget] * len(weights))
    cursor = 0
    ranges = []
    for duration in durations:
        ranges.append((cursor, cursor + duration))
        cursor += duration
    return ranges


def build_sequence_timeline(
    scenes: Iterable[object],
    *,
    max_duration_seconds: float = 30.0,
    default_scene_duration_seconds: float = 4.0,
    minimum_scene_duration_seconds: float = 1.0,
    exact_duration: bool = False,
) -> list[SequenceSegment]:
    """Plan contiguous cuts in milliseconds. Protect recorded lines from trimming."""
    budget = _milliseconds(max_duration_seconds, "max_duration_seconds", ROUND_FLOOR)
    default = _milliseconds(default_scene_duration_seconds, "default_scene_duration_seconds")
    minimum = _milliseconds(minimum_scene_duration_seconds, "minimum_scene_duration_seconds")
    shots = [(_to_sequence_shot(scene), getattr(scene, "audio_path", None)) for scene in scenes]
    shots.sort(key=lambda pair: pair[0].scene_number)
    if not shots:
        raise ValueError("At least one scene is required for a sequence timeline")
    if len({shot.scene_number for shot, _ in shots}) != len(shots):
        raise ValueError("Sequence contains duplicate scene numbers")
    weights, floors, ceilings = [], [], []
    for shot, audio_path in shots:
        measured = 0
        if shot.duration_seconds is not None:
            measured = _milliseconds(shot.duration_seconds, f"Scene {shot.scene_number} duration", allow_zero=True)
        recorded = bool(measured and audio_path and shot.dialogue.lower() not in NO_DIALOGUE_MARKERS)
        floor = max(minimum, measured) if recorded else minimum
        # Match the composition gate's one-second or 15% trailing pause allowance.
        if recorded:
            lower_ms = _milliseconds(shot.duration_seconds, "audio duration", ROUND_FLOOR, allow_zero=True)
            ceiling = max(lower_ms + 1000, lower_ms * 100 // 85)
        else:
            ceiling = budget
        floors.append(floor)
        ceilings.append(ceiling)
        weights.append(max(floor, measured + 300 if measured else default))
    target = budget if exact_duration else min(budget, sum(weights))
    durations = allocate_durations(weights, target, floors, ceilings)
    segments = []
    cursor = 0
    for (shot, _), duration in zip(shots, durations):
        end = cursor + duration
        segments.append(SequenceSegment(shot.scene_number, cursor / 1000, end / 1000))
        cursor = end
    return segments


def _to_sequence_shot(scene: object, item: dict | None = None) -> SequenceShot:
    scene_number = getattr(scene, "scene_number", None)
    if isinstance(scene_number, bool) or not isinstance(scene_number, int) or scene_number <= 0:
        raise ValueError("Scene number must be a positive integer")
    visual = str(getattr(scene, "visual_description", None) or getattr(scene, "image_prompt", None) or "").strip()
    item = item or {}
    names = cast_names(scene, item)
    speaker, offscreen, empty = dialogue_staging(scene, {}, [], {}, item=item)
    if not names and not empty:
        # Preserve legacy records that have a character but no explicit cast.
        name = str(getattr(scene, "character_name", None) or "").strip()
        if name.lower() not in NO_DIALOGUE_MARKERS:
            names = [name]
    dialogue = str(getattr(scene, "dialogue", None) or "").strip()
    return SequenceShot(
        scene_number=scene_number,
        role=str(getattr(scene, "shot_role", None) or "story_shot"),
        character_name=", ".join(names),
        visible_names=tuple(names),
        dialogue_speaker=speaker,
        offscreen_dialogue=offscreen,
        empty_insert=empty,
        visual_summary=visual[:280],
        dialogue="" if dialogue.lower() in NO_DIALOGUE_MARKERS else dialogue[:180],
        duration_seconds=getattr(scene, "audio_duration", None),
        has_keyframe=bool(getattr(scene, "image_path", None)),
        has_video=bool(getattr(scene, "video_path", None)),
    )
