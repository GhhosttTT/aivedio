"""Local adapter for the pinned shuohao production modules."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess


def _signature(scene):
    fields = ("scene_number", "characters", "description", "speaker", "dialogue", "camera",
              "environment", "lighting", "blocking", "location_id", "shot_spec", "single_action", "emotion",
              "set_anchors", "story_beat", "recipe", "h3_prompt", "episode_number")
    return hashlib.sha256(json.dumps([scene.get(k) for k in fields], sort_keys=True).encode()).hexdigest()


def _usable_binding(binding):
    """Ignore incomplete saved plans before image and video workers consume them."""
    if not isinstance(binding.get("people"), list):
        return False
    for key in ("anchors", "scales"):
        values = binding.get(key, [])
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            return False
    for key in ("location", "lighting", "blocking"):
        if binding.get(key) and not isinstance(binding[key], str):
            return False
    for person in binding["people"]:
        if not isinstance(person, dict):
            return False
        if not all(isinstance(person.get(k), str) and person[k].strip() for k in ("name", "album_view")):
            return False
        if any(person.get(k) and not isinstance(person[k], str) for k in ("start", "end")):
            return False
        pos = person.get("position")
        if pos and (not isinstance(pos, dict)
                    or not all(isinstance(pos.get(k), str) for k in ("side", "row"))
                    or not all(type(pos.get(k)) in (int, float) for k in ("x", "y"))):
            return False
    return True


def scene_binding(scene):
    raw = getattr(getattr(scene, "project", None), "script", None)
    if not isinstance(raw, str):
        return {}
    try:
        script = json.loads(raw)
        items = script["scenes"]
        plan = script["storyboard_audit"]["production"]
        if len(items) != len(plan["bindings"]):
            return {}
        if any(b["source"] != _signature(s) for s, b in zip(items, plan["bindings"])):
            return {}  # Another shot may supply the shared location anchor.
        for item, binding in zip(items, plan["bindings"]):
            if item["scene_number"] != scene.scene_number:
                continue
            if (binding["number"] != scene.scene_number
                    or (item.get("speaker") or "") != (getattr(scene, "character_name", item.get("speaker")) or "")
                    or item.get("description") != scene.visual_description
                    or (item.get("dialogue") or "") != (scene.dialogue or "")):
                return {}
            return binding if _usable_binding(binding) else {}
    except (KeyError, ValueError, TypeError, AttributeError):
        pass
    return {}


def binding_prompt(scene, *, ending=False):
    bound = scene_binding(scene)
    if not bound:
        return ""
    parts = []
    for label, field in (("Location", "location"), ("Lighting", "lighting"), ("Blocking", "blocking")):
        text = bound.get(field)
        if text and text not in ("无", bound.get("location_id")):
            parts.append(f"{label}: {text[:120]}")
    for key in ("anchors", "scales"):
        if bound.get(key):
            parts.append(f"{key}: " + ", ".join(bound[key])[:100])
    for person in bound["people"]:
        if pos := person.get("position"):
            parts.append(f"{person['name']} frame {pos['side']}, {pos['row']} depth")
        state = person.get("end" if ending else "start")
        if state:
            parts.append(f"{person['name']}: {state[:90]}")
    return ". ".join(parts)[:500]


def audit_storyboard(scenes: list[dict], *, roster=None, source=None) -> dict:
    node = shutil.which("node")
    if not node:
        return {"status": "unavailable", "error": "分镜检查需要 Node.js 18 或以上版本"}
    adapter = Path(__file__).resolve().parents[2] / "scripts" / "audit_local_storyboard.mjs"
    try:
        proc = subprocess.run(
            [node, str(adapter)], input=json.dumps({"scenes": scenes, "roster": roster or [],
                                                    "source": source if isinstance(source, str) else ""}, ensure_ascii=False),
            encoding="utf-8", capture_output=True, timeout=12, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        board = json.loads(proc.stdout)
        from src.services.shot_state_continuity import ShotStateContinuityService
        # Staging also resolves sets from environment assets and descriptions.
        # Keep those inferred IDs out of the original script and its signatures.
        bindings = board["production"]["bindings"]
        resolved = (
            {**scene, "location_id": binding["location_id"]}
            for scene, binding in zip(scenes, bindings, strict=True)
        )
        continuity = ShotStateContinuityService().assess(resolved, bridge_inserts=True)
        board["continuity"] = continuity["summary"]
        issues = continuity["conflicts"] + continuity["asset_conflicts"]
        if issues:
            board["status"] = "needs_review"
            board["gates"].append({
                "id": "state-continuity", "ok": False,
                "detail": "；".join(issue["message"] + " " + ", ".join(issue.get("mismatches", {}))
                                    for issue in issues[:12]),
            })
        for scene, binding in zip(scenes, bindings, strict=True):
            binding["source"] = _signature(scene)
        return board
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {"status": "unavailable", "error": f"分镜检查执行失败：{type(exc).__name__}"}
