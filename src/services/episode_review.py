"""Map the rendered edit to unblended frames and bounded review prompts."""

from __future__ import annotations

from src.services.shot_complexity_service import NO_DIALOGUE_MARKERS


def episode_shots(edit: dict, scenes: list[dict]) -> list[dict]:
    """Resolve pure picture ranges. The two sides of a dissolve must not share a face."""
    if not isinstance(edit, dict) or not isinstance(edit.get("shots"), list):
        raise ValueError("Missing rendered episode shot ranges")
    fps, count = edit.get("fps"), edit.get("video_frames")
    ranges = edit["shots"]
    if type(fps) is not int or fps <= 0 or type(count) is not int or count < 3:
        raise ValueError("Invalid rendered episode frame count or fps")
    if not ranges or not isinstance(scenes, list) or len(scenes) != len(ranges):
        raise ValueError("Rendered episode must have one range for each scene")
    seen = set()
    previous_end = 0
    result = []
    for index, (scene, interval) in enumerate(zip(scenes, ranges)):
        if not isinstance(scene, dict) or not isinstance(interval, dict):
            raise ValueError("Invalid rendered episode scene")
        number = scene.get("scene_number")
        if type(number) is not int or number <= 0 or number in seen:
            raise ValueError("Invalid or duplicate episode scene number")
        seen.add(number)
        start = interval.get("start_frame")
        end = interval.get("end_frame_exclusive")
        if (type(start) is not int or type(end) is not int or not 0 <= start <= previous_end < end <= count
                or (index and start <= result[-1]["start_frame"])):
            raise ValueError("Episode contains a gap, invalid overlap or an obscured scene")
        if index:
            result[-1]["end_frame_exclusive"] = start
            result[-1]["end_seconds"] = round(start / fps, 6)
        shot = {
            key: scene[key] for key in ("character", "visible_names", "dialogue_speaker", "offscreen_dialogue",
                                        "empty_insert", "has_subtitle", "has_audio") if key in scene
        }
        line = str(scene.get("dialogue") or "").strip()
        shot.update({
            "scene_number": number,
            "description": str(scene.get("visual_description") or "")[:280],
            "dialogue": "" if line.lower() in NO_DIALOGUE_MARKERS else line[:180],
            "start_frame": previous_end,
            "end_frame_exclusive": end,
            "start_seconds": round(previous_end / fps, 6),
            "end_seconds": round(end / fps, 6),
            "transition_frames": previous_end - start,
        })
        result.append(shot)
        previous_end = end
    if previous_end != count:
        raise ValueError("Rendered episode has an uncovered ending")
    return result


def window_scene(scene: dict, shots: list[dict]) -> dict:
    """Send only the facts visible in this window, keeping the episode role for finishing scores."""
    names = list(dict.fromkeys(name for shot in shots for name in shot.get("visible_names", []) if name))
    cast = {item["name"]: item for item in scene.get("visible_characters", []) or []
            if isinstance(item, dict) and item.get("name") in names}
    plan = dict(scene.get("shot_plan") or {})
    plan["empty_insert"] = all(shot.get("empty_insert") is True for shot in shots)
    plan["offscreen_dialogue"] = len(shots) == 1 and shots[0].get("offscreen_dialogue") is True
    plan["dialogue_speaker"] = (shots[0].get("dialogue_speaker") or "") if len(shots) == 1 else ""
    plan["cut_boundary"] = len(shots) > 1
    # One frame on either side of a cut cannot establish mouth articulation.
    # Within-shot batches inspect performance, including any actual line.
    return {
        "scene_number": shots[0]["scene_number"],
        "description": "Check the timed shots and the planned cast at each cut.",
        "sequence_shots": shots,
        "shot_plan": plan,
        "dialogue": shots[0].get("dialogue", "") if len(shots) == 1 else "",
        "visible_characters": [cast.get(name, {"name": name}) for name in names],
    }
