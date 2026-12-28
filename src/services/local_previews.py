"""Read project-owned trial clips separately from approved production assets."""
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import httpx


def local_device(base_url: str) -> dict | None:
    """Report live device evidence only for a loopback ComfyUI server."""
    try:
        url = urlsplit(base_url)
        if url.scheme not in ("http", "https") or url.hostname not in {"localhost", "127.0.0.1", "::1"}:
            return None
        with httpx.Client(timeout=1.5, trust_env=False, follow_redirects=False) as client:
            response = client.get(base_url.rstrip("/") + "/system_stats")
            response.raise_for_status()
            device = response.json()["devices"][0]
            info = {"name": str(device["name"]).split(" : ")[0][:100],
                    "vram_gb": round(int(device["vram_total"]) / 2**30, 1)}
            # /prompt exposes only the engine-wide count. Never request other users' workflows.
            try:
                counts = client.get(base_url.rstrip("/") + "/prompt")
                counts.raise_for_status()
                remaining = counts.json()["exec_info"]["queue_remaining"]
                if type(remaining) is int and remaining >= 0:
                    info["remaining"] = remaining
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                pass
            return info
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, TypeError, KeyError, IndexError, OverflowError):
        return None


def preview_catalog(project_dir: Path, scenes: dict[int, int]) -> list[dict]:
    """An optional local index describes edited cuts. Other files must belong to a scene."""
    folder = project_dir / "previews"
    try:
        if not folder.is_dir() or folder.resolve() != folder:
            return []
    except (ValueError, OSError, RuntimeError):
        return []
    try:
        index = folder / "reels.json"
        curated = []
        if index.is_file() and index.resolve() == index and index.stat().st_size <= 256_000:
            curated = json.loads(index.read_text(encoding="utf-8"))
    except (ValueError, OSError, RuntimeError):
        curated = []
    clips = []
    seen = set()

    def add(path: Path, title: str, note: str, chapters=None):
        try:
            if path.resolve().parent != folder or path.is_symlink() or not path.is_file() or path.name in seen:
                return
            stat = path.stat()
            if stat.st_size:
                clips.append({"path": str(path), "title": title[:80], "note": note[:180],
                              "modified_at": int(stat.st_mtime)})
                if isinstance(chapters, list):
                    clips[-1]["chapters"] = [
                        {"title": c["title"][:60], "seconds": c["seconds"]} for c in chapters[:80]
                        if isinstance(c, dict) and isinstance(c.get("title"), str) and c["title"].strip()
                        and type(c.get("seconds")) in (int, float) and 0 <= c["seconds"] < 86400
                    ]
                seen.add(path.name)
        except (OSError, RuntimeError):
            return

    if isinstance(curated, list):
        for item in curated[:50]:
            if not isinstance(item, dict):
                continue
            name = item.get("file")
            if isinstance(name, str) and not name.startswith("scene_") and re.fullmatch(r"[a-zA-Z0-9_-]{1,96}\.mp4", name):
                add(folder / name, str(item.get("title") or name), str(item.get("note") or ""), item.get("chapters"))
    split = len(clips)
    for path in folder.glob("scene_*.mp4"):
        match = re.fullmatch(r"scene_(\d{1,18})_[\da-fA-F-]{36}\.mp4", path.name)
        if match and int(match[1]) in scenes:
            add(path, f"第 {scenes[int(match[1])]} 镜", "分镜试拍 · 未经成片审核")
    return clips[:split] + sorted(clips[split:], key=lambda c: c["modified_at"], reverse=True)


def trial_frame_path(scene) -> Path:
    """Unapproved stills are tied to this scene and never written to its production image_path."""
    from src.services.generation_review import fingerprint
    from src.utils.storage import storage_manager

    root = storage_manager.base_path.resolve() / "projects" / str(scene.project_id)
    folder = root / "previews" / "frames"
    if folder.resolve() != folder:
        raise ValueError("试拍目录无效")
    revision = fingerprint([scene.visual_description, scene.image_prompt, scene.character_name,
                            scene.project.script if scene.project else None])
    return folder / f"{scene.id}-{revision}.png"


def preview_opening(scene) -> Path:
    from src.utils.storage import storage_manager

    root = storage_manager.base_path.resolve() / "projects" / str(scene.project_id)
    opening = Path(scene.image_path).resolve() if scene.image_path else trial_frame_path(scene)
    if opening.resolve() != opening or not opening.is_relative_to(root) or not opening.is_file():
        raise ValueError("分镜关键帧不存在或不属于当前项目")
    return opening


def scene_signature(scene) -> str:
    from src.config import settings
    from src.services.generation_review import fingerprint, file_hash
    opening = preview_opening(scene)
    workflow = Path(settings.COMFYUI_VIDEO_WORKFLOW_PATH)
    return fingerprint({
        "image_path": str(opening), "image_sha256": file_hash(opening),
        "description": scene.visual_description, "dialogue": scene.dialogue,
        "character_name": scene.character_name, "image_prompt": scene.image_prompt,
        "script": scene.project.script if scene.project else None,
        "shot_spec": getattr(scene, "shot_spec", None),
        "sampling": settings.video_sampling(None),
        "cfg": settings.GENERATION_VIDEO_CFG,
        "workflow": str(workflow),
        "workflow_sha256": file_hash(workflow) if workflow.is_file() else None,
    })


def scene_inventory(root, scenes, clips):
    from src.services.launch_story import trial_prompt
    from src.services.preview_editor import sources

    by_id = {s.id: s for s in scenes}
    try:
        project = getattr(scenes[0], "project", None) if scenes else None
        script = json.loads(project.script) if project and project.script else {}
        cast = {item["name"]: item.get("description", "") for item in script.get("characters", [])}
        prompts = {shot["scene_number"]: trial_prompt(shot) for shot in script.get("scenes", [])}
    except (ValueError, TypeError, KeyError, AttributeError):
        prompts, cast = {}, {}
    stats = {}
    for scene in sorted(scenes, key=lambda item: item.scene_number):
        try:
            signature = scene_signature(scene)
            frame = str(preview_opening(scene))
        except (ValueError, OSError, RuntimeError):
            signature = None
        stats[scene.id] = {"number": scene.scene_number, "keyframe": bool(signature),
                           "signature": signature, "versions": 0, "older": 0,
                           "frame": frame if signature else None,
                           "trial": not bool(scene.image_path),
                           "prompt": prompts.get(scene.scene_number) or getattr(scene, "image_prompt", "") or "",
                           "action": (scene.visual_description or "")[:120]}
    available = []
    for take in sources(root / "previews", clips):
        if take["take"].startswith("scene/"):
            path = Path(take["path"])
            sid = int(path.name.split("_")[1])
            if sid not in by_id:
                continue
            record = stats[sid]
            sidecar = path.with_suffix(".source.json")
            stored = None
            try:
                if sidecar.resolve() == sidecar and sidecar.stat().st_size < 4096:
                    stored = json.loads(sidecar.read_text("utf8"))
            except (ValueError, OSError, RuntimeError):
                pass
            if isinstance(stored, dict) and stored.get("rejected"):
                for clip in clips:
                    if clip["path"] == str(path):
                        clip["note"] = "试拍未通过 · " + str(stored["rejected"])[:100]
                continue
            if not (record["signature"] and isinstance(stored, dict)
                    and stored.get("signature") == record["signature"]):
                record["older"] += 1
                continue
            record["versions"] += 1
            line = (by_id[sid].dialogue or "").strip()
            take["line"] = "" if line.lower() in {"无", "无对白", "没有对白", "none", "null", "-", "n/a"} else line
            speaker = getattr(by_id[sid], "character_name", None) or ""
            take["speaker"] = speaker if take["line"] else ""
            take["voice"] = "low" if re.search(r"岁男|男性", str(cast.get(speaker, ""))) else "natural"
            take["scene_id"] = sid
            take["number"] = record["number"]
        available.append(take)
    for item in stats.values():
        del item["signature"]
    return available, list(stats.values())


def horizontal_tearing(frames) -> bool:
    """Look for a sustained, abrupt shift to horizontal bands within a single take."""
    import numpy as np

    if len(frames) < 5:
        return False
    samples = np.asarray(frames, dtype=np.float32)
    dx = np.abs(np.diff(samples, axis=2)).mean(axis=(1, 2))
    dy = np.abs(np.diff(samples, axis=1)).mean(axis=(1, 2))
    ratio = dy / np.maximum(dx, 1.0)
    drift = np.abs(samples - samples[:1]).mean(axis=(1, 2))
    bad = (ratio > max(2.1, 2.6 * np.median(ratio[:3]))) & (drift > 30)
    return bool(np.any(bad[:-2] & bad[1:-1] & bad[2:]))


class TrialVideoRejected(ValueError):
    """An isolated bad take can be skipped without retrying the GPU job."""


def validate_trial_video(path: Path):
    import subprocess
    import numpy as np

    result = subprocess.run([
        "ffmpeg", "-v", "error", "-xerror", "-i", str(path), "-t", "15",
        "-vf", "fps=5,scale=160:288", "-pix_fmt", "gray", "-f", "rawvideo", "-"
    ], capture_output=True, timeout=40, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode or not result.stdout or len(result.stdout) % (160 * 288):
        raise TrialVideoRejected("试拍视频无法完整解码，请重新试拍")
    frames = np.frombuffer(result.stdout, dtype=np.uint8).reshape(-1, 288, 160)
    if horizontal_tearing(frames):
        raise TrialVideoRejected("画面疑似横向撕裂，已排除出自动剪辑，请重新试拍")
