"""Local queue receipts shared by the API and Celery workers on the same storage."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import json
import math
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
        if (not isinstance(data, dict)
                or type(data.get("until")) not in (float, int)
                or not math.isfinite(data["until"]) or data["until"] < 0
                or data.get("state") not in ("queued", "running", "completed", "failed")
                or not isinstance(data.get("signature"), str) or not data["signature"].strip()
                or not isinstance(data.get("worker_lock", False), bool)
                or str(UUID(data["job_id"])) != data["job_id"]):
            raise ValueError
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError) as exc:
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
    # Publication moves the sidecar first. An incomplete pair is not a
    # terminal result. Consult the worker lock and job receipt for liveness.
    if not path.is_file() or not path.stat().st_size:
        return None
    state, reason = preview_take_status(path, signature)
    if state == "ready":
        return {"status": "completed", "video_path": str(path), "reviewed": False}
    return {"status": "failed", "error": reason, "take_rejected": state in {"trimmable", "rejected"}}


def _worker_lock(path: Path):
    # Use a separate inode from the receipt lock so callers can inspect a live job.
    return json_update_lock(path.with_suffix(".worker"), blocking=False)


def _current_locked(path: Path, project_id: int, scene_id: int) -> dict:
    job = read_receipt(path)
    if job.get("state") != "running" or not job.get("worker_lock"):
        return job
    # A worker holds this lock continuously from claim through publication.
    # An ungraceful process exit releases it even before the Celery timeout.
    try:
        with _worker_lock(path):
            pass
    except BlockingIOError:
        return job
    take = completed_take(project_id, scene_id, job["job_id"], job["signature"])
    job.update(state=take["status"] if take else "failed", until=time.time())
    write_json_atomic(path, job)
    return job


def current_job(project_id: int, scene_id: int) -> dict:
    path = receipt(project_id, scene_id)
    with json_update_lock(path):
        return _current_locked(path, project_id, scene_id)


def _active(job: dict) -> bool:
    return (job.get("state") in {"queued", "running"}
            and (job["until"] > time.time() or (job["state"] == "running" and job.get("worker_lock") is True)))


def reserve(project_id: int, scene_id: int, signature: str, only_missing: bool) -> tuple[str, bool]:
    path = receipt(project_id, scene_id)
    with json_update_lock(path):
        previous = _current_locked(path, project_id, scene_id)
        if _active(previous):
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


def _claim(project_id: int, scene_id: int, job_id: str, signature: str, locks: ExitStack | None) -> bool:
    path = receipt(project_id, scene_id)
    with json_update_lock(path):
        job = read_receipt(path)
        if (job.get("job_id") != job_id or job.get("state") != "queued"
                or job.get("signature") != signature or job["until"] <= time.time()):
            return False
        if locks is not None:
            try:
                locks.enter_context(_worker_lock(path))
            except BlockingIOError:
                return False
            job["worker_lock"] = True
        job.update(state="running", until=time.time() + RUN_SECONDS)
        write_json_atomic(path, job)
        return True


def claim(project_id: int, scene_id: int, job_id: str, signature: str) -> bool:
    """Support older callers which cannot hold a lock for the life of the render."""
    return _claim(project_id, scene_id, job_id, signature, None)


@contextmanager
def worker_claim(project_id: int, scene_id: int, job_id: str, signature: str):
    with ExitStack() as locks:
        yield _claim(project_id, scene_id, job_id, signature, locks)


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
