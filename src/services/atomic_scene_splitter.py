"""Apply deterministic atomic-shot split plans to a persisted project script."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from src.services.shot_complexity_service import ShotComplexityService


class AtomicSceneSplitError(ValueError):
    """Raised when a scene cannot be safely split without losing story data."""


def build_atomic_scene_split(scene: dict[str, Any], visible_characters: list[str] | None = None) -> list[dict[str, Any]]:
    """Build replacement scene dictionaries while preserving the story contract.

    The operation is intentionally pure. Database renumbering and media
    invalidation belong to the caller so this planner can be tested and used in
    a preview endpoint before anything is mutated.
    """
    if not isinstance(scene, dict):
        raise AtomicSceneSplitError("scene must be an object")
    report = ShotComplexityService().diagnose(
        " ".join(
            str(scene.get(key) or "")
            for key in (
                "description", "precondition", "trigger", "obstacle", "single_action", "result_state",
            )
        ),
        visible_characters or scene.get("characters") or [],
        scene.get("dialogue") or "",
    )
    suggestions = report.suggested_atomic_shots
    if len(suggestions) <= 1:
        raise AtomicSceneSplitError("scene does not contain enough distinct atomic actions to split")

    original_number = scene.get("scene_number")
    if not isinstance(original_number, int) or original_number < 1:
        raise AtomicSceneSplitError("scene_number must be a positive integer")

    result: list[dict[str, Any]] = []
    original_story_beat = str(scene.get("story_beat") or "").strip()
    original_precondition = str(scene.get("precondition") or "").strip()
    original_trigger = str(scene.get("trigger") or "").strip()
    original_obstacle = str(scene.get("obstacle") or "").strip()
    original_result = str(scene.get("result_state") or "").strip()

    for index, suggestion in enumerate(suggestions, start=1):
        item = deepcopy(scene)
        item["scene_number"] = original_number + index - 1
        item["split_from_scene"] = original_number
        item["split_order"] = index
        item["split_count"] = len(suggestions)
        item["description"] = suggestion.get("visual_description") or item.get("description") or ""
        item["visual_description"] = item["description"]
        item["characters"] = list(suggestion.get("visible_characters") or item.get("characters") or [])
        item["camera"] = suggestion.get("camera") or item.get("camera") or "static camera"
        item["story_beat"] = (
            f"{original_story_beat}（原子镜头 {index}/{len(suggestions)}）"
            if original_story_beat
            else f"原镜头 {original_number} 原子动作 {index}/{len(suggestions)}"
        )
        item["precondition"] = original_precondition if index == 1 else (
            result[-1].get("result_state") or "上一原子镜头动作刚刚完成"
        )
        item["trigger"] = original_trigger if index == 1 else "上一原子镜头完成，当前动作自然发生"
        item["obstacle"] = original_obstacle if index == 1 else "无新增阻碍"
        item["single_action"] = suggestion.get("primary_action") or "保持一个可读动作"
        item["result_state"] = (
            original_result if index == len(suggestions) and original_result
            else f"{item['single_action']}完成，等待下一原子镜头"
        )
        # Keep a spoken line exactly once. The first atomic beat owns the
        # original dialogue so timing is not duplicated during recomposition.
        item["dialogue"] = scene.get("dialogue") if index == 1 else None
        item["speaker"] = scene.get("speaker") if index == 1 else None
        result.append(item)
    return result


def apply_atomic_split_to_script(
    script: dict[str, Any],
    scene_number: int,
    visible_characters: list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return a re-numbered script and an evidence-bearing split report."""
    if not isinstance(script, dict):
        raise AtomicSceneSplitError("script must be an object")
    scenes = script.get("scenes")
    if not isinstance(scenes, list):
        raise AtomicSceneSplitError("script.scenes must be a list")
    target_index = next(
        (index for index, item in enumerate(scenes)
         if isinstance(item, dict) and item.get("scene_number") == scene_number),
        None,
    )
    if target_index is None:
        raise AtomicSceneSplitError(f"scene {scene_number} does not exist")

    replacement = build_atomic_scene_split(scenes[target_index], visible_characters)
    updated = deepcopy(script)
    updated_scenes = scenes[:target_index] + replacement + scenes[target_index + 1:]
    for number, item in enumerate(updated_scenes, start=1):
        item["scene_number"] = number
    updated["scenes"] = updated_scenes
    contract = dict(updated.get("script_contract") or {})
    contract["status"] = "needs_review"
    contract["auto_split_applied"] = True
    contract["split_from_scene"] = scene_number
    contract["split_count"] = len(replacement)
    updated["script_contract"] = contract
    return updated, {
        "status": "applied",
        "split_from_scene": scene_number,
        "created_scene_count": len(replacement),
        "new_scene_count": len(updated_scenes),
        "invalidated_from_scene": scene_number,
        "media_rebuild_required": True,
    }
