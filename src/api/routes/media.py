"""Short-lived links to project-owned artifacts; no public storage directory."""
from datetime import timedelta
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from anyio import to_thread
import subprocess
from uuid import uuid4
from pydantic import BaseModel, Field
from src.services.generation_review import file_hash
from src.services.preview_editor import Cut, render, RENDER, attach_edits

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from src.api.auth import create_access_token, decode_access_token
from src.api.dependencies import get_current_user
from src.config import settings
from src.database.models import Project, Scene
from src.services.local_previews import PREVIEW_SIGNATURE_VERSION, local_device, preview_catalog, scene_inventory
from src.database.session import get_db_session
from src.utils.storage import storage_manager
from src.utils.atomic_json import json_update_lock

router = APIRouter(prefix="/api", tags=["媒体"])
ALLOWED = {".mp4", ".mov", ".webm", ".m4v", ".mkv", ".png", ".jpg", ".jpeg", ".webp", ".srt", ".ass", ".json", ".wav", ".mp3", ".zip"}


def project_file(project_id: int, path: str) -> Path:
    storage_root = storage_manager.base_path.resolve()
    localization_root = Path(settings.STORAGE_PATH).resolve()
    roots = (
        storage_root / "projects" / str(project_id),
        storage_root / "characters" / str(project_id),
        localization_root / f"project_{project_id}" / "localization",
    )
    try:
        candidate = Path(path).resolve()
        # Resolve the file, but keep the project directories fixed so a
        # symlink cannot move the allowed boundary into another project.
        if (not any(candidate.is_relative_to(root) for root in roots)
                or candidate.suffix.lower() not in ALLOWED or not candidate.is_file()):
            raise HTTPException(404, "文件不存在")
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(404, "文件不存在") from exc
    return candidate


@router.get("/projects/{project_id}/local-previews")
def local_previews(project_id: int, user=Depends(get_current_user), db: Session = Depends(get_db_session)):
    if not db.query(Project.id).filter(Project.id == project_id, Project.user_id == user.id).first():
        raise HTTPException(404, "项目不存在")
    scenes = db.query(Scene).filter(Scene.project_id == project_id).all()
    root = storage_manager.base_path.resolve() / "projects" / str(project_id)
    clips = preview_catalog(root, {scene.id: scene.scene_number for scene in scenes})
    available, inventory = scene_inventory(root, scenes, clips, allow_trimming=True)
    attach_edits(clips)
    return {"signature_version": PREVIEW_SIGNATURE_VERSION, "guarded_submissions": True,
            "clips": clips, "device": local_device(settings.COMFYUI_BASE_URL),
            "takes": available, "inventory": inventory, "scene_count": len(scenes),
            "preview_scene_count": sum(item["versions"] > 0 for item in inventory)}


@router.post("/projects/{project_id}/local-previews/edit")
def edit_preview(project_id: int, cut: Cut, user=Depends(get_current_user), db: Session = Depends(get_db_session)):
    if not db.query(Project.id).filter(Project.id == project_id, Project.user_id == user.id).first():
        raise HTTPException(404, "项目不存在")
    scenes = db.query(Scene).filter(Scene.project_id == project_id).all()
    root = storage_manager.base_path.resolve() / "projects" / str(project_id)
    clips = preview_catalog(root, {scene.id: scene.scene_number for scene in scenes})
    available, inventory = scene_inventory(root, scenes, clips, allow_trimming=True)
    if not available:
        raise HTTPException(400, "请先生成分镜试拍")
    if not RENDER.acquire(blocking=False):
        raise HTTPException(409, "正在合成另一部试拍，请稍后再试")
    try:
        return {"path": render(root / "previews", available, cut,
                               expected_scenes=[item["number"] for item in inventory])}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise HTTPException(500, "本地合成失败，请检查视频素材、FFmpeg 和配音环境") from exc
    finally:
        RENDER.release()


@router.get("/projects/{project_id}/media-url")
def media_url(project_id: int, path: str, user=Depends(get_current_user), db: Session = Depends(get_db_session),
              expected_sha256: str | None = Query(None, pattern=r"^[a-f0-9]{64}$")):
    project = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if project is None:
        raise HTTPException(404, "项目不存在")
    candidate = project_file(project_id, path)
    digest = file_hash(candidate)
    if expected_sha256 is not None and digest != expected_sha256:
        raise HTTPException(409, "素材版本已变更，请刷新并重新选择")
    token = create_access_token({"kind": "media", "project_id": project_id, "path": str(candidate),
                                 "sha256": digest}, timedelta(minutes=30))
    return {"url": f"/api/media?token={token}"}


class _SignedMediaResponse(FileResponse):
    """Keep verified bytes private until the last ASGI send, including on disconnect."""

    def __init__(self, path: Path, digest: str, download: bool):
        super().__init__(path, filename=path.name if download else None,
                         headers={"Cache-Control": "private, no-cache", "ETag": f'"{digest}"'})
        self.digest = digest

    def _snapshot(self, destination: Path):
        try:
            shutil.copyfile(self.path, destination)
        except FileNotFoundError as exc:
            raise HTTPException(404, "文件不存在") from exc
        if file_hash(destination) != self.digest:
            raise HTTPException(409, "素材版本已变更，请刷新并重新获取链接")

    async def __call__(self, scope, receive, send):
        # FileResponse normally opens the path *after* sending headers.
        # A path replacement or an in-place rewrite must not alter this response.
        with TemporaryDirectory(prefix="signed-media-") as directory:
            snapshot = Path(directory) / "media"
            await to_thread.run_sync(self._snapshot, snapshot)
            self.path = snapshot
            await super().__call__(scope, receive, send)


@router.get("/media")
def read_media(token: str, download: bool = False):
    payload = decode_access_token(token)
    if (
        not payload
        or payload.get("token_type") != "access"
        or payload.get("kind") != "media"
        or not isinstance(payload.get("path"), str)
    ):
        raise HTTPException(401, "媒体链接无效或已过期")
    try:
        project_id = int(payload.get("project_id"))
    except (TypeError, ValueError):
        raise HTTPException(401, "媒体链接无效或已过期")
    if project_id <= 0:
        raise HTTPException(401, "媒体链接无效或已过期")
    candidate = project_file(project_id, payload["path"])
    if payload.get("sha256") != file_hash(candidate):
        raise HTTPException(409, "素材版本已变更，请刷新并重新获取链接")
    return _SignedMediaResponse(candidate, payload["sha256"], download)



class TrialFrameRequest(BaseModel):
    prompt: str = Field(min_length=3, max_length=1200)
    frame_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    only_missing: bool = True


@router.post("/projects/{project_id}/local-previews/frames/{number}")
def make_trial_frame(project_id: int, number: int, body: TrialFrameRequest,
                     user=Depends(get_current_user), db: Session = Depends(get_db_session)):
    from src.services.comfyui_service import ComfyUIService
    from src.services.local_previews import trial_frame_path, trial_frame_revision

    query = db.query(Scene).join(Project).filter(
        Project.user_id == user.id, Scene.project_id == project_id, Scene.scene_number == number
    )
    scene = query.first()
    if not scene:
        raise HTTPException(404, "分镜不存在")
    if scene.image_path:
        raise HTTPException(409, "已有项目关键帧，请在分镜页调整")
    if not body.prompt.strip():
        raise HTTPException(422, "请填写画面描述")

    def check_frame():
        if scene.image_path or scene.scene_number != number:
            raise HTTPException(409, "分镜已更新，请刷新后重新选择")
        target = trial_frame_path(scene)
        revision = trial_frame_revision(scene)
        if target.exists() and (body.only_missing or not body.frame_revision):
            raise HTTPException(409, "已有试拍首帧，请刷新后确认是否替换")
        if body.frame_revision and body.frame_revision != revision:
            raise HTTPException(409, "分镜或试拍首帧已更新，请刷新后重新选择")
        return target, revision

    try:
        # All API processes sharing this local engine use the same nonblocking lock.
        with json_update_lock(storage_manager.base_path / "preview-jobs" / "frames", blocking=False):
            device = local_device(settings.COMFYUI_BASE_URL)
            if not device or device.get("remaining") != 0:
                raise HTTPException(409, "本机引擎离线或正在生成，请稍后重试")
            target, revision = check_frame()
            target.parent.mkdir(exist_ok=True, parents=True)
            tmp = target.with_name(f"draft-{uuid4()}.png")
            db.rollback()
            try:
                service = ComfyUIService(base_url=settings.COMFYUI_BASE_URL, max_retries=1)
                try:
                    service.generate_image(
                        prompt=body.prompt.strip(), width=576, height=1024, steps=25, cfg_scale=5.5,
                        negative_prompt="deformed face, duplicate people, extra fingers, unreadable text, watermark, collage",
                        output_path=str(tmp), use_ipadapter=False,
                    )
                finally:
                    service.client.close()
                scene = query.populate_existing().first()
                if scene is None:
                    raise HTTPException(409, "分镜已移除，请刷新后重新选择")
                if check_frame() != (target, revision):
                    raise HTTPException(409, "分镜已更新，请重新生成")
                tmp.replace(target)
                return {"number": number}
            finally:
                tmp.unlink(missing_ok=True)
    except BlockingIOError as exc:
        raise HTTPException(409, "正在生成试拍首帧，请稍后重试") from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, "生成失败，请检查本机图像模型和工作流") from exc
