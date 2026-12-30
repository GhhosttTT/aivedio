"""Read project-owned trial clips separately from approved production assets."""
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import httpx


# Bump when the set of inputs to scene_signature changes.
PREVIEW_SIGNATURE_VERSION = 4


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


def preview_catalog(project_dir: Path, scenes: dict[int, int], *, include_edits: bool = True) -> list[dict]:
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
        if include_edits and index.is_file() and index.resolve() == index and index.stat().st_size <= 256_000:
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
                previous = len(clips)
                add(folder / name, str(item.get("title") or name), str(item.get("note") or ""), item.get("chapters"))
                if len(clips) > previous and ("cut_sha256" in item or "video_sha256" in item):
                    clips[-1].update(cut_sha256=item.get("cut_sha256"), video_sha256=item.get("video_sha256"))
    split = len(clips)
    for path in folder.glob("scene_*.mp4"):
        match = re.fullmatch(r"scene_(\d{1,18})_[\da-fA-F-]{36}\.mp4", path.name)
        if match and int(match[1]) in scenes:
            add(path, f"第 {scenes[int(match[1])]} 镜", "分镜试拍 · 未经成片审核")
    return clips[:split] + sorted(clips[split:], key=lambda c: c["modified_at"], reverse=True)


def _current_trial_prompt(scene, item):
    from src.services.launch_story import trial_prompt

    try:
        return trial_prompt(item) or getattr(scene, "image_prompt", "") or ""
    except (TypeError, AttributeError):
        return getattr(scene, "image_prompt", "") or ""


def _shot_inputs(scene):
    """Use the current shot, visible cast, shared blocking and actual style controls."""
    from src.services.character_identity_service import load_identity_spec
    from src.services.scene_context import cast_names, current_scene
    from src.services.storyboard_skill import scene_binding
    from src.services.visual_style_assets import VisualStyleAssetService

    project = getattr(scene, "project", None)
    item = current_scene(scene, project)
    names = cast_names(scene, item)
    cast = []
    for actor in getattr(project, "characters", None) or []:
        if actor.name in names:
            cast.append({
                "name": actor.name, "appearance": getattr(actor, "appearance", None),
                "personality": getattr(actor, "personality", None),
                "identity": load_identity_spec(getattr(actor, "visual_description", None)),
            })
    style = VisualStyleAssetService()
    return {
        "number": getattr(scene, "scene_number", None), "story": item, "binding": scene_binding(scene),
        "visible": sorted(cast, key=lambda item: item["name"]),
        "style": style.generation_prompt_for_project(scene.project_id),
        "negative": style.generation_negative_for_project(scene.project_id),
    }


def trial_frame_path(scene) -> Path:
    """Unapproved stills are tied to this scene and never written to its production image_path."""
    from src.services.generation_review import fingerprint
    from src.utils.storage import storage_manager

    root = storage_manager.base_path.resolve() / "projects" / str(scene.project_id)
    folder = root / "previews" / "frames"
    if folder.resolve() != folder:
        raise ValueError("试拍目录无效")
    from src.services.scene_context import current_scene
    from src.services.storyboard_skill import scene_binding

    item = current_scene(scene, getattr(scene, "project", None))
    base = [scene.visual_description, scene.image_prompt, scene.character_name]
    # Timing and motion-only edits must not discard a manually chosen opening pose.
    revision = fingerprint([*base, _current_trial_prompt(scene, item), item.get("characters"),
                            item.get("character_description"), scene_binding(scene)])
    target = folder / f"{scene.id}-{revision}.png"
    if not target.exists():
        # Only reuse the exact old scene + script digest. Never glob for a nearby revision.
        raw = getattr(getattr(scene, "project", None), "script", None)
        old = folder / f"{scene.id}-{fingerprint([*base, raw])}.png"
        if old.is_file() and old.resolve() == old:
            return old
    return target


def trial_frame_revision(scene) -> str:
    """Identify both the intended shot and any existing trial still before replacement."""
    from src.services.generation_review import file_hash, fingerprint

    path = trial_frame_path(scene)
    if path.resolve() != path:
        raise ValueError("试拍首帧路径无效")
    digest = file_hash(path) if path.exists() else None
    return fingerprint([path.name, scene.scene_number, scene.dialogue, getattr(scene, "shot_spec", None), digest])


def preview_opening(scene) -> Path:
    from src.utils.storage import storage_manager

    root = storage_manager.base_path.resolve() / "projects" / str(scene.project_id)
    opening = Path(scene.image_path).resolve() if scene.image_path else trial_frame_path(scene)
    if opening.resolve() != opening or not opening.is_relative_to(root) or not opening.is_file():
        raise ValueError("分镜关键帧不存在或不属于当前项目")
    return opening


def preview_duration_limit(scene) -> float | None:
    """Recorded dialogue and motion-controlled shots keep their planned duration."""
    from src.config import settings
    from src.services import ltx_union

    if getattr(scene, "audio_path", None) or ltx_union.independent_scene(scene):
        return None
    seconds = settings.GENERATION_VIDEO_PREVIEW_SECONDS
    return seconds if seconds > 0 else None


def scene_signature(scene, *, legacy_v3=False) -> str:
    from src.config import settings
    from src.services.generation_review import fingerprint, file_hash
    opening = preview_opening(scene)
    workflow = Path(settings.COMFYUI_VIDEO_WORKFLOW_PATH)
    return fingerprint({
        "image_path": str(opening), "image_sha256": file_hash(opening),
        "description": scene.visual_description, "dialogue": scene.dialogue,
        "character_name": scene.character_name, "image_prompt": scene.image_prompt,
        "script": (scene.project.script if scene.project else None) if legacy_v3 else _shot_inputs(scene),
        "shot_spec": getattr(scene, "shot_spec", None),
        "timing": {
            "limit": preview_duration_limit(scene),
            "dialogue_seconds": getattr(scene, "audio_duration", None),
            "target": settings.GENERATION_VIDEO_TARGET_SECONDS,
            "fps": max(8, int(settings.GENERATION_VIDEO_MODEL_FPS)),
            "max_frames": settings.GENERATION_VIDEO_MAX_FRAMES,
            "max_seconds": settings.GENERATION_VIDEO_MAX_SECONDS,
        },
        "sampling": settings.video_sampling(None),
        "cfg": settings.GENERATION_VIDEO_CFG,
        "workflow": str(workflow),
        "workflow_sha256": file_hash(workflow) if workflow.is_file() else None,
    })


def record_preview(path: Path, signature: str, *, rejection: str = "",
                   trimmable: bool = False, trim_frames: tuple[int, int] | None = None):
    """Bind the worker's outcome to these exact bytes and signature rules."""
    from src.services.generation_review import file_hash
    from src.utils.atomic_json import write_json_atomic

    data = {"signature_version": PREVIEW_SIGNATURE_VERSION, "video_sha256": file_hash(path)}
    if rejection:
        data.update(rejected=rejection[:500], rejected_signature=signature)
        if trimmable:
            data["trim_signature"] = signature
            if trim_frames is not None:
                data["trim_frames"] = trim_frames
    else:
        data["signature"] = signature
    write_json_atomic(path.with_suffix(".source.json"), data)


def preview_take_status(path: Path, signature: str | None, *, take: dict | None = None, legacy_scene=None) -> tuple[str, str]:
    """Old, unversioned receipts still require an exact match with today's inputs."""
    from src.services.generation_review import file_hash

    sidecar = path.with_suffix(".source.json")
    try:
        if sidecar.resolve() != sidecar or sidecar.stat().st_size >= 4096:
            return "unverified", "试拍记录不完整"
        stored = json.loads(sidecar.read_text("utf8"))
        if not isinstance(stored, dict):
            return "unverified", "试拍记录无效"
        if "signature_version" in stored:
            if type(stored["signature_version"]) is int and stored["signature_version"] == 2:
                return "outdated", "旧版试拍缺少时长依据，请核对后按需重新试拍"
            version = stored["signature_version"]
            if type(version) is not int or version not in (3, PREVIEW_SIGNATURE_VERSION):
                return "incompatible", "试拍服务签名版本不一致"
            if not stored.get("video_sha256"):
                return "unverified", "缺少试拍文件摘要"
        listed = take.get("video_sha256") if take is not None else None
        if "video_sha256" in stored or listed is not None:
            current = file_hash(path)
            if listed is not None and current != listed:
                return "unverified", "读取试拍列表时视频已变化，请刷新后核对"
            if "video_sha256" in stored and stored["video_sha256"] != current:
                return "unverified", "视频已替换，原检查结果失效"
        if stored.get("signature_version") == 3 and legacy_scene is not None and signature:
            # Version 3 bound the whole script. Accept only an exact original
            # match with intact media and retain any original rejection.
            signature = scene_signature(legacy_scene, legacy_v3=True)
    except (ValueError, OSError, RuntimeError):
        return "unverified", "试拍记录缺失或暂时不可读"
    reason = str(stored.get("rejected") or "")[:100]
    if reason:
        recorded = stored.get("trim_signature") or stored.get("rejected_signature")
        if recorded and recorded != signature:
            return "outdated", "试拍所用分镜或配置已变化"
        if signature and stored.get("trim_signature") == signature:
            suggestion = stored.get("trim_frames")
            if (take is not None and isinstance(suggestion, list) and len(suggestion) == 2
                    and all(type(n) is int for n in suggestion)
                    and 0 <= suggestion[0] <= suggestion[1] - 10 <= 740):
                take["trim_frames"] = suggestion
            return "trimmable", reason
        return "rejected", reason
    if not stored.get("signature"):
        return "unverified", "缺少分镜签名"
    if not signature or stored["signature"] != signature:
        return "outdated", "分镜、首帧或生成配置已变化"
    return "ready", ""


def preview_state(record: dict) -> str:
    if record["versions"]:
        return "ready"
    if not record["keyframe"]:
        return "missing_frame"
    for state in ("incompatible", "unverified", "trimmable", "rejected", "outdated"):
        if record["counts"].get(state):
            return state
    return "missing"


def scene_inventory(root, scenes, clips, *, allow_trimming=False):
    from src.services.scene_context import current_item, index_scenes, script_payload
    from src.services.shot_complexity_service import NO_DIALOGUE_MARKERS
    from src.services.preview_editor import sources
    from src.services.generation_review import file_hash

    by_id = {s.id: s for s in scenes}
    project = getattr(scenes[0], "project", None) if scenes else None
    script = script_payload(project)
    shots = index_scenes(script)
    actors = script.get("characters")
    cast = {item["name"]: item.get("description", "") for item in actors
            if isinstance(item, dict) and isinstance(item.get("name"), str)} if isinstance(actors, list) else {}
    stats = {}
    for scene in sorted(scenes, key=lambda item: item.scene_number):
        try:
            signature = scene_signature(scene)
            frame = str(preview_opening(scene))
        except (ValueError, OSError, RuntimeError):
            signature = None
        frame_revision = None
        if not scene.image_path:
            try:
                frame_revision = trial_frame_revision(scene)
            except (ValueError, OSError, RuntimeError):
                pass  # A missing or unsafe storage location must not enable replacement.
        stats[scene.id] = {"number": scene.scene_number, "keyframe": bool(signature),
                           "signature": signature, "versions": 0, "older": 0, "counts": {},
                           "frame": frame if signature else None, "frame_revision": frame_revision,
                           "trial": not bool(scene.image_path),
                           "prompt": _current_trial_prompt(scene, current_item(scene, shots.get(scene.scene_number))),
                           "action": (scene.visual_description or "")[:120]}
    available = []
    by_path = {clip["path"]: clip for clip in clips}
    for take in sources(root / "previews", clips):
        if take["take"].startswith("scene/"):
            path = Path(take["path"])
            sid = int(path.name.split("_")[1])
            if sid not in by_id:
                continue
            record = stats[sid]
            try:
                take["video_sha256"] = file_hash(path)
                by_path[str(path)]["video_sha256"] = take["video_sha256"]
                state, reason = preview_take_status(path, record["signature"], take=take, legacy_scene=by_id[sid])
            except OSError:
                state, reason = "unverified", "试拍文件暂时不可读"
            counts = record["counts"]
            counts[state] = counts.get(state, 0) + 1
            if state == "ready":
                record["versions"] += 1
            else:
                clip = by_path[str(path)]
                clip["take_status"] = state
                if state in {"trimmable", "rejected"}:
                    clip["note"] = "试拍未通过 · " + reason
                else:
                    record["older"] += 1
                    clip["note"] = reason
                if state != "trimmable" or not allow_trimming:
                    continue
                take["trim_warning"] = reason
            line = (by_id[sid].dialogue or "").strip()
            take["line"] = "" if line.lower() in NO_DIALOGUE_MARKERS else line
            speaker = getattr(by_id[sid], "character_name", None) or ""
            take["speaker"] = speaker if take["line"] else ""
            take["voice"] = "low" if re.search(r"岁男|男性", str(cast.get(speaker, ""))) else "natural"
            take["scene_id"] = sid
            take["number"] = record["number"]
        available.append(take)
    for item in stats.values():
        item["state"] = preview_state(item)
        item["revision"] = item.pop("signature")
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


class TrialChromaRejected(TrialVideoRejected):
    """Manual trims may use clean intervals after revalidation."""
    trim_frames: tuple[int, int] | None = None


def _flash_samples(rgb, *, stride=2, max_hold=1):
    """Locate repeated chroma jumps in the same tile, ignoring global cuts."""
    import numpy as np

    if len(rgb) < 3:
        return []
    samples = rgb[:, ::stride, ::stride].astype(np.float32)
    chroma = samples - samples.mean(axis=-1, keepdims=True)
    jumps = np.abs(np.diff(chroma, axis=0)).max(axis=-1)
    frames, height, width = jumps.shape
    h, w = height // 16, width // 16
    if not h or not w:
        return []
    tiles = jumps[:, :h*16, :w*16].reshape(frames, h, 16, w, 16).mean(axis=(2, 4))
    high = (tiles > 55) & (tiles > 3 * jumps.mean(axis=(1, 2), keepdims=True))
    repeated = high[:-1] & high[1:] & (tiles[1:] > 72)
    if frames >= 3:
        repeated[:-1] |= high[:-2] & high[1:-1] & high[2:]
    hits = set((np.flatnonzero(repeated.any(axis=(1, 2))) + 1).tolist())
    if max_hold > 1:
        # A localized glitch may hold for a few frames. Require opposite
        # transitions back to the same color so a single cut stays valid.
        colors = chroma[:, :h*16, :w*16].reshape(frames+1, h, 16, w, 16, 3).mean(axis=(2, 4))
        for hold in range(2, min(max_hold + 1, frames)):
            pair = high[:-hold] & high[hold:] & (tiles[hold:] > 72)
            if not pair.any():
                continue
            returned = np.abs(colors[hold+1:] - colors[:-hold-1]).max(axis=-1) < 30
            for index in np.flatnonzero((pair & returned).any(axis=(1, 2))):
                hits.update(range(int(index)+1, int(index)+1+hold))
    return sorted(hits)


def _suggest_trim(hits, samples, *, rate=8):
    """Round safe ranges inward on the editor's 25 fps grid."""
    if not hits:
        return None
    start = 0
    best = None
    # The last sample may represent a partial interval at the end of the source.
    for hit in [*hits, samples + 1]:
        left = (start * 25 + rate - 1) // rate
        right = (hit - 2) * 25 // rate
        if right - left >= 10 and (best is None or right - left > best[1] - best[0]):
            best = (left, right)
        start = hit + 3
    return best


def chroma_flashes(rgb) -> bool:
    return bool(_flash_samples(rgb))


def _edit_grid_flashes(rgb):
    """Check one-frame flashes and slower oscillation with bounded working arrays."""
    import numpy as np

    hits = set()
    for offset in range(0, len(rgb), 48):
        # Overlap by the longest hold plus its return to the baseline.
        block = rgb[offset:offset+55]
        hits.update(offset + i for i in _flash_samples(block, stride=1, max_hold=6))
    # At 25 fps a flash that persists for multiple frames has non-adjacent
    # transitions. Keep the earlier 8 Hz check without decoding the clip twice.
    indices = np.arange(round(len(rgb) * 8 / 25))
    indices = ((indices * 2 + 1) * 25 // 16).clip(max=len(rgb)-1)
    sparse = rgb[indices]
    for offset in range(0, len(sparse), 48):
        for i in _flash_samples(sparse[offset:offset+51], stride=1):
            index = int(indices[offset+i])
            if not hits.intersection(range(index - 2, index + 3)):
                hits.add(index)
    return sorted(hits), sparse


def validate_trial_video(path: Path, *, start: float = 0, seconds: float | None = None):
    import subprocess
    import numpy as np

    if (type(start) not in (int, float) or not 0 <= start < 30
            or (seconds is not None and (type(seconds) not in (int, float)
                                        or not 0 < seconds <= 30 - start + 1e-6))):
        raise ValueError("试拍检查区间无效")
    # Include one sentinel frame for overlong sources. Match the editor's
    # seek, trim and fps filters, inspecting every frame the viewer will see.
    limit = seconds if seconds is not None else 30.08 - start
    result = subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-ss", str(start), "-t", str(limit),
        "-i", str(path), "-map", "0:v:0", "-vf", "fps=25,scale=80:144", "-frames:v", "751",
        "-pix_fmt", "rgb24", "-f", "rawvideo", "-"
    ], capture_output=True, timeout=40, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode or not result.stdout or len(result.stdout) % (80 * 144 * 3):
        raise TrialVideoRejected("试拍视频无法完整解码，请重新试拍")
    rgb = np.frombuffer(result.stdout, dtype=np.uint8).reshape(-1, 144, 80, 3)
    if len(rgb) > round((30 - start) * 25):
        raise TrialVideoRejected("试拍素材超过 30 秒，请拆分后重新检查")
    if seconds is not None and len(rgb) < round(seconds * 25) - 1:
        raise TrialVideoRejected("素材提前结束，请缩短选取区间")
    hits, sparse = _edit_grid_flashes(rgb)
    if hits:
        error = TrialChromaRejected(f"素材约 {start + hits[0]/25:.2f} 秒处出现异常色块，请调整裁剪区间或重新试拍")
        if start == 0 and seconds is None:
            error.trim_frames = _suggest_trim(hits, len(rgb), rate=25)
        raise error
    if horizontal_tearing(sparse.mean(axis=-1, dtype=np.float32)):
        raise TrialVideoRejected("画面疑似横向撕裂，请调整裁剪区间或重新试拍")
