"""Local queue receipts shared by the API and Celery workers on the same storage."""
from __future__ import annotations

import json
import time
from pathlib import Path
from uuid import UUID, uuid4

from src.services.local_previews import preview_catalog, preview_take_status
from src.utils.atomic_json import json_update_lock, write_json_atomic
from src.utils.storage import storage_manager

# Queue messages expire before a new reservation is allowed. A running worker
# has a separate deadline longer than the configured 3900-second hard limit.
QUEUE_SECONDS = 3600
RUN_SECONDS = 4200


class PreviewConflict(ValueError):
    pass


def receipt(project_id: int, scene_id: int) -> Path:
    return storage_manager.base_path / "preview-jobs" / str(project_id) / f"{scene_id}.json"


def read_receipt(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf8"))
        if not isinstance(data, dict) or not isinstance(data.get("until"), (float, int)):
            raise ValueError
        UUID(data["job_id"])
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise PreviewConflict("试拍任务记录暂时无法核对，请检查本机存储后重试") from exc


def trial_path(project_id: int, scene_id: int, job_id: str) -> Path:
    root = storage_manager.base_path.resolve() / "projects" / str(project_id) / "previews"
    path = root / f"scene_{scene_id}_{UUID(job_id)}.mp4"
    if path.resolve() != path:
        raise PreviewConflict("试拍文件路径无效")
    return path


def completed_take(project_id: int, scene_id: int, job_id: str, signature: str) -> dict | None:
    path = trial_path(project_id, scene_id, job_id)
    if not path.with_suffix(".source.json").is_file():
        return None
    if not path.is_file() or not path.stat().st_size:
        return {"status": "failed", "error": "试拍文件缺失或为空"}
    state, reason = preview_take_status(path, signature)
    if state == "ready":
        return {"status": "completed", "video_path": str(path), "reviewed": False}
    return {"status": "failed", "error": reason, "take_rejected": state in {"trimmable", "rejected"}}


def reserve(project_id: int, scene_id: int, signature: str, only_missing: bool) -> tuple[str, bool]:
    path = receipt(project_id, scene_id)
    with json_update_lock(path):
        previous = read_receipt(path)
        if previous.get("state") in {"queued", "running"} and previous["until"] > time.time():
            if previous.get("signature") == signature:
                return previous["job_id"], False
            if previous["state"] == "running":
                raise PreviewConflict("旧版分镜仍在试拍，请等待当前镜头结束后重试")
        if only_missing:
            root = storage_manager.base_path.resolve() / "projects" / str(project_id)
            clips = preview_catalog(root, {scene_id: 1}, include_edits=False)
            if clips:
                raise PreviewConflict("该镜已有试拍记录，请刷新核对后按需单镜重拍")
        job_id = str(uuid4())
        write_json_atomic(path, {"job_id": job_id, "signature": signature,
                                 "state": "queued", "until": time.time() + QUEUE_SECONDS})
        return job_id, True


def claim(project_id: int, scene_id: int, job_id: str, signature: str) -> bool:
    path = receipt(project_id, scene_id)
    with json_update_lock(path):
        job = read_receipt(path)
        if (job.get("job_id") != job_id or job.get("state") != "queued"
                or job.get("signature") != signature or job["until"] <= time.time()):
            return False
        job.update(state="running", until=time.time() + RUN_SECONDS)
        write_json_atomic(path, job)
        return True


def finish(project_id: int, scene_id: int, job_id: str, state: str, *, queued_only=False):
    path = receipt(project_id, scene_id)
    with json_update_lock(path):
        job = read_receipt(path)
        if job.get("job_id") != job_id or job.get("state") not in {"queued", "running"}:
            return
        if queued_only and job["state"] != "queued":
            return
        job.update(state=state, until=time.time())
        write_json_atomic(path, job)
