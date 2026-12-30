"""Resolve script facts shared by the still, motion and review pipelines."""

from __future__ import annotations

import json

from src.services.shot_complexity_service import NO_DIALOGUE_MARKERS


def script_payload(project) -> dict:
    try:
        data = json.loads(getattr(project, "script", None) or "{}")
    except (TypeError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def parse_scene_number(value) -> int | None:
    # Some imports use decimal strings. In Python True and 1.0 also equal 1.
    if isinstance(value, str) and len(value) <= 20 and value.isascii() and value.isdecimal():
        value = int(value)
    return value if type(value) is int and value > 0 else None


def index_scenes(payload: dict) -> dict[int, dict]:
    """Omit ambiguous records instead of choosing a different winner in each pipeline."""
    items = payload.get("scenes")
    if not isinstance(items, list):
        return {}
    result = {}
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        number = parse_scene_number(item.get("scene_number"))
        if number is None:
            continue
        if number in seen:
            result.pop(number, None)
            continue
        seen.add(number)
        result[number] = item if type(item["scene_number"]) is int else {**item, "scene_number": number}
    return result


def script_scene_map(project) -> dict[int, dict]:
    return index_scenes(script_payload(project))


def _line(value) -> str:
    text = value.strip() if isinstance(value, str) else ""
    return "" if text.lower() in NO_DIALOGUE_MARKERS else text


def current_item(scene, item: dict | None, *, require_description: bool = False) -> dict:
    """Allow legacy cast-only records while matching every supplied render field."""
    if not isinstance(item, dict) or not item:
        return {}
    if "scene_number" in item:
        number = parse_scene_number(item["scene_number"])
        if number is None or number != parse_scene_number(getattr(scene, "scene_number", None)):
            return {}
    description = item.get("visual_description") or item.get("description")
    if require_description or "description" in item or "visual_description" in item:
        if not isinstance(description, str) or description.strip() != (getattr(scene, "visual_description", "") or "").strip():
            return {}
    if require_description or "dialogue" in item:
        if _line(item.get("dialogue")) != _line(getattr(scene, "dialogue", "")):
            return {}
    if "speaker" in item and hasattr(scene, "character_name"):
        if _line(item["speaker"]) != _line(scene.character_name):
            return {}
    return item


def current_scene(scene, project, *, require_description: bool = False) -> dict:
    item = script_scene_map(project).get(parse_scene_number(getattr(scene, "scene_number", None)))
    return current_item(scene, item, require_description=require_description)


def cast_names(scene, item: dict) -> list[str]:
    visible = current_item(scene, item).get("characters")
    if visible is None:
        name = _line(getattr(scene, "character_name", None))
        visual = getattr(scene, "visual_description", "") or ""
        return [name] if name and name in visual else []
    if isinstance(visible, str):
        visible = [visible]
    if not isinstance(visible, list):
        return []
    return list(dict.fromkeys(name.strip() for name in visible if isinstance(name, str) and name.strip()))


def dialogue_staging(scene, story: dict, visible: list[dict], binding: dict, *,
                     item: dict | None = None) -> tuple[str, bool, bool]:
    """Resolve speaker, offscreen delivery and a deliberately unoccupied insert.

    No loaded character assets does not by itself prove an empty frame. Only a
    current explicit cast list or a matching storyboard binding can do that.
    """
    if item is None:
        item = current_scene(scene, getattr(scene, "project", None))
    people = binding.get("people")
    cast = [str(person.get("name") or "").strip() for person in visible]
    if not cast:
        if isinstance(people, list):
            cast = [person["name"] for person in people]
        elif "characters" in item:
            cast = cast_names(scene, item)
    empty = not cast and (people == [] or item.get("characters") == [])
    if not _line(getattr(scene, "dialogue", None)):
        return "", False, empty
    speaker = _line(story.get("speaker") or item.get("speaker") or getattr(scene, "character_name", ""))
    offscreen = empty or bool(speaker and cast and all(cast) and speaker not in cast)
    return speaker, offscreen, empty
